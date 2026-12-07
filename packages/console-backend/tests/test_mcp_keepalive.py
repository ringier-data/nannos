"""Tests for the MCP progress-notification keepalive (utils/mcp_keepalive)."""

import asyncio
import os
from unittest.mock import AsyncMock

import pytest

os.environ.setdefault("ECS_CONTAINER_METADATA_URI", "true")

from console_backend.utils.mcp_keepalive import with_progress_keepalive


@pytest.mark.asyncio
async def test_keepalive_pings_during_slow_call_and_returns_result():
    ping = AsyncMock()

    async def slow():
        await asyncio.sleep(0.25)
        return "done"

    result = await with_progress_keepalive(slow(), ping, interval=0.05)

    assert result == "done"
    assert ping.await_count >= 2
    # Progress is monotonic and stays below 1 (asymptotic curve).
    fractions = [c.args[0] for c in ping.await_args_list]
    assert fractions == sorted(fractions)
    assert all(0 < f < 1.0 for f in fractions)


@pytest.mark.asyncio
async def test_fast_call_sends_no_keepalive():
    ping = AsyncMock()

    async def fast():
        return "quick"

    result = await with_progress_keepalive(fast(), ping, interval=0.05)

    assert result == "quick"
    ping.assert_not_awaited()


@pytest.mark.asyncio
async def test_exception_propagates_unchanged():
    async def boom():
        await asyncio.sleep(0.12)
        raise ValueError("tool failed")

    with pytest.raises(ValueError, match="tool failed"):
        await with_progress_keepalive(boom(), AsyncMock(), interval=0.05)


@pytest.mark.asyncio
async def test_no_ping_awaits_without_keepalive():
    async def work():
        await asyncio.sleep(0.12)
        return "ok"

    assert await with_progress_keepalive(work(), None, interval=0.05) == "ok"


@pytest.mark.asyncio
async def test_failed_keepalive_does_not_break_tool():
    ping = AsyncMock(side_effect=RuntimeError("stream gone"))

    async def slow():
        await asyncio.sleep(0.15)
        return "survived"

    assert await with_progress_keepalive(slow(), ping, interval=0.05) == "survived"
    assert ping.await_count >= 1


@pytest.mark.asyncio
async def test_outer_cancellation_cancels_underlying_tool_task():
    """If the MCP handler is cancelled mid-call, the shielded tool task must not
    be left running detached — the keepalive cancels it on the way out."""
    cancelled = asyncio.Event()

    async def slow():
        try:
            await asyncio.sleep(10)
            return "should not finish"
        except asyncio.CancelledError:
            cancelled.set()
            raise

    outer = asyncio.ensure_future(with_progress_keepalive(slow(), AsyncMock(), interval=0.05))
    # Let the keepalive loop tick at least once, then cancel the outer wrapper.
    await asyncio.sleep(0.12)
    outer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await outer
    # The underlying tool task must have received the cancellation (no orphan leak).
    await asyncio.wait_for(cancelled.wait(), timeout=1.0)


# ---------------------------------------------------------------- fastmcp_ping


def _context(meta, protocol):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    fastmcp_context = SimpleNamespace(
        request_context=SimpleNamespace(meta=meta, protocol_version=protocol),
        report_progress=AsyncMock(),
        log=AsyncMock(),
    )
    return SimpleNamespace(fastmcp_context=fastmcp_context), fastmcp_context


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "meta, protocol, progress, logged",
    [
        ({"progressToken": 7}, "2026-07-28", True, False),
        ({"progressToken": 7}, "2025-11-25", True, False),
        (None, "2025-11-25", False, True),
        ({}, "2026-07-28", False, False),  # logging is deprecated from 2026-07-28 (SEP-2577)
    ],
)
async def test_fastmcp_ping_sends_progress_with_a_token_and_logs_only_where_logging_exists(
    meta, protocol, progress, logged
):
    from console_backend.utils.mcp_keepalive import fastmcp_ping

    context, fastmcp_context = _context(meta, protocol)
    ping = fastmcp_ping(context)
    await ping(0.5)
    assert fastmcp_context.report_progress.await_count == (1 if progress else 0)
    assert fastmcp_context.log.await_count == (1 if logged else 0)
