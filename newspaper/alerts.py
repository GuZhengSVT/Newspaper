"""Private, deduplicated failure alerts for one explicitly configured account."""
from __future__ import annotations

import hashlib
import json

from .accounts import accounts
from .model_status import RELAY_HEALTH_KEY
from .notify import UncertainDelivery, readiness, send_text
from .storage import utcnow


COMMANDS = {'run', 'notify', 'build', 'clean', 'publish-site'}


def record_command(settings, store, command: str, error: Exception | None = None) -> None:
    if not settings.values.get('notifications', {}).get('failure_alerts'):return
    if error is None:
        store.db.execute('delete from workflow_health where command=?', (command,))
    else:
        now = utcnow().timestamp()
        # Exception text from providers can expose tokens, so retain only the type.
        store.db.execute('''insert into workflow_health values(?,1,?,?,?)
            on conflict(command) do update set failures=failures+1,
            updated_at=excluded.updated_at,last_error=excluded.last_error''',
            (command, now, now, type(error).__name__))
    store.db.commit()


def incidents(store, now: float) -> list[tuple[str, str]]:
    result = []
    for table, key_fields in [('account_outbox', ('batch_id', 'account_id', 'channel', 'recipient')),
                              ('notification_outbox', ('batch_id', 'channel')),
                              ('deliveries', ('day', 'channel'))]:
        # These are fixed table and column names, never configuration or model text.
        parent, foreign_key, primary_key = ('editions', 'day', 'day') if table == 'deliveries' else (
            'notification_batches', 'batch_id', 'id')
        for row in store.db.execute(f'''select q.* from {table} q join {parent} p on p.{primary_key}=q.{foreign_key}
            where q.state in ('failed','uncertain') and p.expires_at>?''', (now,)):
            identity = json.dumps([table, *[row[k] for k in key_fields]])
            digest = hashlib.sha256(identity.encode()).hexdigest()
            body = (f"新闻投递任务：{row['batch_id'] if 'batch_id' in row.keys() else row['day']}\n"
                    f"渠道：{row['channel']}\n投递状态：{row['state']}，尝试 {row['attempts']} 次。\n"
                    f"错误：{row['last_error']}。")
            result.append(('delivery:' + digest, body))
    for row in store.db.execute('select * from workflow_health where failures>=1'):
        if row['command'] == RELAY_HEALTH_KEY:
            result.append((f"relay:{row['first_failure']}",
                           f"中转站模型已连续 {row['failures']} 次连接失败，本轮新闻生产已停止。\n"
                           f"最后错误：{row['last_error']}。\n请在模型恢复后重启本日任务，或等待下个生产日。"))
            continue
        result.append((f"command:{row['command']}:{row['first_failure']}",
                       f"流程命令：{row['command']}\n已连续失败 {row['failures']} 次。\n错误：{row['last_error']}。"))
    return result


def process_failure_alerts(settings, store) -> dict:
    cfg = settings.values.get('notifications', {}).get('failure_alerts')
    result = {'sent': 0, 'failed': 0, 'uncertain': 0, 'unconfigured': 0}
    if not cfg:return result
    now = utcnow().timestamp()
    target = next((a for a in accounts(settings) if a['id'] == cfg['account_id']), None)
    destinations = []
    if target:
        destinations = [('email', address) for address in target['emails']]
        if target['telegram_chat_id']:destinations.append(('telegram', target['telegram_chat_id']))
    destinations = [(channel, recipient) for channel, recipient in destinations
                    if settings.values.get('notifications', {}).get(channel, {}).get('enabled')]
    active = dict(incidents(store, now))
    # A short-lived failure can recover before the administrator receives its alert.
    for row in store.db.execute('''select incident_id,body from failure_alert_outbox
        where state in ('pending','failed') and expires_at>?''', (now,)):
        incident_id = row['incident_id']
        if not incident_id.startswith('publication:') or not store.published(incident_id.removeprefix('publication:')):
            active.setdefault(incident_id, row['body'])
    subject = settings.values.get('project', {}).get('name', 'Newspaper') + ' · 流程失败告警'
    for incident_id, body in active.items():
        for channel, recipient in destinations:
            store.db.execute('''insert or ignore into failure_alert_outbox
                (incident_id,account_id,channel,recipient,subject,body,expires_at) values(?,?,?,?,?,?,?)''',
                (incident_id, cfg['account_id'], channel, recipient, subject, body[:4000], now + 7 * 86400))
    interrupted = store.db.execute("update failure_alert_outbox set state='uncertain',last_error='InterruptedSend' where state='sending'")
    result['uncertain'] = interrupted.rowcount
    store.db.commit()
    rows = store.db.execute('''select * from failure_alert_outbox
        where state in ('pending','failed') and attempts<5 and next_attempt<=? and expires_at>?''', (now, now)).fetchall()
    for row in rows:
        identity = (row['incident_id'], row['account_id'], row['channel'], row['recipient'])
        where = 'incident_id=? and account_id=? and channel=? and recipient=?'
        if (row['incident_id'] not in active or row['account_id'] != cfg['account_id']
            or (row['channel'], row['recipient']) not in destinations):
            store.db.execute(f"update failure_alert_outbox set state='cancelled' where {where}", identity)
            store.db.commit();continue
        if not readiness(row['channel'], recipient=row['recipient']):
            result['unconfigured'] += 1;continue
        store.db.execute(f"update failure_alert_outbox set state='sending',attempts=attempts+1 where {where}", identity)
        store.db.commit()
        def checkpoint(part):
            store.db.execute(f'update failure_alert_outbox set progress=? where {where}', (part, *identity))
            store.db.commit()
        try:
            delivery_id = 'failure-' + hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:32]
            send_text(settings, row['channel'], row['subject'], row['body'], delivery_id,
                      recipient=row['recipient'], start_part=row['progress'], on_part_sent=checkpoint)
            state = 'sent';error = None
        except UncertainDelivery:
            state = 'uncertain';error = 'UncertainDelivery'
        except Exception as exc:
            state = 'failed';error = type(exc).__name__
        result[state] += 1
        store.db.execute(f'''update failure_alert_outbox set state=?,last_error=?,next_attempt=? where {where}''',
                         (state, error, now + min(3600, 60 * 2 ** (row['attempts'] + 1)), *identity))
        store.db.commit()
    return result
