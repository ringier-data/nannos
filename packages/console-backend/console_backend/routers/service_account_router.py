"""Admin API for service accounts and resource grants (ADR-0019).

Public subset: these routes are part of the supported API for CLIs and CI.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from ..db.session import DbSession
from ..dependencies import require_admin, require_identity_admin
from ..models.service_account import (
    PrincipalType,
    ResourceGrant,
    ResourceGrantCreate,
    ResourceGrantListResponse,
    ResourceType,
    ServiceAccount,
    ServiceAccountCreate,
    ServiceAccountListResponse,
    ServiceAccountSecret,
    ServiceAccountUpdate,
)
from ..models.user import User
from ..repositories.service_account_repository import ResourceGrantRepository
from ..services.service_account_service import ServiceAccountService

router = APIRouter(prefix="/api/v1/admin", tags=["admin-service-accounts", "public"])


def _service(request: Request) -> ServiceAccountService:
    return request.app.state.service_account_service


def _grants(request: Request) -> ResourceGrantRepository:
    return request.app.state.resource_grant_repository


@router.get("/service-accounts", response_model=ServiceAccountListResponse, operation_id="list_service_accounts")
async def list_service_accounts(
    request: Request, db: DbSession, _: User = Depends(require_admin)
) -> ServiceAccountListResponse:
    """List every service account."""
    return ServiceAccountListResponse(service_accounts=await _service(request).accounts.list_all(db))


@router.post(
    "/service-accounts",
    response_model=ServiceAccountSecret,
    status_code=status.HTTP_201_CREATED,
    operation_id="create_service_account",
)
async def create_service_account(
    body: ServiceAccountCreate, request: Request, db: DbSession, admin: User = Depends(require_identity_admin)
) -> ServiceAccountSecret:
    """Create a service account and its identity-provider client. The secret is shown once."""
    secret = await _service(request).create(db, admin, body)
    await db.commit()
    return secret


@router.get("/service-accounts/{account_id}", response_model=ServiceAccount, operation_id="get_service_account")
async def get_service_account(
    account_id: int, request: Request, db: DbSession, _: User = Depends(require_admin)
) -> ServiceAccount:
    account = await _service(request).accounts.get(db, account_id)
    if account is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Service account not found")
    return account


@router.patch("/service-accounts/{account_id}", response_model=ServiceAccount, operation_id="update_service_account")
async def update_service_account(
    account_id: int,
    body: ServiceAccountUpdate,
    request: Request,
    db: DbSession,
    admin: User = Depends(require_identity_admin),
) -> ServiceAccount:
    """Change an account. ``enabled: false`` also disables its identity-provider client."""
    account = await _service(request).update(db, admin, account_id, body)
    await db.commit()
    return account


@router.post(
    "/service-accounts/{account_id}/rotate-secret",
    response_model=ServiceAccountSecret,
    operation_id="rotate_service_account_secret",
)
async def rotate_service_account_secret(
    account_id: int, request: Request, db: DbSession, admin: User = Depends(require_identity_admin)
) -> ServiceAccountSecret:
    """Issue a new secret; the old one stops working at once. The secret is shown once."""
    secret = await _service(request).rotate(db, admin, account_id)
    await db.commit()
    return secret


@router.delete(
    "/service-accounts/{account_id}", status_code=status.HTTP_204_NO_CONTENT, operation_id="delete_service_account"
)
async def delete_service_account(
    account_id: int, request: Request, db: DbSession, admin: User = Depends(require_identity_admin)
) -> None:
    """Delete an account, its grants and its identity-provider client."""
    await _service(request).delete(db, admin, account_id)
    await db.commit()


@router.get("/resource-grants", response_model=ResourceGrantListResponse, operation_id="list_resource_grants")
async def list_resource_grants(
    request: Request,
    db: DbSession,
    principal_type: PrincipalType | None = Query(default=None),
    principal_id: str | None = Query(default=None),
    resource_type: ResourceType | None = Query(default=None),
    resource_id: str | None = Query(default=None),
    _: User = Depends(require_admin),
) -> ResourceGrantListResponse:
    """List grants, optionally for one principal or one resource."""
    return ResourceGrantListResponse(
        grants=await _grants(request).list(
            db,
            principal_type=principal_type,
            principal_id=principal_id,
            resource_type=resource_type,
            resource_id=resource_id,
        )
    )


@router.put("/resource-grants", response_model=ResourceGrant, operation_id="put_resource_grant")
async def put_resource_grant(
    body: ResourceGrantCreate, request: Request, db: DbSession, admin: User = Depends(require_identity_admin)
) -> ResourceGrant:
    """Grant a role on a resource (replacing the principal's role on it, if any)."""
    if body.principal_type is PrincipalType.SERVICE_ACCOUNT:
        if not body.principal_id.isdigit() or await _service(request).accounts.get(db, int(body.principal_id)) is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Service account not found")
    # A grant names a sub-agent that exists, by its numeric id: a name or a typo would be stored
    # and listed while granting nothing. MCP servers live on the gateways, so their names pass.
    if body.resource_type is ResourceType.SUB_AGENT and body.resource_id != "*":
        agents = request.app.state.sub_agent_service
        if not body.resource_id.isdecimal() or await agents.get_sub_agent_by_id(db, int(body.resource_id)) is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Sub-agent not found: a grant names an existing agent by its numeric id",
            )
    grant = await _grants(request).create_grant(db, admin, body)
    await db.commit()
    return grant


@router.delete(
    "/resource-grants/{grant_id}", status_code=status.HTTP_204_NO_CONTENT, operation_id="delete_resource_grant"
)
async def delete_resource_grant(
    grant_id: int, request: Request, db: DbSession, admin: User = Depends(require_identity_admin)
) -> None:
    if await _grants(request).get(db, grant_id) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Grant not found")
    await _grants(request).delete_grant(db, admin, grant_id)
    await db.commit()
