"""MCP progress callback for progressToken injection.

Providing a progress callback causes the MCP SDK to include a progressToken
in every tool-call request's ``_meta``, which signals the MCP gateway (Gatana)
to keep the connection alive during long-running tool executions.

Actual timeout protection is handled by the existing transport and session
layers:

* **Transport-level** — httpx SSE ``sse_read_timeout`` is a per-event idle
  timeout that resets on every SSE event, including progress notifications.
  This is the correct mechanism for long-running tool calls.
* **JSON-RPC level** — ``ClientSession(read_timeout_seconds=...)`` is an
  absolute ``anyio.fail_after`` deadline that does NOT reset on progress events.
  Do NOT set this to the same value as ``sse_read_timeout`` — it will cancel
  long-running operations regardless of ongoing progress notifications.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass


@dataclass(frozen=True)
class CallbackContext:
    """Where a progress notification came from."""

    server_name: str | None = None
    tool_name: str | None = None


logger = logging.getLogger(__name__)


async def on_mcp_progress(
    progress: float,
    total: float | None,
    message: str | None,
    context: CallbackContext,
) -> None:
    """Log MCP progress notifications at DEBUG level.

    This callback is intentionally lightweight — its primary purpose is to
    trigger the MCP SDK's automatic ``progressToken`` injection rather than
    to process the notifications themselves.
    """
    server = context.server_name or "unknown"
    tool = context.tool_name or "unknown"
    pct = f"{progress / total * 100:.0f}%" if total else f"{progress}"
    logger.debug(f"MCP progress [{server}/{tool}]: {pct} - {message or ''}")
