"""Admin router for MCP gateway server access management."""

import logging

from fastapi import APIRouter, Depends, HTTPException, Request

from ..config import config
from ..db.session import DbSession
from ..dependencies import require_admin
from ..models.mcp_gateway_server_access import (
    McpGatewayGrantServerAccessRequest,
    McpGatewayServerPermissionsResponse,
    McpGatewayStatusResponse,
)
from ..models.user import User
from ..services.entitlement_version import touch_group_member_entitlements
from ..services.gatana_server_overview import RESTRICTED_HINT
from ..services.mcp_gateway_server_access_service import GatanaReadRefused, McpGatewayServerAccessService
from ..utils.gatana_auth import get_gatana_token

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/admin/groups", tags=["admin-mcp-gateway"])


def get_mcp_gateway_service(request: Request) -> McpGatewayServerAccessService:
    """Get MCP gateway server access service from app state."""
    return request.app.state.mcp_gateway_server_access_service


#: Why a write is refused where Gatana access is read-only.
READ_ONLY_REASON = (
    "Gatana access is read-only in this environment: every environment shares one Gatana "
    "organization, so it is changed from the environment that owns the Gatana sync "
    "(GATANA_ACCESS_WRITABLE)."
)


def _require_writable() -> None:
    """Writes go to the Gatana organization every environment shares: only the environment
    that owns the Gatana sync may make them."""
    if not config.mcp_gateway.gatana_access_writable:
        raise HTTPException(status_code=403, detail=READ_ONLY_REASON)


def _forget_overview(request: Request) -> None:
    """Gatana access changed: the MCP Servers page's cached Gatana overview is stale for everyone."""
    overview = getattr(request.app.state, "gatana_server_overview", None)
    forget = getattr(overview, "forget", None)
    if callable(forget):
        forget()


async def _touch_group_members(db: DbSession, group_id: int, reason: str) -> None:
    """Move the members' entitlement version so the orchestrator re-discovers their tools.

    Group → MCP-server access lives in the gateway, so the version fingerprint cannot see
    the change on its own — this is the one entitlement that needs an explicit bump.
    Best-effort: the gateway write it follows cannot be rolled back, so a failure here is
    logged and the members converge within the orchestrator's cache TTL instead.
    """
    try:
        await touch_group_member_entitlements(db, group_id)
        await db.commit()
    except Exception as e:  # noqa: BLE001 — must never fail an already-applied gateway grant
        logger.warning("Failed to bump entitlement version for members of group %s (%s): %s", group_id, reason, e)
        await db.rollback()  # leave the session usable for the dependency's teardown commit


@router.get(
    "/{group_id}/mcp-gateway-status",
    response_model=McpGatewayStatusResponse,
    summary="Check if a group is managed by the MCP gateway",
    description="Returns whether the group has been synced to the MCP gateway via outbound SCIM and its team ID.",
)
async def get_mcp_gateway_status(
    group_id: int,
    request: Request,
    user: User = Depends(require_admin),
    service: McpGatewayServerAccessService = Depends(get_mcp_gateway_service),
) -> McpGatewayStatusResponse:
    team_id = await service.resolve_gateway_team_id(group_id)
    return McpGatewayStatusResponse(
        managed=team_id is not None, team_id=team_id, writable=config.mcp_gateway.gatana_access_writable
    )


@router.get(
    "/{group_id}/mcp-gateway-servers",
    response_model=McpGatewayServerPermissionsResponse,
    summary="List MCP server access for a group",
    description="Returns the list of MCP servers that the group has access to via the gateway.",
)
async def list_mcp_gateway_servers(
    group_id: int,
    request: Request,
    user: User = Depends(require_admin),
    service: McpGatewayServerAccessService = Depends(get_mcp_gateway_service),
) -> McpGatewayServerPermissionsResponse:
    gatana_token = await get_gatana_token(request, user)
    try:
        permissions = await service.list_server_access(gatana_token, group_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except GatanaReadRefused as e:
        # 502: Gatana's answer, not the console's; never shown as an empty list.
        detail = f"Gatana refused the read of this group's server access (HTTP {e.status_code})."
        if e.status_code in (401, 403):
            detail = f"{detail} {RESTRICTED_HINT}"
        else:
            detail = f"Gatana answered HTTP {e.status_code} for this group's server access."
        raise HTTPException(status_code=502, detail=detail) from None
    return McpGatewayServerPermissionsResponse(permissions=permissions)


@router.put(
    "/{group_id}/mcp-gateway-servers/{server_slug}",
    status_code=204,
    summary="Grant or update MCP server access for a group",
    description="Grants or updates the access role for a group on a specific MCP server.",
)
async def grant_mcp_gateway_server_access(
    group_id: int,
    server_slug: str,
    body: McpGatewayGrantServerAccessRequest,
    request: Request,
    db: DbSession,
    user: User = Depends(require_admin),
    service: McpGatewayServerAccessService = Depends(get_mcp_gateway_service),
) -> None:
    _require_writable()
    gatana_token = await get_gatana_token(request, user)
    try:
        await service.grant_server_access(gatana_token, group_id, server_slug, body.role)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    await _touch_group_members(db, group_id, f"grant server '{server_slug}'")
    _forget_overview(request)


@router.delete(
    "/{group_id}/mcp-gateway-servers/{server_slug}",
    status_code=204,
    summary="Revoke MCP server access for a group",
    description="Revokes the group's access to a specific MCP server.",
)
async def revoke_mcp_gateway_server_access(
    group_id: int,
    server_slug: str,
    request: Request,
    db: DbSession,
    user: User = Depends(require_admin),
    service: McpGatewayServerAccessService = Depends(get_mcp_gateway_service),
) -> None:
    _require_writable()
    gatana_token = await get_gatana_token(request, user)
    try:
        await service.revoke_server_access(gatana_token, group_id, server_slug)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    await _touch_group_members(db, group_id, f"revoke server '{server_slug}'")
    _forget_overview(request)
