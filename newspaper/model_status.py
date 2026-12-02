"""Check the configured relay with a small streaming model request."""
from __future__ import annotations

import argparse
import asyncio
import json
import os

import httpx

from .config import ConfigError, Settings


RELAY_HEALTH_KEY = 'model_relay'
RELAY_FAILURE_LIMIT = 3


class ModelRelayUnavailable(RuntimeError):
    pass


async def _probe(settings: Settings) -> str | None:
    model = settings.values['model']
    key = os.environ.get(model.get('api_key_env', 'NEWSPAPER_API_KEY'))
    if not key:
        return 'MissingModelCredential'
    try:
        async with asyncio.timeout(30), httpx.AsyncClient(timeout=30) as client:
            async with client.stream(
                'POST', model['base_url'].rstrip('/') + '/chat/completions',
                headers={'Authorization': 'Bearer ' + key},
                json={'model': model['id'], 'stream': True, 'max_tokens': 32,
                      'messages': [{'role': 'user', 'content': 'Reply with OK.'}]},
            ) as response:
                if not response.is_success:
                    return f'HTTP_{response.status_code}'
                async for line in response.aiter_lines():
                    if not line.startswith('data:'):
                        continue
                    data = line[5:].strip()
                    if data == '[DONE]':
                        break
                    event = json.loads(data)
                    if not isinstance(event, dict) or event.get('error'):
                        return 'ModelStreamError'
                    for choice in event.get('choices') or []:
                        delta = choice.get('delta') or {}
                        if delta.get('content') or delta.get('reasoning_content'):
                            return None
    except (TimeoutError, httpx.RequestError) as exc:
        return type(exc).__name__
    except (ValueError, AttributeError, TypeError):
        return 'InvalidModelStream'
    return 'EmptyModelStream'


def probe_model(settings: Settings) -> str | None:
    return asyncio.run(_probe(settings))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config')
    args = parser.parse_args()
    try:
        settings = Settings.load(args.config)
        problem = probe_model(settings)
    except ConfigError as exc:
        print(json.dumps({'state': 'configuration_error', 'error': str(exc)}))
        return 1
    print(json.dumps({'state': 'unavailable', 'error': problem} if problem else {'state': 'available'}))
    return int(problem is not None)


if __name__ == '__main__':
    raise SystemExit(main())
