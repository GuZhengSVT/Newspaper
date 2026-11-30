"""Drive one streaming DeepSeek Harness session per scheduled board."""
from __future__ import annotations

import json
import os
import signal
import subprocess
from threading import Timer

from .config import (
    DEFAULT_COLLECTION_TIMEOUT, DEFAULT_CONTEXT_WINDOW, DEFAULT_MAX_TOKENS,
    DEFAULT_REASONING_EFFORT, DEFAULT_SEARCH_ENGINES, REASONING_EFFORTS, ROOT,
)
from .trash import trash


def prepare_profile(settings):
    work = settings.data / 'tmp' / 'dsh'
    profile = work / 'profiles' / 'newspaper'
    profile.mkdir(parents=True, exist_ok=True)
    # DSH rewrites its profile root on startup and needs an owned, writable file.
    if (profile / 'cordis.yml').is_symlink():
        trash(profile / 'cordis.yml')
    for name in ('package.json', 'cordis.patch.yml', 'news-feed.mjs'):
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


def produce_board(settings, board_id: str, issues: list[dict]) -> dict:
    work, env = prepare_profile(settings)
    prompt = (ROOT / 'prompts' / 'board.md').read_text(encoding='utf-8')
    payload = {'editorial_instructions': settings.editorial_prompts(),
               'source_timezones': settings.values.get('publication_timezones', {}),
               'board': board_id, 'issues': issues}
    task = prompt + '\n\n本轮排期与配置\n' + json.dumps(payload, ensure_ascii=False)

    command = [str(ROOT / 'node_modules' / '.bin' / 'dsh'), '--profile', 'newspaper', '--json', '-']
    with subprocess.Popen(command, cwd=work, env=env, text=True, encoding='utf-8',
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, start_new_session=True) as process:
        def stop_session():
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

        deadline = Timer(settings.values.get('search', {}).get('collection_timeout_seconds', DEFAULT_COLLECTION_TIMEOUT), stop_session)
        deadline.start()
        final = None
        try:
            try:
                with process.stdin as stdin:
                    stdin.write(task)
            except BrokenPipeError:
                pass  # The process result below carries the startup failure.
            for line in process.stdout:
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue  # Cordis and plugins can also emit startup diagnostics.
                if event.get('type') == 'final':
                    final = event['text']
            if process.wait() or final is None:
                raise RuntimeError('DSH did not complete the board session')
        finally:
            deadline.cancel()
            if process.poll() is None:
                stop_session()
    return json.loads(final)['editions']
