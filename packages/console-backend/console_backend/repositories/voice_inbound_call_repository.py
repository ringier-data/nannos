"""Inbound calls the voice-agent registered, and the one gateway-token mint each allows.

An inbound call has no user token: the voice-agent identifies the caller by caller ID and asks
console-backend for a gateway token minted from the user's stored offline token. Each
registered call allows exactly one mint, within ``window_seconds`` of its registration.

Every write here is audited in the same transaction as the write itself (actor: the
voice-agent service principal); the caller owns the transaction. The flow around these writes
(the Twilio check, the token exchange and its audited outcome) is ``VoiceInboundCallService``.
"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.audit import AuditAction, AuditEntityType
from ..models.user import User
from .base import AuditedRepository

#: Registrations older than this are deleted on the next registration (they can no longer mint).
_KEEP = "1 day"


class CallOwnedByAnotherUser(Exception):
    """The CallSid is already registered for a different user."""


class VoiceInboundCallRepository(AuditedRepository):
    def __init__(self) -> None:
        super().__init__(entity_type=AuditEntityType.VOICE_SESSION, table_name="voice_inbound_calls")

    async def register(self, db: AsyncSession, actor: User, call_sid: str, user_id: str) -> None:
        """Register an inbound call for ``user_id``; idempotent for the same user.

        Raises ``CallOwnedByAnotherUser`` when the CallSid is registered for someone else.
        """
        await db.execute(text(f"DELETE FROM voice_inbound_calls WHERE created_at < NOW() - INTERVAL '{_KEEP}'"))
        owner = (
            await db.execute(
                text(
                    "INSERT INTO voice_inbound_calls (call_sid, user_id) VALUES (:sid, :uid) "
                    "ON CONFLICT (call_sid) DO UPDATE SET call_sid = EXCLUDED.call_sid RETURNING user_id"
                ),
                {"sid": call_sid, "uid": user_id},
            )
        ).scalar_one()
        if owner != user_id:
            raise CallOwnedByAnotherUser(call_sid)
        await self.audit_service.log_action(
            db=db,
            actor=actor,
            entity_type=self.entity_type,
            entity_id=call_sid,
            action=AuditAction.CREATE,
            changes={"after": {"call_sid": call_sid, "user_id": user_id}},
        )

    async def claim_mint(
        self,
        db: AsyncSession,
        actor: User,
        call_sid: str,
        user_id: str,
        *,
        window_seconds: int,
    ) -> bool:
        """Use the call's one mint: True when ``call_sid`` is registered for ``user_id``, has not
        minted yet and was registered within ``window_seconds``.

        The claim is audited with it, so once committed a used mint is on the audit trail
        whatever happens to the token exchange that follows.
        """
        minted_at = (
            await db.execute(
                text(
                    "UPDATE voice_inbound_calls SET minted_at = NOW() "
                    "WHERE call_sid = :sid AND user_id = :uid AND minted_at IS NULL "
                    "AND created_at > NOW() - make_interval(secs => :window) RETURNING minted_at"
                ),
                {"sid": call_sid, "uid": user_id, "window": window_seconds},
            )
        ).scalar_one_or_none()
        if minted_at is None:
            return False
        await self.audit_service.log_action(
            db=db,
            actor=actor,
            entity_type=self.entity_type,
            entity_id=call_sid,
            action=AuditAction.UPDATE,
            changes={
                "before": {"minted_at": None},
                "after": {
                    "call_sid": call_sid,
                    "user_id": user_id,
                    "minted_at": minted_at.isoformat(),
                },
            },
        )
        return True
