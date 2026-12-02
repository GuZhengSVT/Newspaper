"""Expire working files at the start of production. The next full build prunes the public site."""
from datetime import date, datetime, timedelta

from .storage import RETENTION_DAYS, expiry, utcnow
from .trash import trash

DAILY_CLEAN_DATE = 'daily-clean-date'


def daily_cleanup_done(settings, day):
    try:
        return (settings.data / DAILY_CLEAN_DATE).read_text() == f'{day.isoformat()} {RETENTION_DAYS}'
    except FileNotFoundError:
        return False


def clean_daily(settings, store, day):
    if not daily_cleanup_done(settings, day):
        clean(settings, store)
        (settings.data / DAILY_CLEAN_DATE).write_text(f'{day.isoformat()} {RETENTION_DAYS}')


def clean(settings, store, now=None):
    now = utcnow().timestamp() if now is None else now
    day = datetime.fromtimestamp(now, settings.timezone).date()
    cutoff = (day - timedelta(days=RETENTION_DAYS)).isoformat()
    # Existing databases may still contain expiry timestamps written with the old policy.
    for row in store.db.execute('SELECT day,expires_at FROM editions').fetchall():
        end = expiry(row['day'], settings.timezone)
        if row['expires_at'] > end:
            store.db.execute('UPDATE editions SET expires_at=? WHERE day=?', (end, row['day']))
    for row in store.db.execute('SELECT id,window_end,expires_at FROM notification_batches').fetchall():
        end = expiry(row['window_end'][:10], settings.timezone)
        if row['expires_at'] > end:
            store.db.execute('UPDATE notification_batches SET expires_at=? WHERE id=?', (end, row['id']))
    store.db.execute('DELETE FROM notification_batches WHERE expires_at<=?', (now,))
    store.db.execute('DELETE FROM editions WHERE expires_at<=?', (now,))
    store.db.execute('DELETE FROM runs WHERE substr(day,1,10)<=?', (cutoff,))
    store.db.execute('DELETE FROM workflow_health WHERE updated_at<=?', (now - RETENTION_DAYS * 86400,))
    # Alert expiry was formerly 30 days from creation.
    marker = settings.data / DAILY_CLEAN_DATE
    if not marker.exists() or not marker.read_text().endswith(f' {RETENTION_DAYS}'):
        store.db.execute('UPDATE failure_alert_outbox SET expires_at=expires_at-? WHERE expires_at>?',
                         ((30 - RETENTION_DAYS) * 86400, now + RETENTION_DAYS * 86400))
    store.db.execute('DELETE FROM failure_alert_outbox WHERE expires_at<=?', (now,))
    if store.db.execute("SELECT 1 FROM sqlite_master WHERE name='model_token_usage'").fetchone():
        store.db.execute('DELETE FROM model_token_usage WHERE substr(day,1,10)<=?', (cutoff,))
    store.db.commit()
    removed = []
    for root in (settings.data / 'editions', settings.data / 'tmp'):
        for path in root.iterdir():
            try:
                created = date.fromisoformat(path.name)
            except ValueError:
                created = datetime.fromtimestamp(path.stat().st_mtime, settings.timezone).date()
            if created.isoformat() <= cutoff:
                trash(path)
                removed.append(path.name)
    active = (settings.web / 'current').resolve()
    for old in (settings.web / 'releases').iterdir():
        if old != active:
            trash(old)
    return {'removed': removed, 'retention_days': RETENTION_DAYS}
