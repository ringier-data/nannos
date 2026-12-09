"""Service accounts: identity-provider clients that console-backend manages (ADR-0019).

The identity provider holds the credential; this service keeps the provider's client and the
``service_accounts`` row in step. A secret is returned once, on create and on rotate, and is
never stored or logged here.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any
from datetime import datetime, timezone

from fastapi import HTTPException, status
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import config
from ..models.service_account import (
    PrincipalType,
    ServiceAccount,
    ServiceAccountCreate,
    ServiceAccountSecret,
    ServiceAccountUpdate,
    client_id_valid,
    service_account_client_id,
)
from ..models.user import User, UserStatus
from ..repositories.service_account_repository import ResourceGrantRepository, ServiceAccountRepository
from .keycloak_admin_service import KeycloakAdminService, KeycloakSyncError

if TYPE_CHECKING:
    from .user_service import UserService

logger = logging.getLogger(__name__)


async def resolve_service_account_user(
    db: AsyncSession, *, account: ServiceAccount, sub: str, user_service: Any, repository: Any
) -> User:
    """The user row a service account acts as: found by ``sub``, else created as a service
    account's row (named after the account, no e-mail). Links it to the account and records
    the use. The one path for REST (BearerPrincipalMiddleware) and the chat socket."""
    user = await user_service.get_user_by_sub(db, sub)
    if user is None:
        user = await user_service.upsert_user(
            db, sub=sub, email="", first_name=account.name, last_name="", is_service_account=True
        )
    await repository.link_user(db, account.id, user)
    await repository.touch(db, account.id)
    return user


class ServiceAccountService:
    def __init__(
        self,
        accounts: ServiceAccountRepository,
        grants: ResourceGrantRepository,
        keycloak: KeycloakAdminService | None,
    ) -> None:
        self.accounts = accounts
        self.grants = grants
        self.keycloak = keycloak
        self.user_service: UserService | None = None

    def set_user_service(self, user_service: UserService) -> None:
        self.user_service = user_service

    def _idp(self) -> KeycloakAdminService:
        if self.keycloak is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Service accounts need the identity provider's admin client, which is not configured",
            )
        return self.keycloak

    @staticmethod
    def token_url() -> str:
        return f"{config.oidc.issuer.rstrip('/')}/protocol/openid-connect/token"

    @staticmethod
    async def _is_platform_client(db: AsyncSession, client_id: str) -> bool:
        """Whether *client_id* is one of the platform's own clients: this backend, a service
        whose client-credentials token is a principal here, or a registered broker client.
        A service account never takes over such an id, so it never gains that client's
        powers (ADR-0019)."""
        platform = {
            config.oidc.client_id,
            config.orchestrator.client_id,
            config.voice_agent.client_id,
            config.mcp_gateway.client_id,
            config.keycloak_admin.admin_client_id,
        }
        if client_id in platform:
            return True
        found = await db.execute(text("SELECT 1 FROM broker_clients WHERE client_id = :c"), {"c": client_id})
        return found.first() is not None

    async def create(self, db: AsyncSession, actor: User, data: ServiceAccountCreate) -> ServiceAccountSecret:
        client_id = service_account_client_id(data.slug, config.keycloak_admin.group_name_prefix)
        if not client_id_valid(client_id):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"{client_id!r} is not a valid client id: lowercase letters, digits and '-', at most 63",
            )
        if await self.accounts.get_by_client_id(db, client_id) is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail=f"Service account {client_id!r} already exists"
            )
        if await self._is_platform_client(db, client_id):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail=f"{client_id!r} is one of the platform's own clients"
            )
        await self._check_owner(db, data.owner_id)
        idp = self._idp()
        try:
            uuid, secret = await idp.create_service_client(
                client_id, data.name, data.description, audience=config.oidc.client_id
            )
        except KeycloakSyncError as e:
            logger.warning("Creating service-account client %s failed: %s", client_id, e)
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY, detail="The identity provider refused to create the client"
            ) from e
        try:
            account = await self.accounts.create_account(
                db,
                actor,
                client_id=client_id,
                idp_client_uuid=uuid,
                name=data.name,
                description=data.description,
                owner_id=data.owner_id or actor.id,
                platform_role=data.platform_role,
            )
        except Exception:
            # Keep the provider and the table in step: no client without its row.
            try:
                await idp.delete_client(uuid)
            except KeycloakSyncError:
                logger.error("Orphaned service-account client %s left in the identity provider", client_id)
            raise
        return ServiceAccountSecret(
            service_account=account, client_id=client_id, client_secret=secret, token_url=self.token_url()
        )

    async def _get(self, db: AsyncSession, pk: int) -> ServiceAccount:
        account = await self.accounts.get(db, pk)
        if account is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Service account not found")
        return account

    async def rotate(self, db: AsyncSession, actor: User, pk: int) -> ServiceAccountSecret:
        await self._get(db, pk)
        uuid = await self.accounts.idp_client_uuid(db, pk)
        if not uuid:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail="The account has no identity-provider client"
            )
        try:
            secret = await self._idp().rotate_client_secret(uuid)
        except KeycloakSyncError as e:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY, detail="The identity provider refused to rotate the secret"
            ) from e
        account = await self.accounts.update_account(db, actor, pk, {"secret_rotated_at": datetime.now(timezone.utc)})
        return ServiceAccountSecret(
            service_account=account, client_id=account.client_id, client_secret=secret, token_url=self.token_url()
        )

    async def update(self, db: AsyncSession, actor: User, pk: int, data: ServiceAccountUpdate) -> ServiceAccount:
        current = await self._get(db, pk)
        fields = {}
        for attr in ("name", "owner_id", "enabled"):
            value = getattr(data, attr)
            if value is not None:
                fields[attr] = value
        if data.platform_role is not None:
            fields["platform_role"] = data.platform_role.value
        if "description" in data.model_fields_set:
            fields["description"] = data.description
        if "owner_id" in fields:
            await self._check_owner(db, fields["owner_id"])
        if not fields:
            return current
        # The row first, uncommitted: if the provider then refuses, raising rolls it back, so
        # the table and the provider never disagree about whether the account is enabled.
        updated = await self.accounts.update_account(db, actor, pk, fields)
        if "enabled" in fields and fields["enabled"] != current.enabled:
            uuid = await self.accounts.idp_client_uuid(db, pk)
            if uuid:
                try:
                    await self._idp().set_client_enabled(uuid, fields["enabled"])
                except KeycloakSyncError as e:
                    raise HTTPException(
                        status_code=status.HTTP_502_BAD_GATEWAY, detail="The identity provider refused the change"
                    ) from e
        return updated

    @staticmethod
    async def _check_owner(db: AsyncSession, owner_id: str | None) -> None:
        """An owner names an existing user: an unknown id failed the insert after the provider
        had already acted, as a 500 logged as a duplicate."""
        if not owner_id:
            return
        found = await db.execute(text("SELECT 1 FROM users WHERE id = :id"), {"id": owner_id})
        if found.first() is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="owner_id: no such user"
            )

    async def delete(self, db: AsyncSession, actor: User, pk: int) -> None:
        await self._get(db, pk)
        uuid = await self.accounts.idp_client_uuid(db, pk)
        user_id = await self.accounts.user_id(db, pk)
        await self.grants.delete_for_principal(db, actor, PrincipalType.SERVICE_ACCOUNT, str(pk))
        await self.accounts.delete_account(db, actor, pk)
        if user_id and self.user_service is not None:
            # Its user row goes too (soft-deleted, so audit and ownership history keep resolving):
            # otherwise a deleted account would stay an active user on the Users page.
            await self.user_service.update_user_status(db, user_id, actor, UserStatus.DELETED)
        if uuid:
            try:
                await self._idp().delete_client(uuid)
            except KeycloakSyncError:
                # The row is gone, so the client's tokens no longer resolve to an account.
                logger.error("Service account %s deleted; its identity-provider client could not be", pk)
