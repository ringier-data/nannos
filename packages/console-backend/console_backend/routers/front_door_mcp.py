"""The MCP front door's wire (ADR-0018 point 9, Contract 6): an MCP server on FastMCP, on a
host of its own. What a caller sees and may call is ``services/front_door_service.py``.

**Where.** ``FRONT_DOOR_RESOURCE_URL`` (``https://mcp.<env domain>/mcp``) names the front
door's host and path. :class:`FrontDoorMcp` answers ONLY requests for that host, and on it
only three exact paths; app.py puts it in front of every other route with a Starlette
``Host`` route, so the console's own ``/mcp`` (``routers.console_mcp``) and API are never
reachable through the front door's host, and the front door never through the console's.

* ``POST <path>`` (``/mcp``): MCP over streamable HTTP, stateless. No redirect to
  ``<path>/`` (a client posts to the exact URL); ``GET`` is 405 (no server-initiated stream
  without sessions).
* ``GET /.well-known/oauth-protected-resource<path>``: RFC 9728 metadata, the location the
  401 challenge points at. Also at ``/.well-known/oauth-protected-resource`` for clients that
  probe the host's root. Fetchable cross-origin (CORS), unlike the endpoint.
* ``POST <path>/code`` (``/mcp/code``) and its metadata at
  ``/.well-known/oauth-protected-resource<path>/code``: code mode (Amendment 9,
  ``services/front_door_code.py``): ``search`` and ``execute`` instead of the user's full
  listing, which is too large for some clients (ChatGPT). Same token, audience and scope.
* Anything else on the host: 404.

**Auth** is FastMCP's resource-server auth (``RemoteAuthProvider``): the metadata, the 401
challenge (``WWW-Authenticate`` with ``resource_metadata`` and ``scope``; no body when no
token was sent, ``error="invalid_token"`` when one was refused) and bearer verification
through :class:`FrontDoorTokenVerifier`, which applies the backend's one JWT validator with
the front door's audience and the same issuer the metadata announces, and refuses ID tokens
and tokens without ``sub``/``azp``. A client's service-account token is valid but not a
person's: 403 ``insufficient_scope`` (:class:`_RefuseServiceAccounts`). The token is never
forwarded anywhere.

**Which clients** get in is the identity provider's decision: a client that holds a token
with the front door's audience (its clients, their scopes, the user's consent) is served. The
front door keeps no list of its own.

**Who the person is to Nannos** (onboarded, active) is decided in the MCP layer, not with an
HTTP status: a caller Nannos cannot serve lists no tools, and a call answers a tool error
saying why (sign in to the console once, account suspended). An HTTP 403 would read as "step up your scopes" to an MCP client, and signing in
to the chat client again cannot fix any of these.

**Origin.** A request to the endpoint carrying an ``Origin`` other than the front door's own
is refused (403, FastMCP's host/origin guard); a request without one (a chat product's
servers) passes.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import AbstractAsyncContextManager
from typing import Any
from urllib.parse import urlsplit

import mcp.types as mcp_types
from fastmcp import FastMCP
from fastmcp.server.auth import AccessToken, RemoteAuthProvider, TokenVerifier
from fastmcp.server.dependencies import get_access_token
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools import Tool, ToolResult
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.routes import build_resource_metadata_url
from mcp.shared.exceptions import MCPError
from pydantic import AnyHttpUrl
from ringier_a2a_sdk.auth import JWTValidationError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.middleware import Middleware as AsgiMiddleware
from starlette.responses import JSONResponse
from starlette.routing import Route, Router
from starlette.types import ASGIApp, Receive, Scope, Send

from ..config import config
from ..dependencies import token_is_service_account
from ..models.user import UserStatus
from ..services.front_door_code import EXECUTE, SEARCH, CodeModeService
from ..services.front_door_code import INSTRUCTIONS as CODE_MODE_INSTRUCTIONS
from ..services.front_door_service import (
    FrontDoorCaller,
    FrontDoorRefusal,
    FrontDoorService,
    FrontDoorUnknownTool,
    ListedTool,
    client_correlation,
)
from ..utils.jwt_validators import get_jwt_validator, is_access_token
from ..utils.mcp_keepalive import fastmcp_ping, with_progress_keepalive

logger = logging.getLogger(__name__)

#: RFC 9728's well-known prefix; the resource's path is appended to it.
WELL_KNOWN_PROTECTED_RESOURCE = "/.well-known/oauth-protected-resource"

_SERVER_NAME = "nannos-front-door"

SessionFactory = Callable[[], AbstractAsyncContextManager[AsyncSession]]


def _default_session_factory() -> AbstractAsyncContextManager[AsyncSession]:
    from ..db import get_async_session_factory

    return get_async_session_factory()()


def announced_scopes() -> list[str]:
    """``FRONT_DOOR_SCOPES`` as the metadata and the challenge name them: never
    ``offline_access``, which a client adds itself when the identity provider offers it."""
    return [s for s in config.front_door.scopes if s != "offline_access"]


class FrontDoorTokenVerifier(TokenVerifier):
    """A front-door bearer: an access token from the identity provider (``issuer``, the same
    the metadata announces) whose audience is exactly the front door's, naming a subject and a
    client.

    Anything else is ``None`` (FastMCP answers 401 ``invalid_token``). A service account's
    token passes here and is refused with 403 after authentication (:class:`_RefuseServiceAccounts`).
    """

    def __init__(self, *, issuer: str, audience: str) -> None:
        super().__init__()
        self._issuer = issuer
        self._audience = audience

    async def verify_token(self, token: str) -> AccessToken | None:
        validator = get_jwt_validator(issuer=self._issuer, expected_aud=self._audience)
        try:
            claims = await validator.validate(token.strip())
        except JWTValidationError as e:
            # The reason class only: the message can quote claims.
            logger.info("Front door: token refused (%s)", type(e).__name__)
            return None
        # As on every console Bearer path: an ID or refresh token never authenticates a call.
        if not is_access_token(claims):
            logger.info("Front door: token refused (not an access token)")
            return None
        # The audience must be exactly this front door's. A token naming further audiences (for
        # example another deployment's front door, when one realm serves several and a client may
        # request several front-door scopes at once) would be valid in each of them.
        aud = claims.get("aud")
        if (aud if isinstance(aud, list) else [aud]) != [self._audience]:
            logger.info("Front door: token refused (audience is not exactly the front door's)")
            return None
        sub, azp = claims.get("sub"), claims.get("azp")
        if not sub or not azp:
            logger.info("Front door: token refused (no sub or azp)")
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


class _RefuseServiceAccounts:
    """403 for a valid token that belongs to a client's service account, not a person (RFC
    6750 ``insufficient_scope``: the token lacks a person's privilege). Runs after FastMCP's
    authentication, as an HTTP middleware of the endpoint's app."""

    def __init__(self, app: ASGIApp, resource_metadata_url: str) -> None:
        self.app = app
        self._metadata_url = resource_metadata_url

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        user = scope.get("user") if scope["type"] == "http" else None
        if isinstance(user, AuthenticatedUser) and token_is_service_account(user.access_token.claims or {}):
            description = "The access token must belong to a person."
            logger.info("Front door: service-account token of client %s refused", user.access_token.client_id)
            challenge = (
                f'Bearer error="insufficient_scope", error_description="{description}", '
                f'resource_metadata="{self._metadata_url}"'
            )
            response = JSONResponse(
                {"error": "insufficient_scope", "error_description": description},
                status_code=403,
                headers={"WWW-Authenticate": challenge},
            )
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


class FrontDoorMcp:
    """The front door's FastMCP server, its host and paths, and its per-request caller.

    ``state`` holds the services (``front_door_service``, ``user_service``): the
    application's ``app.state``. Config is read once, here.
    """

    def __init__(self, state: Any, session_factory: SessionFactory | None = None) -> None:
        self._state = state
        self._session_factory = session_factory or _default_session_factory
        resource = urlsplit(config.front_door_resource_url)
        #: The front door's host (no port): the only host it answers, and nothing else does.
        self.host: str = (resource.hostname or "").lower()
        #: The origin a browser-borne request to the endpoint must carry, if it carries one.
        self.origin = f"{resource.scheme}://{resource.netloc}"
        #: The endpoint's exact path.
        self.path: str = resource.path or "/"
        issuer = config.front_door_authorization_server
        #: Without an issuer nothing could be verified: the host then answers 404 only.
        self.configured = bool(issuer and self.host)
        if not self.configured:
            logger.error("MCP front door not served: OIDC_ISSUER or FRONT_DOOR_RESOURCE_URL is missing")
            return
        #: Code mode's exact path (Amendment 9).
        self.code_path: str = self.path.rstrip("/") + "/code"
        self.auth, self.server, self._endpoint = self._build(self.path, _FrontDoorMiddleware(self))
        self.code_auth, self.code_server, self._code_endpoint = self._build(
            self.code_path, _CodeModeMiddleware(self), instructions=CODE_MODE_INSTRUCTIONS
        )
        self._code_mode: CodeModeService | None = None
        self._router = Router(routes=self._routes(), redirect_slashes=False)

    # ------------------------------------------------------------------------ wiring

    def _build(
        self, path: str, middleware: Middleware, *, instructions: str | None = None
    ) -> tuple[RemoteAuthProvider, FastMCP, Any]:
        """One endpoint: its resource-server auth (a provider per path: it keeps the path its
        metadata names), its FastMCP server and its ASGI app."""
        issuer = config.front_door_authorization_server
        auth = RemoteAuthProvider(
            token_verifier=FrontDoorTokenVerifier(issuer=issuer, audience=config.front_door_audience),
            authorization_servers=[AnyHttpUrl(issuer)],
            base_url=self.origin,
            scopes_supported=announced_scopes(),
            # Asked for in the challenge, not required in the token: the audience is the gate.
            challenge_scopes=announced_scopes(),
            required_scopes=[],
            resource_name="Nannos",
        )
        ttl = config.front_door.listing_ttl_seconds
        server: FastMCP = FastMCP(
            _SERVER_NAME,
            instructions=instructions,
            auth=auth,
            middleware=[middleware],
            # tools/list differs per user: a client may cache it for as long as the service
            # reuses it, never share it (2026-07-28 caching: ttlMs, cacheScope "private").
            cache_ttl=ttl if ttl > 0 else None,
            cache_scope="private" if ttl > 0 else None,
        )
        metadata_url = str(build_resource_metadata_url(AnyHttpUrl(f"{self.origin}{path}")))
        endpoint = server.http_app(
            path=path,
            transport="streamable-http",
            stateless_http=True,
            json_response=False,
            middleware=[AsgiMiddleware(_RefuseServiceAccounts, resource_metadata_url=metadata_url)],
            host_origin_protection=True,
            allowed_hosts=[self.host],
            allowed_origins=[self.origin],
        )
        return auth, server, endpoint

    def _routes(self) -> list[Route]:
        """Each endpoint and its metadata, each at its exact path."""
        routes = [Route(self.path, endpoint=self._endpoint), Route(self.code_path, endpoint=self._code_endpoint)]
        routes.extend(self.code_auth.get_well_known_routes(mcp_path=self.code_path))
        well_known = self.auth.get_well_known_routes(mcp_path=self.path)
        routes.extend(well_known)
        if well_known and well_known[0].path != WELL_KNOWN_PROTECTED_RESOURCE:
            routes.append(
                Route(WELL_KNOWN_PROTECTED_RESOURCE, endpoint=well_known[0].endpoint, methods=["GET", "OPTIONS"])
            )
        return routes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """The front door's host: its paths, else 404 (also every path while it is off)."""
        if not config.front_door.enabled or not self.configured:
            if scope["type"] == "http":
                await JSONResponse({"detail": "Not Found"}, status_code=404)(scope, receive, send)
            return
        await self._router(scope, receive, send)

    def lifespan(self) -> AbstractAsyncContextManager[None]:
        """The transports' lifespans, for the application's own lifespan to enter (each builds
        a fresh session manager each time, so it is re-entrant across lifespans)."""
        if not self.configured:
            return contextlib.nullcontext()
        return self._lifespans()

    @contextlib.asynccontextmanager
    async def _lifespans(self) -> AsyncIterator[None]:
        async with contextlib.AsyncExitStack() as stack:
            await stack.enter_async_context(self._endpoint.lifespan(self._endpoint))
            await stack.enter_async_context(self._code_endpoint.lifespan(self._code_endpoint))
            yield

    @contextlib.asynccontextmanager
    async def _db(self) -> AsyncIterator[AsyncSession]:
        async with self._session_factory() as session:
            yield session

    # --------------------------------------------------------------- who is calling

    @property
    def service(self) -> FrontDoorService:
        return self._state.front_door_service

    @property
    def code_mode(self) -> CodeModeService:
        if self._code_mode is None:
            self._code_mode = CodeModeService(self.service, self._db)
        return self._code_mode

    async def caller(self, context: Any = None) -> FrontDoorCaller | str:
        """The authenticated request's caller, or why Nannos cannot serve this person.
        ``context`` (the middleware's) supplies the client's conversation and request ids."""
        token = get_access_token()
        claims = (token.claims if token is not None else None) or {}
        sub, azp = claims.get("sub"), claims.get("azp")
        if not sub or not azp:  # not reached: the verifier requires both
            return "The access token must name a person and a client."
        async with self._db() as db:
            user = await self._state.user_service.get_user_by_sub(db, sub)
            if user is None:
                # Never onboarded here: the user has no vaulted sign-in either, so nothing
                # could run for them.
                logger.info("Front door: token of an unknown user via client %s", azp)
                return FrontDoorService._sign_in_message()
            if user.status != UserStatus.ACTIVE:
                logger.info("Front door: user %s is %s", user.id, user.status.value)
                return f"Your Nannos account is {user.status.value}."
        request = getattr(getattr(context, "fastmcp_context", None), "request_context", None)
        conversation, client_request = client_correlation(request.meta if request is not None else None)
        return FrontDoorCaller(
            user=user, oauth_client_id=str(azp), conversation=conversation, client_request=client_request
        )


def _as_tool(listed: ListedTool) -> Tool:
    """A listed tool as FastMCP lists it (it is answered by :class:`_FrontDoorMiddleware`,
    never run by FastMCP)."""
    return _wire_tool(listed.as_mcp())


def _wire_tool(wire: mcp_types.Tool) -> Tool:
    """An MCP tool as FastMCP lists it, answered by a middleware, never run by FastMCP."""
    return Tool(
        name=wire.name,
        title=wire.title,
        description=wire.description,
        parameters=dict(wire.input_schema),
        output_schema=dict(wire.output_schema) if wire.output_schema else None,
        annotations=wire.annotations,
    )


class _FrontDoorMiddleware(Middleware):
    """``tools/list`` and ``tools/call`` for the request's caller; FastMCP holds no tools of
    its own. The listing is the service's (per user, cached for
    ``FRONT_DOOR_LISTING_TTL_SECONDS``); FastMCP's input-schema cache, refreshed from every
    listing, serves ``Mcp-Param`` header validation, so a call never re-lists."""

    def __init__(self, door: FrontDoorMcp) -> None:
        self._door = door

    async def on_list_tools(
        self,
        context: MiddlewareContext[mcp_types.ListToolsRequest],
        call_next: CallNext[mcp_types.ListToolsRequest, Sequence[Tool]],
    ) -> Sequence[Tool]:
        caller = await self._door.caller(context)
        if isinstance(caller, str):
            return []
        async with self._door._db() as db:
            try:
                listed = await self._door.service.list_tools(db, caller)
            except FrontDoorRefusal:
                # Nothing can run for this user (e.g. no vaulted sign-in): no tools; a call
                # says why.
                logger.info("Front door: user %s cannot be served; empty listing", caller.user.id)
                return []
        console = sum(1 for t in listed if t.console)
        logger.info(
            "Front door listing for user %s via client %s: %d tools (%d console)",
            caller.user.id,
            caller.oauth_client_id,
            len(listed),
            console,
        )
        return [_as_tool(t) for t in listed]

    async def on_call_tool(
        self,
        context: MiddlewareContext[mcp_types.CallToolRequestParams],
        call_next: CallNext[mcp_types.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        name = context.message.name
        arguments = dict(context.message.arguments or {})
        caller = await self._door.caller(context)
        if isinstance(caller, str):
            return ToolResult(content=[mcp_types.TextContent(type="text", text=caller)], is_error=True)
        async with self._door._db() as db:
            try:
                result = await with_progress_keepalive(
                    self._door.service.call_tool(db, caller, name, arguments), fastmcp_ping(context)
                )
            except FrontDoorUnknownTool:
                raise MCPError(mcp_types.INVALID_PARAMS, f"Unknown tool: {name}") from None
        return ToolResult.from_mcp_result(result)


class _CodeModeMiddleware(Middleware):
    """Code mode (Amendment 9): ``tools/list`` is the two code-mode tools, and ``tools/call``
    runs them for the request's caller (``services/front_door_code.py``)."""

    def __init__(self, door: FrontDoorMcp) -> None:
        self._door = door

    async def on_list_tools(
        self,
        context: MiddlewareContext[mcp_types.ListToolsRequest],
        call_next: CallNext[mcp_types.ListToolsRequest, Sequence[Tool]],
    ) -> Sequence[Tool]:
        caller = await self._door.caller(context)
        if isinstance(caller, str):
            return []
        async with self._door._db() as db:
            try:
                tools = await self._door.code_mode.tools(db, caller)
            except FrontDoorRefusal:
                logger.info("Front door: user %s cannot be served; empty code-mode listing", caller.user.id)
                return []
        logger.info("Front door code-mode listing for user %s via client %s", caller.user.id, caller.oauth_client_id)
        return [_wire_tool(t) for t in tools]

    async def on_call_tool(
        self,
        context: MiddlewareContext[mcp_types.CallToolRequestParams],
        call_next: CallNext[mcp_types.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        name = context.message.name
        arguments = dict(context.message.arguments or {})
        caller = await self._door.caller(context)
        if isinstance(caller, str):
            return ToolResult(content=[mcp_types.TextContent(type="text", text=caller)], is_error=True)
        code = self._door.code_mode
        async with self._door._db() as db:
            try:
                if name == SEARCH:
                    run = code.search(db, caller, str(arguments.get("query") or ""), arguments.get("limit"))
                elif name == EXECUTE:
                    run = code.execute(db, caller, arguments.get("code"))
                else:
                    raise MCPError(mcp_types.INVALID_PARAMS, f"Unknown tool: {name}")
                result = await with_progress_keepalive(run, fastmcp_ping(context))
            except FrontDoorRefusal as e:
                return ToolResult(content=[mcp_types.TextContent(type="text", text=e.message)], is_error=True)
        return ToolResult.from_mcp_result(result)
