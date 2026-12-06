"""The MCP front door's wire: OAuth protected-resource metadata and the MCP endpoint
(ADR-0018 point 9). What a caller sees and may call is ``services/front_door_service.py``.

Why a path of its own (``/mcp/front-door``) rather than the existing ``/mcp``:

* ``/mcp`` serves console tools to Nannos's own services (the orchestrator, agent-runner),
  which call it with the user's token exchanged for this backend's audience (the one Bearer
  rule, ``utils/jwt_validators.validate_console_bearer``) and expect a handshake that needs
  no token. The front door must answer every unauthenticated request
  with a 401 that points at its metadata (that is how an MCP client discovers where to sign
  in), and must accept only tokens minted for it. One endpoint cannot do both without
  breaking today's callers.
* It sits under ``/mcp``, which every deployment already routes to this backend.

Endpoints:

* ``GET /mcp/front-door/.well-known/oauth-protected-resource`` — RFC 9728 metadata; the
  401 challenge points here. Also served at the RFC's own location,
  ``/.well-known/oauth-protected-resource/mcp/front-door``, for clients that probe it
  (a deployment must route that path to this backend for it to be reachable).
* ``POST /mcp/front-door`` — MCP over streamable HTTP, stateless. Every request needs a
  bearer token issued by the identity provider with the front door's audience; the token
  is never forwarded anywhere.
"""

from __future__ import annotations

import contextlib
import json
import logging
from collections.abc import AsyncIterator, Callable
from typing import Any

import mcp.types as mcp_types
from mcp.server.context import ServerRequestContext
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.shared.exceptions import MCPError
from ringier_a2a_sdk.auth import JWTValidationError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.types import Receive, Scope, Send

from ..config import config
from ..dependencies import token_is_service_account
from ..models.user import UserStatus
from ..services.front_door_service import FrontDoorCaller, FrontDoorRefusal, FrontDoorService
from ..utils.jwt_validators import get_jwt_validator, is_access_token
from ..utils.mcp_keepalive import PROGRESS_MESSAGE, log_message, with_progress_keepalive

logger = logging.getLogger(__name__)

#: The front door's path on this backend.
PATH = "/mcp/front-door"
#: Where its metadata is served, next to it (the 401 challenge points here).
METADATA_PATH = f"{PATH}/.well-known/oauth-protected-resource"
#: The RFC 9728 location of the same metadata (path inserted after the well-known prefix).
WELL_KNOWN_METADATA_PATH = f"/.well-known/oauth-protected-resource{PATH}"

_SERVER_NAME = "nannos-front-door"
_STATE_KEY = "front_door_caller"


def metadata_url() -> str:
    return f"{config.front_door_resource_url}/.well-known/oauth-protected-resource"


def protected_resource_metadata() -> dict[str, Any]:
    """RFC 9728 metadata. ``resource`` is exactly what a user enters into the client."""
    return {
        "resource": config.front_door_resource_url,
        "authorization_servers": [config.front_door_authorization_server],
        "scopes_supported": list(config.front_door.scopes),
        "bearer_methods_supported": ["header"],
        "resource_name": "Nannos",
    }


def _challenge(error: str | None, description: str | None = None) -> Response:
    """A 401 that tells an MCP client where to sign in (RFC 9728 §5.1, RFC 6750 §3)."""
    params = [f'resource_metadata="{metadata_url()}"']
    if config.front_door.scopes:
        params.append(f'scope="{" ".join(config.front_door.scopes)}"')
    body: dict[str, str] = {"error": error or "unauthorized"}
    if error:
        params.append(f'error="{error}"')
    if description:
        params.append(f'error_description="{description}"')
        body["error_description"] = description
    return JSONResponse(body, status_code=401, headers={"WWW-Authenticate": "Bearer " + ", ".join(params)})


def _forbidden(description: str) -> Response:
    return JSONResponse({"error": "access_denied", "error_description": description}, status_code=403)


SessionFactory = Callable[[], contextlib.AbstractAsyncContextManager[AsyncSession]]


def _default_session_factory() -> contextlib.AbstractAsyncContextManager[AsyncSession]:
    from ..db import get_async_session_factory

    return get_async_session_factory()()


class _Asgi:
    """An ASGI callable Starlette's ``Route`` mounts as is (a bound method would be wrapped
    as a request handler)."""

    def __init__(self, app: Callable[[Scope, Receive, Send], Any]) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        await self._app(scope, receive, send)


class FrontDoorMcp:
    """The front door's MCP server, its routes, and its per-request authentication."""

    def __init__(self, session_factory: SessionFactory | None = None) -> None:
        self._session_factory = session_factory or _default_session_factory
        # Plain handlers, no tool cache: every user sees different tools, so nothing may be
        # shared between requests.
        self.server: Server = Server(_SERVER_NAME, on_list_tools=self._list_tools, on_call_tool=self._call_tool)

    # ------------------------------------------------------------------------ wiring

    def routes(self) -> list[Route]:
        """Every route of the front door. Register them before the ``/mcp`` mount."""
        endpoint = _Asgi(self.handle)
        return [
            Route(PATH, endpoint=endpoint, methods=["GET", "POST", "DELETE"]),
            Route(f"{PATH}/", endpoint=endpoint, methods=["GET", "POST", "DELETE"]),
            Route(METADATA_PATH, endpoint=_metadata, methods=["GET"]),
            Route(WELL_KNOWN_METADATA_PATH, endpoint=_metadata, methods=["GET"]),
        ]

    def session_manager(self) -> StreamableHTTPSessionManager:
        """A new transport manager; one per application lifespan (its ``run()`` is single-use)."""
        return StreamableHTTPSessionManager(app=self.server, json_response=False, stateless=True)

    @contextlib.asynccontextmanager
    async def _db(self) -> AsyncIterator[AsyncSession]:
        async with self._session_factory() as session:
            yield session

    # -------------------------------------------------------------------- the endpoint

    async def handle(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Authenticate the request, resolve the caller, and hand it to the MCP transport."""
        app = scope["app"]
        if not config.front_door.enabled:
            await JSONResponse({"detail": "Not Found"}, status_code=404)(scope, receive, send)
            return
        response, caller = await self._authenticate(app, Headers(scope=scope))
        if response is not None:
            await response(scope, receive, send)
            return
        scope.setdefault("state", {})[_STATE_KEY] = caller
        manager: StreamableHTTPSessionManager = app.state.front_door_session_manager
        await manager.handle_request(scope, receive, send)

    async def _authenticate(self, app: Any, headers: Headers) -> tuple[Response | None, FrontDoorCaller | None]:
        authorization = headers.get("authorization") or ""
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            return _challenge(None), None
        validator = get_jwt_validator(issuer=config.oidc.issuer, expected_aud=config.front_door_audience)
        try:
            claims = await validator.validate(token.strip())
        except JWTValidationError as e:
            # The reason class only: the message can quote claims.
            logger.info("Front door: token refused (%s)", type(e).__name__)
            return _challenge("invalid_token", "The access token is not valid for this resource."), None
        # As on every console Bearer path: an ID or refresh token never authenticates a call.
        if not is_access_token(claims):
            logger.info("Front door: token refused (not an access token)")
            return _challenge("invalid_token", "The access token is not valid for this resource."), None
        sub, azp = claims.get("sub"), claims.get("azp")
        if not sub or not azp or token_is_service_account(claims):
            return _challenge("invalid_token", "The access token must belong to a person."), None

        service: FrontDoorService = app.state.front_door_service
        async with self._db() as db:
            user = await app.state.user_service.get_user_by_sub(db, sub)
            if user is None:
                # Never onboarded here: the user has no vaulted sign-in either, so nothing
                # could run for them. Not a 401: signing in to the client again cannot help.
                return _forbidden(FrontDoorService._sign_in_message()), None
            if user.status != UserStatus.ACTIVE:
                return _forbidden(f"Your Nannos account is {user.status.value}."), None
            client = await service.resolve_client(db, str(azp))
        if client is None:
            logger.info("Front door: user %s via unassigned client %s", user.id, azp)
        return None, FrontDoorCaller(user=user, oauth_client_id=str(azp), client=client)

    # ------------------------------------------------------------------- MCP handlers

    @staticmethod
    def _context(ctx: ServerRequestContext[Any, Any]) -> tuple[FrontDoorService, FrontDoorCaller]:
        request: Request = ctx.request  # type: ignore[assignment]
        return request.app.state.front_door_service, request.state.front_door_caller

    async def _list_tools(
        self, ctx: ServerRequestContext[Any, Any], params: mcp_types.PaginatedRequestParams | None
    ) -> mcp_types.ListToolsResult:
        service, caller = self._context(ctx)
        async with self._db() as db:
            try:
                tools = await service.list_tools(db, caller)
            except FrontDoorRefusal as e:
                raise MCPError(mcp_types.INVALID_REQUEST, e.message) from None
        return mcp_types.ListToolsResult(tools=[t.as_mcp() for t in tools])

    async def _call_tool(
        self, ctx: ServerRequestContext[Any, Any], params: mcp_types.CallToolRequestParams
    ) -> mcp_types.CallToolResult:
        service, caller = self._context(ctx)
        arguments = params.arguments or {}
        async with self._db() as db:
            return await with_progress_keepalive(service.call_tool(db, caller, params.name, arguments), _ping(ctx))


def _ping(ctx: ServerRequestContext[Any, Any]) -> Any:
    """The keepalive of a front-door call: a progress notification (when the client gave a
    token) and a log notification, each allowed to fail on its own (``utils.mcp_keepalive``)."""

    async def ping(fraction: float) -> None:
        try:
            await ctx.session.report_progress(fraction, 1.0, PROGRESS_MESSAGE)
        except Exception:
            logger.debug("MCP keepalive: progress notification failed", exc_info=True)
        await ctx.session.send_log_message("debug", log_message(fraction), related_request_id=ctx.request_id)

    return ping


async def _metadata(request: Request) -> Response:
    if not config.front_door.enabled:
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    return Response(
        json.dumps(protected_resource_metadata()),
        media_type="application/json",
        headers={"Cache-Control": "public, max-age=300", "Access-Control-Allow-Origin": "*"},
    )
