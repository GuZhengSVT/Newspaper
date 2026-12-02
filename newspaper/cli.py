from __future__ import annotations

import argparse
import json
import os
import logging
import time
import shutil
import sys
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path

from .cycle import read_cycle, write_cycle, wait_for_release
from .config import CONFIG_VERSION, ROOT, ConfigError, Settings, release_info
from .model_status import ModelRelayUnavailable
from .notify import deliver, readiness
from .pipeline import generate
from .publish import build
from .retention import clean, clean_daily
from .storage import Store, lock
from .alerts import COMMANDS, record_command, process_failure_alerts


def main() -> int:
    parser = argparse.ArgumentParser(description="Newspaper daily publishing pipeline")
    parser.add_argument("--config")
    release = release_info()
    parser.add_argument("--version", action="version",
                        version=f"newspaper {release['version']} ({release['commit'] or 'source checkout'})")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="Generate and publish to the configured site")
    run.add_argument("--no-notify", action="store_true", help="Publish to the configured site without notifications")
    run.add_argument("--daily-clean", action="store_true", help="Start at local noon and complete cleanup once before production")
    run.add_argument("--retry-failed", action="store_true", help="Retry due failed editions without waiting for backoff")
    preview = commands.add_parser("preview", help="Generate into a new private directory without publishing or notifying")
    preview.add_argument("--output", type=Path, required=True, help="New directory for preview data and website")
    for command in (run, preview):
        command.add_argument('--manual',action='store_true',help='Run enabled schedules immediately, with separate manual publication IDs')
        command.add_argument('--task',help='Run only the task ID printed by schedule')
        command.add_argument("--cutoff", type=datetime.fromisoformat,
                             help="Explicit timezone-aware cutoff for today's issue; defaults to noon")
    for cmd in ["build", "clean", "notify", "publish-site", "status", "doctor", "schedule", "check-config",
                "settings", "accounts"]:
        command_parser=commands.add_parser(cmd)
        if cmd=='schedule':command_parser.add_argument('--manual',action='store_true',help='List all enabled tasks, including future schedules')
    alarm = commands.add_parser('service-alert', help='Record a failed systemd unit')
    alarm.add_argument('unit', choices=['newspaper.service','newspaper-pages.service','newspaper-publish.service','newspaper-notify.service'])
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(name)s %(message)s')
    logging.getLogger('httpx').setLevel(logging.WARNING)
    started = time.monotonic()
    cycle = None
    try:
        settings = Settings.load(args.config)
        if args.command == "settings":
            print(json.dumps(settings.effective(), ensure_ascii=False))
            return 0
        if args.command == "preview":
            settings = settings.for_preview(args.output)
            with lock(settings):
                store = Store(settings)
                try:
                    result = generate(settings, store, notify=False, cutoff=args.cutoff,
                                      manual=args.manual, task_id=args.task)
                    if not (settings.web / "current").exists():
                        build(settings, store)
                finally:
                    store.close()
            print(json.dumps({**result, "preview_site": str(settings.web / "current")}, ensure_ascii=False))
            return 1 if result.get("state") == "partial_failure" else 0
        if args.command=='accounts':
            from .accounts import accounts, account_mode
            # Addresses stay private even in command output and service logs.
            print(json.dumps({'mode':'accounts' if account_mode(settings) else 'legacy','accounts':[
                {'id':a['id'],'name':a.get('name',a['id']),'email_count':len(a['emails']),
                 'telegram_bound':bool(a['telegram_chat_id']),'subscriptions':a['options']}
                for a in accounts(settings)]},ensure_ascii=False));return 0
        if args.command in {'schedule','check-config'}:
            from .schedule import jobs
            from .storage import utcnow
            result={'valid':True,'groups':len(settings.editions),'sections':len(settings.sections),
                    'config_version':CONFIG_VERSION}
            if args.command=='schedule':
                scheduled=jobs(settings,utcnow(),manual=True) if args.manual else jobs(settings,utcnow());tasks={}
                result['jobs']=[{'id':e['id'],'task_id':e['task_id'],'name':e['name'],'sections':e['sections'],
                    'schedule':e['schedule'],'notify':e['notify'],**w} for e,w in scheduled]
                for job,window in scheduled:
                    item=tasks.setdefault(job['task_id'],{'id':job['task_id'],'schedule':job['schedule'],**window,'publications':[]})
                    item['publications'].append(job['id'])
                result['tasks']=list(tasks.values())
            print(json.dumps(result,ensure_ascii=False));return 0
        if args.command == "doctor":
            result = {"node": shutil.which("node") is not None,
                      "dsh_installed": (ROOT / "node_modules/.bin/dsh").is_file(),
                      "model_configured": bool(os.environ.get(settings.values.get("model", {}).get("api_key_env", "NEWSPAPER_API_KEY"))),
                      "sections": len(settings.sections),
                      "email_configured": readiness("email"), "telegram_configured": readiness("telegram"),
                      "base_url": settings.base_url}
            print(json.dumps(result, ensure_ascii=False))
            return 0 if result["node"] and result["dsh_installed"] and result["model_configured"] else 1
        clean_day = None
        if args.command == "run" and args.daily_clean:
            now = datetime.now(settings.timezone)
            if now.hour < 12:
                print(json.dumps({"state": "before_scheduled_window", "date": now.date().isoformat()}))
                return 0
            clean_day = now.date()
        # The daily run must not be lost when a maintenance job holds the lock.
        reading = args.command == 'status' and (settings.data / 'newspaper.sqlite').is_file()
        guard = nullcontext() if reading else lock(settings, wait_seconds=300 if args.command == 'run' else 90 if args.command == 'service-alert' else 0)
        with guard:
            store = Store(settings, read_only=reading)
            try:
                if args.command == "run":
                    if clean_day is not None:
                        record_command(settings,store,'daily_delivery_deadline')
                        old = read_cycle(settings)
                        if old.get('date') == clean_day.isoformat() and not args.retry_failed and not args.manual:
                            print(json.dumps({'state': old['state'], 'date': old['date']}))
                            return 0
                        cycle = {'date': clean_day.isoformat(), 'started_at': time.time(),
                                 'deadline': time.time() + 3600 - (time.monotonic() - started)}
                        write_cycle(settings, cycle, 'producing')
                        clean_daily(settings, store, clean_day)
                    result = generate(settings, store, notify=not args.no_notify, cutoff=args.cutoff,
                                      manual=args.manual,task_id=args.task,retry_failed=args.retry_failed,start=started)
                    if cycle is not None:
                        keys = result.get('editions', [])
                        batches = set(result.get('batches', []))
                        # Include previously staged editions from the same release after a restart or upgrade.
                        if not args.no_notify:
                            for row in store.db.execute("SELECT id,expected FROM notification_batches WHERE state IN ('ready','waiting')"):
                                if any(key.split('/')[0] == cycle['date'] for key in json.loads(row['expected'])):
                                    batches.add(row['id'])
                        cycle.update(batches=sorted(batches), editions=keys)
                        write_cycle(settings, cycle, 'awaiting_release' if result['state'] in {'published','idle'} else result['state'])
                    if result['state'] == 'published' and not args.no_notify and settings.values.get('publication',{}).get('mode','local') == 'local':
                        result['notifications'] = deliver(settings, store)
                elif args.command == 'publish-site':
                    from .publication import sync_pages
                    result = sync_pages(settings)
                    if result.get('state') == 'live':
                        record_command(settings,store,'newspaper-pages.service')
                        record_command(settings,store,'newspaper-publish.service')
                elif args.command == 'service-alert':
                    if args.unit == 'newspaper.service':
                        stopped = read_cycle(settings)
                        if stopped.get('state') in {'producing','awaiting_release'}:
                            stopped['error'] = 'ServiceInterrupted'
                            write_cycle(settings, stopped, 'failed')
                    known = {'newspaper.service': ('run','model_relay','daily_delivery_deadline'), 'newspaper-publish.service': ('publish-site',),
                             'newspaper-notify.service': ('notify',)}.get(args.unit, ())
                    if not any(store.db.execute('SELECT 1 FROM workflow_health WHERE command=?', (k,)).fetchone() for k in known):
                        record_command(settings,store,args.unit,RuntimeError())
                    result = process_failure_alerts(settings,store)
                elif args.command == "build":
                    result = build(settings, store)
                elif args.command == "clean":
                    result = clean(settings, store)
                elif args.command == "notify":
                    result = deliver(settings, store)
                else:
                    from .publication import status
                    result = {"published": len(store.editions()), "sections": len(settings.sections),
                              "publication": status(settings), "release": release, "config_version": CONFIG_VERSION,
                              "workflow": "parallel_boards", "cycle": read_cycle(settings),
                              "notifications": [dict(r) for r in store.db.execute("SELECT channel,state,count(*) AS count FROM deliveries GROUP BY channel,state")],
                              "task_notifications": [dict(r) for r in store.db.execute("SELECT batch_id,channel,state,attempts,last_error FROM notification_outbox")],
                              "account_notifications": [dict(r) for r in store.db.execute("SELECT batch_id,account_id,channel,state,attempts,progress,last_error FROM account_outbox")],
                              "failure_alerts": [dict(r) for r in store.db.execute("SELECT incident_id,account_id,channel,state,attempts,last_error FROM failure_alert_outbox")],
                              "tasks": [dict(r) for r in store.db.execute("SELECT id,period,window_end,state FROM notification_batches")]}
            except Exception as exc:
                if cycle is not None:
                    cycle['error'] = type(exc).__name__
                    write_cycle(settings, cycle, 'failed')
                    logging.getLogger(__name__).error('Daily production failed: %s', exc)
                if args.command in COMMANDS and not (args.command == 'run' and args.no_notify):
                    if not isinstance(exc, ModelRelayUnavailable):
                        record_command(settings,store,args.command,exc)
                    process_failure_alerts(settings,store)
                raise
            else:
                if args.command in COMMANDS and not (args.command == 'run' and args.no_notify):
                    record_command(settings,store,args.command)
                    if args.command in {'run', 'notify'}:
                        record_command(settings,store,'newspaper.service' if args.command=='run' else 'newspaper-notify.service')
                    alerts=process_failure_alerts(settings,store)
                    if settings.values.get('notifications',{}).get('failure_alerts'):
                        result['failure_alerts']=alerts
            finally:
                store.close()
        if cycle and cycle['state'] == 'awaiting_release':
            try:
                wait_for_release(settings, cycle)
            except TimeoutError as exc:
                with lock(settings, wait_seconds=10):
                    store = Store(settings)
                    try:
                        record_command(settings, store, 'daily_delivery_deadline', exc)
                        process_failure_alerts(settings, store)
                    finally:
                        store.close()
                raise
            result['state'] = 'complete'
        print(json.dumps(result, ensure_ascii=False))
        return 1 if result.get("state") == "partial_failure" else 0
    except BlockingIOError:
        print('{"state":"busy"}')
        return 1 if args.command == 'run' else 75
    except ModelRelayUnavailable as exc:
        print(json.dumps({'state': 'relay_unavailable', 'error': str(exc)}))
        return 1
    except ConfigError as exc:
        print(json.dumps({"state": "failed", "error_type": type(exc).__name__, "error": str(exc)}))
        return 1
    except Exception as exc:
        print(json.dumps({"state": "failed", "error_type": type(exc).__name__}))
        return 1


if __name__ == "__main__":
    sys.exit(main())
