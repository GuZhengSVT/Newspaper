"""One production-wide circuit breaker and stateless short model calls."""
import asyncio
import hashlib
import json
import os
from pathlib import Path

import httpx

from .config import ROOT
from .model_status import ModelRelayUnavailable, RELAY_FAILURE_LIMIT
from .storage import atomic_json


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


class ModelCalls:
    def __init__(self, settings, client):
        self.config = settings.values['model']
        self.client = client
        self.slots = asyncio.Semaphore(8)
        self.failed = asyncio.Event()
        self.streak = 0
        self.problem = ''
        self.counts = {}
        self.tokens = {}
        self.token_details = {}
        self.pending = {}
        self.templates = {name: (ROOT / 'prompts' / (name + '.md')).read_text()
                          for name in ('summarize', 'translate')}

    def usage(self, stage, total, uncached, cached, output):
        self.tokens[stage] = self.tokens.get(stage, 0) + (total or uncached + cached + output)
        details = self.token_details.setdefault(stage, {'uncached_input': 0, 'cached_input': 0, 'output': 0})
        for key, value in [('uncached_input', uncached), ('cached_input', cached), ('output', output)]:
            details[key] += value

    def outcome(self, problem=None):
        if self.failed.is_set():
            return
        self.streak = self.streak + 1 if problem else 0
        if self.streak >= RELAY_FAILURE_LIMIT:
            self.problem = problem
            self.failed.set()

    async def cached(self, folder: Path, stage, value, max_tokens):
        key = fingerprint([self.config['id'], self.templates[stage], value])
        path = folder / stage / (key + '.json')
        if path.is_file():
            return json.loads(path.read_text())
        if path in self.pending:
            return await self.pending[path]

        async def produce():
            result = await self.request(stage, value, max_tokens)
            atomic_json(path, result)
            return result

        task = self.pending[path] = asyncio.create_task(produce())
        try:
            return await task
        finally:
            self.pending.pop(path, None)

    async def request(self, stage, value, max_tokens):
        model = self.config
        headers = {'Authorization': 'Bearer ' + os.environ.get(model.get('api_key_env', 'NEWSPAPER_API_KEY'), '')}
        payload = {'model': model['id'], 'messages': [
            {'role': 'system', 'content': self.templates[stage]},
            {'role': 'user', 'content': json.dumps(value, ensure_ascii=False)}],
            'thinking': {'type': 'enabled'}, 'reasoning_effort': 'low', 'max_tokens': max_tokens,
            'stream': True, 'stream_options': {'include_usage': True}, 'response_format': {'type': 'json_object'}}
        for attempt in range(RELAY_FAILURE_LIMIT):
            async with self.slots:
                if self.failed.is_set():
                    raise ModelRelayUnavailable(self.problem)
                self.counts[stage] = self.counts.get(stage, 0) + 1
                try:
                    async with asyncio.timeout(90), self.client.stream('POST', model['base_url'].rstrip('/') +
                            '/chat/completions', headers=headers, json=payload, timeout=80) as response:
                        response.raise_for_status()
                        parts, complete = [], False
                        async for line in response.aiter_lines():
                            if not line.startswith('data:'):
                                continue
                            raw = line[5:].strip()
                            if raw == '[DONE]':
                                break
                            chunk = json.loads(raw)
                            if chunk.get('error'):
                                raise ValueError('model stream error')
                            for choice in chunk.get('choices') or []:
                                if part := (choice.get('delta') or {}).get('content'):
                                    parts.append(part)
                                complete |= choice.get('finish_reason') == 'stop'
                            if usage := chunk.get('usage'):
                                cached = usage.get('prompt_cache_hit_tokens') or (usage.get('prompt_tokens_details') or {}).get('cached_tokens') or 0
                                self.usage(stage, usage.get('total_tokens'), max(0, (usage.get('prompt_tokens') or 0) - cached),
                                           cached, usage.get('completion_tokens') or 0)
                        if not complete:
                            raise ValueError('incomplete model response')
                        result = json.loads(''.join(parts))
                        if not isinstance(result, dict):
                            raise ValueError('invalid JSON result')
                except (TimeoutError, httpx.HTTPError, ValueError, TypeError, AttributeError) as exc:
                    error = ('HTTP_' + str(exc.response.status_code) if isinstance(exc, httpx.HTTPStatusError)
                             else type(exc).__name__)
                    self.outcome(error)
                    if self.failed.is_set():
                        raise ModelRelayUnavailable(error) from None
                    if attempt + 1 == RELAY_FAILURE_LIMIT:
                        raise RuntimeError(f'{stage} model call failed ({error})') from None
                else:
                    self.outcome()
                    return result
            await asyncio.sleep(1 + attempt)
