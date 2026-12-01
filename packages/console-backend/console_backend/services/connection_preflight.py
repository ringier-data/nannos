"""Pre-flight for scheduled jobs on Nannos-held servers (ADR-0018 point 4, "Pre-flight").

Nannos knows before calling whether a user has connected a server whose logins it holds,
so a scheduled job is checked up front instead of failing (or parking) on its first call:

* creating, subscribing to, copying or switching on a job is refused with a 400 carrying
  the connect link, as ADR-0011 point 6 does for a missing offline token, so the
  task-scheduler agent can relay it (``SchedulerService``);
* before each run, a subscriber who is not connected has the subscription held
  (``PauseCode.AWAITING_CONNECTION``), and connecting releases it (``SchedulerEngine``,
  the connections router).

A job's tools are its watch's ``check_tool`` and its sub-agent's ``mcp_tools``. Only
servers whose gateway entry gives them the ``nannos`` holder AND that are registered (and
enabled) as connection servers count: Nannos holds no login for anything else. An expired
connection is not connected. Which gateway serves a server can depend on the user (Gatana
next to LiteLLM); it is then asked for the job's subscriber (``tool_gateways.ServerOwners``).
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable

from ringier_a2a_sdk.auth.need_credentials import HOLDER_NANNOS
from ringier_a2a_sdk.tools import GatewayRegistry, ToolRef, is_tool_key, split_prefixed_name
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import config
from ..repositories.connection_repository import UserConnectionRepository
from .connection_service import ConnectionService
from .tool_gateways import ServerOwners, ToolRoutingError
from .tool_gateways import owners as default_owners
from .tool_gateways import registry as default_registry

logger = logging.getLogger(__name__)


class ConnectionRequiredError(ValueError):
    """A job's tools need a Nannos-held connection the user has not made.

    A ValueError, like ``SchedulerNotReadyError``: every router answers it with a 400
    whose detail — the connect link included — the task-scheduler agent relays.
    """

    def __init__(self, servers: list[str]) -> None:
        self.servers = servers
        links = "; ".join(f"{s}: {ConnectionService.connect_url(s)}" for s in servers)
        named = ", ".join(servers)
        super().__init__(
            f"This job uses {named}, which you have not connected to Nannos, so it could not run under your "
            f"account. Connect it ({links}) and then try again."
        )

    @property
    def server(self) -> str:
        return self.servers[0]


class ConnectionPreflight:
    """Which Nannos-held servers a set of tools needs, and which of them a user lacks."""

    def __init__(
        self,
        *,
        connection_repo: UserConnectionRepository | None = None,
        registry: Callable[[], GatewayRegistry] = default_registry,
        owners: ServerOwners = default_owners,
    ) -> None:
        self._connections = connection_repo or UserConnectionRepository()
        self._registry = registry
        self._owners = owners

    def enabled(self) -> bool:
        """Whether anything can be Nannos-held here at all; otherwise every check is free."""
        if not config.connections.enabled:
            return False
        try:
            return self._registry().uses_nannos_connections
        except ValueError:  # a misconfigured TOOL_GATEWAYS is refused loudly elsewhere
            return False

    async def _nannos_held(self, server: str, user_id: str) -> bool:
        gateway = self._registry().gateway_for(server)
        if gateway is None:
            try:
                gateway = await self._owners.gateway_for(server, user_id=user_id)
            except ToolRoutingError as e:
                # Registered as a Nannos-held server and nobody can say otherwise right now:
                # the job needs the connection (a connected user is never refused for it).
                logger.warning(
                    "Pre-flight cannot place %s for user %s (%s); treating it as Nannos-held", server, user_id, e
                )
                return True
        return gateway is not None and gateway.connections_holder_for(server) == HOLDER_NANNOS

    async def missing(self, db: AsyncSession, user_id: str, tools: Iterable[str | None]) -> list[str]:
        """The Nannos-held servers ``tools`` use that ``user_id`` has not connected
        (or whose connection expired), sorted. Empty when there is nothing to check."""
        entries = [t for t in tools if isinstance(t, str) and t.strip()]
        if not entries or not self.enabled():
            return []
        rows = await self._connections.list_for_user(db, user_id)
        registered = {row["server"]: row["state"] for row in rows if await self._nannos_held(row["server"], user_id)}
        if not registered:
            return []
        needed: set[str] = set()
        for entry in entries:
            ref = ToolRef.try_parse(entry) if is_tool_key(entry) else split_prefixed_name(entry, registered)
            if ref is not None and ref.server in registered:
                needed.add(ref.server)
        # A row's state is None (never connected), "expired", or connected.
        return sorted(s for s in needed if registered[s] is None or registered[s] == "expired")

    async def require(self, db: AsyncSession, user_id: str, tools: Iterable[str | None]) -> None:
        """Raise :class:`ConnectionRequiredError` naming what ``user_id`` must connect."""
        missing = await self.missing(db, user_id, tools)
        if missing:
            raise ConnectionRequiredError(missing)
