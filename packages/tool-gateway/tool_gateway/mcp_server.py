"""The MCP front door's wire (ADR-0018 point 9, Contract 6): an MCP server on FastMCP, on a
host of its own. What a caller sees and may call is :mod:`tool_gateway.service`.

**Where.** ``FRONT_DOOR_RESOURCE_URL`` (``https://mcp.<env domain>/mcp``) names the front
door's host and path; the app routes that host here (:mod:`tool_gateway.app`), and on it:

* ``POST <path>`` (``/mcp``): MCP over streamable HTTP, stateless. No redirect to
  ``<path>/``; ``GET`` is 405.
* ``GET /.well-known/oauth-protected-resource<path>``: RFC 9728 metadata, the location the
  401 challenge points at; also at ``/.well-known/oauth-protected-resource``. CORS-readable.
* ``POST <path>/code`` and ``/.well-known/oauth-protected-resource<path>/code``: code mode
  (Amendment 9, :mod:`tool_gateway.code_mode`). Same token, audience and scope.
* ``POST <path>/sets/<slug>`` and ``/.well-known/oauth-protected-resource<path>/sets/<slug>``:
  a tool set (Amendment 12, :mod:`tool_gateway.tool_sets`): the user's tools narrowed to the
  set's. ``<path>/sets/<slug>/code`` is the same set in code mode. The two choices are
  independent: which tools (all of the user's, or a set's) and how they are presented (each
  tool, or ``search`` + ``execute``). Same token, audience and scope; ``resource`` is the set's own URL. Every slug is
  served alike (metadata, challenge): whether the set exists for the user is only known once
  they are, and then a set that does not lists nothing.
* ``GET /health``; anything else on the host: 404.

**Auth** is FastMCP's resource-server auth (``RemoteAuthProvider``): the metadata, the 401
challenge (no body when no token was sent, ``error="invalid_token"`` when one was refused) and
bearer verification (:class:`~tool_gateway.identity.FrontDoorTokenVerifier`). A client's
service-account token is valid but not a person's: 403 ``insufficient_scope``. The token is
never forwarded: it is traded at console-backend for the user's own ``tool-gateway`` token.

**Who the person is to Nannos** (known, active, signed in to the console once) is decided by
the trade, in the MCP layer: a caller Nannos cannot serve lists no tools, and a call answers a
tool error saying why. An HTTP 403 would read as "step up your scopes" to an MCP client.

**Origin.** A request carrying an ``Origin`` other than the front door's own is refused (403,
FastMCP's host/origin guard); a request without one (a chat product's servers) passes.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import AsyncIterator, Sequence
from contextlib import AbstractAsyncContextManager
from typing import Any

import mcp.types as mcp_types
from fastmcp import FastMCP
from fastmcp.server.auth import RemoteAuthProvider
from fastmcp.server.dependencies import get_access_token, get_http_request
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools import Tool, ToolResult
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.routes import build_resource_metadata_url
from mcp.shared.exceptions import MCPError
from pydantic import AnyHttpUrl
from starlette.middleware import Middleware as AsgiMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route, Router
from starlette.types import ASGIApp, Receive, Scope, Send

from .code_mode import EXECUTE, SEARCH, CodeModeService
from .code_mode import INSTRUCTIONS as CODE_MODE_INSTRUCTIONS
from .config import CHANNEL_FRONT_DOOR, Config
from .identity import FrontDoorTokenVerifier, FrontDoorTrade, IdentityRefusal, is_service_account
from .keepalive import fastmcp_ping, with_progress_keepalive
from .service import Caller, FrontDoorService, FrontDoorUnknownTool, ListedTool, client_correlation
from .tool_calls import ToolCallRecord
from .tool_sets import ToolSet, ToolSets, ToolSetsUnavailable, is_slug

logger = logging.getLogger(__name__)

#: RFC 9728's well-known prefix; the resource's path is appended to it.
WELL_KNOWN_PROTECTED_RESOURCE = "/.well-known/oauth-protected-resource"

_SERVER_NAME = "nannos-front-door"
#: The ASGI scope key the tool set of a ``<path>/sets/<slug>`` request is carried under.
TOOL_SET_SCOPE_KEY = "nannos.tool_set"
_NO_SUCH_SET = (
    "This tool set does not exist or is not assigned to you. Ask a Nannos administrator to assign it to "
    "one of your groups."
)
_SET_UNAVAILABLE = "Nannos could not check this tool set right now; try again shortly."


class _RefuseServiceAccounts:
    """403 for a valid token of a client's service account, not a person (RFC 6750
    ``insufficient_scope``). Runs after FastMCP's authentication."""

    def __init__(self, app: ASGIApp, resource_metadata_url: str) -> None:
        self.app = app
        self._metadata_url = resource_metadata_url

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        user = scope.get("user") if scope["type"] == "http" else None
        if isinstance(user, AuthenticatedUser) and is_service_account(user.access_token.claims or {}):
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


class _ToolSetEndpoint:
    """``<path>/sets/<slug>`` and ``<path>/sets/<slug>/code``: one MCP endpoint per presentation
    for every tool set. The request is handed to the endpoint built for the slug-less path
    (``<path>/sets``, ``<path>/sets/code``) with the slug in its scope, and a challenge it
    answers names the set's own metadata (RFC 9728: ``resource`` is the URL the client uses)."""

    def __init__(self, app: ASGIApp, *, path: str, metadata_url: str, own_metadata_url: str) -> None:
        """``path``: the inner endpoint's; ``metadata_url``: as its challenge spells it;
        ``own_metadata_url``: the set's, with ``{slug}`` where the slug goes."""
        self._app = app
        self._path = path
        self._metadata = f'resource_metadata="{metadata_url}"'.encode()
        self._own_metadata = f'resource_metadata="{own_metadata_url}"'

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        slug = str((scope.get("path_params") or {}).get("slug") or "")
        if scope["type"] != "http" or not is_slug(slug):
            await Response(status_code=404)(scope, receive, send)
            return
        inner = dict(scope)
        inner["path"] = self._path
        inner["raw_path"] = self._path.encode()
        inner[TOOL_SET_SCOPE_KEY] = slug
        own_metadata = self._own_metadata.format(slug=slug).encode()

        async def send_with_own_metadata(message: Any) -> None:
            if message["type"] == "http.response.start":
                message = {
                    **message,
                    "headers": [
                        (k, v.replace(self._metadata, own_metadata) if k.lower() == b"www-authenticate" else v)
                        for k, v in message.get("headers", [])
                    ],
                }
            await send(message)

        await self._app(inner, receive, send_with_own_metadata)


class FrontDoorMcp:
    """The front door's FastMCP servers (``/mcp``, ``/mcp/code`` and ``/mcp/sets/<slug>``),
    their paths and the per-request caller."""

    def __init__(
        self, config: Config, service: FrontDoorService, trade: FrontDoorTrade, tool_sets: ToolSets | None = None
    ) -> None:
        self._config = config
        self.service = service
        self.trade = trade
        self.tool_sets = tool_sets
        self.code_mode = CodeModeService(service)
        self.host = config.front_door_host
        self.origin = config.front_door_origin
        self.path = config.front_door_path
        self.code_path = self.path.rstrip("/") + "/code"
        self.sets_path = self.path.rstrip("/") + "/sets"
        #: The inner path of a set's code mode (``<path>/sets/<slug>/code`` outside).
        self.sets_code_path = self.sets_path + "/code"
        self._sets_endpoint: Any = None
        self._sets_code_endpoint: Any = None
        self.configured = bool(config.oidc_issuer and self.host)
        if not self.configured:
            logger.error("MCP front door not served: OIDC_ISSUER or FRONT_DOOR_RESOURCE_URL is missing")
            self._router = Router(routes=[], redirect_slashes=False)
            return
        self.auth, self.server, self._endpoint = self._build(self.path, _FrontDoorMiddleware(self))
        self.code_auth, self.code_server, self._code_endpoint = self._build(
            self.code_path, _CodeModeMiddleware(self), instructions=CODE_MODE_INSTRUCTIONS
        )
        if tool_sets is not None:
            self.sets_auth, self.sets_server, self._sets_endpoint = self._build(
                self.sets_path, _ToolSetMiddleware(self)
            )
            _, self.sets_code_server, self._sets_code_endpoint = self._build(
                self.sets_code_path, _ToolSetCodeModeMiddleware(self), instructions=CODE_MODE_INSTRUCTIONS
            )
        self._router = Router(routes=self._routes(), redirect_slashes=False)

    def _build(
        self, path: str, middleware: Middleware, *, instructions: str | None = None
    ) -> tuple[RemoteAuthProvider, FastMCP, Any]:
        issuer = self._config.oidc_issuer
        scopes = self._config.announced_scopes
        auth = RemoteAuthProvider(
            token_verifier=FrontDoorTokenVerifier(issuer=issuer, audience=self._config.front_door_audience),
            authorization_servers=[AnyHttpUrl(issuer)],
            base_url=self.origin,
            scopes_supported=scopes,
            # Asked for in the challenge, not required in the token: the audience is the gate.
            challenge_scopes=scopes,
            required_scopes=[],
            resource_name="Nannos",
        )
        ttl = self._config.listing_ttl_seconds
        server: FastMCP = FastMCP(
            _SERVER_NAME,
            instructions=instructions,
            auth=auth,
            middleware=[middleware],
            # tools/list differs per user: a client may cache it, never share it.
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
        routes = [Route(self.path, endpoint=self._endpoint), Route(self.code_path, endpoint=self._code_endpoint)]
        routes.extend(self.code_auth.get_well_known_routes(mcp_path=self.code_path))
        well_known = self.auth.get_well_known_routes(mcp_path=self.path)
        routes.extend(well_known)
        if well_known and well_known[0].path != WELL_KNOWN_PROTECTED_RESOURCE:
            routes.append(
                Route(WELL_KNOWN_PROTECTED_RESOURCE, endpoint=well_known[0].endpoint, methods=["GET", "OPTIONS"])
            )
        if self._sets_endpoint is not None:
            metadata_path = WELL_KNOWN_PROTECTED_RESOURCE + self.sets_path
            # Per presentation: (suffix after the slug, the inner endpoint and its path).
            for suffix, endpoint, inner_path in (
                ("", self._sets_endpoint, self.sets_path),
                ("/code", self._sets_code_endpoint, self.sets_code_path),
            ):
                routes.append(
                    Route(
                        self.sets_path + "/{slug}" + suffix,
                        endpoint=_ToolSetEndpoint(
                            endpoint,
                            path=inner_path,
                            # As the challenge spells it (the same normalization), so the rewrite finds it.
                            metadata_url=str(build_resource_metadata_url(AnyHttpUrl(f"{self.origin}{inner_path}"))),
                            own_metadata_url=f"{self.origin}{metadata_path}/{{slug}}{suffix}",
                        ),
                    )
                )
                routes.append(
                    Route(
                        metadata_path + "/{slug}" + suffix,
                        endpoint=self._set_metadata(suffix),
                        methods=["GET", "OPTIONS"],
                    )
                )
        return routes

    def _set_metadata(self, suffix: str) -> Any:
        """RFC 9728 metadata of one tool set's endpoint (``suffix``: ``""`` or ``"/code"``): the
        front door's own, with that URL as ``resource``. Served for every slug (see the module's
        note), CORS-readable."""

        async def metadata(request: Request) -> Response:
            slug = request.path_params["slug"]
            if not is_slug(slug):
                return Response(status_code=404)
            cors = {
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "GET, OPTIONS",
                "Access-Control-Allow-Headers": "*",
            }
            if request.method == "OPTIONS":
                return Response(status_code=204, headers=cors)
            return JSONResponse(
                {
                    "resource": f"{self.origin}{self.sets_path}/{slug}{suffix}",
                    "authorization_servers": [self._config.oidc_issuer],
                    "scopes_supported": self._config.announced_scopes,
                    "bearer_methods_supported": ["header"],
                    "resource_name": "Nannos",
                },
                headers={**cors, "Cache-Control": "public, max-age=3600"},
            )

        return metadata

    @property
    def routes(self) -> list[Any]:
        return list(self._router.routes)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        await self._router(scope, receive, send)

    def lifespan(self) -> AbstractAsyncContextManager[None]:
        if not self.configured:
            return contextlib.nullcontext()
        return self._lifespans()

    @contextlib.asynccontextmanager
    async def _lifespans(self) -> AsyncIterator[None]:
        async with contextlib.AsyncExitStack() as stack:
            await stack.enter_async_context(self._endpoint.lifespan(self._endpoint))
            await stack.enter_async_context(self._code_endpoint.lifespan(self._code_endpoint))
            for endpoint in (self._sets_endpoint, self._sets_code_endpoint):
                if endpoint is not None:
                    await stack.enter_async_context(endpoint.lifespan(endpoint))
            yield

    async def caller(self, context: Any = None) -> Caller | str:
        """The authenticated request's caller, or why Nannos cannot serve this person.
        ``context`` (the middleware's) supplies the client's conversation and request ids."""
        token = get_access_token()
        claims = (token.claims if token is not None else None) or {}
        azp = claims.get("azp")
        if token is None or not claims.get("sub") or not azp:  # not reached: the verifier requires both
            return "The access token must name a person and a client."
        try:
            identity = await self.trade.identity(token.token)
        except IdentityRefusal as e:
            logger.info("Front door: caller via client %s cannot be served (%s)", azp, e.code or "refused")
            return e.message
        request = getattr(getattr(context, "fastmcp_context", None), "request_context", None)
        conversation, client_request = client_correlation(request.meta if request is not None else None)
        return Caller(
            identity=identity, oauth_client_id=str(azp), conversation=conversation, client_request=client_request
        )

    async def refuse(
        self, message: str, name: str, arguments: dict[str, Any], context: Any, *, server: str | None = None
    ) -> ToolResult:
        """A call by a caller Nannos cannot serve: a tool error saying why, and its row in the
        log (no user id: the trade did not name one)."""
        token = get_access_token()
        claims = (token.claims if token is not None else None) or {}
        request = getattr(getattr(context, "fastmcp_context", None), "request_context", None)
        conversation, client_request = client_correlation(request.meta if request is not None else None)
        await self.service.record(
            ToolCallRecord(
                channel=CHANNEL_FRONT_DOOR,
                outcome="refused_identity",
                client=str(claims.get("azp") or "") or None,
                conversation=conversation,
                client_request=client_request,
                server=server,
                tool=name,
                arg_keys=sorted(str(k) for k in arguments),
                # The set the request came through, if any: it needs no caller.
                tool_set=_requested_tool_set() or None,
            )
        )
        return _refused(message)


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


def _as_tool(listed: ListedTool) -> Tool:
    return _wire_tool(listed.as_mcp())


def _refused(message: str) -> ToolResult:
    return ToolResult(content=[mcp_types.TextContent(type="text", text=message)], is_error=True)


class _FrontDoorMiddleware(Middleware):
    """``tools/list`` and ``tools/call`` for the request's caller; FastMCP holds no tools of
    its own. FastMCP's input-schema cache, refreshed from every listing, serves ``Mcp-Param``
    header validation, so a call never re-lists."""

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
        listed = await self._door.service.list_tools(caller)
        console = sum(1 for t in listed if t.console)
        logger.info(
            "Front door listing for user %s via client %s: %d tools (%d console)",
            caller.user_id,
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
            return await self._door.refuse(caller, name, arguments, context)
        try:
            result = await with_progress_keepalive(
                self._door.service.call_tool(caller, name, arguments), fastmcp_ping(context)
            )
        except FrontDoorUnknownTool:
            raise MCPError(mcp_types.INVALID_PARAMS, f"Unknown tool: {name}") from None
        return ToolResult.from_mcp_result(result)


class _CodeModeMiddleware(Middleware):
    """Code mode (Amendment 9): ``tools/list`` is the two code-mode tools, and ``tools/call``
    runs them for the request's caller."""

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
        tools = await self._door.code_mode.tools(caller)
        logger.info("Front door code-mode listing for user %s via client %s", caller.user_id, caller.oauth_client_id)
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
            return await self._door.refuse(caller, name, {}, context, server="code")
        code = self._door.code_mode
        if name == SEARCH:
            run = code.search(caller, str(arguments.get("query") or ""), arguments.get("limit"))
        elif name == EXECUTE:
            run = code.execute(caller, arguments.get("code"))
        else:
            raise MCPError(mcp_types.INVALID_PARAMS, f"Unknown tool: {name}")
        result = await with_progress_keepalive(run, fastmcp_ping(context))
        return ToolResult.from_mcp_result(result)


def _requested_tool_set() -> str:
    try:
        return str(get_http_request().scope.get(TOOL_SET_SCOPE_KEY) or "")
    except RuntimeError:
        return ""


async def _requested_set(door: FrontDoorMcp, caller: Caller, slug: str) -> ToolSet | str:
    """The caller's tool set for ``slug``, or why there is none to serve: ``_NO_SUCH_SET`` (it
    does not exist or is not theirs) or ``_SET_UNAVAILABLE`` (console-backend cannot say)."""
    assert door.tool_sets is not None
    try:
        found = await door.tool_sets.get(caller.identity, slug)
    except ToolSetsUnavailable as e:
        logger.warning("Front door: tool set %s could not be read for user %s (%s)", slug, caller.user_id, e)
        return _SET_UNAVAILABLE
    return found if found is not None else _NO_SUCH_SET


async def _refuse_set(
    door: FrontDoorMcp,
    caller: Caller,
    slug: str,
    reason: str,
    name: str,
    arguments: dict[str, Any],
    *,
    server: str | None = None,
) -> ToolResult:
    """A call on a set that is not the caller's, or that could not be checked: a tool error
    saying which, and its row in the log (with the slug asked for)."""
    await door.service.record(
        ToolCallRecord(
            channel=CHANNEL_FRONT_DOOR,
            outcome="failed" if reason == _SET_UNAVAILABLE else "refused_tool_set",
            user_id=caller.user_id,
            client=caller.oauth_client_id,
            conversation=caller.conversation,
            client_request=caller.client_request,
            server=server,
            tool=name,
            arg_keys=sorted(str(k) for k in arguments),
            tool_set=slug,
        )
    )
    return _refused(reason)


class _ToolSetMiddleware(Middleware):
    """A tool set (Amendment 12): ``tools/list`` is the caller's own tools the set names, and
    ``tools/call`` runs only those. A set that does not exist, or is not assigned to one of
    the caller's groups, lists nothing and answers a call with a tool error saying so."""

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
        slug = _requested_tool_set()
        tool_set = await _requested_set(self._door, caller, slug)
        if tool_set == _SET_UNAVAILABLE:
            # Not an empty set: a client keeps a listing, and "no tools" would stay with it
            # after console-backend is back. An error is retried.
            raise MCPError(mcp_types.INTERNAL_ERROR, _SET_UNAVAILABLE)
        if isinstance(tool_set, str):
            logger.info("Front door: tool set %s lists nothing for user %s", slug, caller.user_id)
            return []
        listed = [t for t in await self._door.service.list_tools(caller) if tool_set.selects(t)]
        logger.info("Front door listing of tool set %s for user %s: %d tools", slug, caller.user_id, len(listed))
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
            return await self._door.refuse(caller, name, arguments, context)
        slug = _requested_tool_set()
        tool_set = await _requested_set(self._door, caller, slug)
        if isinstance(tool_set, str):
            return await _refuse_set(self._door, caller, slug, tool_set, name, arguments)
        try:
            result = await with_progress_keepalive(
                self._door.service.call_tool(caller, name, arguments, view=tool_set), fastmcp_ping(context)
            )
        except FrontDoorUnknownTool:
            raise MCPError(mcp_types.INVALID_PARAMS, f"Unknown tool: {name}") from None
        return ToolResult.from_mcp_result(result)


class _ToolSetCodeModeMiddleware(Middleware):
    """Code mode on a tool set (``<path>/sets/<slug>/code``): the two code-mode tools, working
    on the set's tools only. ``search`` finds and describes them, and a script's
    ``tools.call`` reaches no other tool of the user's."""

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
        slug = _requested_tool_set()
        tool_set = await _requested_set(self._door, caller, slug)
        if tool_set == _SET_UNAVAILABLE:
            raise MCPError(mcp_types.INTERNAL_ERROR, _SET_UNAVAILABLE)
        if isinstance(tool_set, str):
            # As the set's direct endpoint: nothing, not two tools that can do nothing.
            logger.info("Front door: tool set %s (code mode) lists nothing for user %s", slug, caller.user_id)
            return []
        tools = await self._door.code_mode.tools(caller, view=tool_set)
        logger.info("Front door code-mode listing of tool set %s for user %s", slug, caller.user_id)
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
            return await self._door.refuse(caller, name, {}, context, server="code")
        slug = _requested_tool_set()
        tool_set = await _requested_set(self._door, caller, slug)
        if isinstance(tool_set, str):
            return await _refuse_set(self._door, caller, slug, tool_set, name, {}, server="code")
        code = self._door.code_mode
        if name == SEARCH:
            run = code.search(caller, str(arguments.get("query") or ""), arguments.get("limit"), view=tool_set)
        elif name == EXECUTE:
            run = code.execute(caller, arguments.get("code"), view=tool_set)
        else:
            raise MCPError(mcp_types.INVALID_PARAMS, f"Unknown tool: {name}")
        result = await with_progress_keepalive(run, fastmcp_ping(context))
        return ToolResult.from_mcp_result(result)
