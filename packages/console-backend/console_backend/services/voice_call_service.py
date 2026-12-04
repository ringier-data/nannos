"""Inbound calls the voice-agent registered, so a user-scoped gateway token is minted only
for a call that is live.

An inbound call has no user token: the voice-agent identifies the caller by caller ID and
asks console-backend for a gateway token minted from the user's stored offline token. That
mint is tied to a call the voice-agent registered when it accepted the call, still active and
younger than ``max_seconds``; the media stream's end marks it ended, and the age limit covers
a missed end.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)


class CallOwnedByAnotherUser(Exception):
    """The CallSid is already registered for a different user."""


class VoiceCallService:
    async def register(self, db: AsyncSession, call_sid: str, user_id: str) -> None:
        """Register an inbound call for ``user_id``; idempotent for the same user."""
        await db.execute(
            text(
                "INSERT INTO voice_inbound_calls (call_sid, user_id) VALUES (:sid, :uid) "
                "ON CONFLICT (call_sid) DO NOTHING"
            ),
            {"sid": call_sid, "uid": user_id},
        )
        owner = (
            await db.execute(text("SELECT user_id FROM voice_inbound_calls WHERE call_sid = :sid"), {"sid": call_sid})
        ).scalar_one()
        if owner != user_id:
            await db.rollback()
            raise CallOwnedByAnotherUser(call_sid)
        await db.commit()

    async def end(self, db: AsyncSession, call_sid: str) -> None:
        """Mark the call ended (idempotent; an unknown CallSid is ignored)."""
        await db.execute(
            text(
                "UPDATE voice_inbound_calls SET status = 'ended', ended_at = NOW() "
                "WHERE call_sid = :sid AND status = 'active'"
            ),
            {"sid": call_sid},
        )
        await db.commit()

    async def is_live(self, db: AsyncSession, call_sid: str, user_id: str, *, max_seconds: int) -> bool:
        """Whether ``call_sid`` is registered for ``user_id``, active and younger than ``max_seconds``."""
        row = (
            (
                await db.execute(
                    text("SELECT user_id, status, created_at FROM voice_inbound_calls WHERE call_sid = :sid"),
                    {"sid": call_sid},
                )
            )
            .mappings()
            .first()
        )
        if row is None or row["user_id"] != user_id or row["status"] != "active":
            return False
        created = row["created_at"]
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) - created <= timedelta(seconds=max_seconds)
