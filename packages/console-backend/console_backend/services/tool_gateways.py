"""This backend's view of the tool gateways (ADR-0018).

The deployment's gateways are built once from config (``config.mcp_gateway``) through
``ringier_a2a_sdk.tools.build_gateways``; nothing in console-backend talks to a gateway
any other way. What this module adds is the step from a STORED tool name to a call:

* a console tool name (``console_*``, ``scheduler_*``) is served by this backend;
* a key ``"<server>/<tool>"`` is served by the gateway that serves ``server``, which is
  asked for the name it lists the tool under;
* any other name is a legacy model-facing name (one migration 116 could not split, or an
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
    GatewayRegistry,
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

    def __init__(self, *, resolve: Callable[[str], Awaitable[LiteLLMUserAccess]], cache_seconds: float) -> None:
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
            access = await self._resolve(sub)
            self._cache[sub] = (time.monotonic() + self._ttl, access)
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
def _build(
    url: str, client_id: str, direct_servers: str, gateways: str, litellm_url: str, litellm_server_names: str
) -> GatewayRegistry:
    # Every config value read here is in the key: a registry is never served for a
    # configuration it was not built from.
    registry = build_gateways(
        names=gateways or None,
        gatana_url=url,
        gatana_audience=client_id,
        direct_servers=direct_servers,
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
    return _build(gw.url, gw.client_id, gw.direct_servers, gw.gateways, gw.litellm_mcp_url, gw.litellm_server_names)


def aggregate_gateway() -> ToolGateway | None:
    """The one gateway with an aggregate endpoint, if exactly one has it.

    Next to LiteLLM, Gatana is the one: a name that is not a key is a legacy Gatana-shaped
    name (``<slug>_<tool>``), which LiteLLM's aggregate endpoint does not serve.
    """
    candidates = [g for g in registry() if g.has_aggregate_endpoint]
    if len(candidates) > 1:
        candidates = [g for g in candidates if g.name == "gatana"]
    return candidates[0] if len(candidates) == 1 else None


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


def resolve_tool(tool: str) -> ToolTarget:
    """Route a stored tool name (see the module docstring).

    Raises:
        ToolRoutingError: no configured gateway serves it.
    """
    if is_console_tool_name(tool):
        return ToolTarget(gateway=None, server=None, call_name=tool)
    ref = ToolRef.try_parse(tool)
    if ref is not None:
        gateway = registry().gateway_for(ref.server)
        if gateway is None:
            raise ToolRoutingError(f"No configured tool gateway serves the server '{ref.server}'")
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
