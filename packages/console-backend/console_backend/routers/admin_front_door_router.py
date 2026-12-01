"""Admin router for the MCP front door's per-client profiles (``/api/v1/admin/front-door``).

A profile says which tools an outside chat client may see and call and up to which risk;
a client rule says which OAuth client of the identity provider gets which profile. Every
write is audited by the repositories. A client with no rule gets nothing.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Request, status

from ..config import config
from ..db.session import DbSession
from ..dependencies import require_admin
from ..models.front_door import (
    FrontDoorClient,
    FrontDoorClientCreate,
    FrontDoorClientListResponse,
    FrontDoorClientUpdate,
    FrontDoorProfile,
    FrontDoorProfileCreate,
    FrontDoorProfileListResponse,
    FrontDoorProfileUpdate,
)
from ..models.user import User
from ..services.front_door_service import FrontDoorService

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/admin/front-door", tags=["admin-front-door"])


def _service(request: Request) -> FrontDoorService:
    service = getattr(request.app.state, "front_door_service", None)
    if service is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="The front door is not set up")
    return service


def _unprocessable(e: ValueError) -> HTTPException:
    code = status.HTTP_409_CONFLICT if "already exists" in str(e) else status.HTTP_422_UNPROCESSABLE_ENTITY
    return HTTPException(status_code=code, detail=str(e))


# ------------------------------------------------------------------------- profiles


@router.get("/profiles", response_model=FrontDoorProfileListResponse)
async def list_front_door_profiles(
    request: Request, db: DbSession, _: User = Depends(require_admin)
) -> FrontDoorProfileListResponse:
    return FrontDoorProfileListResponse(profiles=await _service(request).list_profiles(db))


@router.post("/profiles", response_model=FrontDoorProfile, status_code=status.HTTP_201_CREATED)
async def create_front_door_profile(
    body: FrontDoorProfileCreate, request: Request, db: DbSession, admin: User = Depends(require_admin)
) -> FrontDoorProfile:
    """Create a profile: tool selectors (``<server>/<tool>`` or ``<server>/*``) and a risk
    ceiling (at most 0.8, the agents' approval threshold; default 0.4, reads only)."""
    try:
        profile = await _service(request).create_profile(db, admin, body)
    except ValueError as e:
        raise _unprocessable(e) from e
    await db.commit()
    return profile


@router.get("/profiles/{profile_id}", response_model=FrontDoorProfile)
async def get_front_door_profile(
    profile_id: int, request: Request, db: DbSession, _: User = Depends(require_admin)
) -> FrontDoorProfile:
    profile = await _service(request).get_profile(db, profile_id)
    if profile is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Profile not found")
    return profile


@router.patch("/profiles/{profile_id}", response_model=FrontDoorProfile)
async def update_front_door_profile(
    profile_id: int,
    body: FrontDoorProfileUpdate,
    request: Request,
    db: DbSession,
    admin: User = Depends(require_admin),
) -> FrontDoorProfile:
    """Change a profile. Omitted fields are unchanged. Callers see the change within the
    front door's listing TTL."""
    try:
        profile = await _service(request).update_profile(db, admin, profile_id, body)
    except ValueError as e:
        raise _unprocessable(e) from e
    if profile is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Profile not found")
    await db.commit()
    return profile


@router.delete("/profiles/{profile_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_front_door_profile(
    profile_id: int, request: Request, db: DbSession, admin: User = Depends(require_admin)
) -> None:
    """Delete a profile. Refused (409) while a client is assigned to it."""
    try:
        deleted = await _service(request).delete_profile(db, admin, profile_id)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e)) from e
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Profile not found")
    await db.commit()


# -------------------------------------------------------------------------- clients


@router.get("/clients", response_model=FrontDoorClientListResponse)
async def list_front_door_clients(
    request: Request, db: DbSession, _: User = Depends(require_admin)
) -> FrontDoorClientListResponse:
    """Every client rule, and what a user enters into an outside client to reach the front door."""
    return FrontDoorClientListResponse(
        clients=await _service(request).list_clients(db),
        resource_url=config.front_door_resource_url,
        authorization_server=config.front_door_authorization_server,
        enabled=config.front_door.enabled,
    )


@router.post("/clients", response_model=FrontDoorClient, status_code=status.HTTP_201_CREATED)
async def create_front_door_client(
    body: FrontDoorClientCreate, request: Request, db: DbSession, admin: User = Depends(require_admin)
) -> FrontDoorClient:
    """Assign a profile to an outside client: by its exact OAuth client id
    (``match_kind=client_id``; a pre-registered client or a client id metadata document URL),
    or, for clients that register dynamically, by the prefix every one of its redirect URIs
    must start with (``match_kind=redirect_uri_prefix``, e.g.
    ``https://claude.ai/api/mcp/auth_callback``)."""
    try:
        client = await _service(request).create_client(db, admin, body)
    except ValueError as e:
        raise _unprocessable(e) from e
    await db.commit()
    return client


@router.patch("/clients/{client_pk}", response_model=FrontDoorClient)
async def update_front_door_client(
    client_pk: int,
    body: FrontDoorClientUpdate,
    request: Request,
    db: DbSession,
    admin: User = Depends(require_admin),
) -> FrontDoorClient:
    """Rename, reassign or switch off a client rule. The match itself is fixed; replace the
    rule to change it."""
    try:
        client = await _service(request).update_client(db, admin, client_pk, body)
    except ValueError as e:
        raise _unprocessable(e) from e
    if client is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Client not found")
    await db.commit()
    return client


@router.delete("/clients/{client_pk}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_front_door_client(
    client_pk: int, request: Request, db: DbSession, admin: User = Depends(require_admin)
) -> None:
    if not await _service(request).delete_client(db, admin, client_pk):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Client not found")
    await db.commit()
