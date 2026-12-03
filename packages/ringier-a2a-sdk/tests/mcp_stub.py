"""In-process MCP servers for tests: requests go through a real httpx2 client and FastMCP.

``modern_stub()`` is the ``mcp`` SDK's own low-level ``Server`` (2026-07-28, stateless);
``legacy_app()`` is a raw JSON-RPC app that only knows the initialize handshake. Both sit
behind :class:`Wire`, an httpx2 transport that records every request and can fail one.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from typing import Any

import httpx2
from mcp import types
from mcp.server.lowlevel import Server

NOTIFICATIONS = [{"id": "1", "reason": "mention"}]
TOOLS = ["whoami", "write", "fail", "slow", "list_notifications"]


class Wire(httpx2.AsyncBaseTransport):
    """Records ``(rpc method, tool, authorization, headers)`` per request; ``fault`` fails the
    requests whose rpc method is in ``fault_on`` (``tools/call`` unless set).

    ``fault(record)`` returns ``None`` (pass through), an HTTP status to answer with, or one of
    ``"refused"``, ``"connect_timeout"`` (the request never leaves), ``"read_timeout"``,
    ``"closed"`` (the server runs the request, then the response is lost).
    """

    def __init__(self, app: Any) -> None:
        self.inner = httpx2.ASGITransport(app=app)
        self.requests: list[dict[str, Any]] = []
        self.fault: Any = None
        self.fault_on: tuple[str, ...] = ("tools/call",)

    def factory(self, **kwargs: Any) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(transport=self, **kwargs)

    def connection(self, **extra: Any) -> dict[str, Any]:
        return {
            "transport": "streamable_http",
            "url": "http://stub/mcp",
            "httpx_client_factory": self.factory,
            **extra,
        }

    def methods(self) -> list[str]:
        return [r["method"] for r in self.requests if r["method"]]

    def calls(self) -> list[dict[str, Any]]:
        return [r for r in self.requests if r["method"] == "tools/call"]

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        try:
            rpc = json.loads(request.content)
        except ValueError:
            rpc = {}
        record = {
            "method": rpc.get("method"),
            "tool": (rpc.get("params") or {}).get("name"),
            "arguments": (rpc.get("params") or {}).get("arguments"),
            "params": rpc.get("params") or {},
            "authorization": request.headers.get("authorization"),
            "headers": dict(request.headers),
        }
        self.requests.append(record)
        fault = self.fault(record) if self.fault and record["method"] in self.fault_on else None
        if fault == "refused":
            raise httpx2.ConnectError("All connection attempts failed", request=request)
        if fault == "connect_timeout":
            raise httpx2.ConnectTimeout("timed out", request=request)
        if isinstance(fault, int):
            return httpx2.Response(fault, text="upstream says no", request=request)
        response = await self.inner.handle_async_request(request)
        if fault == "read_timeout":
            raise httpx2.ReadTimeout("timed out", request=request)
        if fault == "closed":
            raise httpx2.RemoteProtocolError("peer closed connection", request=request)
        return response


class ModernStub:
    def __init__(self) -> None:
        self.executed: list[str] = []
        self.gate: asyncio.Event | None = None  # when set, ``whoami`` waits for it (to overlap calls)
        self.server = Server("stub", on_list_tools=self._list, on_call_tool=self._call)
        self.wire = Wire(self.server.streamable_http_app(host="stub"))

    async def _list(self, ctx: Any, params: Any) -> types.ListToolsResult:
        return types.ListToolsResult(tools=[self.definition(name) for name in TOOLS])

    @staticmethod
    def definition(name: str) -> types.Tool:
        output = {"type": ["null", "array"]} if name == "list_notifications" else None
        return types.Tool(name=name, inputSchema={"type": "object"}, outputSchema=output)

    async def _call(self, ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
        self.executed.append(params.name)
        if params.name == "list_notifications":
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=json.dumps(NOTIFICATIONS))],
                structuredContent=NOTIFICATIONS,
            )
        if params.name == "fail":
            text = json.dumps(
                {
                    "errorCode": "need-credentials",
                    "authorizeUrl": "https://auth.example",
                }
            )
            return types.CallToolResult(content=[types.TextContent(type="text", text=text)], isError=True)
        if params.name == "whoami" and self.gate is not None:
            await asyncio.wait_for(self.gate.wait(), timeout=10)
        if params.name == "slow":
            await ctx.session.report_progress(1, 2, "half way")
        return types.CallToolResult(content=[types.TextContent(type="text", text="ok")])


@asynccontextmanager
async def modern_stub():
    stub = ModernStub()
    async with stub.server.session_manager.run():
        yield stub


def legacy_app(sessions: bool = False, not_found_code: int = -32600) -> Wire:
    """A handshake-era (2025-11-25) server: ``initialize``, ``tools/list``, ``tools/call``.

    With ``sessions`` it is stateful: every ``initialize`` issues a new ``mcp-session-id``, kept
    in ``wire.sessions``. A request for a session not in there is answered as the MCP SDK
    servers do, before anything is dispatched: 404 with a JSON-RPC "Session not found".
    """
    issued: list[str] = []
    known: set[str] = set()
    from starlette.applications import Starlette
    from starlette.responses import JSONResponse, Response
    from starlette.routing import Route

    async def endpoint(request: Any) -> Response:
        body = await request.json()
        rid, method = body.get("id"), body.get("method")
        session = request.headers.get("mcp-session-id")
        if session is not None and session not in known:
            error = {"code": not_found_code, "message": "Session not found"}
            return JSONResponse({"jsonrpc": "2.0", "id": None, "error": error}, status_code=404)
        if rid is None:
            return Response(status_code=202)
        if method == "initialize":
            result: Any = {
                "protocolVersion": "2025-11-25",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "legacy", "version": "1"},
            }
        elif method == "tools/list":
            result = {"tools": [{"name": "echo", "inputSchema": {"type": "object"}}]}
        elif method == "tools/call":
            result = {"content": [{"type": "text", "text": "hi"}]}
        else:
            return JSONResponse(
                {
                    "jsonrpc": "2.0",
                    "id": rid,
                    "error": {"code": -32601, "message": "not found"},
                }
            )
        headers = {}
        if sessions and method == "initialize":
            issued.append(f"session-{len(issued) + 1}")
            known.add(issued[-1])
            headers["mcp-session-id"] = issued[-1]
        return JSONResponse({"jsonrpc": "2.0", "id": rid, "result": result}, headers=headers)

    wire = Wire(Starlette(routes=[Route("/mcp", endpoint, methods=["POST"])]))
    wire.sessions = known
    return wire
