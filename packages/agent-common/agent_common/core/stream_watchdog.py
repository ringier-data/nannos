"""Client-side streaming watchdog (the gated 3-C escalation).

The spike proved the gateway silently ignores `stream_timeout` on Bedrock streaming
(#23375), so proxy timeouts are not sufficient. This wraps an async stream and
enforces a first-token timeout and an inter-chunk (idle) timeout on the client,
cancelling and raising `StreamStallError` if the model hangs mid-stream — the exact
failure that caused the original incident.

Going async (the gateway/ChatOpenAI path) is what makes this possible; the old
synchronous boto3 path could not separate these timeouts.

GRANULARITY CAVEAT: applied around `graph.astream(...)`, this measures the gap
between *graph stream parts*, not between individual LLM tokens. Legitimate gaps
(a long tool call, an A2A sub-agent hop) occur between parts, so the inter-chunk
budget here is a COARSE idle backstop (default 60s) — generous enough not to trip
on normal multi-step execution while still catching a fully hung stream (the 5-min
incident). A true per-token ~5s inter-chunk guard would require wrapping the LLM
stream inside the agent graph, which isn't cleanly exposed; revisit if needed.
"""

import asyncio
import inspect
import logging
import os
from typing import Any, AsyncIterator, Awaitable, Callable, TypeVar

logger = logging.getLogger(__name__)

T = TypeVar("T")


class StreamStallError(TimeoutError):
    """Raised when a streamed response stalls past the configured timeout.

    ``phase`` says which budget tripped ("first-token" or "inter-chunk") and
    ``budget`` is the effective timeout in seconds that was exceeded, so callers
    can apply phase-specific recovery policy without parsing the message.
    """

    def __init__(self, message: str, *, phase: str, budget: float) -> None:
        super().__init__(message)
        self.phase = phase
        self.budget = budget


def _env_float(name: str, default: float, *, minimum: float) -> float:
    # A watchdog misconfiguration must degrade to "watchdog too lenient", never to
    # "every request fails": unparsable values fall back to the default and values
    # below `minimum` (0 would make asyncio.wait_for trip instantly) are clamped.
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError:
        logger.warning("[watchdog] invalid %s=%r — using default %.1f", name, raw, default)
        return default
    if value < minimum:
        logger.warning("[watchdog] %s=%s below minimum — clamping to %.1f", name, raw, minimum)
        return minimum
    return value


def first_token_timeout() -> float:
    # TTFT scales with the *uncached* prompt size: a ~150k-token prompt on a cold
    # Bedrock cache takes 30s+ of prompt ingestion before the first token, which is
    # normal operation, not a hang. 90s distinguishes slow ingestion from a genuine
    # stall (the original incident hung for 5+ minutes).
    return _env_float("LLM_FIRST_TOKEN_TIMEOUT", 90.0, minimum=1.0)


def inter_chunk_timeout() -> float:
    # Coarse graph-level idle backstop (see GRANULARITY CAVEAT), not per-token.
    return _env_float("LLM_INTER_CHUNK_TIMEOUT", 60.0, minimum=1.0)


def stall_resume_budget_multiplier() -> float:
    # How much the tripped budget grows for the auto-resume pass. Clamped to >=1 so
    # a misconfigured value can never make the resume run under a SMALLER budget
    # than the pass that already stalled (which would lose the same race again).
    return _env_float("LLM_STALL_RESUME_BUDGET_MULTIPLIER", 3.0, minimum=1.0)


async def watch_stream(
    stream: AsyncIterator[T],
    *,
    first_timeout: float | None = None,
    chunk_timeout: float | None = None,
    label: str = "llm-stream",
) -> AsyncIterator[T]:
    """Yield from `stream`, enforcing first-token and inter-chunk timeouts.

    Raises StreamStallError if no first chunk arrives within `first_timeout`, or
    if the gap between consecutive chunks exceeds `chunk_timeout`.
    """
    ft = first_token_timeout() if first_timeout is None else first_timeout
    ct = inter_chunk_timeout() if chunk_timeout is None else chunk_timeout

    it = stream.__aiter__()
    waiting_for_first = True
    while True:
        budget = ft if waiting_for_first else ct
        try:
            chunk = await asyncio.wait_for(it.__anext__(), timeout=budget)
        except StopAsyncIteration:
            return
        except asyncio.TimeoutError as e:
            phase = "first-token" if waiting_for_first else "inter-chunk"
            logger.warning("[watchdog] %s %s timeout after %.1fs — aborting stream", label, phase, budget)
            # Best-effort: close the underlying generator so the connection is released.
            aclose = getattr(it, "aclose", None)
            if aclose is not None:
                try:
                    await aclose()
                except Exception:
                    pass
            raise StreamStallError(f"{label}: {phase} timeout after {budget:.1f}s", phase=phase, budget=budget) from e
        waiting_for_first = False
        yield chunk


async def watch_stream_with_resume(
    make_stream: Callable[[bool], AsyncIterator[T]],
    *,
    first_timeout: float | None = None,
    chunk_timeout: float | None = None,
    label: str = "llm-stream",
    recovery_part: T | None = None,
) -> AsyncIterator[T]:
    """`watch_stream` plus a single auto-resume from checkpoint after a stall.

    ``make_stream(resuming)`` must build a fresh stream each call: ``resuming=False``
    for the initial pass, ``resuming=True`` after a stall — where it should resume
    pending checkpoint work (e.g. ``graph.astream(None, config, ...)``).

    On a stall, only the budget that tripped (``StreamStallError.phase``) is scaled
    by LLM_STALL_RESUME_BUDGET_MULTIPLIER for the resume pass — retrying it against
    the same effective budget would lose the same race deterministically — while the
    other budget keeps its default so a *different* kind of hang on the resume pass
    is still detected promptly. Scaling starts from the budget the failed pass
    actually used, so the resume is more generous by construction even if the first
    pass ran with an explicit override.

    If ``recovery_part`` is given it is yielded before resuming, letting consumers
    reset parse state and surface a "recovering" status.

    A resume that yields no parts re-raises the original stall instead of returning
    silently: an empty resume means the checkpoint held no pending work (the turn's
    input may never have been persisted), and completing normally would let the
    caller serve stale prior-turn state as this turn's result.

    A second stall propagates to the caller.
    """
    first_budget = first_timeout  # None → env default (see watch_stream)
    chunk_budget = chunk_timeout
    first_stall: StreamStallError | None = None
    while True:
        resuming = first_stall is not None
        parts_seen = False
        try:
            async for part in watch_stream(
                make_stream(resuming),
                label=label,
                first_timeout=first_budget,
                chunk_timeout=chunk_budget,
            ):
                parts_seen = True
                yield part
        except StreamStallError as stall:
            if resuming:
                raise
            first_stall = stall
            logger.warning("[watchdog] %s stalled (%s); auto-resuming once from checkpoint", label, stall)
            if recovery_part is not None:
                yield recovery_part
            if stall.phase == "first-token":
                first_budget = stall.budget * stall_resume_budget_multiplier()
            else:
                chunk_budget = stall.budget * stall_resume_budget_multiplier()
            continue
        if resuming and not parts_seen:
            logger.error(
                "[watchdog] %s resume yielded no parts — checkpoint had no pending work; failing loudly", label
            )
            raise first_stall
        return


# The custom stream part every consumer ignores (the orchestrator matches it, DynamicAgent's
# loop finds no `status` in it): its only job is to be a graph stream part, which resets
# `watch_stream`'s inter-chunk timer. Emitted by sub-agent dispatch (DynamicToolDispatchMiddleware)
# and by `await_with_keepalive`, both through `emit_keepalive`.
KEEPALIVE_EVENT = "keepalive"


def keepalive_tick() -> float:
    """How often a busy-but-silent node emits a keepalive: half the inter-chunk budget, so the
    watchdog sees at least two resets before it could trip, whatever LLM_INTER_CHUNK_TIMEOUT is."""
    return max(1.0, inter_chunk_timeout() / 2)


async def emit_keepalive(writer: Callable[[Any], Any], source: str, waited: float) -> None:
    """Push one keepalive part; best-effort, never fatal."""
    try:
        result = writer((KEEPALIVE_EVENT, {"source": source, "waited_s": round(waited, 1)}))
        if inspect.iscoroutine(result):
            await result
    except Exception as e:
        logger.debug("[watchdog] %s keepalive failed: %s", source, e)


def _stream_writer() -> Callable[[Any], Any] | None:
    try:
        from langgraph.config import get_stream_writer

        return get_stream_writer()
    except Exception:  # outside a graph run: nothing is watching, nothing to feed
        return None


async def keepalive_while(aw: Awaitable[T], *, source: str) -> T:
    """Await `aw` in the caller's own task while a side task feeds the graph's idle watchdog.

    For a tool call: it may run longer than LLM_INTER_CHUNK_TIMEOUT without a stream part
    (a long sandbox command, or a code-mode script making several quick calls, none of
    which waits long enough to send its own keepalive), and a tripped watchdog resumes
    from the checkpoint taken before the tool node, running the tool, and its writes,
    again. Unlike ``await_with_keepalive`` the work is not moved to a new task, so context
    variables it sets stay visible to the caller. Outside a graph run this is a plain await.
    """
    writer = _stream_writer()
    if writer is None:
        return await aw
    tick = keepalive_tick()

    async def feed() -> None:
        waited = 0.0
        while True:
            await asyncio.sleep(tick)
            waited += tick
            await emit_keepalive(writer, source, waited)

    feeder = asyncio.ensure_future(feed())
    try:
        return await aw
    finally:
        feeder.cancel()


async def await_with_keepalive(
    aw: Awaitable[T],
    *,
    source: str,
    on_slow: Callable[[], Awaitable[None]] | None = None,
    slow_after: float = 2.0,
) -> T:
    """Await `aw` from inside a graph node without tripping the graph's idle watchdog.

    A node that awaits silent work (an LLM side-call made from a middleware hook) yields no
    stream parts, so `watch_stream`'s inter-chunk budget (LLM_INTER_CHUNK_TIMEOUT) cannot tell
    it from a hung stream and cancels the turn. While `aw` runs this pushes a keepalive part at
    half that budget — at least two resets before it could trip, whatever the env sets. The
    watchdog still catches a genuinely hung stream: a keepalive only flows while `aw` is
    pending, and `aw` carries its own timeouts.

    `on_slow` runs once when `aw` is still pending after `slow_after` seconds: room for a
    user-visible status that appears only when the wait is actually noticeable, not on every
    instant (cached) answer. Outside a graph run this is a plain await.
    """
    task = asyncio.ensure_future(aw)
    writer = _stream_writer()
    if writer is None:
        return await task
    tick = keepalive_tick()
    slow_pending = on_slow is not None
    waited = 0.0
    try:
        while True:
            timeout = min(slow_after, tick) if slow_pending else tick
            done, _ = await asyncio.wait({task}, timeout=timeout)
            if done:
                return task.result()
            waited += timeout
            if slow_pending:
                slow_pending = False
                try:
                    await on_slow()  # type: ignore[misc]  # slow_pending implies on_slow
                except Exception as e:  # a status line is best-effort, never fatal
                    logger.debug("[watchdog] %s on_slow callback failed: %s", source, e)
                continue
            await emit_keepalive(writer, source, waited)
    finally:
        if not task.done():
            task.cancel()
