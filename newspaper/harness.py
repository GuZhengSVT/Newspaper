"""Run each editor inside its own DSH home, with shared cancellation and a private submission port."""
import asyncio
import json
import logging
import os
import secrets
import signal
from contextlib import suppress

from .config import DEFAULT_CONTEXT_WINDOW, DEFAULT_MAX_TOKENS, DEFAULT_REASONING_EFFORT, DEFAULT_SEARCH_ENGINES, REASONING_EFFORTS, ROOT
from .editor import BoardEditor
from .storage import atomic_json
from .trash import trash

logger = logging.getLogger(__name__)

def prepare_profile(settings, work):
    profile = work / 'profiles' / 'newspaper'
    profile.mkdir(parents=True, exist_ok=True)
    # DSH rewrites its profile root on startup and needs an owned, writable file.
    if (profile / 'cordis.yml').is_symlink():
        trash(profile / 'cordis.yml')
    for name in ('package.json', 'cordis.patch.yml', 'newsroom.mjs'):
        destination = profile / name
        if not destination.is_symlink():
            destination.symlink_to(ROOT / 'dsh' / 'profile' / name)
    modules = profile / 'node_modules'
    if not modules.is_symlink():
        modules.symlink_to(ROOT / 'node_modules', target_is_directory=True)

    model = settings.values['model']
    provider, model_id = model.get('provider', 'compatible'), model['id']
    key_name = model.get('api_key_env', 'NEWSPAPER_API_KEY')
    reasoning_effort = model.get('reasoning_effort', DEFAULT_REASONING_EFFORT)
    route = {
        'api': 'openai-completions',
        'apiKeyEnv': key_name,
        'baseURL': model['base_url'].rstrip('/'),
        'transport': 'sse',
        'reasoning': reasoning_effort,
        'cacheRetention': 'long',
        'timeoutMs': model.get('timeout_seconds', 180) * 1000,
        'compat': {'thinkingFormat': 'deepseek', 'supportsDeveloperRole': False,
                   'supportsReasoningEffort': True, 'supportsUsageInStreaming': True,
                   'maxTokensField': 'max_tokens'},
        'models': [{'id': model_id, 'name': model_id, 'input': ['text'],
                    'contextWindow': model.get('context_window', DEFAULT_CONTEXT_WINDOW),
                    'maxTokens': model.get('max_tokens', DEFAULT_MAX_TOKENS),
                    'reasoningEfforts': REASONING_EFFORTS}],
    }
    search = settings.values.get('search', {})
    engines = search.get('engines', DEFAULT_SEARCH_ENGINES)
    env = {name: value for name, value in os.environ.items()
           if name in {'PATH', 'LANG', 'TZ', key_name, 'EXA_API_KEY', 'FIRECRAWL_API_KEY'}
           or name.lower().endswith('_proxy')
           or name in {'SSL_CERT_FILE', 'SSL_CERT_DIR', 'NODE_EXTRA_CA_CERTS'}}
    env.update(DSH_HOME=str(work), XDG_CACHE_HOME=str(work / 'cache'),
               NO_COLOR='1', NODE_USE_ENV_PROXY='1',
               NEWSPAPER_DSH_ROUTE=json.dumps({provider: route}),
               NEWSPAPER_DSH_MODEL=json.dumps({'provider': provider, 'model': model_id,
                                               'reasoningEffort': reasoning_effort}),
               NEWSPAPER_DSH_ENGINES=json.dumps(engines),
               NEWSPAPER_DSH_PERSONA=(ROOT / 'prompts' / 'newsroom.md').read_text(encoding='utf-8'))
    return work, env


async def session(work, env, prompt, models, board, session_id=None):
    command = [str(ROOT / 'node_modules' / '.bin' / 'dsh'), '--profile', 'newspaper', '--json']
    if session_id:
        command += ['--session-id', session_id]
    proc = await asyncio.create_subprocess_exec(*command, '-', cwd=work, env=env, start_new_session=True,
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL, limit=2**20)
    failure = None
    try:
        proc.stdin.write(prompt.encode())
        await proc.stdin.drain()
        proc.stdin.close()
        async for line in proc.stdout:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            kind = event.get('type')
            if kind == 'session':
                session_id = event['sessionId']
                atomic_json(work.parent / 'session.json', {'session_id': session_id})
                logger.info('%s DSH session %s', board, session_id)
            elif kind == 'newspaper.model':
                failure = event.get('failure')
                models.outcome(failure)
                models.counts['editor'] = models.counts.get('editor', 0) + 1
            elif kind == 'status' and event.get('phase') == 'step_end':
                usage = event.get('usage') or {}
                models.usage('editor', usage.get('totalTokens'), usage.get('inputTokens') or 0,
                             (usage.get('cacheReadTokens') or 0) + (usage.get('cacheWriteTokens') or 0),
                             usage.get('outputTokens') or 0)
        code = await proc.wait()
        if not session_id:
            raise RuntimeError(f'{board}: DSH startup failed (exit {code})')
        return session_id, failure
    finally:
        if proc.returncode is None:
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            await proc.wait()


async def produce_board(settings, board, issues, collector, models, folder, cache, history):
    receipts_file = folder / 'receipts.json'
    receipts = json.loads(receipts_file.read_text()) if receipts_file.is_file() else {}
    pending = [i for i in issues if i['key'] not in receipts]
    if not pending:
        return receipts
    checkpoint = folder / 'candidates.json'
    if checkpoint.is_file():
        candidates = json.loads(checkpoint.read_text())
    else:
        logger.info('%s collecting configured news sources', board)
        candidates = await collector.collect(pending, folder)
    logger.info('%s source cards=%d unavailable indexes=%d', board, len(candidates['cards']), len(candidates['unavailable']))
    token = secrets.token_hex(24)
    editor = BoardEditor(pending, models, folder, cache, candidates['cards'], token)
    editor.finished.update(receipts)
    work, env = prepare_profile(settings, folder / 'dsh')
    server = await asyncio.start_server(editor.connection, '127.0.0.1', 0, limit=256 * 1024)
    env.update(NEWSPAPER_EDITOR_PORT=str(server.sockets[0].getsockname()[1]), NEWSPAPER_EDITOR_TOKEN=token)
    issues_payload = [{**issue, 'sections': [{k: v for k, v in section.items() if k not in {'sources', 'batch'}
                        and v and (k != 'prompts' or any(v.values()))} for section in issue['sections']]} for issue in pending]
    data = {'board': board, 'issues': issues_payload, 'policy': settings.editorial_prompts(),
            'source_timezones': collector.zones, 'coverage': candidates, 'supplemental_tool_budget': editor.limits, 'recent_headlines': history}
    prompt = (ROOT / 'prompts' / 'board.md').read_text() + '\n' + json.dumps(data, ensure_ascii=False, separators=(',', ':'))
    try:
        async with server:
            previous = folder / 'session.json'
            sid = json.loads(previous.read_text())['session_id'] if previous.is_file() else None
            if sid:
                prompt = ('继续原会话。已登记的双语稿和验收回执可以复用。请完成 ' +
                          json.dumps([i['key'] for i in pending]) + '，交付 finish_issue。')
            sid, failure = await session(work, env, prompt, models, board, sid)
            for _ in range(2):
                missing = [i['key'] for i in pending if i['key'] not in editor.finished]
                if not missing:
                    return editor.finished
                prompt = '请完成未交稿的刊期，使用 translate_article 和 finish_issue 获取程序回执。' + json.dumps(missing)
                sid, failure = await session(work, env, prompt, models, board, sid)
            if any(i['key'] not in editor.finished for i in pending):
                raise RuntimeError(f'{board}: missing accepted issue' + (f' ({failure})' if failure else ''))
            return editor.finished
    finally:
        active = list(editor.clients)
        for task in active:
            task.cancel()
        await asyncio.gather(*active, return_exceptions=True)
