"""Ask the LLM provider whether a key is accepted before a bot joins on it."""

from __future__ import annotations

import asyncio

import aiohttp

TIMEOUT_SECS = 5

_MODELS_REQUESTS = {
    "openai": (
        "https://api.openai.com/v1/models",
        lambda key: {"Authorization": f"Bearer {key}"},
    ),
    "anthropic": (
        "https://api.anthropic.com/v1/models?limit=1",
        lambda key: {"x-api-key": key, "anthropic-version": "2023-06-01"},
    ),
}


async def llm_key_rejected(provider: str, key: str) -> bool:
    """True only on a 401 from the provider: an outage or a scoped key never blocks a bot."""
    request = _MODELS_REQUESTS.get(provider)
    key = key.strip()
    if not request or not key:
        return False
    url, headers = request
    try:
        timeout = aiohttp.ClientTimeout(total=TIMEOUT_SECS)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url, headers=headers(key)) as response:
                return response.status == 401
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        return False
