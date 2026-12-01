"""The ``nannos`` upstream-credentials provider (ADR-0018 Contract 4, point 4).

For a server whose ``TOOL_GATEWAYS`` entry says ``connections_holder: nannos``,
console-backend keeps the user's upstream login. Every call to such a server asks
console-backend for a short-lived upstream ACCESS token and hands it to the gateway in
the header that gateway forwards (LiteLLM: ``x-mcp-<name>-authorization``; a direct
server: ``Authorization``) — :meth:`ToolGateway.upstream_credential_headers`.

How the call to console-backend is authenticated is how its connections route
authenticates callers (``require_connection_caller``): the USER's own token, exchanged
for console-backend's audience by this service. One issuer-signed token then names both
the user (``sub``) and the calling service (``azp``, which console-backend checks against
``CONNECTIONS_TOKEN_CALLERS``). The exchange is the caller's ``UserTokenProvider`` (the
``user_ctx`` every tool interceptor already passes), so it is memoised per audience there.

Answers:

* ``200`` — the token, cached per ``(user, server)`` until shortly before it expires.
  Every hand-out is an audit row in console-backend; the cache keeps that to one per
  token rather than one per call.
* ``409`` — the body is a :class:`NeedCredentials`; raised as
  :class:`NeedCredentialsError`, which the auth middleware turns into the sign-in card or
  a parked run (ADR-0009) exactly as a gateway's refusal.
* anything else — an error naming the server and the status only.

Never logged: a token, a response body. Users are named by nothing (the subject is a
cache key only).
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx
from ringier_a2a_sdk.auth.need_credentials import (
    HOLDER_NANNOS,
    NeedCredentials,
    NeedCredentialsError,
    NeedCredentialsReason,
    from_access_token_conflict,
)
from ringier_a2a_sdk.tools import GatewayRegistry, LiteLLMGateway, ToolGateway, UpstreamHeaders, parse_tool_gateways
from ringier_a2a_sdk.tools.gateway import GatewayConfigError

from agent_common.core.token_provider import jwt_claim
from agent_common.core.tool_gateways import default_gateways, set_default_upstream_headers

logger = logging.getLogger(__name__)

#: A cached token is used only while at least this many seconds remain.
DEFAULT_REFRESH_MARGIN_S = 60.0
#: Upper bound on cached (user, server) tokens per process.
DEFAULT_CACHE_SIZE = 4096


class UpstreamCredentialsError(RuntimeError):
    """console-backend could not hand out a token for a reason other than the user's login."""


@dataclass
class _Cached:
    token: str
    expires_at: float


class NannosConnectionsProvider:
    """A Contract-4 ``upstream_headers(server, user_ctx)`` for Nannos-held connections.

    ``gateways`` is the deployment's registry, or a factory for it (built on first use, so
    a misconfiguration fails the call that needs it, not the process start). Servers whose
    holder is not ``nannos`` get ``{}``, as with no provider at all.
    """

    def __init__(
        self,
        *,
        console_backend_url: str,
        console_audience: str,
        gateways: GatewayRegistry | Callable[[], GatewayRegistry] = default_gateways,
        http_client: httpx.AsyncClient | None = None,
        timeout_seconds: float = 10.0,
        refresh_margin_seconds: float = DEFAULT_REFRESH_MARGIN_S,
        cache_size: int = DEFAULT_CACHE_SIZE,
    ) -> None:
        if not console_backend_url:
            raise ValueError("Nannos-held connections need CONSOLE_BACKEND_URL")
        self._base = console_backend_url.rstrip("/")
        self._audience = console_audience
        self._gateways = gateways
        self._registry: GatewayRegistry | None = gateways if isinstance(gateways, GatewayRegistry) else None
        self._client = http_client
        self._timeout = timeout_seconds
        self._margin = refresh_margin_seconds
        self._cache_size = cache_size
        self._cache: OrderedDict[tuple[str, str], _Cached] = OrderedDict()
        self._locks: dict[tuple[str, str], asyncio.Lock] = {}

    # ------------------------------------------------------------------ Contract 4

    async def __call__(self, server: str, user_ctx: Any) -> dict[str, str]:
        registry = self._registry_now()
        gateway = registry.gateway_for(server)
        if gateway is None:
            gateway = await _litellm_owner(registry, server, user_ctx)
        if gateway is None or gateway.connections_holder_for(server) != HOLDER_NANNOS:
            return {}
        token = await self.access_token(server, user_ctx)
        return gateway.upstream_credential_headers(server, token)

    def _registry_now(self) -> GatewayRegistry:
        if self._registry is None:
            assert callable(self._gateways)
            self._registry = self._gateways()
        return self._registry

    # ------------------------------------------------------------------ tokens

    async def access_token(self, server: str, user_ctx: Any) -> str:
        """The user's upstream access token for ``server``, cached until near its expiry.

        Raises :class:`NeedCredentialsError` when the user must connect (again), and
        :class:`UpstreamCredentialsError` when the token cannot be had for another reason.
        """
        get = getattr(user_ctx, "get", None)
        if not callable(get):
            raise UpstreamCredentialsError(f"no user identity to fetch the {server} connection with")
        subject = _subject_of(user_ctx)
        key = (subject, server) if subject else None
        if key is not None and (token := self._fresh(key)) is not None:
            return token
        if key is None:
            token, _ = await self._fetch(server, get)
            return token
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            if (token := self._fresh(key)) is not None:
                return token
            token, expires_at = await self._fetch(server, get)
            if expires_at is not None:
                self._store(key, _Cached(token=token, expires_at=expires_at))
            return token

    def invalidate(self, server: str, user_ctx: Any = None) -> None:
        """Forget cached tokens for ``server`` (one user's, or everyone's) — e.g. after the
        tool server rejected one."""
        subject = _subject_of(user_ctx) if user_ctx is not None else None
        for key in [k for k in self._cache if k[1] == server and (subject is None or k[0] == subject)]:
            self._cache.pop(key, None)

    def _fresh(self, key: tuple[str, str]) -> str | None:
        cached = self._cache.get(key)
        if cached is None:
            return None
        if cached.expires_at - self._margin <= time.time():
            self._cache.pop(key, None)
            return None
        self._cache.move_to_end(key)
        return cached.token

    def _store(self, key: tuple[str, str], value: _Cached) -> None:
        self._cache[key] = value
        self._cache.move_to_end(key)
        while len(self._cache) > self._cache_size:
            old, _ = self._cache.popitem(last=False)
            self._locks.pop(old, None)

    async def _fetch(self, server: str, get: Callable[[str], Any]) -> tuple[str, float | None]:
        bearer = await get(self._audience)
        url = f"{self._base}/api/v1/connections/{quote(server, safe='')}/access-token"
        headers = {"Authorization": f"Bearer {bearer}"}
        body = {"min_ttl_seconds": int(self._margin)}
        try:
            if self._client is not None:
                response = await self._client.post(url, json=body, headers=headers, timeout=self._timeout)
            else:
                async with httpx.AsyncClient(timeout=self._timeout) as client:
                    response = await client.post(url, json=body, headers=headers)
        except httpx.HTTPError as e:
            raise UpstreamCredentialsError(
                f"console-backend unreachable for the {server} connection ({type(e).__name__})"
            ) from None
        if response.status_code == 409:
            need = from_access_token_conflict(response) or NeedCredentials(
                server=server, reason=NeedCredentialsReason.NOT_CONNECTED, holder=HOLDER_NANNOS
            )
            if not need.server:
                need = need.model_copy(update={"server": server})
            logger.info("Connection to %s needs the user (%s)", server, need.reason.value)
            raise NeedCredentialsError(need)
        if response.status_code != 200:
            logger.warning("access-token for %s answered %s", server, response.status_code)
            raise UpstreamCredentialsError(
                f"console-backend answered {response.status_code} for the {server} connection"
            )
        try:
            data = response.json()
            token = data["access_token"]
        except (ValueError, KeyError, TypeError):
            raise UpstreamCredentialsError(f"console-backend sent no token for the {server} connection") from None
        if not isinstance(token, str) or not token:
            raise UpstreamCredentialsError(f"console-backend sent no token for the {server} connection")
        return token, _expiry(data)


async def _litellm_owner(registry: GatewayRegistry, server: str, user_ctx: Any) -> ToolGateway | None:
    """With several gateways listing their servers dynamically (Gatana next to LiteLLM), the
    LiteLLM one is asked whether it serves ``server``: its server list comes with the user's
    key (cached), so asking costs nothing per call. Gatana's would be a request per call,
    and a Gatana server needs no Nannos credential anyway (its holder is ``gateway``)."""
    get = getattr(user_ctx, "get", None)
    if not callable(get):
        return None
    for gateway in registry:
        if isinstance(gateway, LiteLLMGateway):
            try:
                servers = await gateway.list_servers(get)
            except Exception:  # noqa: BLE001 - no key, no LiteLLM call either: the call itself reports it
                return None
            if any(s.slug == server for s in servers):
                return gateway
    return None


def _expiry(data: dict[str, Any]) -> float | None:
    """When the token stops being usable, in local time. ``expires_in`` first (immune to
    clock skew); ``None`` when console-backend did not say — such a token is not cached."""
    expires_in = data.get("expires_in")
    if isinstance(expires_in, (int, float)) and expires_in > 0:
        return time.time() + float(expires_in)
    return None


def _subject_of(user_ctx: Any) -> str | None:
    """The user a ``UserTokenProvider`` acts for: its subject token's ``sub``. Only a cache
    key; console-backend authenticates the exchanged token itself."""
    subject_token = getattr(user_ctx, "subject_token", None)
    if not isinstance(subject_token, str) or not subject_token:
        return None
    sub = jwt_claim(subject_token, "sub")
    return sub if isinstance(sub, str) and sub else None


def install_from_env(
    *,
    console_backend_url: str | None = None,
    console_audience: str | None = None,
    gateways: GatewayRegistry | Callable[[], GatewayRegistry] | None = None,
) -> UpstreamHeaders | None:
    """Install the provider as the process default when ``TOOL_GATEWAYS`` gives any gateway
    or server the ``nannos`` holder; otherwise leave the default (no upstream headers).

    Returns the installed provider, or ``None``. An unreadable ``TOOL_GATEWAYS`` installs
    nothing: discovery refuses the same list loudly.
    """
    try:
        specs = parse_tool_gateways(os.getenv("TOOL_GATEWAYS"))
    except GatewayConfigError:
        return None
    if not any(s.connections_holder == HOLDER_NANNOS or HOLDER_NANNOS in s.holder_overrides.values() for s in specs):
        return None
    provider = NannosConnectionsProvider(
        console_backend_url=console_backend_url or os.getenv("CONSOLE_BACKEND_URL", ""),
        console_audience=console_audience or os.getenv("CONSOLE_BACKEND_CLIENT_ID", "agent-console"),
        gateways=gateways or default_gateways,
    )
    set_default_upstream_headers(provider)
    logger.info("Nannos-held connections: upstream credentials provider installed")
    return provider
