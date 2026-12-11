"""HTTP-level regression test for the streaming MCP keepalive on the console's /mcp.

Guards the two-part fix together, over a real server and the client the orchestrator uses
(FastMCP's):
  1. ConsoleMcp sends progress notifications during a slow tool call;
  2. /mcp answers over SSE (``json_response=False``), so those notifications flush as
     events while the call runs instead of being buffered until the tool returns.

If the transport is switched to JSON responses (or anything else that buffers), this test
fails because no notification arrives before the final result.
"""

import asyncio
import json
import os
import socket
import threading
import time
from contextlib import AsyncExitStack, asynccontextmanager

import httpx
import pytest
import uvicorn

os.environ.setdefault("ECS_CONTAINER_METADATA_URI", "true")

from fastapi import FastAPI
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

from console_backend.routers.console_mcp import ConsoleMcp
from console_backend.routers.console_mcp import lifespan as console_mcp_lifespan


def _build_app(interval: float = 0.4) -> FastAPI:
    """An app wired like app.py: ConsoleMcp over the MCP-tagged routes, mounted at /mcp."""

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async with AsyncExitStack() as stack:
            await stack.enter_async_context(console_mcp_lifespan(mcp_app))
            yield

    app = FastAPI(lifespan=lifespan)

    @app.post("/api/v1/slow", tags=["MCP"], operation_id="slow_tool", response_model=str)
    async def slow_tool(seconds: float = 2.0) -> str:
        await asyncio.sleep(seconds)
        return f"done after {seconds}s"

    mcp_app = ConsoleMcp(app, keepalive_interval=interval).http_app()
    app.mount("/mcp", mcp_app)
    return app


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@asynccontextmanager
async def _serve(app: FastAPI):
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not server.started:
            await asyncio.sleep(0.05)
        assert server.started, "uvicorn did not start"
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


@pytest.mark.asyncio
async def test_keepalive_notifications_stream_before_result():
    notifications: list[tuple[float, str]] = []
    t0 = time.monotonic()

    async def on_progress(progress, total, message):
        notifications.append((time.monotonic() - t0, "progress"))

    async def on_log(message):
        notifications.append((time.monotonic() - t0, "log"))

    async with _serve(_build_app()) as base:
        async with Client(StreamableHttpTransport(f"{base}/mcp/"), log_handler=on_log) as client:
            result = await client.call_tool("slow_tool", {"seconds": 2.0}, progress_handler=on_progress)
            result_at = time.monotonic() - t0

    assert not result.is_error
    assert result.content[0].text == '"done after 2.0s"'
    # Keepalives must have arrived, and BEFORE the result (i.e. they streamed).
    assert notifications, "no keepalive notifications received — transport is buffering"
    assert any(t < result_at - 0.2 for t, _ in notifications), (
        f"notifications did not stream before result: {notifications} vs result_at={result_at:.2f}"
    )
    assert any(kind == "progress" for _, kind in notifications)
    # The client gave a progress token, so no log notification is sent (it is only for
    # clients without one, before 2026-07-28: utils.mcp_keepalive).
    assert not any(kind == "log" for _, kind in notifications)


@pytest.mark.asyncio
async def test_bare_tools_list_without_session_id_is_served():
    """The orchestrator's raw-bytes catalogue fast path POSTs ``tools/list`` with no
    ``initialize`` handshake and no ``Mcp-Session-Id``. A stateful transport would answer
    ``400 Missing session ID`` and our own server would fall back to the slow path."""
    async with _serve(_build_app()) as base:
        async with httpx.AsyncClient(follow_redirects=True) as client:
            resp = await client.post(
                f"{base}/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                headers={"Accept": "application/json, text/event-stream"},
            )
    assert resp.status_code == 200, resp.text
    # SSE transport: the result is the data payload of the first event.
    payload = next(line for line in resp.text.splitlines() if line.startswith("data:"))
    body = json.loads(payload[len("data:") :])
    assert body["id"] == 1 and "error" not in body, body
    assert [t["name"] for t in body["result"]["tools"]] == ["slow_tool"]
