"""Admin API for Nannos-owned tool access (ADR-0018 point 5) and users' LiteLLM keys.

Group grants (``/api/v1/admin/groups/{group_id}/tool-grants``):
  GET    ""            — the group's grants
  PUT    /{server}     — grant the server: every tool (``tools`` null) or a subset
  DELETE /{server}     — withdraw the grant

Users (``/api/v1/admin/users/{user_id}``):
  GET    /tool-access  — the user's union over their groups
  GET    /gateway-key  — their LiteLLM key's state (never the key)
  POST   /gateway-key/rotate — replace the key (new one minted, old one deleted at the proxy)
  DELETE /gateway-key  — revoke at once (the next use mints a new key)

Every write is audited. A change is projected onto the affected users' LiteLLM keys right
after it is committed; the projector retries what the proxy refused. This feeds the LiteLLM
gateway only: Gatana's access keeps its own team projection
(``/api/v1/admin/groups/{id}/mcp-gateway-servers``).
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy import text

from ..config import config
from ..db.session import DbSession
from ..dependencies import require_admin
from ..models.tool_access import (
    EffectiveToolAccess,
    GatewayKeyStatusResponse,
    ToolServerGrant,
    ToolServerGrantListResponse,
    ToolServerGrantWrite,
    check_server_slug,
)
from ..models.user import User
from ..services.tool_access_service import ToolAccessError, ToolAccessService

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/admin", tags=["admin-tool-access"])


def _service(request: Request) -> ToolAccessService:
    service = getattr(request.app.state, "tool_access_service", None)
    if service is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Tool access is not available")
    return service


async def _require_group(db: DbSession, group_id: int) -> None:
    found = await db.execute(text("SELECT 1 FROM user_groups WHERE id = :id AND deleted_at IS NULL"), {"id": group_id})
    if found.first() is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Group not found")


async def _require_user(db: DbSession, user_id: str) -> None:
    found = await db.execute(text("SELECT 1 FROM users WHERE id = :id"), {"id": user_id})
    if found.first() is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")


def _slug(server: str) -> str:
    try:
        return check_server_slug(server)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="server: " + str(e)) from e


@router.get("/groups/{group_id}/tool-grants", response_model=ToolServerGrantListResponse)
async def list_tool_grants(
    group_id: int, request: Request, db: DbSession, _: User = Depends(require_admin)
) -> ToolServerGrantListResponse:
    await _require_group(db, group_id)
    return ToolServerGrantListResponse(grants=await _service(request).list_grants(db, group_id))


@router.put("/groups/{group_id}/tool-grants/{server}", response_model=ToolServerGrant)
async def put_tool_grant(
    group_id: int,
    server: str,
    body: ToolServerGrantWrite,
    request: Request,
    response: Response,
    db: DbSession,
    admin: User = Depends(require_admin),
) -> ToolServerGrant:
    """Grant ``server`` to the group: every tool, or the listed upstream tool names."""
    service = _service(request)
    await _require_group(db, group_id)
    try:
        grant, created = await service.put_grant(db, admin, group_id, _slug(server), body.tools)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e)) from e
    await db.commit()
    await service.after_commit()
    if created:
        response.status_code = status.HTTP_201_CREATED
    return grant


@router.delete("/groups/{group_id}/tool-grants/{server}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_tool_grant(
    group_id: int, server: str, request: Request, db: DbSession, admin: User = Depends(require_admin)
) -> None:
    service = _service(request)
    await _require_group(db, group_id)
    if not await service.delete_grant(db, admin, group_id, _slug(server)):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="The group does not grant this server")
    await db.commit()
    await service.after_commit()


@router.get("/users/{user_id}/tool-access", response_model=EffectiveToolAccess)
async def get_user_tool_access(
    user_id: str, request: Request, db: DbSession, _: User = Depends(require_admin)
) -> EffectiveToolAccess:
    """What the user may reach, per server: the tools, the groups granting them, and, for a
    server whose per-user logins Nannos holds, the user's connection state."""
    await _require_user(db, user_id)
    access = await _service(request).effective_access(db, user_id)
    connections = getattr(request.app.state, "connection_service", None)
    user_service = getattr(request.app.state, "user_service", None)
    if connections is not None and user_service is not None and config.connections.enabled:
        user = await user_service.get_user(db, user_id)
        if user is not None:
            states = {c.server: c.state for c in await connections.list_connections(db, user)}
            for server in access.servers:
                server.connection = states.get(server.server)
    return access


@router.get("/users/{user_id}/gateway-key", response_model=GatewayKeyStatusResponse)
async def get_user_gateway_key(
    user_id: str, request: Request, db: DbSession, _: User = Depends(require_admin)
) -> GatewayKeyStatusResponse:
    await _require_user(db, user_id)
    return GatewayKeyStatusResponse(keys=await _service(request).key_status(db, user_id))


@router.post("/users/{user_id}/gateway-key/rotate", status_code=status.HTTP_204_NO_CONTENT)
async def rotate_user_gateway_key(
    user_id: str, request: Request, db: DbSession, admin: User = Depends(require_admin)
) -> None:
    service = _service(request)
    await _require_user(db, user_id)
    try:
        rotated = await service.rotate(db, admin, user_id)
    except ToolAccessError as e:
        await db.rollback()
        raise HTTPException(status_code=e.status_code, detail=str(e)) from e
    if not rotated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="The user has no key yet")
    await db.commit()
    await service.after_commit()


@router.delete("/users/{user_id}/gateway-key", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_user_gateway_key(
    user_id: str, request: Request, db: DbSession, admin: User = Depends(require_admin)
) -> None:
    """Revoke at once: deleted at the proxy right after commit (retried until it is)."""
    service = _service(request)
    await _require_user(db, user_id)
    if not await service.revoke_user(db, admin, user_id, why="admin"):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="The user has no key")
    await db.commit()
    await service.after_commit()
