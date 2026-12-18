"""One load per key at a time, shared by everyone who asks while it runs.

A cache miss that several requests hit together (a client calling tools in parallel just
after an answer expired) must cost one upstream read, not one each, and a read that fails
or hangs must not be repeated by every request that was waiting for it: they get the same
answer, or the same error, at the same moment.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Hashable
from typing import Any


class SingleFlight:
    """``await run(key, load)``: the result of ``load()`` for ``key``, started by the first
    caller and awaited by the others. Nothing is kept once it has finished: keeping answers
    is the caller's cache's business."""

    def __init__(self) -> None:
        self._running: dict[Hashable, asyncio.Future[Any]] = {}

    async def run(self, key: Hashable, load: Callable[[], Awaitable[Any]]) -> Any:
        running = self._running.get(key)
        if running is None:
            running = asyncio.ensure_future(self._load(key, load))
            # Every waiter may have given up before a load fails: its error is then nobody's
            # to read, and must not be logged as "Task exception was never retrieved".
            running.add_done_callback(_retrieve)
            self._running[key] = running
        # shield: one waiter giving up (its request was cancelled) must not cancel the load
        # the others are waiting for.
        return await asyncio.shield(running)

    async def _load(self, key: Hashable, load: Callable[[], Awaitable[Any]]) -> Any:
        try:
            return await load()
        finally:
            self._running.pop(key, None)


def _retrieve(future: asyncio.Future[Any]) -> None:
    """Mark a finished load's error as read (the waiters that are left still get it)."""
    if not future.cancelled():
        future.exception()
