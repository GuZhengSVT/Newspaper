from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import sqlite3
import tempfile
import time as clock
from datetime import date, datetime, time, timedelta
from pathlib import Path

from .config import TZ, Settings


def utcnow() -> datetime:
    return datetime.now(TZ)


def edition_key(doc: dict) -> str:
    day = date.fromisoformat(doc["date"]).isoformat()
    slug = doc.get("edition", "")
    if slug and not re.fullmatch(r"[a-z][a-z0-9-]{0,40}", slug):
        raise ValueError("Unsafe edition id")
    return day + ("/" + slug if slug else "")


RETENTION_DAYS = 7


def expiry(day: str, timezone=TZ) -> float:
    # Rebuilds never extend retention. Keep the edition date and the next six dates.
    return datetime.combine(date.fromisoformat(day.split("/")[0]) + timedelta(days=RETENTION_DAYS), time(), timezone).timestamp()


def atomic_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".write-")
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


@contextlib.contextmanager
def lock(settings: Settings, wait_seconds: float = 0):
    settings.prepare()
    with (settings.data / "pipeline.lock").open("a") as stream:
        deadline = clock.monotonic() + wait_seconds
        while True:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if clock.monotonic() >= deadline:
                    raise BlockingIOError("Another Newspaper job is already running")
                clock.sleep(0.05)
        yield


class Store:
    def __init__(self, settings: Settings, *, read_only: bool = False):
        self.settings = settings
        database = settings.data / "newspaper.sqlite"
        if read_only:
            self.db = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
            self.db.row_factory = sqlite3.Row
            return
        settings.prepare()
        self.db = sqlite3.connect(database)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
          PRAGMA foreign_keys=ON;
          PRAGMA secure_delete=ON;
          PRAGMA journal_mode=DELETE;
          CREATE TABLE IF NOT EXISTS editions (
            day TEXT PRIMARY KEY, expires_at REAL NOT NULL, status TEXT NOT NULL,
            title TEXT NOT NULL, summary TEXT NOT NULL, legacy INTEGER NOT NULL DEFAULT 0,
            notify_suppressed INTEGER NOT NULL DEFAULT 0
          );
          CREATE TABLE IF NOT EXISTS deliveries (
            day TEXT NOT NULL REFERENCES editions(day) ON DELETE CASCADE, channel TEXT NOT NULL,
            state TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
            next_attempt REAL NOT NULL DEFAULT 0, last_error TEXT,
            PRIMARY KEY(day, channel)
          );
          CREATE TABLE IF NOT EXISTS runs (
            id INTEGER PRIMARY KEY, day TEXT NOT NULL, started_at REAL NOT NULL,
            finished_at REAL, status TEXT NOT NULL, error TEXT
          );
          CREATE TABLE IF NOT EXISTS publication_tasks (
            day TEXT PRIMARY KEY REFERENCES editions(day) ON DELETE CASCADE, task_id TEXT NOT NULL
          );
          CREATE INDEX IF NOT EXISTS publication_task_lookup ON publication_tasks(task_id);
          CREATE TABLE IF NOT EXISTS notification_batches (
            id TEXT PRIMARY KEY, task_id TEXT NOT NULL, period TEXT NOT NULL,
            window_start TEXT NOT NULL, window_end TEXT NOT NULL,
            expected TEXT NOT NULL, channels TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'waiting',
            expires_at REAL NOT NULL
          );
          CREATE TABLE IF NOT EXISTS notification_outbox (
            batch_id TEXT NOT NULL REFERENCES notification_batches(id) ON DELETE CASCADE,
            channel TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
            next_attempt REAL NOT NULL DEFAULT 0, last_error TEXT, PRIMARY KEY(batch_id,channel)
          );
          CREATE TABLE IF NOT EXISTS account_outbox (
            batch_id TEXT NOT NULL REFERENCES notification_batches(id) ON DELETE CASCADE,
            account_id TEXT NOT NULL, channel TEXT NOT NULL, recipient TEXT NOT NULL, options TEXT NOT NULL,
            state TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
            progress INTEGER NOT NULL DEFAULT 0, next_attempt REAL NOT NULL DEFAULT 0, last_error TEXT,
            PRIMARY KEY(batch_id,account_id,channel,recipient)
          );
          CREATE TABLE IF NOT EXISTS workflow_health (
            command TEXT PRIMARY KEY, failures INTEGER NOT NULL, first_failure REAL NOT NULL,
            updated_at REAL NOT NULL, last_error TEXT NOT NULL
          );
          CREATE TABLE IF NOT EXISTS failure_alert_outbox (
            incident_id TEXT NOT NULL, account_id TEXT NOT NULL, channel TEXT NOT NULL,
            recipient TEXT NOT NULL, subject TEXT NOT NULL, body TEXT NOT NULL,
            state TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
            progress INTEGER NOT NULL DEFAULT 0, next_attempt REAL NOT NULL DEFAULT 0,
            last_error TEXT, expires_at REAL NOT NULL,
            PRIMARY KEY(incident_id,account_id,channel,recipient)
          );
        """)
        if 'notify_suppressed' not in {r[1] for r in self.db.execute('PRAGMA table_info(editions)')}:
            self.db.execute('ALTER TABLE editions ADD COLUMN notify_suppressed INTEGER NOT NULL DEFAULT 0')
        if "metrics" not in {r[1] for r in self.db.execute("PRAGMA table_info(runs)")}:
            self.db.execute("ALTER TABLE runs ADD COLUMN metrics TEXT NOT NULL DEFAULT '{}'")
        if 'progress' not in {r[1] for r in self.db.execute('PRAGMA table_info(notification_outbox)')}:
            self.db.execute('ALTER TABLE notification_outbox ADD COLUMN progress INTEGER NOT NULL DEFAULT 0')
        if 'progress' not in {r[1] for r in self.db.execute('PRAGMA table_info(deliveries)')}:
            self.db.execute('ALTER TABLE deliveries ADD COLUMN progress INTEGER NOT NULL DEFAULT 0')
        if 'correction_note' not in {r[1] for r in self.db.execute('PRAGMA table_info(notification_batches)')}:
            self.db.execute("ALTER TABLE notification_batches ADD COLUMN correction_note TEXT NOT NULL DEFAULT ''")
        self.db.commit()

    def close(self) -> None:
        self.db.close()

    def editions(self, now: float | None = None) -> list[dict]:
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM editions WHERE expires_at>? AND status IN ('ready','published') ORDER BY day DESC",
            (now if now is not None else utcnow().timestamp(),),
        )]

    def add(self, doc: dict, task_id: str | None = None, *, suppress_notification: bool = False) -> None:
        key = edition_key(doc)
        self.db.execute(
            "INSERT INTO editions(day,expires_at,status,title,summary,notify_suppressed) VALUES(?,?,'ready',?,?,?)",
            (key, expiry(doc["date"], self.settings.timezone), doc["title"], doc["summary"], int(suppress_notification)),
        )
        if task_id:
            self.db.execute("INSERT INTO publication_tasks(day,task_id) VALUES(?,?)", (key, task_id))
        self.db.commit()

    def existing_publication(self, job: dict, window: dict) -> str | None:
        """A group rename does not create a new issue for the same sections and slot."""
        key=window['date']+'/'+job['id']
        if self.db.execute("select 1 from editions where day=? and status in ('ready','published')",(key,)).fetchone():
            return key
        rows=self.db.execute("""select e.day from editions e join publication_tasks t on t.day=e.day
            where (t.task_id=? or e.day like ?) and e.status in ('ready','published') and e.expires_at>?""",
            (job['task_id'],window['date']+'/%',utcnow().timestamp())).fetchall()
        matches=[]
        for row in rows:
            doc=self.document(row['day'])
            if (all(doc.get(k)==window[k] for k in ['date','window_start','window_end'])
                and {s['id'] for s in doc.get('sections',[])}==set(job['sections'])):
                matches.append((doc['generated_at'],row['day']))
        return max(matches)[1] if matches else None

    def document(self, day: str) -> dict:
        parts = day.split("/")
        date.fromisoformat(parts[0])
        if len(parts) > 2 or (len(parts) == 2 and not re.fullmatch(r"[a-z][a-z0-9-]{0,40}", parts[1])):
            raise ValueError("Unsafe document path")
        return json.loads((self.settings.data / "editions" / day / "report.json").read_text())

    def published(self, day: str) -> bool:
        return self.db.execute("SELECT 1 FROM editions WHERE day=? AND status='published'", (day,)).fetchone() is not None
