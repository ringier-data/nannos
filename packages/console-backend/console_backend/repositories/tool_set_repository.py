"""Repository for tool sets (audited admin data) and who may use them."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.audit import AuditAction, AuditEntityType
from ..models.tool_set import ToolSet, ToolSetCreate, ToolSetGroup, ToolSetUpdate, UserToolSet
from ..models.user import User
from .base import AuditedRepository

logger = logging.getLogger(__name__)

# A set's groups, without the ones deleted since (user_groups is soft-deleted).
_GROUPS = """
    COALESCE((
        SELECT json_agg(json_build_object('id', g.id, 'name', g.name) ORDER BY g.name)
        FROM tool_set_groups tsg
        JOIN user_groups g ON g.id = tsg.user_group_id AND g.deleted_at IS NULL
        WHERE tsg.tool_set_id = ts.id
    ), '[]'::json) AS groups
"""
# Whether :user_id is a member of one of the set's groups.
_MEMBER = """
    EXISTS (
        SELECT 1
        FROM tool_set_groups tsg
        JOIN user_groups g ON g.id = tsg.user_group_id AND g.deleted_at IS NULL
        JOIN user_group_members m ON m.user_group_id = g.id
        WHERE tsg.tool_set_id = ts.id AND m.user_id = :user_id
    )
"""


class UnknownGroups(ValueError):
    """A write named groups that do not exist."""


def _row_to_set(row: Any) -> ToolSet:
    return ToolSet(
        id=row["id"],
        slug=row["slug"],
        name=row["name"],
        description=row["description"],
        tools=list(row["tools"] or []),
        groups=[ToolSetGroup(**g) for g in (row["groups"] or [])],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _row_to_user_set(row: Any) -> UserToolSet:
    return UserToolSet(
        slug=row["slug"], name=row["name"], description=row["description"], tool_count=len(row["tools"] or [])
    )


class ToolSetRepository(AuditedRepository):
    def __init__(self) -> None:
        super().__init__(entity_type=AuditEntityType.TOOL_SET, table_name="tool_sets")

    # ------------------------------------------------------------------ administrators

    async def list_all(self, db: AsyncSession) -> list[ToolSet]:
        result = await db.execute(text(f"SELECT ts.*, {_GROUPS} FROM tool_sets ts ORDER BY ts.name, ts.slug"))
        return [_row_to_set(row) for row in result.mappings().all()]

    async def get_by_id(self, db: AsyncSession, set_id: int) -> ToolSet | None:
        result = await db.execute(text(f"SELECT ts.*, {_GROUPS} FROM tool_sets ts WHERE ts.id = :id"), {"id": set_id})
        row = result.mappings().first()
        return _row_to_set(row) if row else None

    async def create_set(self, db: AsyncSession, actor: User, data: ToolSetCreate) -> ToolSet:
        """Create a set. A slug already taken is a ValueError; unknown groups, UnknownGroups."""
        group_ids = await self._existing_groups(db, data.group_ids)
        now = datetime.now(timezone.utc)
        fields: dict[str, Any] = {
            "slug": data.slug,
            "name": data.name,
            "description": data.description,
            "tools": data.tools,
            "created_by": actor.id,
            "created_at": now,
            "updated_at": now,
        }
        try:
            # SAVEPOINT: a duplicate slug rolls back only this INSERT, so the caller's
            # transaction stays usable for the 409 it answers with.
            async with db.begin_nested():
                set_id: int = await self.create(db=db, actor=actor, fields=fields)
        except IntegrityError as e:
            raise ValueError(f"A tool set with the slug {data.slug!r} already exists") from e
        await self._set_groups(db, actor, set_id, group_ids)
        created = await self.get_by_id(db, set_id)
        assert created is not None
        return created

    async def update_set(self, db: AsyncSession, actor: User, set_id: int, data: ToolSetUpdate) -> ToolSet | None:
        """Partial update. None when the set does not exist; unknown groups, UnknownGroups."""
        current = await self.get_by_id(db, set_id)
        if current is None:
            return None
        group_ids = None if data.group_ids is None else await self._existing_groups(db, data.group_ids)
        # Only what differs is written: the console's form sends every field on each save, and
        # a save that changes nothing must leave no audit record.
        fields: dict[str, Any] = {}
        for attr in ("name", "tools"):
            value = getattr(data, attr)
            if value is not None and value != getattr(current, attr):
                fields[attr] = value
        # The one nullable field: an explicit null clears it, an omitted field keeps it.
        if "description" in data.model_fields_set and data.description != current.description:
            fields["description"] = data.description
        groups_changed = group_ids is not None and group_ids != sorted(g.id for g in current.groups)
        if fields or groups_changed:
            fields["updated_at"] = datetime.now(timezone.utc)
            await self.update(db=db, actor=actor, entity_id=set_id, fields=fields)
        if groups_changed:
            assert group_ids is not None
            await self._set_groups(db, actor, set_id, group_ids, before=sorted(g.id for g in current.groups))
        return await self.get_by_id(db, set_id)

    async def delete_set(self, db: AsyncSession, actor: User, set_id: int) -> bool:
        if await self.get_by_id(db, set_id) is None:
            return False
        await self.delete(db=db, actor=actor, entity_id=set_id, soft=False)
        return True

    async def _existing_groups(self, db: AsyncSession, group_ids: list[int]) -> list[int]:
        wanted = sorted(set(group_ids))
        if not wanted:
            return []
        result = await db.execute(
            text("SELECT id FROM user_groups WHERE id = ANY(:ids) AND deleted_at IS NULL"), {"ids": wanted}
        )
        found = {row[0] for row in result.all()}
        missing = [g for g in wanted if g not in found]
        if missing:
            raise UnknownGroups(f"Unknown group ids: {', '.join(str(g) for g in missing)}")
        return wanted

    async def _set_groups(
        self, db: AsyncSession, actor: User, set_id: int, group_ids: list[int], *, before: list[int] | None = None
    ) -> None:
        """Replace the set's groups; the change is one audit record of its own. ``before`` is
        what the set showed (its groups that still exist): rows of groups deleted since go too."""
        if not group_ids and before is None:
            return  # a new set with no group: nothing to write
        await db.execute(text("DELETE FROM tool_set_groups WHERE tool_set_id = :id"), {"id": set_id})
        if group_ids:
            await db.execute(
                text(
                    "INSERT INTO tool_set_groups (tool_set_id, user_group_id) "
                    "SELECT :id, group_id FROM unnest(CAST(:group_ids AS INTEGER[])) AS g(group_id)"
                ),
                {"id": set_id, "group_ids": group_ids},
            )
        await self.audit_service.log_action(
            db=db,
            actor=actor,
            entity_type=self.entity_type,
            entity_id=str(set_id),
            action=AuditAction.UPDATE,
            changes={"before": {"group_ids": before or []}, "after": {"group_ids": group_ids}},
        )

    # ------------------------------------------------------------------------- users

    async def list_for_user(self, db: AsyncSession, user_id: str) -> list[UserToolSet]:
        """The sets assigned to one of the user's groups."""
        result = await db.execute(
            text(f"SELECT ts.* FROM tool_sets ts WHERE {_MEMBER} ORDER BY ts.name, ts.slug"), {"user_id": user_id}
        )
        return [_row_to_user_set(row) for row in result.mappings().all()]

    async def get_for_user(self, db: AsyncSession, user_id: str, slug: str) -> UserToolSet | None:
        """The set with this slug, if it is assigned to one of the user's groups."""
        result = await db.execute(
            text(f"SELECT ts.* FROM tool_sets ts WHERE ts.slug = :slug AND {_MEMBER}"),
            {"slug": slug, "user_id": user_id},
        )
        row = result.mappings().first()
        return _row_to_user_set(row) if row else None

    async def get_entries_for_user(self, db: AsyncSession, user_id: str, slug: str) -> list[str] | None:
        """The entries of the set with this slug, if it is assigned to one of the user's groups
        (the same check as :meth:`get_for_user`)."""
        result = await db.execute(
            text(f"SELECT ts.tools FROM tool_sets ts WHERE ts.slug = :slug AND {_MEMBER}"),
            {"slug": slug, "user_id": user_id},
        )
        row = result.mappings().first()
        return list(row["tools"] or []) if row else None
