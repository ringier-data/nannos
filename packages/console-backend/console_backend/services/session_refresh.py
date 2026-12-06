"""Refreshing a console session's tokens: the one place that does it.

At sign-in the session and the scheduler's vault get the same offline refresh token. When
the session's access token runs out, the session's refresh token is refreshed, the result is
written back to the session, and Keycloak's rotated refresh token also keeps the vaulted
copy fresh (``SchedulerTokenService.store_session_rotation``).

Everything here is keyed on the session's OWNER (``session.user_id``), never on the
request's user: while an admin impersonates someone, the request's user is the impersonated
one but the session, and so the refresh token, is the admin's own. Feeding the vault by the
request's user would put the admin's token into the impersonated user's vault, and their
scheduled jobs and broker mints would then run as the admin.
"""

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from ..models.session import StoredSession
    from .scheduler_token_service import SchedulerTokenService
    from .session_service import SessionService

logger = logging.getLogger(__name__)


class _RefreshingClient(Protocol):
    async def refresh_token(self, refresh_token: str) -> dict[str, Any]: ...


@dataclass(frozen=True)
class RefreshedSession:
    """What a refresh produced, for the caller's in-memory state."""

    access_token: str
    access_token_expires_at: datetime
    refresh_token: str


async def refresh_session_tokens(
    *,
    session_id: str,
    session: "StoredSession",
    session_service: "SessionService",
    oauth_client: _RefreshingClient,
    token_service: "SchedulerTokenService | None",
) -> RefreshedSession:
    """Refresh *session*'s tokens, write them back to it, and feed the owner's vault.

    Raises whatever the refresh raises: without a new access token the caller has nothing.
    Writing back and feeding the vault are best effort. The session keeps a refresh token
    that still works if the write-back fails (a refresh does not revoke the token it used),
    and ``store_session_rotation`` never raises.
    """
    refreshed = await oauth_client.refresh_token(session.refresh_token)
    now = datetime.now(timezone.utc)
    access_token = refreshed["access_token"]
    expires_at = now + timedelta(seconds=int(refreshed["expires_in"]))
    # The OIDC client hands back the token it sent when Keycloak returns none.
    refresh_token = refreshed.get("refresh_token") or session.refresh_token

    try:
        await session_service.update_session(
            session_id=session_id,
            user_id=session.user_id,
            access_token=access_token,
            access_token_expires_at=expires_at,
            refresh_token=refresh_token,
            # The OIDC client returns "" when the IdP sends no id_token; keep the stored one,
            # which logout needs as its id_token_hint.
            id_token=refreshed.get("id_token") or session.id_token,
            issued_at=now,
        )
    except Exception as exc:  # noqa: BLE001 — the refresh itself has succeeded
        logger.warning(
            "Could not write the refreshed tokens back to the session of user %s (%s)",
            session.user_id,
            type(exc).__name__,
        )

    # Only a token Keycloak actually rotated: the one sent may be older than the vaulted one.
    if token_service is not None and refresh_token != session.refresh_token:
        await token_service.store_session_rotation(session.user_id, refresh_token)

    return RefreshedSession(access_token=access_token, access_token_expires_at=expires_at, refresh_token=refresh_token)
