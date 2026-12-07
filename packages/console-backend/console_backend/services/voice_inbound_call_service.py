"""Inbound calls: registration, and the one audited gateway-token mint each registered call allows.

An inbound call has no user token: the voice-agent identifies the caller by caller ID,
registers the call, and asks for a gateway token minted from the user's stored offline token.

What this does and does not stop: it bounds what the voice-agent's credentials can do to one
audited token per registered call. It does not, on its own, prove the call is real; that is
the optional Twilio check (``VOICE_INBOUND_TWILIO_CHECK``).

The audit trail of a mint has two entries. The claim (the call's mint used up) is audited with
the claim itself, so it is on the trail before any token exists. The outcome (``issued``, or
why not) is an event audited here once the exchange is over.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from sqlalchemy.ext.asyncio import AsyncSession

from ..config import config
from ..models.audit import AuditAction, AuditEntityType
from ..models.user import User
from . import twilio_call_check
from .scheduler_token_service import NoOfflineTokenError, OfflineTokenExpiredError

if TYPE_CHECKING:
    from ..repositories.voice_inbound_call_repository import VoiceInboundCallRepository
    from .audit_service import AuditService
    from .scheduler_token_service import SchedulerTokenService
    from .user_service import UserService

logger = logging.getLogger(__name__)


class CallNotVerified(Exception):
    """With the Twilio check on: the CallSid is not a live inbound call from the user's number."""


class NoMintableCall(Exception):
    """The call is not registered for the user, has minted already, or its window has passed."""


class NoUsableOfflineToken(Exception):
    """The user has no stored offline token, or Keycloak refused it."""

    def __init__(self, outcome: str) -> None:
        super().__init__(outcome)
        self.outcome = outcome


class MintFailed(Exception):
    """The token exchange failed for another reason (Keycloak unreachable, refused the exchange)."""

    outcome = "exchange_failed"


class VoiceInboundCallService:
    def __init__(self) -> None:
        self._repo: VoiceInboundCallRepository | None = None
        self._audit_service: AuditService | None = None
        self._token_service: SchedulerTokenService | None = None
        self._user_service: UserService | None = None

    def set_repository(self, repo: VoiceInboundCallRepository) -> None:
        self._repo = repo

    def set_audit_service(self, audit_service: AuditService) -> None:
        self._audit_service = audit_service

    def set_token_service(self, token_service: SchedulerTokenService) -> None:
        self._token_service = token_service

    def set_user_service(self, user_service: UserService) -> None:
        self._user_service = user_service

    @staticmethod
    def _required(dependency, name: str):
        if dependency is None:
            raise RuntimeError(f"{name} not injected into VoiceInboundCallService")
        return dependency

    @property
    def repo(self) -> VoiceInboundCallRepository:
        return self._required(self._repo, "VoiceInboundCallRepository")

    @property
    def audit_service(self) -> AuditService:
        return self._required(self._audit_service, "AuditService")

    @property
    def token_service(self) -> SchedulerTokenService:
        return self._required(self._token_service, "SchedulerTokenService")

    @property
    def user_service(self) -> UserService:
        return self._required(self._user_service, "UserService")

    async def register_call(self, db: AsyncSession, actor: User, call_sid: str, user_id: str) -> None:
        """Register an accepted inbound call; it then allows one gateway-token mint.

        Raises ``CallNotVerified`` (Twilio check on, and the call is not a live inbound call
        from the user's number) or ``CallOwnedByAnotherUser``.
        """
        if config.voice_agent.inbound_twilio_check:
            call = await twilio_call_check.fetch_call(call_sid)
            caller = (
                await self.user_service.get_user_by_phone_number(db, call.from_number)
                if call is not None and call.is_live_inbound and call.from_number
                else None
            )
            if caller is None or caller.id != user_id:
                raise CallNotVerified(call_sid)
        try:
            await self.repo.register(db, actor, call_sid, user_id)
            await db.commit()
        except BaseException:
            await db.rollback()
            raise

    async def mint_gateway_token(self, db: AsyncSession, actor: User, call_sid: str, user_id: str) -> str:
        """The call's one gateway token, minted from the user's stored offline token.

        The mint is claimed first, so an unregistered call is refused whatever the user's
        consent. Once claimed, the outcome is audited on every path: ``issued`` only when the
        token is in hand, and a token is never returned without that entry.

        Raises ``NoMintableCall``, ``NoUsableOfflineToken`` or ``MintFailed``.
        """
        try:
            claimed = await self.repo.claim_mint(
                db,
                actor,
                call_sid,
                user_id,
                window_seconds=config.voice_agent.inbound_call_mint_window_seconds,
            )
            await db.commit()
        except BaseException:
            await db.rollback()
            raise
        if not claimed:
            raise NoMintableCall(call_sid)

        audience = config.mcp_gateway.client_id
        outcome = "error"
        try:
            token = await self._exchange(db, user_id, audience)
            outcome = "issued"
        except (NoUsableOfflineToken, MintFailed) as exc:
            outcome = exc.outcome
            raise
        finally:
            await self._audit_outcome(db, actor, call_sid, user_id, audience=audience, outcome=outcome)
        return token

    async def _exchange(self, db: AsyncSession, user_id: str, audience: str) -> str:
        tokens = self.token_service
        if not await tokens.has_consent(db, user_id):
            raise NoUsableOfflineToken("no_consent")
        try:
            return await tokens.get_exchanged_token(db, user_id, audience=audience)
        except OfflineTokenExpiredError as exc:
            # Keycloak refused the stored token: count it as absent from now on.
            await tokens.mark_expired(db, user_id, exc.stored_at)
            raise NoUsableOfflineToken("offline_token_expired") from exc
        except NoOfflineTokenError as exc:
            raise NoUsableOfflineToken("no_consent") from exc
        except Exception as exc:
            status_code = getattr(getattr(exc, "response", None), "status_code", None)
            logger.error(
                "Failed to mint MCP gateway token for user %s: %s %s",
                user_id,
                type(exc).__name__,
                status_code or "",
            )
            raise MintFailed() from exc

    async def _audit_outcome(
        self,
        db: AsyncSession,
        actor: User,
        call_sid: str,
        user_id: str,
        *,
        audience: str,
        outcome: str,
    ) -> None:
        """Audit a claimed mint's outcome. An ``issued`` entry that cannot be written fails the
        request (no token leaves without it); any other is logged and dropped, so the error
        that ended the mint is the one the caller sees. The claim is on the trail either way."""
        try:
            if outcome != "issued":
                # The exchange may have left the session mid-failure. Nothing of the mint is
                # pending in it: the claim, mark_expired and a rotated offline token are
                # committed by then.
                await db.rollback()
            await self.audit_service.log_action(
                db=db,
                actor=actor,
                entity_type=AuditEntityType.VOICE_SESSION,
                entity_id=call_sid,
                action=AuditAction.ISSUE_TOKEN,
                changes={
                    "after": {
                        "call_sid": call_sid,
                        "user_id": user_id,
                        "audience": audience,
                        "outcome": outcome,
                    }
                },
            )
            await db.commit()
        except Exception:
            await db.rollback()
            if outcome == "issued":
                raise
            logger.exception("Could not audit the %s outcome of call %s's mint", outcome, call_sid)
