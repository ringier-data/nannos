"""Admin audit log router.

GET /api/v1/admin/audit-logs         — entries, newest first, one keyset page at a time
GET /api/v1/admin/audit-logs/facets  — the entity types, actions and actors under the filters
"""

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from ..db.session import get_db_session
from ..dependencies import require_admin
from ..models.audit import AuditAction, AuditEntityType, AuditLogFacets, AuditLogPage
from ..models.user import User
from ..services.audit_service import DEFAULT_LIMIT, MAX_LIMIT, AuditLogFilters, AuditService, InvalidCursor

router = APIRouter(prefix="/api/v1/admin/audit-logs", tags=["admin-audit"])

DbSession = Annotated[AsyncSession, Depends(get_db_session)]


def get_audit_service(request: Request) -> AuditService:
    """Get audit service from app state."""
    return request.app.state.audit_service


def audit_log_filters(
    entity_type: AuditEntityType | None = Query(None, description="Only entries on this entity type"),
    entity_id: str | None = Query(None, description="Only entries on this entity ID (exact)"),
    actor: str | None = Query(None, description="Only entries by this actor subject (exact)"),
    action: AuditAction | None = Query(None, description="Only entries of this action"),
    from_date: datetime | None = Query(None, description="Entries at or after this time"),
    to_date: datetime | None = Query(None, description="Entries at or before this time"),
    search: str | None = Query(None, description="A substring of the entity ID, actor subject, or actor name/email"),
) -> AuditLogFilters:
    """The filters the list and its facets share."""
    return AuditLogFilters(
        entity_type=entity_type,
        entity_id=entity_id or None,
        actor=actor or None,
        action=action,
        from_date=from_date,
        to_date=to_date,
        search=(search or "").strip() or None,
    )


Filters = Annotated[AuditLogFilters, Depends(audit_log_filters)]


@router.get("", response_model=AuditLogPage, responses={400: {"description": "The cursor is not valid."}})
async def list_audit_logs(
    request: Request,
    _: Annotated[User, Depends(require_admin)],
    db: DbSession,
    filters: Filters,
    limit: int = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT, description="Entries per page"),
    cursor: str | None = Query(None, description="``next_cursor`` of the previous page"),
) -> AuditLogPage:
    """Audit log entries matching the filters, newest first. Admin only.

    Keyset-paginated: pass a page's ``next_cursor`` as ``cursor`` for the next (older) one,
    with the same filters. No total here; the facets carry it.
    """
    try:
        logs, next_cursor = await get_audit_service(request).list_logs(db, filters=filters, limit=limit, cursor=cursor)
    except InvalidCursor:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="cursor is not valid") from None
    return AuditLogPage(items=logs, next_cursor=next_cursor)


@router.get("/facets", response_model=AuditLogFacets)
async def audit_log_facets(
    request: Request,
    _: Annotated[User, Depends(require_admin)],
    db: DbSession,
    filters: Filters,
) -> AuditLogFacets:
    """The entity types, actions and actors of the matching entries, with counts, and the total.
    Admin only.

    Each facet ignores its own filter, so its list offers the values the filter can switch to.
    """
    return await get_audit_service(request).facets(db, filters=filters)
