"""The console's own MCP endpoint, ``/mcp``: the routes tagged ``MCP`` as tools.

Nannos's own services (the orchestrator, agent-runner) call the console's tools
(``console_*``, ``scheduler_*``) here. The server is FastMCP's OpenAPI provider over this
app's own OpenAPI document, restricted to the ``MCP``-tagged operations; a tool's name is
its route's ``operation_id`` (agents and stored references name tools by it).

* **A call runs the route in process.** The provider's HTTP client sends the request over
  an ASGI transport straight into this app, so the route's own dependencies decide who the
  caller is and what they may do. The handshake and ``tools/list`` need no token; a call
  carries the ``/mcp`` request's ``Authorization`` (the user's token exchanged for this
  backend, ``utils.jwt_validators.validate_console_bearer``) and ``X-Nannos-Context``
  (cost attribution, ``services.forwarded_attribution``) on to the route, and nothing
  else. A route that refuses (401/403/422/...) answers the call as a tool error naming
  the status.
* **In process as a user** (the MCP front door): :meth:`ConsoleMcp.call` with a ``user``
  runs the route as that user (``utils.in_process``) and forwards no header.
* **Results** are the route's JSON as indented text, as the console's tools have always
  answered (a watch's CEL reads it as ``result``); no structured content or output schema.
* **Long calls** send a progress and a log notification every
  ``MCP_KEEPALIVE_INTERVAL_SECONDS`` (``utils.mcp_keepalive``) on the call's SSE stream.
* **Transport**: streamable HTTP, stateless (no ``Mcp-Session-Id``, so a bare
  ``POST tools/list`` works and requests are not pinned to one task behind the ALB), SSE
  responses so the keepalive notifications stream.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from contextlib import AbstractAsyncContextManager
from typing import Any

import httpx2
import mcp.types as mcp_types
from fastapi import FastAPI
from fastmcp import FastMCP
from fastmcp.exceptions import NotFoundError, ToolError
from fastmcp.server.dependencies import get_http_headers
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.server.providers.openapi import MCPType, OpenAPITool, RouteMap
from fastmcp.tools import Tool, ToolResult
from fastmcp.utilities.json_schema import dereference_refs
from fastmcp.utilities.openapi import HTTPRoute
from sqlalchemy import text as sa_text

from ..utils.in_process import as_caller, in_process_user, running_as
from ..utils.mcp_keepalive import KEEPALIVE_INTERVAL, PROGRESS_MESSAGE, log_message, with_progress_keepalive

logger = logging.getLogger(__name__)

#: The tag that makes a route a console MCP tool.
MCP_TAG = "MCP"
#: The headers of the ``/mcp`` request a tool call carries on to its route.
FORWARDED_HEADERS = ("authorization", "x-nannos-context")
#: Listed on ``/mcp`` only to a caller who may triage bug reports (the route checks too).
TRIAGE_ONLY_TOOLS = frozenset({"console_set_bug_report_external_link"})

_BASE_URL = "http://apiserver"


class ConsoleMcp:
    """The console's MCP server (FastMCP), its ``/mcp`` ASGI app, and an in-process call."""

    def __init__(self, app: FastAPI, *, keepalive_interval: float = KEEPALIVE_INTERVAL) -> None:
        self._routes: dict[str, HTTPRoute] = {}
        self._tools: dict[str, OpenAPITool] = {}
        client = httpx2.AsyncClient(
            # raise_app_exceptions=False: a route that crashes answers 500 (this app's own
            # handler), which the call reports like any other refusal.
            transport=httpx2.ASGITransport(app=as_caller(app), raise_app_exceptions=False),
            base_url=_BASE_URL,
            event_hooks={"request": [_carry_caller_headers]},
        )
        self.server: FastMCP = FastMCP.from_openapi(
            app.openapi(),
            client=client,
            name=app.title,
            route_maps=[RouteMap(tags={MCP_TAG}, mcp_type=MCPType.TOOL), RouteMap(mcp_type=MCPType.EXCLUDE)],
            mcp_component_fn=self._shape,
            # Headers are carried by _carry_caller_headers, from an allow-list.
            forward_client_headers=False,
            middleware=[_ConsoleToolsMiddleware(keepalive_interval)],
        )

    # ------------------------------------------------------------------ the catalogue

    def _shape(self, route: HTTPRoute, component: Any) -> None:
        """Each tool as the console has always listed it: no output schema (results are
        text), ``$ref``s inlined, and the summary above the description."""
        if not isinstance(component, OpenAPITool):
            return
        component.output_schema = None
        component.parameters = dereference_refs(component.parameters)
        if route.summary and route.description:
            component.description = f"{route.summary}\n\n{route.description}"
        self._routes[component.name] = route
        self._tools[component.name] = component

    @property
    def tools(self) -> list[mcp_types.Tool]:
        """Every console tool with the input schema ``/mcp`` serves (before any per-caller
        hiding, which is :class:`_ConsoleToolsMiddleware`'s and each consumer's)."""
        return [tool.to_mcp_tool() for tool in self._tools.values()]

    def method(self, name: str) -> str | None:
        """The HTTP method of the tool's route (lower case), or None for an unknown tool."""
        route = self._routes.get(name)
        return route.method.lower() if route is not None else None

    # ------------------------------------------------------------------- serving

    def http_app(self) -> Any:
        """The ``/mcp`` ASGI app (mount it at ``/mcp``). Its lifespan starts the transport:
        enter it in the application's lifespan (it is re-entrant across lifespans)."""
        return self.server.http_app(path="/", transport="streamable-http", stateless_http=True, json_response=False)

    async def call(self, name: str, arguments: dict[str, Any], *, user: Any = None) -> mcp_types.CallToolResult:
        """Run the console tool ``name`` in process; with ``user``, as that user (and with no
        header of any outer request). A refusal is an ``isError`` result, as on ``/mcp``."""
        if user is None:
            result = await self.server.call_tool(name, arguments)
        else:
            with running_as(user):
                result = await self.server.call_tool(name, arguments)
        return mcp_types.CallToolResult(
            content=result.content, structured_content=result.structured_content, is_error=result.is_error
        )


def lifespan(http_app: Any) -> AbstractAsyncContextManager[None]:
    """The ``/mcp`` app's lifespan, for the application's own lifespan to enter."""
    return http_app.lifespan(http_app)


async def _carry_caller_headers(request: httpx2.Request) -> None:
    """Carry the allow-listed headers of the ``/mcp`` request on to the route. Never on an
    in-process call made as a user: that user is the caller, and an outer request's token
    is not theirs to forward."""
    if in_process_user() is not None:
        return
    # authorization is a credential FastMCP strips by default; it is the point here.
    headers = get_http_headers(include={"authorization"})
    for name in FORWARDED_HEADERS:
        value = headers.get(name)
        if value is not None:
            request.headers[name] = value


class _ConsoleToolsMiddleware(Middleware):
    """What ``/mcp`` adds around the tools: per-caller hiding in ``tools/list``, and for a
    call the keepalive, the text result and the console's error wording."""

    def __init__(self, keepalive_interval: float) -> None:
        self._interval = keepalive_interval

    async def on_list_tools(
        self,
        context: MiddlewareContext[mcp_types.ListToolsRequest],
        call_next: CallNext[mcp_types.ListToolsRequest, Sequence[Tool]],
    ) -> Sequence[Tool]:
        from ..config import config
        from ..services.web_grounding import hidden_console_tools

        tools = await call_next(context)
        hidden = set(hidden_console_tools(config.web_grounding))
        if await _hides_triage(get_http_headers(include={"authorization"}).get("authorization", "")):
            hidden |= TRIAGE_ONLY_TOOLS
        return [tool for tool in tools if tool.name not in hidden]

    async def on_call_tool(
        self,
        context: MiddlewareContext[mcp_types.CallToolRequestParams],
        call_next: CallNext[mcp_types.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        name = context.message.name
        try:
            result = await with_progress_keepalive(call_next(context), _ping(context), interval=self._interval)
        except NotFoundError:
            return _error(f"Unknown tool: {name}")
        except ToolError as e:
            response = getattr(e.__cause__, "response", None)
            if isinstance(e.__cause__, httpx2.HTTPStatusError) and response is not None:
                return _error(f"Error calling {name}. Status code: {response.status_code}. Response: {response.text}")
            raise
        return _as_text(result)


def _ping(context: MiddlewareContext[Any]) -> Any:
    """The keepalive of a call made over ``/mcp``; None for an in-process call."""
    ctx = context.fastmcp_context
    if ctx is None or ctx.request_context is None:
        return None

    async def ping(fraction: float) -> None:
        # Two notifications, each allowed to fail on its own (see utils.mcp_keepalive).
        try:
            await ctx.report_progress(fraction, 1.0, PROGRESS_MESSAGE)
        except Exception:
            logger.debug("MCP keepalive: progress notification failed", exc_info=True)
        await ctx.log(log_message(fraction), level="debug")

    return ping


def _as_text(result: ToolResult) -> ToolResult:
    """The route's JSON as indented text, without structured content."""
    if result.structured_content is None:
        return result
    payload: Any = result.structured_content
    if ((result.meta or {}).get("fastmcp") or {}).get("wrap_result"):
        payload = payload.get("result")
    return ToolResult(
        content=[mcp_types.TextContent(type="text", text=json.dumps(payload, indent=2, ensure_ascii=False))]
    )


def _error(text: str) -> ToolResult:
    return ToolResult(content=[mcp_types.TextContent(type="text", text=text)], is_error=True)


async def _hides_triage(authorization: str) -> bool:
    """Whether the triage-only tools are hidden from this caller: only when the bearer passes
    the one Bearer rule and names a user who may not triage bug reports (or no user here).
    No token, a refused token or any failure lists everything: the route is the real gate."""
    if not authorization.startswith("Bearer "):
        return False
    try:
        from ..authorization import check_capability
        from ..db import get_async_session_factory
        from ..utils.jwt_validators import validate_console_bearer

        payload = await validate_console_bearer(authorization.split(" ", 1)[1], route="/mcp")
        sub = payload.get("sub")
        if not sub:
            return False
        async with get_async_session_factory()() as db:
            row = (
                await db.execute(sa_text("SELECT role, is_administrator FROM users WHERE sub = :sub"), {"sub": sub})
            ).first()
        if row is None:
            return True
        role, is_admin = row[0], row[1]
        return not (is_admin or any(check_capability(role, "bug_reports", c) for c in ("triage", "triage.admin")))
    except Exception:
        logger.debug("MCP list_tools: could not determine the caller's role, listing every tool", exc_info=True)
        return False
