"""Admin audit log router.

GET /api/v1/admin/audit-logs         — entries, newest first, one keyset page at a time
GET /api/v1/admin/audit-logs/facets  — the entity types, actions and actors under the filters
"""

from datetime import datetime
from typing import Annotated, Any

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


#: Most values one list filter takes, and the longest id or substring one takes.
MAX_FILTER_VALUES = 50
MAX_FILTER_CHARS = 200


def _capped_list(name: str, values: list[Any]) -> tuple[Any, ...]:
    """A list filter's values, or a 422 naming the parameter (never its values)."""
    if len(values) > MAX_FILTER_VALUES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"{name}: at most {MAX_FILTER_VALUES} values",
        )
    return tuple(v for v in values if v)


def _capped_text(name: str, value: str | None) -> str | None:
    if value and len(value) > MAX_FILTER_CHARS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"{name}: at most {MAX_FILTER_CHARS} characters",
        )
    return value or None


def audit_log_filters(
    entity_type: list[AuditEntityType] = Query([], description="Only entries on one of these entity types"),
    entity_type_not: list[AuditEntityType] = Query(
        [], alias="entity_type__not", description="No entries on any of these entity types"
    ),
    entity_id: str | None = Query(None, description="Only entries on this entity ID (exact)"),
    entity_id_contains: str | None = Query(
        None, alias="entity_id__contains", description="Only entries whose entity ID contains this (case-insensitive)"
    ),
    entity_id_not: str | None = Query(None, alias="entity_id__not", description="No entries on this entity ID (exact)"),
    entity_id_not_contains: str | None = Query(
        None, alias="entity_id__not_contains", description="No entries whose entity ID contains this (case-insensitive)"
    ),
    actor: list[str] = Query([], description="Only entries by one of these actor subjects (exact)"),
    actor_not: list[str] = Query([], alias="actor__not", description="No entries by any of these actor subjects"),
    action: list[AuditAction] = Query([], description="Only entries of one of these actions"),
    action_not: list[AuditAction] = Query([], alias="action__not", description="No entries of any of these actions"),
    from_date: datetime | None = Query(None, description="Entries at or after this time"),
    to_date: datetime | None = Query(None, description="Entries at or before this time"),
    search: str | None = Query(None, description="A substring of the entity ID, actor subject, or actor name/email"),
) -> AuditLogFilters:
    """The filters the list and its facets share. A list filter repeats its key
    (``?entity_type=user&entity_type=group``); its ``__not`` twin excludes. The entity id is
    exact (``entity_id``, ``entity_id__not``) or a substring (``__contains``, ``__not_contains``)."""
    return AuditLogFilters(
        entity_type=_capped_list("entity_type", entity_type),
        entity_type_not=_capped_list("entity_type__not", entity_type_not),
        action=_capped_list("action", action),
        action_not=_capped_list("action__not", action_not),
        actor=_capped_list("actor", actor),
        actor_not=_capped_list("actor__not", actor_not),
        entity_id=_capped_text("entity_id", entity_id),
        entity_id_contains=_capped_text("entity_id__contains", (entity_id_contains or "").strip() or None),
        entity_id_not=_capped_text("entity_id__not", entity_id_not),
        entity_id_not_contains=_capped_text("entity_id__not_contains", (entity_id_not_contains or "").strip() or None),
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
