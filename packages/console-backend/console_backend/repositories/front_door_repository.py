"""Storage of the MCP front door's per-client profiles (ADR-0018 point 9).

Both tables are admin data written through ``AuditedRepository``. The calls an outside
client makes are not stored here: each is an audit record (``tool_call``) and a usage row,
written by ``FrontDoorService``.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.audit import AuditEntityType
from ..models.user import User
from .base import AuditedRepository

_PROFILE_SELECT = """
    SELECT p.*, (SELECT COUNT(*) FROM front_door_clients c WHERE c.profile_id = p.id) AS client_count
    FROM front_door_profiles p
"""

_CLIENT_SELECT = """
    SELECT c.*, p.name AS profile_name
    FROM front_door_clients c
    JOIN front_door_profiles p ON p.id = c.profile_id
"""


class FrontDoorProfileRepository(AuditedRepository):
    def __init__(self) -> None:
        super().__init__(entity_type=AuditEntityType.FRONT_DOOR_PROFILE, table_name="front_door_profiles")

    async def list_all(self, db: AsyncSession) -> list[dict[str, Any]]:
        result = await db.execute(text(_PROFILE_SELECT + " ORDER BY p.name"))
        return [dict(row) for row in result.mappings().all()]

    async def get_by_id(self, db: AsyncSession, profile_id: int) -> dict[str, Any] | None:
        result = await db.execute(text(_PROFILE_SELECT + " WHERE p.id = :id"), {"id": profile_id})
        row = result.mappings().first()
        return dict(row) if row else None

    async def create_profile(self, db: AsyncSession, actor: User, fields: dict[str, Any]) -> int:
        """Insert a profile. A name that is taken is a ValueError."""
        try:
            async with db.begin_nested():
                return await self.create(db=db, actor=actor, fields={**fields, "created_by": actor.id})
        except IntegrityError as e:
            raise ValueError("a profile with this name already exists") from e

    async def update_profile(self, db: AsyncSession, actor: User, profile_id: int, fields: dict[str, Any]) -> None:
        try:
            async with db.begin_nested():
                await self.update(
                    db=db,
                    actor=actor,
                    entity_id=profile_id,
                    fields={**fields, "updated_at": datetime.now(timezone.utc)},
                )
        except IntegrityError as e:
            raise ValueError("a profile with this name already exists") from e

    async def delete_profile(self, db: AsyncSession, actor: User, profile_id: int) -> None:
        """Delete a profile. One still assigned to a client is a ValueError."""
        try:
            async with db.begin_nested():
                await self.delete(db=db, actor=actor, entity_id=profile_id, soft=False)
        except IntegrityError as e:
            raise ValueError("the profile is assigned to a client; reassign or remove the client first") from e


class FrontDoorClientRepository(AuditedRepository):
    def __init__(self) -> None:
        super().__init__(entity_type=AuditEntityType.FRONT_DOOR_CLIENT, table_name="front_door_clients")

    async def list_all(self, db: AsyncSession) -> list[dict[str, Any]]:
        result = await db.execute(text(_CLIENT_SELECT + " ORDER BY c.display_name, c.id"))
        return [dict(row) for row in result.mappings().all()]

    async def get_by_id(self, db: AsyncSession, client_pk: int) -> dict[str, Any] | None:
        result = await db.execute(text(_CLIENT_SELECT + " WHERE c.id = :id"), {"id": client_pk})
        row = result.mappings().first()
        return dict(row) if row else None

    async def enabled_rules(self, db: AsyncSession) -> list[dict[str, Any]]:
        """Every enabled client rule with its profile, for resolving a caller."""
        result = await db.execute(
            text("""
                SELECT c.id, c.display_name, c.match_kind, c.match_value,
                       p.id AS profile_id, p.name AS profile_name, p.tools, p.risk_ceiling
                FROM front_door_clients c
                JOIN front_door_profiles p ON p.id = c.profile_id
                WHERE c.enabled
            """)
        )
        return [dict(row) for row in result.mappings().all()]

    async def create_client(self, db: AsyncSession, actor: User, fields: dict[str, Any]) -> int:
        """Insert a client rule. A duplicate rule or an unknown profile is a ValueError."""
        try:
            async with db.begin_nested():
                return await self.create(db=db, actor=actor, fields={**fields, "created_by": actor.id})
        except IntegrityError as e:
            raise ValueError(_integrity_message(e)) from e

    async def update_client(self, db: AsyncSession, actor: User, client_pk: int, fields: dict[str, Any]) -> None:
        try:
            async with db.begin_nested():
                await self.update(
                    db=db,
                    actor=actor,
                    entity_id=client_pk,
                    fields={**fields, "updated_at": datetime.now(timezone.utc)},
                )
        except IntegrityError as e:
            raise ValueError(_integrity_message(e)) from e

    async def delete_client(self, db: AsyncSession, actor: User, client_pk: int) -> None:
        await self.delete(db=db, actor=actor, entity_id=client_pk, soft=False)


def _integrity_message(error: IntegrityError) -> str:
    text_ = str(error.orig) if error.orig is not None else ""
    if "profile_id" in text_ or "front_door_profiles" in text_:
        return "profile_id names no profile"
    if "match_unique" in text_:
        return "a client with this match_kind and match_value already exists"
    if "prefix_has_path" in text_:
        return "a redirect_uri_prefix must include the origin and a path"
    return "the client conflicts with an existing one"
