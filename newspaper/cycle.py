"""One durable status for the scheduled run, including the public receipt and delivery."""
import json
import time

from .publication import status
from .storage import Store, atomic_json


def read_cycle(settings):
    try:
        return json.loads((settings.data / 'daily-cycle.json').read_text())
    except FileNotFoundError:
        return {}


def write_cycle(settings, cycle, state):
    cycle.update(state=state, updated_at=time.time())
    atomic_json(settings.data / 'daily-cycle.json', cycle)


def pending_delivery(store, batch_ids, editions):
    for table in ('account_outbox', 'notification_outbox', 'deliveries'):
        ids = editions if table == 'deliveries' else batch_ids
        if not ids:
            continue
        column = 'day' if table == 'deliveries' else 'batch_id'
        marks = ','.join('?' for _ in ids)
        pending = store.db.execute(f"SELECT 1 FROM {table} WHERE {column} IN ({marks}) AND state NOT IN ('sent','cancelled') LIMIT 1", ids).fetchone()
        if pending:
            return True
    return False


def wait_for_release(settings, cycle):
    while time.time() < cycle['deadline'] - 45:
        if status(settings)['state'] == 'live':
            store = Store(settings, read_only=True)
            try:
                if not pending_delivery(store, cycle['batches'], cycle['editions']):
                    write_cycle(settings, cycle, 'complete')
                    return
            finally:
                store.close()
        time.sleep(4)
    write_cycle(settings, cycle, 'delivery_overdue')
    raise TimeoutError('Public release or delivery exceeded the daily deadline')
