"""Storage for Nannos-owned tool access (ADR-0018 point 5) and users' LiteLLM keys.

* ``GroupToolGrantRepository``: which servers (and tools) each group grants. Admin data, an
  ``AuditedRepository``; a user's access is the union over their live groups.
* ``UserGatewayKeyRepository``: each user's LiteLLM virtual key, encrypted. Sign-in state
  like ``user_connections``, so not an ``AuditedRepository``: mint, rotation and revocation
  are audited by ``ToolAccessService`` where they happen, never with the key.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY, TEXT
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.audit import AuditEntityType
from ..models.user import User
from .base import AuditedRepository

#: server -> upstream tool names, ``None`` meaning every tool of the server.
Union = dict[str, frozenset[str] | None]


class GroupToolGrantRepository(AuditedRepository):
    def __init__(self) -> None:
        super().__init__(entity_type=AuditEntityType.TOOL_SERVER_GRANT, table_name="group_tool_grants")

    async def list_for_group(self, db: AsyncSession, group_id: int) -> list[dict[str, Any]]:
        result = await db.execute(
            text("SELECT * FROM group_tool_grants WHERE group_id = :group_id ORDER BY server"), {"group_id": group_id}
        )
        return [dict(row) for row in result.mappings().all()]

    async def get(self, db: AsyncSession, group_id: int, server: str) -> dict[str, Any] | None:
        result = await db.execute(
            text("SELECT * FROM group_tool_grants WHERE group_id = :group_id AND server = :server"),
            {"group_id": group_id, "server": server},
        )
        row = result.mappings().first()
        return dict(row) if row else None

    async def put(
        self, db: AsyncSession, actor: User, group_id: int, server: str, tools: list[str] | None
    ) -> tuple[int, bool]:
        """Create or replace a group's grant of ``server``. Returns ``(id, created)``."""
        existing = await self.get(db, group_id, server)
        if existing is not None:
            if (list(existing["tools"]) if existing["tools"] is not None else None) != tools:
                await self.update(
                    db=db,
                    actor=actor,
                    entity_id=existing["id"],
                    fields={"tools": tools, "updated_at": datetime.now(UTC)},
                )
            return existing["id"], False
        try:
            async with db.begin_nested():
                grant_id = await self.create(
                    db=db,
                    actor=actor,
                    fields={"group_id": group_id, "server": server, "tools": tools, "created_by": actor.id},
                )
        except IntegrityError as e:
            raise ValueError("the group does not exist, or the grant was written concurrently") from e
        return grant_id, True

    async def remove(self, db: AsyncSession, actor: User, group_id: int, server: str) -> bool:
        existing = await self.get(db, group_id, server)
        if existing is None:
            return False
        await self.delete(db=db, actor=actor, entity_id=existing["id"], soft=False)
        return True

    async def union_for_user(self, db: AsyncSession, user_id: str) -> Union:
        """The union of the grants of the user's live groups (a soft-deleted group grants nothing)."""
        result = await db.execute(
            text("""
                SELECT g.server, g.tools
                FROM group_tool_grants g
                JOIN user_groups ug ON ug.id = g.group_id AND ug.deleted_at IS NULL
                JOIN user_group_members m ON m.user_group_id = g.group_id AND m.user_id = :user_id
            """),
            {"user_id": user_id},
        )
        return union_of((row.server, row.tools) for row in result)

    async def grants_for_user(self, db: AsyncSession, user_id: str) -> list[dict[str, Any]]:
        """Each grant of the user's live groups, with the group's name (effective access)."""
        result = await db.execute(
            text("""
                SELECT g.server, g.tools, g.group_id, ug.name AS group_name
                FROM group_tool_grants g
                JOIN user_groups ug ON ug.id = g.group_id AND ug.deleted_at IS NULL
                JOIN user_group_members m ON m.user_group_id = g.group_id AND m.user_id = :user_id
                ORDER BY g.server, ug.name
            """),
            {"user_id": user_id},
        )
        return [dict(row) for row in result.mappings().all()]

    async def member_ids(self, db: AsyncSession, group_id: int) -> list[str]:
        result = await db.execute(
            text("SELECT user_id FROM user_group_members WHERE user_group_id = :group_id"), {"group_id": group_id}
        )
        return [row.user_id for row in result]


def union_of(grants: Any) -> Union:
    """Fold ``(server, tools)`` grants into one access: a server is in when any grant names
    it; every tool when any of its grants is unrestricted, else the union of the subsets."""
    union: Union = {}
    for server, tools in grants:
        if server in union and union[server] is None:
            continue
        if tools is None:
            union[server] = None
        else:
            union[server] = frozenset(tools) | (union.get(server) or frozenset())
    return union


_KEY_COLUMNS = """
    id, user_id, state, key_encrypted, key_alias, grant_digest, projected_at,
    created_at, updated_at, revoke_requested_at, revoke_attempts, expires_at, revoke_not_before
"""


class UserGatewayKeyRepository:
    async def lock_user(self, db: AsyncSession, user_id: str) -> None:
        """Serialise mint/rotate/revoke of one user's key across replicas until the transaction ends."""
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
            {"k": f"nannos.gateway_key:litellm:{user_id}"},
        )

    async def get_active(self, db: AsyncSession, user_id: str) -> dict[str, Any] | None:
        result = await db.execute(
            text(f"SELECT {_KEY_COLUMNS} FROM user_gateway_keys WHERE user_id = :user_id AND state = 'active'"),
            {"user_id": user_id},
        )
        row = result.mappings().first()
        return dict(row) if row else None

    async def list_for_user(self, db: AsyncSession, user_id: str) -> list[dict[str, Any]]:
        result = await db.execute(
            text(f"SELECT {_KEY_COLUMNS} FROM user_gateway_keys WHERE user_id = :user_id ORDER BY created_at"),
            {"user_id": user_id},
        )
        return [dict(row) for row in result.mappings().all()]

    async def insert_active(
        self,
        db: AsyncSession,
        *,
        user_id: str,
        key_encrypted: bytes,
        key_alias: str,
        grant_digest: str,
        expires_at: datetime | None = None,
    ) -> int:
        result = await db.execute(
            text("""
                INSERT INTO user_gateway_keys
                    (user_id, state, key_encrypted, key_alias, grant_digest, projected_at, expires_at)
                VALUES (:user_id, 'active', :key_encrypted, :key_alias, :grant_digest, NOW(), :expires_at)
                RETURNING id
            """),
            {
                "user_id": user_id,
                "key_encrypted": key_encrypted,
                "key_alias": key_alias,
                "grant_digest": grant_digest,
                "expires_at": expires_at,
            },
        )
        return int(result.scalar_one())

    async def set_projected(self, db: AsyncSession, key_id: int, grant_digest: str) -> None:
        await db.execute(
            text("""
                UPDATE user_gateway_keys SET grant_digest = :digest, projected_at = NOW(), updated_at = NOW()
                WHERE id = :id
            """),
            {"id": key_id, "digest": grant_digest},
        )

    async def mark_revoking(self, db: AsyncSession, key_id: int, *, not_before: datetime | None = None) -> None:
        """Mark a key for deletion at the proxy: at once, or not before ``not_before`` (a key
        replaced by its renewal stays valid for its holders until then)."""
        await db.execute(
            text("""
                UPDATE user_gateway_keys
                SET state = 'revoking', revoke_requested_at = NOW(), revoke_not_before = :not_before,
                    updated_at = NOW()
                WHERE id = :id AND state = 'active'
            """),
            {"id": key_id, "not_before": not_before},
        )

    async def retire_renewed_now(self, db: AsyncSession, user_ids: list[str]) -> int:
        """Delete at once (on the next revocation pass) the users' keys that renewal retired but
        left to run out their margin (``revoke_not_before``). A rotation, a revocation or a
        grant change must reach them too: such a key still works and still carries the grant
        it was minted with. Holders that follow ``cache_seconds`` have already moved on."""
        if not user_ids:
            return 0
        stmt = text("""
            UPDATE user_gateway_keys SET revoke_not_before = NULL, updated_at = NOW()
            WHERE user_id = ANY(:ids) AND state = 'revoking' AND revoke_not_before IS NOT NULL
        """).bindparams(bindparam("ids", type_=ARRAY(TEXT)))
        result = await db.execute(stmt, {"ids": list(user_ids)})
        return result.rowcount or 0

    async def retire_group_renewed_now(self, db: AsyncSession, group_id: int) -> int:
        """:meth:`retire_renewed_now` for a group's members."""
        result = await db.execute(
            text("""
                UPDATE user_gateway_keys k SET revoke_not_before = NULL, updated_at = NOW()
                FROM user_group_members m
                WHERE m.user_group_id = :group_id AND k.user_id = m.user_id
                  AND k.state = 'revoking' AND k.revoke_not_before IS NOT NULL
            """),
            {"group_id": group_id},
        )
        return result.rowcount or 0

    async def revoke_user(self, db: AsyncSession, user_id: str) -> list[int]:
        """Mark every active key of a user for revocation, and delete a renewed key still left to
        expire at once too. Returns the ids of the keys that were active."""
        await self.retire_renewed_now(db, [user_id])
        result = await db.execute(
            text("""
                UPDATE user_gateway_keys
                SET state = 'revoking', revoke_requested_at = NOW(), revoke_not_before = NULL, updated_at = NOW()
                WHERE user_id = :user_id AND state = 'active'
                RETURNING id
            """),
            {"user_id": user_id},
        )
        return [row.id for row in result]

    async def mark_dirty(self, db: AsyncSession, user_ids: list[str]) -> int:
        """Mark the users' active keys for re-projection (committed with the change that caused it)."""
        if not user_ids:
            return 0
        stmt = text("""
            UPDATE user_gateway_keys SET grant_digest = NULL, updated_at = NOW()
            WHERE user_id = ANY(:ids) AND state = 'active' AND grant_digest IS NOT NULL
        """).bindparams(bindparam("ids", type_=ARRAY(TEXT)))
        result = await db.execute(stmt, {"ids": list(user_ids)})
        return result.rowcount or 0

    async def mark_group_dirty(self, db: AsyncSession, group_id: int) -> int:
        result = await db.execute(
            text("""
                UPDATE user_gateway_keys k SET grant_digest = NULL, updated_at = NOW()
                FROM user_group_members m
                WHERE m.user_group_id = :group_id AND k.user_id = m.user_id
                  AND k.state = 'active' AND k.grant_digest IS NOT NULL
            """),
            {"group_id": group_id},
        )
        return result.rowcount or 0

    async def claim_dirty(self, db: AsyncSession, limit: int) -> list[dict[str, Any]]:
        """Active keys awaiting projection, locked for this transaction (other replicas skip them)."""
        result = await db.execute(
            text(f"""
                SELECT {_KEY_COLUMNS} FROM user_gateway_keys
                WHERE state = 'active' AND grant_digest IS NULL AND (expires_at IS NULL OR expires_at > NOW())
                ORDER BY updated_at
                LIMIT :limit
                FOR UPDATE SKIP LOCKED
            """),
            {"limit": limit},
        )
        return [dict(row) for row in result.mappings().all()]

    async def claim_active(self, db: AsyncSession, after_id: int, limit: int) -> list[dict[str, Any]]:
        """A page of active keys, joined with their user's status, locked for this transaction."""
        result = await db.execute(
            text("""
                SELECT k.id, k.user_id, k.key_encrypted, k.key_alias, k.grant_digest, k.expires_at,
                       u.status::text AS user_status, u.deleted_at AS user_deleted_at
                FROM user_gateway_keys k
                LEFT JOIN users u ON u.id = k.user_id
                WHERE k.state = 'active' AND k.id > :after
                ORDER BY k.id
                LIMIT :limit
                FOR UPDATE OF k SKIP LOCKED
            """),
            {"after": after_id, "limit": limit},
        )
        return [dict(row) for row in result.mappings().all()]

    async def claim_revoking(self, db: AsyncSession, limit: int) -> list[dict[str, Any]]:
        result = await db.execute(
            text(f"""
                SELECT {_KEY_COLUMNS} FROM user_gateway_keys
                WHERE state = 'revoking' AND (revoke_not_before IS NULL OR revoke_not_before <= NOW())
                ORDER BY revoke_requested_at
                LIMIT :limit
                FOR UPDATE SKIP LOCKED
            """),
            {"limit": limit},
        )
        return [dict(row) for row in result.mappings().all()]

    async def revoke_failed(self, db: AsyncSession, key_id: int) -> None:
        await db.execute(
            text(
                "UPDATE user_gateway_keys SET revoke_attempts = revoke_attempts + 1, updated_at = NOW() WHERE id = :id"
            ),
            {"id": key_id},
        )

    async def delete(self, db: AsyncSession, key_id: int) -> None:
        await db.execute(text("DELETE FROM user_gateway_keys WHERE id = :id"), {"id": key_id})
