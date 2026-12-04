"""Nannos-held credentials on console-backend's OWN tool calls (ADR-0018 Contract 4).

The agents get a user's upstream access token over HTTP (``POST /api/v1/connections/
{server}/access-token``). console-backend holds the connections itself, so its own tool
calls — a watch's check, the console's tool invoke — ask its connections service in
process instead, through the same ``upstream_headers(server, user_ctx)`` seam
(``ringier_a2a_sdk.tools.UpstreamHeaders``) and the same single refresh-and-retry
(``call_with_upstream_retry``).

Without this a watch on a Nannos-held server called the tool with no credential, parked
``not_connected``, was released when the owner connected, and parked again on the next
poll — for ever.

``user_ctx`` is the user the call runs as: a :class:`User`, or a user id (a watch knows
its subscriber's id). Every token handed out is audited like an HTTP one, with this
backend's client id as the caller.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from ringier_a2a_sdk.auth.need_credentials import HOLDER_NANNOS, NeedCredentialsError
from ringier_a2a_sdk.tools import GatewayRegistry, UpstreamCredentialsError
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import config
from ..models.connection import AccessTokenRequest
from ..models.user import User, UserStatus
from .connection_service import UNKNOWN_SERVER, ConnectionRefusal, ConnectionService, NeedCredentialsRefusal
from .tool_gateways import ServerOwners, ToolRoutingError
from .tool_gateways import owners as default_owners
from .tool_gateways import registry as default_registry

logger = logging.getLogger(__name__)


class InProcessConnectionsProvider:
    """The ``nannos`` provider for calls made by console-backend itself."""

    def __init__(
        self,
        *,
        connection_service: ConnectionService,
        session_factory: Callable[[], Any],
        user_service: Any,
        registry: Callable[[], GatewayRegistry] = default_registry,
        owners: ServerOwners = default_owners,
        min_ttl_seconds: int = 60,
    ) -> None:
        self._service = connection_service
        self._session_factory = session_factory
        self._users = user_service
        self._registry = registry
        self._owners = owners
        self._min_ttl = min_ttl_seconds

    def holds(self, server: str) -> bool:
        """Whether ``server``'s connections are Nannos-held in this deployment, as far as
        configuration says (a server two dynamic gateways might serve is answered per call)."""
        return self._registry().connections_holder_for(server) == HOLDER_NANNOS

    async def __call__(self, server: str, user_ctx: Any) -> dict[str, str]:
        return await self._headers(server, user_ctx, force_refresh=False)

    async def refresh(self, server: str, user_ctx: Any) -> dict[str, str]:
        """A token minted now: the tool server rejected the last one."""
        return await self._headers(server, user_ctx, force_refresh=True)

    def invalidate(self, server: str, user_ctx: Any = None) -> None:
        """Nothing to do here: the connections service caches the handed-out token
        (``cached_access_token``) and drops it on refresh, expiry and disconnect."""

    async def _headers(self, server: str, user_ctx: Any, *, force_refresh: bool) -> dict[str, str]:
        gateway = self._registry().gateway_for(server)
        if gateway is None:
            # Two gateways list their servers dynamically (Gatana next to LiteLLM): which one
            # serves this server depends on the user, asked as the agents ask.
            try:
                gateway = await self._owners.gateway_for(server, user_id=_user_id_of(user_ctx))
            except ToolRoutingError as e:
                raise UpstreamCredentialsError(str(e)) from None
        if gateway is None or gateway.connections_holder_for(server) != HOLDER_NANNOS:
            return {}
        # A session of its own: the connections service commits (its audit row, a
        # refreshed token), and the caller's transaction must not be committed with it.
        async with self._session_factory() as db:
            user = await self._user(db, user_ctx)
            try:
                served = await self._service.cached_access_token(
                    db,
                    user,
                    server,
                    AccessTokenRequest(force_refresh=force_refresh, min_ttl_seconds=self._min_ttl),
                    config.oidc.client_id,
                )
            except NeedCredentialsRefusal as e:
                logger.info("Connection of user %s to %s needs the user (%s)", user.id, server, e.body.reason.value)
                raise NeedCredentialsError(e.body) from None
            except ConnectionRefusal as e:
                if e.code == UNKNOWN_SERVER:
                    # No connection server by that name: Nannos does not hold this server's
                    # logins (no per-user login, or a shared key the gateway adds), so it is
                    # called without an upstream credential. Holder-as-data: an admin adding
                    # a server needs no restart.
                    return {}
                logger.warning("No token for user %s on %s (%s)", user.id, server, e.status_code)
                raise UpstreamCredentialsError(f"No {server} token could be had ({e.status_code})") from None
        return gateway.upstream_credential_headers(server, served.access_token)

    async def _user(self, db: AsyncSession, user_ctx: Any) -> User:
        if isinstance(user_ctx, User):
            return user_ctx
        user = await self._users.get_user(db, str(user_ctx)) if isinstance(user_ctx, str) and user_ctx else None
        if user is None or user.status != UserStatus.ACTIVE:
            raise UpstreamCredentialsError("The call runs as no active user, so no connection can be used")
        return user


def _user_id_of(user_ctx: Any) -> str | None:
    if isinstance(user_ctx, User):
        return user_ctx.id
    return user_ctx if isinstance(user_ctx, str) and user_ctx else None
