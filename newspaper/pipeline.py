from __future__ import annotations

import json
from datetime import datetime

from .batches import finish_batches, prepare_batches
from .config import Settings
from .harness import produce_board
from .notify import deliver, enqueue
from .publish import build, markdown
from .schedule import jobs
from .storage import Store, atomic_json, utcnow


def generate(settings: Settings, store: Store, notify: bool = True, cutoff: datetime | None = None,
             *, manual: bool = False, task_id: str | None = None) -> dict:
    now = utcnow().astimezone(settings.timezone)
    if cutoff is not None:
        if cutoff.tzinfo is None:
            raise ValueError('Cutoff requires an explicit timezone')
        cutoff = cutoff.astimezone(settings.timezone)
        if cutoff.date() != now.date() or cutoff > now:
            raise ValueError('Cutoff must be on the current day and in the past')
    if not settings.sections:
        return {'state': 'awaiting_sections', 'date': now.date().isoformat()}

    scheduled = [(job, window) for job, window in jobs(settings, (cutoff or now) if manual else now, manual=manual)
                 if task_id is None or job['task_id'] == task_id]
    if task_id and not scheduled:
        raise ValueError('Unknown or not yet scheduled task')
    if cutoff is not None:
        scheduled = [(job, {**window, 'window_end': cutoff.isoformat()}
                      if window['date'] == cutoff.date().isoformat() else window) for job, window in scheduled]
    if not manual:
        scheduled = [({**job, 'id': key.split('/', 1)[1]} if job['id'] and
                      (key := store.existing_publication(job, window)) else job, window)
                     for job, window in scheduled]
    boards = {}
    results = {}
    for job, window in scheduled:
        key = '/'.join(filter(None, (window['date'], job['id'])))
        result = {'edition': job['id'], 'date': window['date']}
        results[key] = result
        if store.published(key):
            result['state'] = 'already_published'
            continue
        failures, last = store.db.execute(
            "SELECT count(*),max(finished_at) FROM runs WHERE day=? AND status='failed' AND started_at>?",
            (key, now.timestamp() - 21600)).fetchone()
        if failures >= 3 or (last is not None and now.timestamp() - last < 300):
            result['state'] = 'retry_deferred'
            continue
        boards.setdefault(job['group_id'], []).append((key, job, window))

    batched = bool(settings.values.get('project') or 'schedule' in settings.values)
    batch_ids = prepare_batches(settings, store, scheduled) if notify and batched and boards else []
    for board, board_jobs in boards.items():
        publish_board(settings, store, board, board_jobs, results, notify, batched)

    state = ('partial_failure' if any(r['state'] == 'failed' for r in results.values()) else
             'published' if any(r['state'] == 'published' for r in results.values()) else 'idle')
    if notify:
        notifications = {'sent': 0, 'failed': 0, 'unconfigured': 0, 'uncertain': 0}
        if batch_ids:
            notifications = finish_batches(settings, store, batch_ids)
        elif not batched and boards:
            notifications = deliver(settings, store)
    return {'state': state, 'date': now.date().isoformat(), 'editions': list(results.values()),
            **({'notifications': notifications} if notify else {})}


def publish_board(settings, store, board, board_jobs, results, notify, batched):
    sections = {section['id']: section for section in settings.sections}
    ready = {}
    issues = []
    runs = {}
    for key, job, window in board_jobs:
        started = utcnow().timestamp()
        runs[key] = store.db.execute(
            "INSERT INTO runs(day,started_at,status,metrics) VALUES(?,?,'running',?)",
            (key, started, json.dumps({'stage': 'dsh', 'board': board}))).lastrowid
        if store.db.execute("SELECT 1 FROM editions WHERE day=? AND status='ready'", (key,)).fetchone():
            doc = store.document(key)
            if doc.get('schema_version') == 3:
                ready[key] = doc
                continue
        issues.append({'key': key, 'name': job['name'], 'window': window,
                       'sections': [sections[sid] for sid in job['sections']]})
    store.db.commit()

    def failed(key, error):
        results[key].update(state='failed', error_type=error)
        store.db.execute("UPDATE runs SET status='failed',finished_at=?,error=? WHERE id=?",
                         (utcnow().timestamp(), error, runs[key]))
        store.db.commit()

    reports = {}
    if issues:
        try:
            reports = produce_board(settings, board, issues)
        except Exception as exc:
            for issue in issues:
                failed(issue['key'], type(exc).__name__)

    staged = {}
    for key, job, window in board_jobs:
        if key in ready:
            staged[key] = ready[key]
            if not notify:
                store.db.execute('UPDATE editions SET notify_suppressed=1 WHERE day=?', (key,))
            continue
        if key not in reports:
            if 'state' not in results[key]:
                failed(key, 'EditorialDeferred')
            continue
        try:
            doc = {**reports[key], **window, 'schema_version': 3, 'generated_at': utcnow().isoformat()}
            if job['id']:
                doc['edition'] = key.split('/', 1)[1]
            else:
                doc.pop('edition', None)
            directory = settings.data / 'editions' / key
            directory.mkdir(parents=True, exist_ok=True)
            rendered = markdown(doc, settings)
            atomic_json(directory / 'report.json', doc)
            (directory / 'report.md').write_text(rendered, encoding='utf-8')
            previous = store.db.execute("SELECT notify_suppressed FROM editions WHERE day=?", (key,)).fetchone()
            store.db.execute("DELETE FROM editions WHERE day=? AND status='ready'", (key,))
            store.add(doc, task_id=job['task_id'], suppress_notification=not notify or bool(previous and previous[0]))
            staged[key] = doc
        except Exception as exc:
            store.db.rollback()
            failed(key, type(exc).__name__)
    if staged:
        try:
            build(settings, store)
        except Exception as exc:
            for key in staged:
                failed(key, type(exc).__name__)
        else:
            for key, doc in staged.items():
                store.db.execute("UPDATE editions SET status='published' WHERE day=?", (key,))
                store.db.execute("UPDATE runs SET status='published',finished_at=? WHERE id=?",
                                 (utcnow().timestamp(), runs[key]))
                if notify and not batched:
                    enqueue(settings, store, key)
                results[key].update(state='published', url=settings.base_url + '/daily/' + key + '/',
                                    articles=sum(len(section['articles']) for section in doc['sections']))
    store.db.commit()
