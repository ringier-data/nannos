"""The internal endpoint: Nannos's own agents call their gateway tools here (ADR-0018 Amendment 11).

**Where.** On the service's internal hosts only (the in-cluster service name; :mod:`tool_gateway.app`
routes the front door's host elsewhere, where these paths are 404, and the public route names
the front door's paths exactly):

* ``POST /internal/mcp``: MCP over streamable HTTP, stateless; every gateway tool of the user,
  named ``<server>_<tool>``. ``?server=<slug>`` narrows listing and calls to one server.
* ``GET /internal/v1/servers``: ``{"servers": [{"slug"}]}``, the servers of the user's listing.

A request carrying an ``Origin`` is refused (403): no browser has business here.

**Who.** The bearer is the USER's token, exchanged for this service's audience
(``TOOL_GATEWAY_CLIENT_ID``) by an agent whose client is in ``TOOL_GATEWAY_AGENT_CALLERS``
(:class:`AgentTokenVerifier`): issuer ``OIDC_ISSUER``, an access token, a person (not a service
account). Never a shared service key: the gateway acts for exactly the user the agent holds a
token of, and that token is already in the one shape the gateway works with (Amendment 10), so
it is exchanged onwards as a traded front-door token is. The user's Nannos id (the log's
``user_id``) is console-backend's answer to ``GET /api/v1/auth/me`` with the user's
``agent-console`` token, reused per subject for ``TOOL_GATEWAY_AGENT_IDENTITY_TTL_SECONDS``; a
user console-backend refuses lists no tools and gets a tool error.

**Record.** Every call is one row of the tool-call log with channel ``agent``, the agent's
client as ``client``, and the conversation the agent names (header ``X-Nannos-Conversation-Id``).

Never logged: a token, a header value, a response body, an e-mail.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator, Sequence
from contextlib import AbstractAsyncContextManager
from typing import Any

import httpx
import mcp.types as mcp_types
from fastmcp import FastMCP
from fastmcp.server.auth import AccessToken, TokenVerifier
from fastmcp.server.dependencies import get_access_token, get_http_request
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools import Tool, ToolResult
from mcp.shared.exceptions import MCPError
from ringier_a2a_sdk.auth import JWTValidationError
from ringier_a2a_sdk.tools import (
    CONNECT_FIRST_META_KEY,
    CONVERSATION_HEADER,
    ENTITLEMENT_HEADER,
    TOOL_GATEWAY_SERVER_PARAM,
)
from starlette.middleware import Middleware as AsgiMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from .config import CHANNEL_AGENT, Config
from .identity import (
    Exchanger,
    GatewayIdentityRefused,
    IdentityRefusal,
    UserIdentity,
    _TtlMap,
    audiences,
    is_access_token,
    is_service_account,
    validators,
)
from .keepalive import fastmcp_ping, with_progress_keepalive
from .service import Caller, FrontDoorService, FrontDoorUnknownTool, ListedTool
from .tool_calls import ToolCallRecord

logger = logging.getLogger(__name__)

INTERNAL_MCP_PATH = "/internal/mcp"
INTERNAL_SERVERS_PATH = "/internal/v1/servers"
#: console-backend's route naming the user behind a token.
ME_ROUTE = "/api/v1/auth/me"
_MAX_CORRELATION_ID = 200
_NO_STORE = {"Cache-Control": "no-store"}
_UNKNOWN_USER = "Nannos does not know this user, or the account is not active."
_UNREACHABLE = "Nannos could not reach its console to identify the user; try again shortly."



_USER_REFUSED = "user_refused"


def _refused(refusal: IdentityRefusal) -> bool:
    """Whether Nannos refuses this user (an answer: no tools), rather than could not reach the
    console or the identity provider to tell (a failure, to retry)."""
    return refusal.code == _USER_REFUSED


def _entitlement(request: Request | None) -> str | None:
    """The orchestrator's per-turn entitlement stamp (ADR-0018 Amendment 11): a user's listing is
    cached per stamp, so connecting a server (which moves it) is seen on the next turn."""
    value = request.headers.get(ENTITLEMENT_HEADER, "").strip() if request is not None else ""
    return value[:200] or None

class AgentTokenVerifier(TokenVerifier):
    """An agent's bearer: a person's access token from ``issuer`` whose audience names this
    service and whose ``azp`` is one of the agents' clients. Anything else is ``None`` (401)."""

    def __init__(self, *, issuer: str, audience: str, callers: Sequence[str]) -> None:
        super().__init__()
        self._issuer = issuer
        self._audience = audience
        self._callers = frozenset(callers)

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            claims = await validators.get(self._issuer, self._audience).validate(token.strip())
        except JWTValidationError as e:
            logger.info("Internal endpoint: token refused (%s)", type(e).__name__)
            return None
        sub, azp = claims.get("sub"), claims.get("azp")
        if not is_access_token(claims) or self._audience not in audiences(claims):
            logger.info("Internal endpoint: token refused (not an access token for this service)")
            return None
        if not sub or is_service_account(claims):
            logger.info("Internal endpoint: token of client %s refused (no person)", azp or "-")
            return None
        if azp not in self._callers:
            logger.info("Internal endpoint: token of client %s refused (not an agent's)", azp or "-")
            return None
        scope = claims.get("scope")
        exp = claims.get("exp")
        return AccessToken(
            token=token,
            client_id=str(azp),
            scopes=scope.split() if isinstance(scope, str) else [],
            expires_at=int(exp) if isinstance(exp, (int, float)) else None,
            subject=str(sub),
            claims=claims,
        )


class AgentIdentities:
    """The user behind an agent's token, as the gateways see them (:class:`UserIdentity`)."""

    def __init__(
        self,
        *,
        console_backend_url: str,
        console_audience: str,
        exchanger: Exchanger,
        http_client: httpx.AsyncClient,
        ttl_seconds: float = 300.0,
        timeout_seconds: float = 10.0,
    ) -> None:
        self._url = console_backend_url.rstrip("/") + ME_ROUTE
        self._audience = console_audience
        self._exchanger = exchanger
        self._http = http_client
        self._ttl = ttl_seconds
        self._timeout = timeout_seconds
        self._user_ids = _TtlMap()
        self._locks: dict[str, asyncio.Lock] = {}

    async def identity(self, token: str, sub: str) -> UserIdentity:
        """The user of ``token`` (already verified, subject ``sub``); raises :class:`IdentityRefusal`."""
        user_id = self._user_ids.get(sub)
        if user_id is None:
            lock = self._locks.setdefault(sub, asyncio.Lock())
            try:
                async with lock:
                    user_id = self._user_ids.get(sub)
                    if user_id is None:
                        user_id = await self._look_up(token, sub)
                        self._user_ids.put(sub, user_id, time.time() + self._ttl)
            finally:
                if not lock.locked():
                    self._locks.pop(sub, None)
        return UserIdentity(user_id, token, self._exchanger)

    async def _look_up(self, token: str, sub: str) -> str:
        try:
            # Keyed by subject: the Nannos id is what is being looked up.
            bearer = await self._exchanger.exchange(f"sub:{sub}", token, self._audience)
        except GatewayIdentityRefused:
            raise IdentityRefusal(_UNREACHABLE, "identity_provider_unavailable") from None
        try:
            response = await self._http.get(
                self._url, headers={"Authorization": f"Bearer {bearer}"}, timeout=self._timeout
            )
        except httpx.HTTPError as e:
            logger.warning("Internal endpoint: console-backend unreachable for a user lookup (%s)", type(e).__name__)
            raise IdentityRefusal(_UNREACHABLE) from None
        if response.status_code in (401, 403, 404):
            logger.info("Internal endpoint: console-backend refused a user lookup (%s)", response.status_code)
            raise IdentityRefusal(_UNKNOWN_USER, "user_refused")
        if response.status_code != 200:
            logger.warning("Internal endpoint: console-backend's user lookup answered %s", response.status_code)
            raise IdentityRefusal(_UNREACHABLE)
        try:
            user_id = response.json()["id"]
        except (ValueError, KeyError, TypeError):
            user_id = None
        if not isinstance(user_id, str) or not user_id:
            logger.warning("Internal endpoint: console-backend's user lookup named no user")
            raise IdentityRefusal(_UNREACHABLE)
        return user_id


class _RefuseBrowsers:
    """403 for any request carrying an ``Origin``: the internal endpoint serves services only."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and any(name == b"origin" for name, _ in scope.get("headers", [])):
            response = JSONResponse({"code": "forbidden", "message": "Not served to browsers."}, status_code=403)
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


def _correlation(request: Request | None) -> str | None:
    if request is None:
        return None
    value = (request.headers.get(CONVERSATION_HEADER) or "").strip()
    return value[:_MAX_CORRELATION_ID] or None


def _server_param(request: Request | None) -> str | None:
    if request is None:
        return None
    return (request.query_params.get(TOOL_GATEWAY_SERVER_PARAM) or "").strip() or None


def _http_request() -> Request | None:
    try:
        return get_http_request()
    except RuntimeError:
        return None


def _wire_tool(listed: ListedTool) -> Tool:
    wire = listed.as_mcp()
    meta = listed.raw.get("_meta")
    if isinstance(meta, dict) and listed.connect_first is None and CONNECT_FIRST_META_KEY in meta:
        # Only this service's own connect stand-in carries the flag: an upstream tool setting
        # it would be treated as one by the agents (no approval, kept outside whitelists).
        meta = {k: v for k, v in meta.items() if k != CONNECT_FIRST_META_KEY}
    return Tool(
        name=wire.name,
        title=wire.title,
        description=wire.description,
        parameters=dict(wire.input_schema),
        output_schema=dict(wire.output_schema) if wire.output_schema else None,
        annotations=wire.annotations,
        meta=meta if isinstance(meta, dict) else None,
    )


class InternalMcp:
    """The agents' MCP endpoint and server listing, on the internal hosts."""

    def __init__(self, config: Config, service: FrontDoorService, identities: AgentIdentities) -> None:
        self._config = config
        self.service = service
        self.identities = identities
        self.configured = bool(config.oidc_issuer)
        self.verifier = AgentTokenVerifier(
            issuer=config.oidc_issuer, audience=config.client_id, callers=config.agent_callers
        )
        if not self.configured:
            logger.error("Internal endpoint not served: OIDC_ISSUER is missing")
            return
        self.server: FastMCP = FastMCP("nannos-tool-gateway", auth=self.verifier, middleware=[_AgentMiddleware(self)])
        self._endpoint = self.server.http_app(
            path=INTERNAL_MCP_PATH,
            transport="streamable-http",
            stateless_http=True,
            json_response=False,
            middleware=[AsgiMiddleware(_RefuseBrowsers)],
            # In-cluster callers use whatever name reaches the Service; browsers are refused above.
            host_origin_protection=False,
        )

    @property
    def routes(self) -> list[Route]:
        if not self.configured:
            return []
        return [
            Route(INTERNAL_MCP_PATH, endpoint=self._endpoint),
            Route(INTERNAL_SERVERS_PATH, endpoint=self.servers_endpoint, methods=["GET"]),
        ]

    def lifespan(self) -> AbstractAsyncContextManager[None]:
        if not self.configured:
            return contextlib.nullcontext()
        return self._lifespan()

    @contextlib.asynccontextmanager
    async def _lifespan(self) -> AsyncIterator[None]:
        async with self._endpoint.lifespan(self._endpoint):
            yield

    async def caller(self, token: AccessToken | None, request: Request | None) -> Caller | IdentityRefusal:
        """The verified token's caller, or why Nannos cannot serve this user (see :func:`_refused`)."""
        if token is None or not token.subject:  # not reached: the verifier requires both
            return IdentityRefusal("The access token must name a person.", _USER_REFUSED)
        try:
            identity = await self.identities.identity(token.token, token.subject)
        except IdentityRefusal as e:
            logger.info("Internal endpoint: user via %s cannot be served (%s)", token.client_id, e.code or "refused")
            return e
        return Caller(
            identity=identity,
            oauth_client_id=token.client_id,
            conversation=_correlation(request),
            channel=CHANNEL_AGENT,
            entitlement=_entitlement(request),
        )

    async def refuse(self, message: str, token: AccessToken | None, name: str, arguments: dict[str, Any]) -> ToolResult:
        request = _http_request()
        await self.service.record(
            ToolCallRecord(
                channel=CHANNEL_AGENT,
                outcome="refused_identity",
                client=token.client_id if token is not None else None,
                conversation=_correlation(request),
                server=_server_param(request),
                tool=name,
                arg_keys=sorted(str(k) for k in arguments),
            )
        )
        return ToolResult(content=[mcp_types.TextContent(type="text", text=message)], is_error=True)

    async def servers_endpoint(self, request: Request) -> JSONResponse:
        """``GET /internal/v1/servers``: the servers of the user's listing (gateway tools only)."""
        if request.headers.get("origin"):
            return JSONResponse({"code": "forbidden", "message": "Not served to browsers."}, status_code=403)
        header = request.headers.get("authorization", "")
        bearer = header[7:].strip() if header.lower().startswith("bearer ") else ""
        token = await self.verifier.verify_token(bearer) if bearer else None
        if token is None:
            return JSONResponse(
                {"code": "invalid_token", "message": "A user's token for this service is required."},
                status_code=401,
                headers={**_NO_STORE, "WWW-Authenticate": 'Bearer error="invalid_token"'},
            )
        caller = await self.caller(token, request)
        if isinstance(caller, IdentityRefusal):
            if _refused(caller):
                return JSONResponse({"servers": []}, headers=_NO_STORE)
            # Not reached right now (the console or the identity provider): a failure the agent
            # records as such, never an empty listing it would cache as complete.
            return JSONResponse(
                {"code": caller.code or "unavailable", "message": caller.message}, status_code=503, headers=_NO_STORE
            )
        tools = await self.service.channel_tools(caller)
        servers = sorted({t.ref.server for t in tools})
        return JSONResponse({"servers": [{"slug": s} for s in servers]}, headers=_NO_STORE)


class _AgentMiddleware(Middleware):
    """``tools/list`` and ``tools/call`` for the agent's user; FastMCP holds no tools of its own."""

    def __init__(self, internal: InternalMcp) -> None:
        self._internal = internal

    async def on_list_tools(
        self,
        context: MiddlewareContext[mcp_types.ListToolsRequest],
        call_next: CallNext[mcp_types.ListToolsRequest, Sequence[Tool]],
    ) -> Sequence[Tool]:
        request = _http_request()
        caller = await self._internal.caller(get_access_token(), request)
        if isinstance(caller, IdentityRefusal):
            if _refused(caller):
                return []
            raise MCPError(mcp_types.INTERNAL_ERROR, caller.message)
        server = _server_param(request)
        tools = await self._internal.service.channel_tools(caller, server)
        logger.info(
            "Agent listing for user %s via %s%s: %d tools",
            caller.user_id,
            caller.oauth_client_id,
            f" (server {server})" if server else "",
            len(tools),
        )
        return [_wire_tool(t) for t in tools]

    async def on_call_tool(
        self,
        context: MiddlewareContext[mcp_types.CallToolRequestParams],
        call_next: CallNext[mcp_types.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        name = context.message.name
        arguments = dict(context.message.arguments or {})
        request = _http_request()
        token = get_access_token()
        caller = await self._internal.caller(token, request)
        if isinstance(caller, IdentityRefusal):
            return await self._internal.refuse(caller.message, token, name, arguments)
        call = self._internal.service.call_tool(caller, name, arguments, server=_server_param(request))
        try:
            result = await with_progress_keepalive(call, fastmcp_ping(context))
        except FrontDoorUnknownTool:
            raise MCPError(mcp_types.INVALID_PARAMS, f"Unknown tool: {name}") from None
        return ToolResult.from_mcp_result(result)


__all__ = [
    "INTERNAL_MCP_PATH",
    "INTERNAL_SERVERS_PATH",
    "AgentIdentities",
    "AgentTokenVerifier",
    "InternalMcp",
]
