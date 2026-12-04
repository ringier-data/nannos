"""Admin router for Nannos-held connection servers (``/api/v1/admin/connection-servers``).

A registration says that one tool server's per-user connections are held by Nannos
(ADR-0018 point 4) and how its authorization server is reached. Every write is audited;
the client secret is write-only, stored KMS-encrypted and redacted from the audit trail.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel

from ..config import config
from ..db.session import DbSession
from ..dependencies import require_admin
from ..models.connection import (
    ConnectionServer,
    ConnectionServerCreate,
    ConnectionServerListResponse,
    ConnectionServerUpdate,
)
from ..models.user import User
from ..services.connection_service import ConnectionRefusal, ConnectionService

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/admin/connection-servers", tags=["admin-connection-servers"])

_URL_FIELDS = ("resource_url", "authorize_url", "token_url", "revocation_url")


class ResetRegistrationResult(BaseModel):
    #: Whether a cached discovery/registration was dropped.
    had_registration: bool


def _service(request: Request) -> ConnectionService:
    service = getattr(request.app.state, "connection_service", None)
    if service is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Connections are not enabled")
    return service


def _check_https(body: ConnectionServerCreate | ConnectionServerUpdate) -> None:
    """Plain http is for local development only. Names the fields, never their values."""
    if config.is_local():
        return
    insecure = [f for f in _URL_FIELDS if (value := getattr(body, f)) and not value.startswith("https://")]
    if insecure:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"must use https:// outside local development: {', '.join(insecure)}",
        )


@router.get("", response_model=ConnectionServerListResponse)
async def list_connection_servers(
    request: Request, db: DbSession, _: User = Depends(require_admin)
) -> ConnectionServerListResponse:
    """Every Nannos-held server, and the redirect URI each upstream registration must allow."""
    return ConnectionServerListResponse(
        servers=await _service(request).list_servers(db),
        redirect_uri_template=ConnectionService.redirect_uri("{server}"),
    )


@router.post("", response_model=ConnectionServer, status_code=status.HTTP_201_CREATED)
async def create_connection_server(
    body: ConnectionServerCreate, request: Request, db: DbSession, admin: User = Depends(require_admin)
) -> ConnectionServer:
    _check_https(body)
    try:
        server = await _service(request).create_server(db, admin, body)
    except ValueError as e:
        code = status.HTTP_409_CONFLICT if "already registered" in str(e) else status.HTTP_422_UNPROCESSABLE_ENTITY
        raise HTTPException(status_code=code, detail=str(e)) from e
    await db.commit()
    return server


@router.get("/{server_pk}", response_model=ConnectionServer)
async def get_connection_server(
    server_pk: int, request: Request, db: DbSession, _: User = Depends(require_admin)
) -> ConnectionServer:
    server = await _service(request).get_server(db, server_pk)
    if server is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Connection server not found")
    return server


@router.patch("/{server_pk}", response_model=ConnectionServer)
async def update_connection_server(
    server_pk: int,
    body: ConnectionServerUpdate,
    request: Request,
    db: DbSession,
    admin: User = Depends(require_admin),
) -> ConnectionServer:
    """Change a server. Omitted fields are unchanged; any change drops the cached discovery
    and registration, which the next connect rebuilds."""
    _check_https(body)
    try:
        server = await _service(request).update_server(db, admin, server_pk, body)
    except ConnectionRefusal as e:
        raise HTTPException(status_code=e.status_code, detail=e.detail) from e
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e)) from e
    if server is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Connection server not found")
    await db.commit()
    return server


@router.delete("/{server_pk}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_connection_server(
    server_pk: int, request: Request, db: DbSession, admin: User = Depends(require_admin)
) -> None:
    """Stop holding a server's connections. Every user's connection to it is revoked
    upstream (best effort) and deleted; switching it off (``enabled``) keeps them."""
    if not await _service(request).delete_server(db, admin, server_pk):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Connection server not found")
    await db.commit()


@router.post("/{server_pk}/reset-registration", response_model=ResetRegistrationResult)
async def reset_connection_server_registration(
    server_pk: int, request: Request, db: DbSession, admin: User = Depends(require_admin)
) -> ResetRegistrationResult:
    """Forget the discovered endpoints and the dynamically registered client; the next
    connect discovers and registers again. Existing connections stop refreshing."""
    dropped = await _service(request).reset_registration(db, admin, server_pk)
    if dropped is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Connection server not found")
    await db.commit()
    return ResetRegistrationResult(had_registration=dropped)
