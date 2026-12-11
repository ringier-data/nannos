"""The front-door token trade (ADR-0018 Amendment 10): an outside app's front-door token for
the user's token with the tool-gateway's audience.

The tool-gateway serves the MCP front door. It never passes an app's front-door token on: it
hands it here, authenticated as itself, and gets back a token for its own audience minted from
the user's vaulted offline token (refresh, then RFC 8693 exchange with the optional client
scope that adds that audience). It can therefore mint only for someone whose valid front-door
token it holds. Every mint is an audit record (the app, the audience; never a token or an
e-mail).
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
from ringier_a2a_sdk.auth import JWTValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import config
from ..models.audit import AuditAction, AuditEntityType
from ..models.tool_gateway import FrontDoorTokenResponse
from ..models.user import UserStatus
from ..utils.jwt_validators import get_jwt_validator, is_access_token
from .front_door_client_names import front_door_client_name
from .scheduler_token_service import NoOfflineTokenError, OfflineTokenExpiredError, _is_invalid_grant

logger = logging.getLogger(__name__)

INVALID_FRONT_DOOR_TOKEN = "invalid_front_door_token"
USER_UNKNOWN = "user_unknown"
USER_INACTIVE = "user_inactive"
SIGN_IN_REQUIRED = "sign_in_required"
IDENTITY_PROVIDER_UNAVAILABLE = "identity_provider_unavailable"


class FrontDoorTokenRefusal(Exception):
    """The trade is refused: ``status_code`` and the ``{"code", "message"}`` answer."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


def _sign_in_message() -> str:
    return (
        "Nannos needs you to sign in to its console once before your tools work here "
        f"(the same sign-in scheduled jobs use): {config.console_sign_in_url}"
    )


async def validate_front_door_token(token: str) -> dict[str, Any]:
    """The claims of a front-door token: issued by ``OIDC_ISSUER``, for exactly the front
    door's audience (``FRONT_DOOR_AUDIENCE``), an access token of a person naming a subject
    and a client. Anything else is a 401 ``invalid_front_door_token`` refusal."""
    from ..dependencies import token_is_service_account

    audience = config.front_door_audience

    def refused(reason: str) -> FrontDoorTokenRefusal:
        logger.info("Front-door token refused (%s)", reason)
        return FrontDoorTokenRefusal(401, INVALID_FRONT_DOOR_TOKEN, "The front-door token is not valid.")

    try:
        claims = await get_jwt_validator(issuer=config.oidc.issuer, expected_aud=audience).validate(token.strip())
    except JWTValidationError as e:
        # The reason class only: the message can quote claims.
        raise refused(type(e).__name__) from None
    if not is_access_token(claims):
        raise refused("not an access token")
    # Exactly the front door's audience: a token naming further audiences would be good there too.
    aud = claims.get("aud")
    if (aud if isinstance(aud, list) else [aud]) != [audience]:
        raise refused("audience is not exactly the front door's")
    if not claims.get("sub") or not claims.get("azp"):
        raise refused("no sub or azp")
    if token_is_service_account(claims):
        raise refused("a service account's token")
    return claims


class FrontDoorTokenService:
    def __init__(
        self,
        *,
        user_service: Any,
        token_service: Any,
        audit_service: Any,
        client_name: Callable[[str], Awaitable[str | None]] = front_door_client_name,
    ) -> None:
        self._users = user_service
        self._tokens = token_service
        self._audit = audit_service
        self._client_name = client_name

    async def trade(self, db: AsyncSession, front_door_token: str, *, caller: str) -> FrontDoorTokenResponse:
        """The user's ``tool-gateway`` token for a valid front-door token, audited.

        Raises :class:`FrontDoorTokenRefusal`.
        """
        claims = await validate_front_door_token(front_door_token)
        app_client = str(claims["azp"])
        user = await self._users.get_user_by_sub(db, str(claims["sub"]))
        if user is None:
            raise FrontDoorTokenRefusal(404, USER_UNKNOWN, _sign_in_message())
        if user.status != UserStatus.ACTIVE:
            status = user.status.value if isinstance(user.status, UserStatus) else str(user.status)
            raise FrontDoorTokenRefusal(403, USER_INACTIVE, f"Your Nannos account is {status}.")
        audience = config.tool_gateway.audience
        try:
            data = await self._tokens.get_exchanged_token_response(
                db, user.id, audience, scope=config.tool_gateway.scope
            )
        except OfflineTokenExpiredError as e:
            # Dead for good (30 days idle, revoked): marked, so the console shows it as absent too.
            await self._tokens.mark_expired(db, user.id, e.stored_at)
            await db.commit()
            raise FrontDoorTokenRefusal(409, SIGN_IN_REQUIRED, _sign_in_message()) from None
        except NoOfflineTokenError:
            raise FrontDoorTokenRefusal(409, SIGN_IN_REQUIRED, _sign_in_message()) from None
        except httpx.HTTPStatusError as e:
            if _is_invalid_grant(e):
                raise FrontDoorTokenRefusal(409, SIGN_IN_REQUIRED, _sign_in_message()) from None
            logger.error(
                "Front-door trade for user %s: the identity provider refused the %s exchange (%s)",
                user.id,
                audience,
                e.response.status_code,
            )
            raise _unavailable() from None
        except httpx.HTTPError as e:
            logger.warning(
                "Front-door trade for user %s: identity provider unreachable (%s)", user.id, type(e).__name__
            )
            raise _unavailable() from None
        except Exception:  # noqa: BLE001 - e.g. the vault's KMS; the same answer to the gateway
            logger.exception("Front-door trade for user %s failed", user.id)
            raise _unavailable() from None

        details: dict[str, Any] = {"oauth_client": app_client, "audience": audience}
        if name := await self._client_name(app_client):
            details["client_name"] = name
        await self._audit.log_action(
            db=db,
            actor=user,
            entity_type=AuditEntityType.FRONT_DOOR_CLIENT,
            entity_id=app_client,
            action=AuditAction.TOKEN_ISSUE,
            changes=details,
        )
        await db.commit()
        logger.info("Front-door token for user %s via client %s minted for %s", user.id, app_client, caller)
        return FrontDoorTokenResponse(
            access_token=str(data["access_token"]),
            expires_in=int(data.get("expires_in") or 0),
            user_id=user.id,
        )


def _unavailable() -> FrontDoorTokenRefusal:
    return FrontDoorTokenRefusal(
        502, IDENTITY_PROVIDER_UNAVAILABLE, "Nannos could not reach its identity provider; try again shortly."
    )
