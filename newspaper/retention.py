from __future__ import annotations

import json
from datetime import date, datetime, timedelta

from .config import Settings
from .publish import build
from .storage import Store, expiry, utcnow
from .trash import trash


DAILY_CLEAN_DATE = 'daily-clean-date'


def daily_cleanup_done(settings: Settings, day: date) -> bool:
    try:
        return (settings.data / DAILY_CLEAN_DATE).read_text() == day.isoformat()
    except FileNotFoundError:
        return False


def clean_daily(settings: Settings, store: Store, day: date) -> None:
    if not daily_cleanup_done(settings, day):
        clean(settings, store)
        (settings.data / DAILY_CLEAN_DATE).write_text(day.isoformat())


def clean(settings: Settings, store: Store, now: float | None = None) -> dict:
    now = utcnow().timestamp() if now is None else now
    expired = [row[0] for row in store.db.execute("SELECT day FROM editions WHERE expires_at<=?", (now,))]
    current = settings.web / "current"
    local_day = datetime.fromtimestamp(now, settings.timezone).date()
    today = local_day.isoformat()
    entries = store.editions(now)
    state_file = settings.data / 'site-inputs.json'
    expired_days = {key.split('/')[0] for key in expired}
    for dirname in ('daily', 'downloads'):
        for path in (current / dirname).glob('[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*'):
            day = path.name[:10]
            try:
                expired_path = expiry(day, settings.timezone) <= now
            except ValueError:
                continue
            if expired_path:
                expired_days.add(day)
    build_error = None
    published = {'editions': len(entries), 'release': current.resolve().name, 'changed': False}
    try:
        try:
            saved = json.loads(state_file.read_text())
        except (FileNotFoundError, ValueError):
            saved = {}
        if (expired_days or not isinstance(saved, dict) or not (current / 'site-version.txt').is_file()
                or not (current / 'site-manifest.json').is_file()
                or not (current / 'index.html').is_file()
                or saved.get('release') != current.resolve().name
                or saved.get('date') != today):
            published = build(settings, store, now)
    except Exception as exc:
        build_error = exc
        if expired_days:
            for name in ('index.html', 'feed.xml', 'search.json', 'site-version.txt', 'site-manifest.json'):
                trash(current / name)
            for path in current.glob('feed-*.xml'):
                trash(path)
            trash(current / 'archive')
            for day in expired_days:
                trash(current / 'daily' / day)
                trash(current / 'downloads' / day)
                for suffix in ["md", "json"]:
                    trash(current / 'downloads' / f'{day}.{suffix}')
    for directory in (settings.web / 'releases').iterdir():
        if directory != current.resolve():
            trash(directory)
    # Include orphan directories from crashes or interrupted generation.
    removed = []
    for directory in (settings.data / "editions").iterdir():
        try:
            date.fromisoformat(directory.name)
            due = expiry(directory.name,settings.timezone) <= now
        except ValueError:
            due = True
        if due:
            trash(directory)
            removed.append(directory.name)
    changes_before = store.db.total_changes
    store.db.execute("DELETE FROM notification_batches WHERE expires_at<=?", (now,))
    store.db.execute("DELETE FROM editions WHERE expires_at<=?", (now,))
    store.db.execute("DELETE FROM runs WHERE started_at<=?", (now - 30 * 86400,))
    store.db.execute("DELETE FROM failure_alert_outbox WHERE expires_at<=?", (now,))
    store.db.execute("DELETE FROM workflow_health WHERE updated_at<=?", (now - 30 * 86400,))
    if store.db.execute("SELECT 1 FROM sqlite_master WHERE name='model_token_usage'").fetchone():
        store.db.execute("DELETE FROM model_token_usage WHERE substr(day,1,10)<=?",
                         ((local_day - timedelta(days=30)).isoformat(),))
    store.db.commit()
    if store.db.total_changes > changes_before:
        free = store.db.execute('PRAGMA freelist_count').fetchone()[0]
        pages = store.db.execute('PRAGMA page_count').fetchone()[0]
        if free >= 64 and free * 4 >= pages:
            store.db.execute("VACUUM")
    # Caller holds the shared job lock. Nothing here can belong to an active run.
    for path in (settings.data / "tmp").iterdir():
        trash(path)
    if build_error is not None:
        raise RuntimeError("Website maintenance could not finish the build") from build_error
    return {"removed": removed, **published}
