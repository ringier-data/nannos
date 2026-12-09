"""This backend's view of the tool gateways (ADR-0018).

The deployment's gateways are built once from config (``config.mcp_gateway``) through
``ringier_a2a_sdk.tools.build_gateways``; nothing in console-backend talks to a gateway
any other way. What this module adds is the step from a STORED tool name to a call:

* a console tool name (``console_*``, ``scheduler_*``) is served by this backend;
* a key ``"<server>/<tool>"`` is served by the gateway that serves ``server``, which is
  asked for the name it lists the tool under. Which gateway that is depends on the user
  when two gateways list their servers dynamically (Gatana next to LiteLLM, the mixed mode
  servers migrate through): see :class:`ServerOwners`. A name both serve is LiteLLM's for
  the users granted it there (the takeover rule), so a call goes where the listing showed it;
* any other name is a legacy model-facing name (one migration 118 could not split, or an
  embedding host's raw name) and is called by that name on the gateway that has an
  aggregate endpoint — exactly what every call did before keys existed.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import lru_cache

from ringier_a2a_sdk.tools import (
    GatanaGateway,
    GatewayConfigError,
    GatewayRegistry,
    LiteLLMGateway,
    LiteLLMKeyError,
    LiteLLMUserAccess,
    TokenSource,
    ToolGateway,
    ToolRef,
    build_gateways,
    is_console_tool_name,
)

from ..config import config

logger = logging.getLogger(__name__)

#: The server's own listing call allowed this long before (the console's server list
#: always waited longer than the orchestrator's 10 s).
_SERVER_LIST_TIMEOUT_S = 30.0


class ToolRoutingError(LookupError):
    """No configured gateway can serve the named tool."""


class LocalLiteLLMKeySource:
    """The LiteLLM gateway's key source inside console-backend: no HTTP round trip to itself.

    The gateway hands it the request's token source; the token minted for this backend's own
    audience is validated like any bearer (the same issuer check as the key route) and names
    the user, whose key ``ToolAccessService`` hands out. Cached per user like the agents'
    ``ConsoleBackendKeySource``.
    """

    def __init__(
        self,
        *,
        resolve: Callable[[str], Awaitable[LiteLLMUserAccess | tuple[LiteLLMUserAccess, float]]],
        cache_seconds: float,
    ) -> None:
        self._resolve = resolve
        self._ttl = cache_seconds
        self._cache: dict[str, tuple[float, LiteLLMUserAccess]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def __call__(self, token_for: TokenSource) -> LiteLLMUserAccess:
        from ..utils.jwt_validators import get_jwt_validator

        token = await token_for(config.oidc.client_id)
        try:
            claims = await get_jwt_validator(issuer=config.oidc.issuer).validate(token)
        except Exception as e:  # noqa: BLE001 - any validation failure is a refusal
            raise LiteLLMKeyError(f"the user's token does not validate ({type(e).__name__})") from None
        sub = claims.get("sub") if isinstance(claims, dict) else None
        if not isinstance(sub, str) or not sub:
            raise LiteLLMKeyError("the token names no user")
        hit = self._cache.get(sub)
        if hit is not None and hit[0] > time.monotonic():
            return hit[1]
        async with self._locks.setdefault(sub, asyncio.Lock()):
            hit = self._cache.get(sub)
            if hit is not None and hit[0] > time.monotonic():
                return hit[1]
            resolved = await self._resolve(sub)
            # A resolver may also say how long the key may be kept (the renewal margin's
            # ``cache_seconds``): never longer than that, or an expired key is sent.
            access, ttl = resolved if isinstance(resolved, tuple) else (resolved, self._ttl)
            ttl = min(self._ttl, ttl)
            if ttl > 0:
                self._cache[sub] = (time.monotonic() + ttl, access)
            return access

    def invalidate(self, sub: str | None = None) -> None:
        if sub is None:
            self._cache.clear()
        else:
            self._cache.pop(sub, None)


_litellm_key_source: Callable[[TokenSource], Awaitable[LiteLLMUserAccess]] | None = None


def set_litellm_key_source(source: Callable[[TokenSource], Awaitable[LiteLLMUserAccess]] | None) -> None:
    """Install the key source the LiteLLM gateway uses here (``service_instances`` at startup)."""
    global _litellm_key_source
    _litellm_key_source = source


async def _installed_key_source(token_for: TokenSource) -> LiteLLMUserAccess:
    if _litellm_key_source is None:
        raise LiteLLMKeyError("the LiteLLM key source is not installed in console-backend")
    return await _litellm_key_source(token_for)


@lru_cache(maxsize=4)
def _build(url: str, client_id: str, gateways: str, litellm_url: str, litellm_server_names: str) -> GatewayRegistry:
    # Every config value read here is in the key: a registry is never served for a
    # configuration it was not built from.
    registry = build_gateways(
        names=gateways or None,
        gatana_url=url,
        gatana_audience=client_id,
        litellm_url=litellm_url,
        litellm_server_names=litellm_server_names,
        litellm_key_source=_installed_key_source,
    )
    for gateway in registry:
        if isinstance(gateway, GatanaGateway):
            gateway.list_timeout = _SERVER_LIST_TIMEOUT_S
    return registry


def registry() -> GatewayRegistry:
    """The deployment's gateways (memoized per configuration)."""
    gw = config.mcp_gateway
    return _build(gw.url, gw.client_id, gw.gateways, gw.litellm_mcp_url, gw.litellm_server_names)


def aggregate_gateway() -> ToolGateway | None:
    """The gateway legacy Gatana-shaped names (``<slug>_<tool>``) go to: Gatana, or none.
    LiteLLM's aggregate endpoint names tools ``<server>-<tool>`` and serves none of them."""
    return registry().legacy_aggregate()


@dataclass(frozen=True, slots=True)
class ToolTarget:
    """Where a stored tool name is called."""

    #: ``None``: this backend's own MCP mount.
    gateway: ToolGateway | None
    #: The server the tool is on; ``None`` when called through an aggregate endpoint by name.
    server: str | None
    #: The name to send in ``tools/call``.
    call_name: str
    ref: ToolRef | None = None

    @property
    def is_console(self) -> bool:
        return self.gateway is None


#: Who serves a server, per user, is remembered this long at most: the agents cache the
#: user's LiteLLM key listing (and with it, which servers LiteLLM serves them) as long.
_OWNERS_MAX_TTL_S = 60.0

#: ``user id -> the LiteLLM servers (slugs) that user may reach``, answered in process
#: (``ToolAccessService.servers_for_user``) for callers that hold no token for the user.
LiteLLMUserServers = Callable[[str], Awaitable[tuple[str, ...]]]

_litellm_user_servers: LiteLLMUserServers | None = None


def set_litellm_user_servers(source: LiteLLMUserServers | None) -> None:
    """Install the in-process answer to "which LiteLLM servers may this user reach"
    (``service_instances`` at startup, next to the key source)."""
    global _litellm_user_servers
    _litellm_user_servers = source
    owners.clear()


class ServerOwners:
    """Which gateway serves a server for one user, when the configuration cannot say.

    ``GatewayRegistry.gateway_for`` places a server without listing when a gateway names
    it statically or when only one gateway lists dynamically. With two dynamic gateways
    (Gatana next to LiteLLM) the answer depends on the user, and console-backend resolves
    it the way the agents do:

    * **With the user's token** (a watch check, the console's tool invoke): every gateway
      is listed for the user, as the agents' discovery does. LiteLLM's listing is the
      user's key listing (cached by the key source), so it costs no extra request. A slug
      both serve goes to LiteLLM's copy (the takeover rule, ``GatewayRegistry.resolve``),
      as at discovery.
    * **Without one** (the scheduled-job pre-flight, the in-process credentials provider):
      LiteLLM is asked in process which of its servers the user may reach, as the agents'
      call path asks LiteLLM from the user's key listing (``litellm_owners``); anything it
      does not serve belongs to the one other dynamic gateway. The same takeover rule: a
      server the user is granted on LiteLLM is LiteLLM's, whatever Gatana serves.

    Answers are cached per user for at most a minute (the agents' key-listing bound). A
    listing with a failed gateway is not cached.
    """

    def __init__(self) -> None:
        self._listed: dict[str, tuple[float, GatewayRegistry, dict[str, ToolGateway]]] = {}
        self._litellm: dict[str, tuple[float, frozenset[str]]] = {}

    def clear(self, user_id: str | None = None) -> None:
        if user_id is None:
            self._listed.clear()
            self._litellm.clear()
        else:
            self._listed.pop(user_id, None)
            self._litellm.pop(user_id, None)

    @staticmethod
    def _ttl() -> float:
        return min(float(config.mcp_gateway.litellm_key_cache_seconds), _OWNERS_MAX_TTL_S)

    async def gateway_for(
        self, server: str, *, user_id: str | None, token_for: TokenSource | None = None
    ) -> ToolGateway | None:
        """The gateway serving ``server`` for this user, or ``None`` when none does.

        Raises:
            ToolRoutingError: a gateway that might serve ``server`` could not be listed.
        """
        reg = registry()
        gateway = reg.gateway_for(server)
        if gateway is not None:
            if isinstance(gateway, LiteLLMGateway) and user_id and _litellm_user_servers is not None:
                # LiteLLM named statically (the only dynamic gateway) serves only what the
                # user is granted: anything else is not available to them, said here rather
                # than by the proxy's "not allowed" after a call.
                return gateway if server in await self._litellm_servers(user_id) else None
            return gateway
        if token_for is not None:
            return await self._from_listing(reg, server, user_id, token_for)
        return await self._from_litellm(reg, server, user_id)

    async def _from_listing(
        self, reg: GatewayRegistry, server: str, user_id: str | None, token_for: TokenSource
    ) -> ToolGateway | None:
        now = time.monotonic()
        hit = self._listed.get(user_id) if user_id else None
        if hit is not None and hit[0] > now and hit[1] is reg:
            return hit[2].get(server)
        try:
            listing = await reg.list_servers(token_for)
        except GatewayConfigError as e:
            raise ToolRoutingError(str(e)) from None
        found = {slug: gw for slug, (gw, _srv) in listing.servers.items()}
        if server not in found and listing.failures:
            failed = ", ".join(f"{name} ({type(exc).__name__})" for name, exc in sorted(listing.failures.items()))
            raise ToolRoutingError(f"Cannot tell which tool gateway serves '{server}': {failed} could not be listed")
        if user_id and not listing.failures:
            self._listed[user_id] = (now + self._ttl(), reg, found)
        return found.get(server)

    async def _from_litellm(self, reg: GatewayRegistry, server: str, user_id: str | None) -> ToolGateway | None:
        litellm = next((g for g in reg if isinstance(g, LiteLLMGateway)), None)
        others = [g for g in reg if g is not litellm]
        if litellm is not None and user_id and _litellm_user_servers is not None:
            if server in await self._litellm_servers(user_id):
                return litellm
        elif litellm is not None:
            # Nobody to ask: LiteLLM may serve it, so neither gateway can be named.
            return None
        return others[0] if len(others) == 1 else None

    async def _litellm_servers(self, user_id: str) -> frozenset[str]:
        now = time.monotonic()
        hit = self._litellm.get(user_id)
        if hit is not None and hit[0] > now:
            return hit[1]
        assert _litellm_user_servers is not None
        try:
            servers = frozenset(await _litellm_user_servers(user_id))
        except Exception as e:  # noqa: BLE001 - the proxy is down: LiteLLM serves nothing we can tell
            logger.warning("LiteLLM servers of user %s unavailable (%s)", user_id, type(e).__name__)
            raise ToolRoutingError(f"Cannot tell which servers LiteLLM serves user {user_id}") from None
        self._litellm[user_id] = (now + self._ttl(), servers)
        return servers


#: The process's per-user ownership answers (cleared with the registry's configuration).
owners = ServerOwners()


async def resolve_tool(tool: str, *, user_id: str | None = None, token_for: TokenSource | None = None) -> ToolTarget:
    """Route a stored tool name (see the module docstring) for the user ``user_id``.

    ``token_for`` mints the user's token for an audience; with several dynamically listed
    gateways it lets the gateways be listed for the user (:class:`ServerOwners`). Without
    it a key is placed by configuration, then by LiteLLM's in-process answer.

    Raises:
        ToolRoutingError: no configured gateway serves it to this user.
    """
    if is_console_tool_name(tool):
        return ToolTarget(gateway=None, server=None, call_name=tool)
    ref = ToolRef.try_parse(tool)
    if ref is not None:
        gateway = await owners.gateway_for(ref.server, user_id=user_id, token_for=token_for)
        if gateway is None:
            raise ToolRoutingError(f"'{ref.server}' is not available here: no tool gateway serves it to this user")
        return ToolTarget(gateway=gateway, server=ref.server, call_name=gateway.listed_name(ref), ref=ref)
    gateway = aggregate_gateway()
    if gateway is None:
        raise ToolRoutingError(f"'{tool}' names no server; expected '<server>/<tool>'")
    return ToolTarget(gateway=gateway, server=None, call_name=tool)


def memoized_token_source(exchange: Callable[[str], Awaitable[str]]) -> Callable[[str], Awaitable[str]]:
    """A token source that exchanges at most once per audience for the life of one request."""
    minted: dict[str, str] = {}

    async def source(audience: str) -> str:
        if audience not in minted:
            minted[audience] = await exchange(audience)
        return minted[audience]

    return source
