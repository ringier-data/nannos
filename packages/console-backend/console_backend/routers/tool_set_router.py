"""Tool sets (ADR-0018 Amendment 12): a named selection of tools the MCP front door serves
at ``<front door>/sets/<slug>`` to the members of the groups the set is assigned to.

Administrators (``/api/v1/admin/tool-sets``, audited):
  GET    ""        — every set
  POST   ""        — create
  GET    /{id}     — one set
  PATCH  /{id}     — change name, description, tools or groups (never the slug)
  DELETE /{id}     — remove; its URL then lists no tools

Users (``/api/v1/tool-sets``): what a set is and where to connect, never its entries:
  GET    ""        — the sets assigned to one of my groups (name, URL, entry count)
  GET    /{slug}   — one of them; 404 for a set that does not exist or is not mine alike

The tool-gateway, with the token it exchanged for a user (same prefix, not in the public API):
  GET    /{slug}/entries — the entries it filters that user's tools with; 403 for any other
                     client, before the set is even looked up

A set only narrows what a user already has, so nothing here checks the tools themselves.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Request, status

from ..config import config
from ..db.session import DbSession
from ..dependencies import get_token_claims_from_request, require_admin, require_auth_or_bearer_token
from ..models.tool_set import (
    ToolSet,
    ToolSetCreate,
    ToolSetEntries,
    ToolSetListResponse,
    ToolSetUpdate,
    UserToolSet,
    UserToolSetListResponse,
    check_slug,
)
from ..models.user import User
from ..repositories.tool_set_repository import ToolSetRepository, UnknownGroups

logger = logging.getLogger(__name__)

# Part of the supported API subset (ADR-0019, amendment of 2026-12-18): the `nannos` CLI
# manages tool sets with these.
admin_router = APIRouter(prefix="/api/v1/admin/tool-sets", tags=["admin-tool-sets", "public"])
router = APIRouter(prefix="/api/v1/tool-sets", tags=["tool-sets", "public"])
# The tool-gateway's own read: no ``public`` tag, so it is neither offered to API clients nor
# in the CLI's generated client.
gateway_router = APIRouter(prefix="/api/v1/tool-sets", tags=["tool-sets"])

_NOT_FOUND = "Tool set not found"


def _repository(request: Request) -> ToolSetRepository:
    return request.app.state.tool_set_repository


def tool_set_url(slug: str) -> str:
    """Where the front door serves the set: ``<front door URL>/sets/<slug>``."""
    return f"{config.front_door_resource_url.rstrip('/')}/sets/{slug}"


def _with_url[T: (ToolSet, UserToolSet)](tool_set: T) -> T:
    return tool_set.model_copy(update={"url": tool_set_url(tool_set.slug)})


# ------------------------------------------------------------------------ administrators


@admin_router.get("", response_model=ToolSetListResponse, operation_id="list_tool_sets")
async def list_tool_sets(request: Request, db: DbSession, _: User = Depends(require_admin)) -> ToolSetListResponse:
    return ToolSetListResponse(tool_sets=[_with_url(s) for s in await _repository(request).list_all(db)])


@admin_router.post("", response_model=ToolSet, status_code=status.HTTP_201_CREATED, operation_id="create_tool_set")
async def create_tool_set(
    body: ToolSetCreate, request: Request, db: DbSession, admin: User = Depends(require_admin)
) -> ToolSet:
    try:
        created = await _repository(request).create_set(db, admin, body)
    except UnknownGroups as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e)) from e
    await db.commit()
    return _with_url(created)


@admin_router.get("/{set_id}", response_model=ToolSet, operation_id="get_tool_set")
async def get_tool_set(set_id: int, request: Request, db: DbSession, _: User = Depends(require_admin)) -> ToolSet:
    found = await _repository(request).get_by_id(db, set_id)
    if found is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
    return _with_url(found)


@admin_router.patch("/{set_id}", response_model=ToolSet, operation_id="update_tool_set")
async def update_tool_set(
    set_id: int, body: ToolSetUpdate, request: Request, db: DbSession, admin: User = Depends(require_admin)
) -> ToolSet:
    try:
        updated = await _repository(request).update_set(db, admin, set_id, body)
    except UnknownGroups as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e)) from e
    if updated is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
    await db.commit()
    return _with_url(updated)


@admin_router.delete("/{set_id}", status_code=status.HTTP_204_NO_CONTENT, operation_id="delete_tool_set")
async def delete_tool_set(set_id: int, request: Request, db: DbSession, admin: User = Depends(require_admin)) -> None:
    if not await _repository(request).delete_set(db, admin, set_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
    await db.commit()


# --------------------------------------------------------------------------------- users


@router.get("", response_model=UserToolSetListResponse, operation_id="list_my_tool_sets")
async def list_my_tool_sets(
    request: Request, db: DbSession, user: User = Depends(require_auth_or_bearer_token)
) -> UserToolSetListResponse:
    """The tool sets assigned to one of the caller's groups: what each is and its URL."""
    sets = await _repository(request).list_for_user(db, user.id)
    return UserToolSetListResponse(tool_sets=[_with_url(s) for s in sets])


@router.get("/{slug}", response_model=UserToolSet, operation_id="get_my_tool_set")
async def get_my_tool_set(
    slug: str, request: Request, db: DbSession, user: User = Depends(require_auth_or_bearer_token)
) -> UserToolSet:
    """One tool set, if it is assigned to one of the caller's groups."""
    try:
        found = await _repository(request).get_for_user(db, user.id, check_slug(slug))
    except ValueError:
        found = None
    if found is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
    return _with_url(found)


# ---------------------------------------------------------------------------- tool-gateway


async def _for_the_gateway(request: Request) -> bool:
    """Whether the tool-gateway is asking, for the user whose token it exchanged (``azp`` is
    its client)."""
    claims = await get_token_claims_from_request(request)
    return bool(claims) and claims.get("azp") in config.tool_gateway.front_door_token_callers


@gateway_router.get("/{slug}/entries", response_model=ToolSetEntries, operation_id="get_my_tool_set_entries")
async def get_my_tool_set_entries(
    slug: str, request: Request, db: DbSession, user: User = Depends(require_auth_or_bearer_token)
) -> ToolSetEntries:
    """A set's entries, for the tool-gateway acting for the user. It reads them with the user's
    own token, so who may use a set is decided here, by the same check as ``get_my_tool_set``.
    Any other caller is refused before the set is looked up: the refusal says nothing about
    whether the set exists or is theirs."""
    if not await _for_the_gateway(request):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only the tool-gateway reads a set's entries")
    try:
        entries = await _repository(request).get_entries_for_user(db, user.id, check_slug(slug))
    except ValueError:
        entries = None
    if entries is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
    return ToolSetEntries(slug=slug, tools=entries)
