"""Speaking bots whose voice pipeline runs beside the recording bot.

In the sidecar pool the pipeline is a second container in the recording bot's
pod, not a child of the API server. The server still takes ``POST /bots``; it
marks the bot's audio URL with a short-lived token and keeps the resolved call
configuration (persona, caller's provider keys) for the sidecar to collect.
The recording bot hands its audio URL to the sidecar, the sidecar fetches the
configuration with the token, and the bot then streams the call's audio to
the sidecar on localhost. The caller's keys travel only on that fetch, never
through the MeetingBaas API or its queue.

A bot that lands on a pod without the sidecar dials the marked URL as it is,
and the server runs the pipeline itself, as before.
"""

import hashlib
import hmac
import json
import os
import secrets
import time
from typing import Any, Dict, Optional, Tuple
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

# Query parameter that marks an audio URL as collectable by a sidecar.
TOKEN_PARAM = "sidecar"
# File the recording bot writes in the shared folder: {"stream_url": "..."}.
CALL_FILE = "call.json"
# Path of the sidecar's own audio socket, whatever the bot's id.
LOCAL_WS_PATH = "/sidecar/ws"
CONFIG_PATH = "/sidecar-config"
# A queued bot can wait for a pod, and a bot that fails to join is sent again to a new
# pod, which collects again. Past this the configuration is not handed out.
TOKEN_TTL_SECS = 30 * 60


def pool_enabled() -> bool:
    """The API server hands new bots' pipelines to the sidecar pool."""
    return os.getenv("SPEAKING_SIDECAR_POOL", "").strip().lower() in ("1", "true", "yes")


def sidecar_dir() -> Optional[str]:
    """Shared folder of a sidecar container; None in the API server."""
    return os.getenv("SPEAKING_SIDECAR_DIR") or None


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class HandoffTokens:
    """Short-lived tokens, one per bot. Memory only, like the keys they guard."""

    def __init__(self, ttl_secs: float = TOKEN_TTL_SECS, clock=time.monotonic):
        self._ttl = ttl_secs
        self._clock = clock
        self._tokens: Dict[str, Tuple[str, float]] = {}

    def mint(self, client_id: str) -> str:
        token = secrets.token_urlsafe(32)
        self._tokens[client_id] = (_digest(token), self._clock() + self._ttl)
        return token

    def redeem(self, client_id: str, token: str) -> bool:
        """True for the right token within its lifetime."""
        entry = self._tokens.get(client_id)
        if entry is None or not token:
            return False
        digest, expires_at = entry
        if self._clock() > expires_at:
            self._tokens.pop(client_id, None)
            return False
        return hmac.compare_digest(digest, _digest(token))

    def forget(self, client_id: str) -> None:
        self._tokens.pop(client_id, None)


HANDOFF_TOKENS = HandoffTokens()


def mark_stream_url(url: str, token: str) -> str:
    """The bot's audio URL with the token: ``.../ws/<id>?sidecar=<token>``."""
    parts = urlsplit(url)
    query = f"{parts.query}&" if parts.query else ""
    return urlunsplit(parts._replace(query=query + urlencode({TOKEN_PARAM: token})))


def config_request(stream_url: str) -> Optional[Tuple[str, str, str]]:
    """(configuration URL, token, client id) for a marked audio URL, else None.

    ``wss://host/p1/ws/<id>?sidecar=<token>`` is collected from
    ``https://host/p1/sidecar-config/<id>``: same host and pod prefix, so the
    request reaches the server that holds the configuration.
    """
    parts = urlsplit(stream_url)
    token = (parse_qs(parts.query).get(TOKEN_PARAM) or [""])[0]
    prefix, marker, client_id = parts.path.rpartition("/ws/")
    if not token or not marker or not client_id or "/" in client_id:
        return None
    scheme = {"ws": "http", "wss": "https"}.get(parts.scheme, parts.scheme)
    if scheme not in ("http", "https") or not parts.netloc:
        return None
    url = urlunsplit((scheme, parts.netloc, f"{prefix}{CONFIG_PATH}/{client_id}", "", ""))
    return url, token, client_id


def from_our_server(url: str, base_url: Optional[str]) -> bool:
    """Whether a configuration URL is on the speaking server this sidecar belongs to.

    The audio URL comes from the bot's request, which a caller writes: a sidecar
    that fetched from anywhere would run a stranger's configuration, unchecked.
    """
    if not base_url:
        return False
    ours, theirs = urlsplit(base_url.strip()), urlsplit(url)
    scheme = {"ws": "http", "wss": "https"}.get(ours.scheme, ours.scheme)
    return bool(ours.netloc) and (scheme, ours.netloc.lower()) == (
        theirs.scheme,
        theirs.netloc.lower(),
    )


def build_config(
    client_id: str, details: tuple, credentials: Optional[Dict[str, str]]
) -> Dict[str, Any]:
    """What a sidecar needs to run one bot's pipeline, from the server's records."""
    return {
        "client_id": client_id,
        "meeting_url": details[0],
        "display_name": details[1],
        "meetingbaas_bot_id": details[2],
        "enable_tools": bool(details[3]),
        "streaming_audio_frequency": details[4],
        "persona_data": details[5] if len(details) > 5 else {},
        "mcp_runtime_headers": details[6] if len(details) > 6 else [],
        "credentials": credentials or {},
    }


def details_from_config(config: Dict[str, Any]) -> Tuple[tuple, Dict[str, str]]:
    """The MEETING_DETAILS tuple and credentials a fetched configuration holds."""
    details = (
        config["meeting_url"],
        config["display_name"],
        config.get("meetingbaas_bot_id"),
        bool(config.get("enable_tools")),
        config.get("streaming_audio_frequency") or "16khz",
        config.get("persona_data") or {},
        config.get("mcp_runtime_headers") or [],
    )
    return details, dict(config.get("credentials") or {})


def read_call_file(directory: str) -> Optional[str]:
    """The audio URL the recording bot left for this pod's call, once it is there."""
    try:
        with open(os.path.join(directory, CALL_FILE)) as f:
            stream_url = json.load(f).get("stream_url")
    except (OSError, ValueError, AttributeError):
        return None
    return stream_url if isinstance(stream_url, str) and stream_url else None
