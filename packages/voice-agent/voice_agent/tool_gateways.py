"""The voice agent on the tool-gateway seam (ADR-0018 points 3 and 4).

A call's ``mcp_tools`` name stored keys (``"<server>/<tool>"``). Where each is served is
the deployment's ``TOOL_GATEWAYS`` (:func:`ringier_a2a_sdk.tools.build_gateways_from_env`):

* a LiteLLM server gets an MCP session of its own, on that server's endpoint, with the gateway's static and identity
  headers (:func:`plan_call`) — for LiteLLM the caller's per-user key
  (``x-litellm-api-key``), fetched from console-backend's key route with the caller's
  exchanged token;
* everything else — Gatana's servers, and names written before keys existed — goes
  through the aggregate endpoint exactly as before (``MCP_GATEWAY_URL``, Gatana, with the
  exchanged or backend-minted bearer). Gatana mode is unchanged.

Next to Gatana, which LiteLLM server a key names cannot be told without listing; the
LiteLLM gateway is asked with the caller's key (:func:`litellm_owners`), Gatana never.

A server whose logins Nannos holds is called with the user's upstream token: every HTTP
request of its session asks the Contract-4 provider (:class:`UpstreamCredentialsAuth`), and
each tool call goes through ``call_with_upstream_retry`` (the single refresh-and-retry).
The provider is the SDK's :class:`NannosConnectionsProvider`, installed only when some
gateway or server is Nannos-held (:func:`upstream_provider`); its ``user_ctx`` is the
caller's token, exchanged for console-backend by this service (:class:`VoiceUserTokens`).

A call lasts up to an hour, longer than an exchanged token or a LiteLLM key handed out
(``LITELLM_USER_KEY_DURATION``, ADR-0018 Amendment 1): a session of its own therefore asks for
the user's identity headers on every request (:class:`UpstreamCredentialsAuth`'s ``identity``),
from the key source's short cache and re-exchanged tokens, and keeps the ones it was opened with
only when that fails.

With ``AGENT_TOOLS_VIA_TOOL_GATEWAY`` on, the tool-gateway service is the only gateway
(Amendment 11): every server gets a session of its own on its internal endpoint, identified by
the caller's token for its audience, and the call's id is the conversation its log records.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import time
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

import httpx2
from ringier_a2a_sdk.auth.need_credentials import NeedCredentialsError
from ringier_a2a_sdk.tools import (
    CONVERSATION_HEADER,
    GatanaGateway,
    GatewayConfigError,
    GatewayRegistry,
    LiteLLMGateway,
    NannosConnectionsProvider,
    ToolGateway,
    ToolRef,
    UpstreamCredentialsError,
    UpstreamHeaders,
    build_gateways_from_env,
    exchange_scopes_for,
)

logger = logging.getLogger(__name__)

_registry: GatewayRegistry | None = None
_provider: UpstreamHeaders | None = None
_provider_built = False


def voice_registry() -> GatewayRegistry:
    """The deployment's gateways, from the environment (built once). A list that cannot
    be read leaves the voice agent on the aggregate endpoint alone, as before the seam."""
    global _registry
    if _registry is None:
        # A call can outlive the caller's token, after which its LiteLLM key cannot be renewed:
        # ask for keys that last the longest call (CALL_DURATION_TIMEOUT_SECONDS) unless the
        # deployment says otherwise.
        os.environ.setdefault("LITELLM_KEY_MIN_TTL_SECONDS", os.getenv("CALL_DURATION_TIMEOUT_SECONDS", "3600"))
        try:
            _registry = build_gateways_from_env()
        except GatewayConfigError:
            logger.exception("TOOL_GATEWAYS is invalid; voice calls use the aggregate MCP endpoint only")
            _registry = GatewayRegistry([])
    return _registry


def upstream_provider() -> UpstreamHeaders | None:
    """The Nannos-held connections provider, when this deployment has any such server."""
    global _provider, _provider_built
    if not _provider_built:
        _provider_built = True
        registry = voice_registry()
        if registry.uses_nannos_connections:
            _provider = NannosConnectionsProvider(
                console_backend_url=os.getenv("CONSOLE_BACKEND_URL", "http://localhost:5001"),
                console_audience=os.getenv("CONSOLE_BACKEND_CLIENT_ID", "agent-console"),
                gateways=registry,
            )
            logger.info("Nannos-held connections: upstream credentials provider installed")
    return _provider


def reset_for_tests() -> None:
    global _registry, _provider, _provider_built
    _registry, _provider, _provider_built = None, None, False


@dataclass(frozen=True)
class ServerEndpoint:
    """One server reached on its own MCP session (a gateway without an aggregate endpoint)."""

    gateway: ToolGateway
    server: str
    url: str
    headers: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class CallPlan:
    """Where a call's tools are served."""

    #: Whether anything goes through the aggregate endpoint (``MCP_GATEWAY_URL``).
    aggregate: bool
    #: Servers with a session of their own.
    servers: tuple[tuple[ToolGateway, str], ...] = ()


def _own_session(gateway: ToolGateway) -> bool:
    """Whether a gateway's servers get a session of their own. The aggregate endpoint here
    is ``MCP_GATEWAY_URL``, Gatana's: every other gateway is reached per server."""
    return not isinstance(gateway, GatanaGateway)


def plan_call(
    registry: GatewayRegistry, mcp_tools: Iterable[str], owners: Mapping[str, ToolGateway] | None = None
) -> CallPlan:
    """Split a call's ``mcp_tools`` between the aggregate endpoint and per-server sessions.

    ``owners`` names the gateway of servers the registry cannot place without listing
    (:func:`litellm_owners`)."""
    aggregate = False
    servers: dict[str, ToolGateway] = {}
    for entry in mcp_tools:
        ref = ToolRef.try_parse(entry)
        gateway = registry.gateway_for(ref.server) if ref is not None else None
        if gateway is None and ref is not None and owners:
            gateway = owners.get(ref.server)
        if ref is not None and gateway is not None and _own_session(gateway):
            servers.setdefault(ref.server, gateway)
        else:
            aggregate = True
    return CallPlan(aggregate=aggregate, servers=tuple((g, s) for s, g in servers.items()))


def without_user_token(plan: CallPlan, *, has_user_token: bool, prebuilt_headers: bool) -> CallPlan:
    """The plan of a call that has no user token but a pre-built gateway bearer (an inbound
    call): no gateway that identifies the user per request (the tool-gateway service, LiteLLM
    on a per-user key) can be reached, so every tool goes through the aggregate endpoint with
    those headers, as before the gateways were split (ADR-0018 Amendment 11). Otherwise the
    plan as it is."""
    if has_user_token or not prebuilt_headers or not plan.servers:
        return plan
    logger.info("No user token for this call: its tools go through the aggregate endpoint")
    return CallPlan(aggregate=True)


async def litellm_owners(registry: GatewayRegistry, mcp_tools: Iterable[str], token_for: Any) -> dict[str, ToolGateway]:
    """The LiteLLM gateway of each key's server the registry cannot place without listing
    (several dynamically listed gateways: Gatana next to LiteLLM).

    Only LiteLLM is asked — its listing is the caller's key's server list, cached — and
    only with the caller's identity; anything it does not list stays with the aggregate
    endpoint, as before. A failure to list is logged and leaves everything there.
    """
    unknown = {
        ref.server
        for entry in mcp_tools
        if (ref := ToolRef.try_parse(entry)) is not None and registry.gateway_for(ref.server) is None
    }
    if not unknown or token_for is None:
        return {}
    owners: dict[str, ToolGateway] = {}
    for gateway in registry:
        if not isinstance(gateway, LiteLLMGateway):
            continue
        try:
            listed = await gateway.list_servers(token_for)
        except Exception as exc:  # noqa: BLE001 - the aggregate endpoint still serves what it can
            logger.warning("LiteLLM servers of the caller unavailable (%s)", type(exc).__name__)
            continue
        for server in listed:
            if server.slug in unknown:
                owners.setdefault(server.slug, gateway)
    return owners


async def server_endpoints(
    plan: CallPlan, token_for: Any = None, conversation: str | None = None
) -> list[ServerEndpoint]:
    """The per-server endpoints of ``plan`` with their static and identity headers.

    ``token_for`` mints a token for an audience as the user, when the gateway needs one.
    ``conversation`` (the call's id) is named to a gateway that records calls (the
    tool-gateway service's log).
    """

    async def no_token(audience: str) -> str:
        raise RuntimeError(f"no user token to identify the call to audience {audience}")

    endpoints = []
    for gateway, server in plan.servers:
        endpoint = gateway.endpoint(server)
        headers = dict(endpoint.headers)
        headers.update(await gateway.auth_headers(server, token_for or no_token))
        if conversation and getattr(gateway, "records_conversation", False):
            headers[CONVERSATION_HEADER] = conversation[:200]
        endpoints.append(ServerEndpoint(gateway=gateway, server=server, url=endpoint.url, headers=headers))
    return endpoints


#: An exchanged token is re-exchanged once fewer seconds than this remain.
TOKEN_LEEWAY_S = 60.0


def _jwt_exp(token: str) -> float | None:
    """``exp`` of a JWT, unverified: only when to re-exchange."""
    try:
        segment = token.split(".")[1]
        segment += "=" * (-len(segment) % 4)
        exp = json.loads(base64.urlsafe_b64decode(segment)).get("exp")
        return float(exp) if isinstance(exp, (int, float)) else None
    except Exception:  # noqa: BLE001 - an opaque token has no known lifetime
        return None


class VoiceUserTokens:
    """The caller's tokens for one call: ``subject_token`` and ``get(audience)`` (an
    RFC 8693 exchange by this service, memoised per audience and re-exchanged near its
    expiry, so an hour-long call keeps a valid one while the caller's own token lasts) —
    the ``user_ctx`` the Contract-4 provider expects."""

    def __init__(self, subject_token: str, oidc_client: Any) -> None:
        self.subject_token = subject_token
        self._oidc = oidc_client
        self._minted: dict[str, tuple[str, float | None]] = {}

    async def get(self, audience: str) -> str:
        hit = self._minted.get(audience)
        if hit is not None and (hit[1] is None or hit[1] - TOKEN_LEEWAY_S > time.time()):
            return hit[0]
        scopes = exchange_scopes_for(audience)
        kwargs: dict[str, Any] = {"requested_scopes": scopes} if scopes else {}
        token = await self._oidc.exchange_token(subject_token=self.subject_token, target_client_id=audience, **kwargs)
        self._minted[audience] = (token, _jwt_exp(token))
        return token


#: The user's identity headers for one request of a session (``gateway.auth_headers``).
IdentityHeaders = Callable[[], Awaitable[dict[str, str]]]


def endpoint_identity(endpoint: ServerEndpoint, user_ctx: Any) -> IdentityHeaders | None:
    """The identity headers of ``endpoint``'s gateway for the caller, asked per request."""
    if user_ctx is None:
        return None

    async def identity() -> dict[str, str]:
        return await endpoint.gateway.auth_headers(endpoint.server, user_ctx.get)

    return identity


class UpstreamCredentialsAuth(httpx2.Auth):
    """Adds the caller's current identity and a Nannos-held server's upstream credential to
    every request of its session.

    * ``identity`` (optional): the gateway's identity headers, asked per request so a LiteLLM
      key renewed during a long call, or a re-exchanged bearer, is what the next request
      carries; they replace the ones the session was opened with. When they cannot be had
      (the caller's own token has expired), the session's headers are kept: the key or token
      handed out at the start stays valid for its own lifetime.
    * ``provider`` (optional): Contract 4, evaluated per request, so a token refreshed after
      a rejection (the provider's cache) is what the re-run carries. A user who is not
      connected gets nothing here: listing still works, and the call itself raises
      ``need-credentials`` before it is sent (``call_with_upstream_retry``). Never replaces a
      header the session already set.
    """

    def __init__(
        self,
        server: str,
        provider: UpstreamHeaders | None,
        user_ctx: Any,
        *,
        identity: IdentityHeaders | None = None,
    ) -> None:
        self.server = server
        self.provider = provider
        self.user_ctx = user_ctx
        self.identity = identity
        self._identity_warned = False

    async def _identity_headers(self) -> dict[str, str]:
        if self.identity is None:
            return {}
        try:
            return await self.identity()
        except Exception as exc:  # noqa: BLE001 - keep the session's own headers
            if not self._identity_warned:
                self._identity_warned = True
                logger.warning(
                    "Identity for %s not renewed (%s); the session keeps its own", self.server, type(exc).__name__
                )
            return {}

    async def async_auth_flow(self, request: httpx2.Request) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        replaced: dict[str, str | None] = {}
        for key, value in (await self._identity_headers()).items():
            replaced[key] = request.headers.get(key)
            request.headers[key] = value
        extra: dict[str, str] = {}
        if self.provider is not None:
            try:
                extra = await self.provider(self.server, self.user_ctx)
            except (NeedCredentialsError, UpstreamCredentialsError):
                extra = {}
        added = [key for key in extra if key not in request.headers]
        try:
            for key in added:
                request.headers[key] = extra[key]
            yield request
        finally:
            # httpx2 attaches the request to the errors it raises: they must not carry the token.
            for key in added:
                request.headers.pop(key, None)
            for key, previous in replaced.items():
                if previous is None:
                    request.headers.pop(key, None)
                else:
                    request.headers[key] = previous
