"""Parallel collection and editing, followed by one all-board release."""
import asyncio
import json
import logging
from time import monotonic

import httpx

from .batches import prepare_batches, prepare_waiting
from .collection import Collector
from .config import DEFAULT_COLLECTION_TIMEOUT
from .harness import produce_board
from .model_calls import ModelCalls, fingerprint
from .model_status import RELAY_FAILURE_LIMIT, RELAY_HEALTH_KEY, ModelRelayUnavailable
from .notify import enqueue
from .publish import build, markdown
from .schedule import jobs
from .storage import atomic_json, expiry, utcnow

logger = logging.getLogger(__name__)


async def edit(settings, boards, root, history, deadline):
    async with httpx.AsyncClient(timeout=15) as client:
        models = ModelCalls(settings, client)
        collector = Collector(client, models, root / 'cache', settings.values.get('publication_timezones', {}))
        tasks = {}
        for board, issues in boards.items():
            identity = fingerprint([(i['key'], i['window']) for i in issues])[:16]
            folder = root / (board or 'daily') / identity
            tasks[board] = asyncio.create_task(produce_board(settings, board, issues, collector,
                                    models, folder, root / 'cache', history.get(board, [])))
        breaker = asyncio.create_task(models.failed.wait())
        try:
            active = {task: board for board, task in tasks.items()}
            reports = {}
            while active:
                done, _ = await asyncio.wait([*active, breaker], timeout=max(0, deadline - monotonic()),
                                             return_when=asyncio.FIRST_COMPLETED)
                if models.failed.is_set():
                    raise ModelRelayUnavailable(models.problem)
                if not done:
                    raise TimeoutError('共享采编时限已到')
                for task in done:
                    board = active.pop(task)
                    try:
                        reports.update(task.result())
                    except Exception as exc:
                        raise RuntimeError(f'{board}: {type(exc).__name__} {str(exc)[:150]}') from exc
            return reports
        finally:
            for task in [*tasks.values(), breaker, *collector.pages.values(), *models.pending.values()]:
                task.cancel()
            await asyncio.gather(*tasks.values(), breaker, *collector.pages.values(), return_exceptions=True)
            atomic_json(root / 'usage.json', {'model_calls': models.counts, 'reported_total_tokens': models.tokens,
                                              'token_breakdown': models.token_details})
            logger.info('Model usage: calls=%s tokens=%s', models.counts, models.tokens)


def generate(settings, store, notify=True, cutoff=None, *, manual=False, task_id=None, retry_failed=False,
             start=None):
    now = utcnow().astimezone(settings.timezone)
    start = monotonic() if start is None else start
    day = now.date().isoformat()
    if cutoff is not None and (cutoff.tzinfo is None or cutoff.astimezone(settings.timezone).date() != now.date() or cutoff > now):
        raise ValueError('Cutoff requires a past time today with explicit timezone')
    scheduled = [(j, w) for j, w in jobs(settings, (cutoff or now) if manual else now, manual=manual)
                 if expiry(w['date'], settings.timezone) > now.timestamp()]
    full_schedule = scheduled
    if task_id:
        scheduled = [(j, w) for j, w in scheduled if j['task_id'] == task_id]
        if not scheduled:
            raise ValueError('Unknown or not yet scheduled task')
    if not scheduled:
        return {'state': 'idle', 'date': day}
    if cutoff:
        scheduled = [(j, {**w, 'window_end': cutoff.isoformat()} if w['date'] == day else w) for j, w in scheduled]
    sections = {s['id']: s for s in settings.sections}
    boards, missing, runs = {}, {}, {}
    for j, w in scheduled:
        key = (store.existing_publication(j, w) if not manual else None) or '/'.join(filter(None, [w['date'], j['id']]))
        if store.published(key):
            continue
        missing[key] = (j, w)
        if not store.db.execute("SELECT 1 FROM editions WHERE day=? AND status='ready'", (key,)).fetchone():
            boards.setdefault(j['group_id'], []).append({'key': key, 'name': j['name'], 'window': w,
                                               'sections': [sections[sid] for sid in j['sections']]})
    if not missing:
        if notify and (settings.values.get("project") or "schedule" in settings.values):
            prepare_waiting(settings, store)
        return {'state': 'idle', 'date': day}
    batched = bool(settings.values.get('project') or 'schedule' in settings.values)
    batches = prepare_batches(settings, store, scheduled) if notify and batched else []
    history = {}
    for row in store.editions():
        if row['status'] != 'published':
            continue
        doc = store.document(row['day'])
        for board, issues in boards.items():
            ids = {s['id'] for issue in issues for s in issue['sections']}
            matches = [a['title'] for s in doc.get('sections', []) if s['id'] in ids for a in s['articles']]
            history.setdefault(board, []).extend(matches[:12])
    # A supervisor kill can leave open rows even though this caller owns the exclusive job lock.
    store.db.execute("UPDATE runs SET status='failed',finished_at=?,error='Interrupted' WHERE status='running'",
                     (now.timestamp(),))
    for key, (j, _) in missing.items():
        runs[key] = store.db.execute("INSERT INTO runs(day,started_at,status,metrics) VALUES(?,?,'running',?)",
                    (key, now.timestamp(), json.dumps({'stage': 'parallel_newsroom', 'board': j['group_id']}))).lastrowid
    store.db.commit()
    try:
        root = settings.data / 'tmp' / day
        budget = min(3000, settings.values.get('search', {}).get('collection_timeout_seconds', DEFAULT_COLLECTION_TIMEOUT))
        reports = asyncio.run(edit(settings, boards, root, {b: h[:75] for b,h in history.items()}, start + budget)) if boards else {}
        for key, (j, window) in missing.items():
            if key not in reports:
                continue  # A locally staged issue from an interrupted build.
            doc = {**reports[key], **window, 'schema_version': 3, 'generated_at': utcnow().isoformat()}
            if '/' in key:
                doc['edition'] = key.split('/', 1)[1]
            directory = settings.data / 'editions' / key
            atomic_json(directory / 'report.json', doc)
            (directory / 'report.md').write_text(markdown(doc, settings))
            store.add(doc, task_id=j['task_id'], suppress_notification=not notify)
        if task_id and not manual and any(not store.published(key) and key not in missing for j, w in full_schedule
                for key in [store.existing_publication(j, w) or '/'.join(filter(None, [w['date'], j['id']]))]):
            store.db.executemany("UPDATE runs SET status='ready',finished_at=? WHERE id=?",
                                 [(utcnow().timestamp(), rid) for rid in runs.values()])
            store.db.commit()
            return {'state': 'awaiting_boards', 'date': day}
        build(settings, store, include_ready=missing)
        for key, run in runs.items():
            store.db.execute("UPDATE editions SET status='published' WHERE day=?", (key,))
            store.db.execute("UPDATE runs SET status='published',finished_at=? WHERE id=?", (utcnow().timestamp(), run))
            if notify and not batched:
                enqueue(settings, store, key)
        store.db.execute('DELETE FROM workflow_health WHERE command=?', (RELAY_HEALTH_KEY,))
        store.db.commit()
        if batches:
            prepare_waiting(settings, store, batches)
    except Exception as exc:
        store.db.rollback()
        for run in runs.values():
            store.db.execute("UPDATE runs SET status='failed',finished_at=?,error=? WHERE id=?",
                             (utcnow().timestamp(), type(exc).__name__, run))
        if isinstance(exc, ModelRelayUnavailable):
            stamp = utcnow().timestamp()
            store.db.execute('''INSERT INTO workflow_health VALUES(?,?,?,?,?)
                ON CONFLICT(command) DO UPDATE SET updated_at=excluded.updated_at,last_error=excluded.last_error''',
                (RELAY_HEALTH_KEY, RELAY_FAILURE_LIMIT, stamp, stamp, str(exc)))
        store.db.commit()
        raise
    return {'state': 'published', 'date': day, 'editions': list(missing), 'batches': batches}
