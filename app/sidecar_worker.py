"""Sidecar container: run the pipeline of the one bot of this pod.

The recording bot writes its audio URL to the shared folder; this collects the
call's configuration from the API server that took the request (see
utils/sidecar.py) and registers the bot here, after which the bot's audio
socket starts the pipeline exactly as it does on the API server.
"""

import asyncio
import os
from typing import Optional

import aiohttp

from core.connection import BOT_CREDENTIALS, MEETING_DETAILS
from core.converter import converter
from meetingbaas_pipecat.utils.logger import logger
from utils import sidecar

POLL_SECS = 0.5
FETCH_ATTEMPTS = 5
# How long the bot's audio socket waits for the configuration before it is
# told to redial. The bot retries on its own.
SOCKET_WAIT_SECS = 30.0

_client_id: Optional[str] = None
_loaded = asyncio.Event()


async def wait_for_call(timeout: float = SOCKET_WAIT_SECS) -> Optional[str]:
    """Client id of this pod's bot once its configuration is here, else None."""
    try:
        await asyncio.wait_for(_loaded.wait(), timeout)
    except asyncio.TimeoutError:
        return None
    return _client_id


async def _fetch(url: str, token: str) -> Optional[dict]:
    """The configuration, or None when the server refuses it (token spent or expired)."""
    timeout = aiohttp.ClientTimeout(total=15)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        for attempt in range(1, FETCH_ATTEMPTS + 1):
            try:
                async with session.get(
                    url,
                    headers={"Authorization": f"Bearer {token}"},
                    # The handoff token must only reach the checked server.
                    allow_redirects=False,
                ) as response:
                    if response.status == 200:
                        return await response.json()
                    if response.status < 500:
                        logger.error(f"Configuration refused with HTTP {response.status}")
                        return None
                    logger.warning(f"Configuration fetch got HTTP {response.status}")
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                logger.warning(f"Configuration fetch failed ({type(e).__name__})")
            await asyncio.sleep(min(2**attempt, 10))
    return None


async def collect_call(directory: str) -> None:
    """Wait for the bot's call file, collect its configuration, register the bot."""
    global _client_id
    logger.info(f"Sidecar mode: waiting for a call in {directory}")
    stream_url = None
    while stream_url is None:
        stream_url = sidecar.read_call_file(directory)
        if stream_url is None:
            await asyncio.sleep(POLL_SECS)

    request = sidecar.config_request(stream_url)
    if request is None:
        logger.error("The bot's audio URL is not one a sidecar can collect")
        return
    url, token, client_id = request
    if not sidecar.from_our_server(url, os.getenv("BASE_URL")):
        logger.error("The bot's audio URL is not on this speaking server (BASE_URL): not collected")
        return
    config = await _fetch(url, token)
    if config is None:
        logger.error(f"No configuration for bot {client_id}: this pod stays silent")
        return

    details, credentials = sidecar.details_from_config(config)
    MEETING_DETAILS[client_id] = details
    if credentials:
        BOT_CREDENTIALS[client_id] = credentials
    converter.set_sample_rate(16000)
    _client_id = client_id
    _loaded.set()
    logger.info(f"Sidecar mode: bot {client_id} registered, waiting for its audio")
