"""Repositories for service accounts and resource grants (ADR-0019), audited."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.audit import AuditEntityType
from ..models.service_account import (
    ROLE_RANK,
    GrantRole,
    PlatformRole,
    PrincipalType,
    ResourceGrant,
    ResourceGrantCreate,
    ResourceType,
    ServiceAccount,
)
from ..models.user import User
from .base import AuditedRepository


def _row_to_account(row: Any) -> ServiceAccount:
    return ServiceAccount(
        id=row["id"],
        client_id=row["client_id"],
        name=row["name"],
        description=row["description"],
        owner_id=row["owner_id"],
        platform_role=PlatformRole(row["platform_role"]),
        enabled=row["enabled"],
        last_used_at=row["last_used_at"],
        secret_rotated_at=row["secret_rotated_at"],
        created_by=row["created_by"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


class ServiceAccountRepository(AuditedRepository):
    """service_accounts, with every write audited."""

    def __init__(self) -> None:
        super().__init__(entity_type=AuditEntityType.SERVICE_ACCOUNT, table_name="service_accounts")

    async def create_account(
        self,
        db: AsyncSession,
        actor: User,
        *,
        client_id: str,
        idp_client_uuid: str | None,
        name: str,
        description: str | None,
        owner_id: str,
        platform_role: PlatformRole,
    ) -> ServiceAccount:
        """Insert the account. A clientId already registered is a ValueError."""
        now = datetime.now(timezone.utc)
        fields: dict[str, Any] = {
            "client_id": client_id,
            "idp_client_uuid": idp_client_uuid,
            "name": name,
            "description": description,
            "owner_id": owner_id,
            "platform_role": platform_role.value,
            "enabled": True,
            "secret_rotated_at": now,
            "created_by": actor.id,
            "created_at": now,
            "updated_at": now,
        }
        try:
            async with db.begin_nested():
                pk: int = await self.create(db=db, actor=actor, fields=fields)
        except IntegrityError as e:
            raise ValueError(f"Service account {client_id!r} already exists") from e
        account = await self.get(db, pk)
        assert account is not None
        return account

    async def _row(self, db: AsyncSession, pk: int) -> Any | None:
        result = await db.execute(text("SELECT * FROM service_accounts WHERE id = :id"), {"id": pk})
        return result.mappings().first()

    async def get(self, db: AsyncSession, pk: int) -> ServiceAccount | None:
        row = await self._row(db, pk)
        return _row_to_account(row) if row else None

    async def idp_client_uuid(self, db: AsyncSession, pk: int) -> str | None:
        row = await self._row(db, pk)
        return row["idp_client_uuid"] if row else None

    async def user_id(self, db: AsyncSession, pk: int) -> str | None:
        """The account's user row (set on its first call), or None if it never called."""
        row = await self._row(db, pk)
        return row["user_id"] if row else None

    async def get_by_client_id(self, db: AsyncSession, client_id: str) -> ServiceAccount | None:
        result = await db.execute(
            text("SELECT * FROM service_accounts WHERE client_id = :client_id"), {"client_id": client_id}
        )
        row = result.mappings().first()
        return _row_to_account(row) if row else None

    async def list_all(self, db: AsyncSession) -> list[ServiceAccount]:
        result = await db.execute(text("SELECT * FROM service_accounts ORDER BY client_id"))
        return [_row_to_account(r) for r in result.mappings().all()]

    async def update_account(self, db: AsyncSession, actor: User, pk: int, fields: dict[str, Any]) -> ServiceAccount:
        fields = {**fields, "updated_at": datetime.now(timezone.utc)}
        await self.update(db=db, actor=actor, entity_id=pk, fields=fields)
        account = await self.get(db, pk)
        assert account is not None
        return account

    async def delete_account(self, db: AsyncSession, actor: User, pk: int) -> None:
        await self.delete(db=db, actor=actor, entity_id=pk, soft=False)

    async def link_user(self, db: AsyncSession, pk: int, user: User) -> None:
        """Link the account to its user row, audited: the link decides which row receives the
        account's grants and which row ``delete`` soft-deletes. A no-op when already linked."""
        if await self.user_id(db, pk) != user.id:
            await self.update(db=db, actor=user, entity_id=pk, fields={"user_id": user.id})

    async def touch(self, db: AsyncSession, pk: int) -> None:
        """Record a use (``last_used_at``, usage bookkeeping exempt from audit), at most once a
        minute: a polling job would otherwise pay a write per request."""
        await db.execute(
            text(
                "UPDATE service_accounts SET last_used_at = NOW() WHERE id = :id"
                " AND (last_used_at IS NULL OR last_used_at < NOW() - INTERVAL '1 minute')"
            ),
            {"id": pk},
        )


def _row_to_grant(row: Any) -> ResourceGrant:
    return ResourceGrant(
        id=row["id"],
        principal_type=PrincipalType(row["principal_type"]),
        principal_id=row["principal_id"],
        role=GrantRole(row["role"]),
        resource_type=ResourceType(row["resource_type"]),
        resource_id=row["resource_id"],
        created_by=row["created_by"],
        created_at=row["created_at"],
    )


class ResourceGrantRepository(AuditedRepository):
    """resource_grants, with every write audited."""

    def __init__(self) -> None:
        super().__init__(entity_type=AuditEntityType.RESOURCE_GRANT, table_name="resource_grants")

    async def create_grant(self, db: AsyncSession, actor: User, data: ResourceGrantCreate) -> ResourceGrant:
        """Grant a role; a grant for the same principal and resource is replaced."""
        existing = await db.execute(
            text(
                "SELECT id FROM resource_grants WHERE principal_type = :pt AND principal_id = :pid"
                " AND resource_type = :rt AND resource_id = :rid"
            ),
            {
                "pt": data.principal_type.value,
                "pid": data.principal_id,
                "rt": data.resource_type.value,
                "rid": data.resource_id,
            },
        )
        found = existing.scalar_one_or_none()
        if found is not None:
            await self.update(db=db, actor=actor, entity_id=found, fields={"role": data.role.value})
            pk = found
        else:
            pk = await self.create(
                db=db,
                actor=actor,
                fields={
                    "principal_type": data.principal_type.value,
                    "principal_id": data.principal_id,
                    "role": data.role.value,
                    "resource_type": data.resource_type.value,
                    "resource_id": data.resource_id,
                    "created_by": actor.id,
                    "created_at": datetime.now(timezone.utc),
                },
            )
        grant = await self.get(db, pk)
        assert grant is not None
        return grant

    async def get(self, db: AsyncSession, pk: int) -> ResourceGrant | None:
        result = await db.execute(text("SELECT * FROM resource_grants WHERE id = :id"), {"id": pk})
        row = result.mappings().first()
        return _row_to_grant(row) if row else None

    async def list(
        self,
        db: AsyncSession,
        *,
        principal_type: PrincipalType | None = None,
        principal_id: str | None = None,
        resource_type: ResourceType | None = None,
        resource_id: str | None = None,
    ) -> list[ResourceGrant]:
        where, params = [], {}
        for column, value in (
            ("principal_type", principal_type.value if principal_type else None),
            ("principal_id", principal_id),
            ("resource_type", resource_type.value if resource_type else None),
            ("resource_id", resource_id),
        ):
            if value is not None:
                where.append(f"{column} = :{column}")
                params[column] = value
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        result = await db.execute(
            text(f"SELECT * FROM resource_grants {clause} ORDER BY resource_type, resource_id, id"), params
        )
        return [_row_to_grant(r) for r in result.mappings().all()]

    async def delete_grant(self, db: AsyncSession, actor: User, pk: int) -> None:
        await self.delete(db=db, actor=actor, entity_id=pk, soft=False)

    async def delete_for_principal(
        self, db: AsyncSession, actor: User, principal_type: PrincipalType, principal_id: str
    ) -> None:
        for grant in await self.list(db, principal_type=principal_type, principal_id=principal_id):
            await self.delete_grant(db, actor, grant.id)

    async def delete_for_resource(
        self, db: AsyncSession, actor: User, resource_type: ResourceType, resource_id: str
    ) -> None:
        """Every grant on one resource (not those on ``*``), each deletion audited."""
        for grant in await self.list(db, resource_type=resource_type, resource_id=resource_id):
            await self.delete_grant(db, actor, grant.id)


#: The grants that reach user ``:uid``: theirs, their live groups' (a group delete is soft and
#: leaves its members), and those of the enabled service account whose user row they are.
_GRANTS_OF_USER = """
    SELECT g.resource_id, g.role FROM resource_grants g
    WHERE g.resource_type = :rt AND (
        (g.principal_type = 'user' AND g.principal_id = :uid)
        OR (g.principal_type = 'group' AND g.principal_id IN (
            SELECT m.user_group_id::text FROM user_group_members m
            JOIN user_groups ug ON ug.id = m.user_group_id AND ug.deleted_at IS NULL
            WHERE m.user_id = :uid))
        OR (g.principal_type = 'service_account' AND g.principal_id IN (
            SELECT id::text FROM service_accounts WHERE user_id = :uid AND enabled))
    )
"""


async def granted_role_for_user(
    db: AsyncSession, user_id: str, resource_type: ResourceType, resource_id: str
) -> GrantRole | None:
    """The highest role ``user_id`` holds on a resource: granted to them, to one of their
    groups, or to the enabled service account whose user row they are."""
    result = await db.execute(
        text(f"SELECT role FROM ({_GRANTS_OF_USER}) AS held WHERE resource_id IN (:rid, '*')"),
        {"rt": resource_type.value, "rid": resource_id, "uid": user_id},
    )
    roles = [GrantRole(r) for r in result.scalars().all()]
    return max(roles, key=lambda r: ROLE_RANK[r]) if roles else None


async def granted_roles_for_user(
    db: AsyncSession, user_id: str, resource_type: ResourceType, resource_ids: list[str]
) -> dict[str, GrantRole]:
    """:func:`granted_role_for_user` for several resources in one query: the highest role per
    resource id (a grant on ``*`` counts for every one). Resources without a grant are absent."""
    if not resource_ids:
        return {}
    result = await db.execute(
        text(f"SELECT resource_id, role FROM ({_GRANTS_OF_USER}) AS held WHERE resource_id = ANY(:rids) OR resource_id = '*'"),
        {"rt": resource_type.value, "rids": resource_ids, "uid": user_id},
    )
    best: dict[str, GrantRole] = {}
    for rid, role in result.all():
        for target in resource_ids if rid == "*" else [rid]:
            granted = GrantRole(role)
            if target not in best or ROLE_RANK[granted] > ROLE_RANK[best[target]]:
                best[target] = granted
    return best


async def granted_resource_ids_for_user(db: AsyncSession, user_id: str, resource_type: ResourceType) -> set[str]:
    """The ids of the resources of *resource_type* that ``user_id`` holds any role on (as
    ``granted_role_for_user`` counts them); ``*`` among them means every one."""
    result = await db.execute(text(_GRANTS_OF_USER), {"rt": resource_type.value, "uid": user_id})
    return {row[0] for row in result.all()}


def audited_resource_grants() -> ResourceGrantRepository:
    """A :class:`ResourceGrantRepository` with its audit service, for a service that deletes a
    principal's or a resource's grants as part of its own change (a group, an agent)."""
    from ..services.audit_service import AuditService

    repository = ResourceGrantRepository()
    repository.set_audit_service(AuditService())
    return repository
