"""Progress-notification keepalive for long-running MCP tool calls.

Prevents 504 Gateway Time-out errors from the ALB / reverse proxy in front of
console-backend's MCP endpoints when a tool runs longer than the proxy's idle
timeout (e.g. ``console_web_search``, which makes a full grounded LLM call), and
keeps the caller's own read timeout from firing: the MCP client resets its
``sse_read_timeout`` (300 s between bytes) on every message.

A raw whitespace/heartbeat keepalive on the tool's FastAPI route does not work
here: a console tool's route is called in process through an ``httpx`` ASGI
transport that reads the whole body before the tool returns, so any bytes a route
streams never reach the outer MCP SSE connection the ALB sees. The connection-keeping
signal that *does* reach the ALB is an MCP **progress/log notification**: it is
written as an SSE event on the per-request stream, flushing bytes through the proxy
and resetting its idle timer.

The orchestrator's MCP client (FastMCP) puts a ``progressToken`` on every tool call,
so the progress notification is the keepalive. A log-level notification is sent
instead only for a client that gave no token (the SDK drops a progress notification
then) and speaks a protocol before 2026-07-28, where logging is deprecated (SEP-2577).

Usage — wrap the coroutine that runs the tool, with the endpoint's way of pinging::

    result = await with_progress_keepalive(slow_tool_coro(), ping)
"""

import asyncio
import contextlib
import logging
import os
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any

logger = logging.getLogger(__name__)

# Seconds between keepalive progress notifications. Must be comfortably below the
# proxy idle timeout (AWS ALB default 60s) so a notification always lands before
# the connection is considered idle. Override via env for ops tuning.
KEEPALIVE_INTERVAL: float = float(os.environ.get("MCP_KEEPALIVE_INTERVAL_SECONDS", "15"))

#: Sends one keepalive, given how far along the call is (0..1, never reaching 1).
Ping = Callable[[float], Awaitable[None]]

PROGRESS_MESSAGE = "Tool still running…"
#: The protocol version from which MCP logging is deprecated (SEP-2577); versions are dates,
#: so they compare as strings.
LOGGING_DEPRECATED_IN = "2026-07-28"


def log_message(fraction: float) -> str:
    """The text of a keepalive log notification."""
    return f"Processing… {fraction:.0%}"


def fastmcp_ping(context: Any) -> Ping | None:
    """The keepalive of a call served by a FastMCP server, from its middleware context; None
    for a call with no MCP request to keep alive (an in-process call)."""
    ctx = getattr(context, "fastmcp_context", None)
    if ctx is None or ctx.request_context is None:
        return None

    request = ctx.request_context
    has_token = (request.meta or {}).get("progressToken") is not None
    logs = not has_token and str(request.protocol_version or "") < LOGGING_DEPRECATED_IN

    async def ping(fraction: float) -> None:
        # Progress when the client gave a token; else a log notification, where it still
        # exists (see the module docstring). Each allowed to fail on its own.
        if has_token:
            try:
                await ctx.report_progress(fraction, 1.0, PROGRESS_MESSAGE)
            except Exception:
                logger.debug("MCP keepalive: progress notification failed", exc_info=True)
        if logs:
            await ctx.log(log_message(fraction), level="debug")

    return ping


async def with_progress_keepalive(
    coro: Coroutine[Any, Any, Any],
    ping: Ping | None,
    *,
    interval: float = KEEPALIVE_INTERVAL,
) -> Any:
    """Run *coro*, calling *ping* every *interval* seconds while it executes.

    1. The coroutine is started immediately.
    2. While it is running, *ping* is awaited every *interval* seconds with an
       asymptotic progress fraction; a failing ping is logged and never breaks the
       call (if the stream is gone, the awaited call surfaces the real error).
    3. The coroutine's result is returned (or its exception re-raised) unchanged.

    With no *ping* (no MCP request to keep alive) the coroutine is just awaited.
    """
    task = asyncio.ensure_future(coro)
    try:
        if ping is None:
            return await task
        steps = 0
        while True:
            try:
                # asyncio.shield so a per-interval timeout cancels only the wait, not
                # the underlying tool call. Returns/raises exactly what the tool does.
                return await asyncio.wait_for(asyncio.shield(task), timeout=interval)
            except asyncio.TimeoutError:
                steps += 1
                # Asymptotic curve: approaches 1 but never reaches it.
                fraction = 1 - 1 / (1 + steps * 0.15)
                try:
                    await ping(fraction)
                except Exception:
                    logger.debug("MCP keepalive: notification failed", exc_info=True)
    finally:
        # If we leave before the tool finished — the MCP request handler was cancelled
        # (client disconnect, server shutdown) — the shielded task is still running
        # detached. Cancel it so we don't leak the underlying tool call (e.g. an upstream
        # LLM request) and its connection. On the normal return/raise paths the task is
        # already done, so this is a no-op.
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
