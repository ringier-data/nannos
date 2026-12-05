"""The user's token exchanged for console-backend's audience.

An agent is called with a token meant for itself; console-backend accepts only tokens meant for
it (its client id in ``aud``). Every call an agent makes to the console API as the user (registry
reads, usage reports, run lookups) therefore exchanges first. One ``UserTokenProvider`` per user token memoises the
exchanged token until it nears expiry, so a turn's several console calls cost one exchange.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Awaitable, Callable

from agent_common.core.token_provider import UserTokenProvider

Exchange = Callable[..., Awaitable[str]]


class ConsoleTokens:
    def __init__(self, exchange: Exchange | None, audience: str, *, max_users: int = 512) -> None:
        self._exchange = exchange
        self._audience = audience
        self._max = max_users
        self._providers: OrderedDict[str, UserTokenProvider] = OrderedDict()
        self._inflight: dict[str, asyncio.Future[str]] = {}

    async def get(self, user_token: str) -> str:
        """The console-audience token for ``user_token``. Without an OAuth client (a local
        stack without OIDC) the token is returned as it came.

        A caller that times out stops waiting, but the exchange it started runs on, so the
        next caller in the same turn joins it instead of starting a second one."""
        if self._exchange is None or not user_token:
            return user_token
        provider = self._providers.get(user_token)
        if provider is None:
            provider = UserTokenProvider(user_token, self._exchange)
            self._providers[user_token] = provider
            while len(self._providers) > self._max:
                self._providers.popitem(last=False)
        else:
            self._providers.move_to_end(user_token)
        task = self._inflight.get(user_token)
        if task is None:
            task = asyncio.ensure_future(provider.get(self._audience))
            self._inflight[user_token] = task
            task.add_done_callback(lambda t, key=user_token: self._done(key, t))
        return await asyncio.shield(task)

    def _done(self, user_token: str, task: asyncio.Future[str]) -> None:
        self._inflight.pop(user_token, None)
        if not task.cancelled():
            task.exception()  # retrieved: every waiter may have timed out before it failed
