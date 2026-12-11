"""The display name of a front-door client, for its audit records: "ChatGPT", not its client id.

A client that publishes a client ID metadata document (CIMD) is provisioned in the identity
provider under that document's URL (docs/mcp-front-door.md §3.5), and the document names it
(``client_name``). The URL reaches us only as the ``azp`` of a validated front-door token, so it
names a client the realm's administrators created, never one a caller chose.

The name is decoration: a slow, failing or odd document gives no name, never a refused trade.
Names are cached per process (a day; a failure for five minutes), so a mint fetches nothing in
the common case and at most once per client and day.
"""

from __future__ import annotations

import logging
import time

import httpx

logger = logging.getLogger(__name__)

_TIMEOUT_SECONDS = 2.0
_MAX_BYTES = 64 * 1024
_MAX_NAME_LENGTH = 100
_TTL_SECONDS = 24 * 3600
_FAILURE_TTL_SECONDS = 300

_cache: dict[str, tuple[str | None, float]] = {}


def clear_cache() -> None:
    _cache.clear()


async def front_door_client_name(client_id: str) -> str | None:
    """``client_name`` of the client's metadata document, or None (no document, or unusable)."""
    if not client_id.startswith("https://"):
        return None  # A plain client id (e.g. `front-door-cursor`): no document to read.
    now = time.monotonic()
    cached = _cache.get(client_id)
    if cached and cached[1] > now:
        return cached[0]
    name = await _fetch(client_id)
    _cache[client_id] = (name, now + (_TTL_SECONDS if name else _FAILURE_TTL_SECONDS))
    return name


async def _fetch(url: str) -> str | None:
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS, follow_redirects=False) as client:
            async with client.stream("GET", url, headers={"Accept": "application/json"}) as response:
                if response.status_code != 200:
                    logger.info("Front-door client metadata %s answered %s", url, response.status_code)
                    return None
                body = b""
                async for chunk in response.aiter_bytes():
                    body += chunk
                    if len(body) > _MAX_BYTES:
                        logger.info("Front-door client metadata %s is larger than %d bytes", url, _MAX_BYTES)
                        return None
        document = httpx.Response(200, content=body).json()
    except (httpx.HTTPError, ValueError) as e:
        logger.info("Front-door client metadata %s unreadable (%s)", url, type(e).__name__)
        return None
    name = document.get("client_name") if isinstance(document, dict) else None
    if not isinstance(name, str) or not name.strip():
        return None
    return " ".join(name.split())[:_MAX_NAME_LENGTH]
