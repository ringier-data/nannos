"""Audit service for logging all changes."""

import base64
import binascii
import json
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.audit import (
    AuditAction,
    AuditActionFacet,
    AuditActorFacet,
    AuditEntityType,
    AuditEntityTypeFacet,
    AuditLog,
    AuditLogFacets,
)
from ..models.user import User
from ..utils.sql_search import like_clause, like_contains

logger = logging.getLogger(__name__)

DEFAULT_LIMIT = 50
MAX_LIMIT = 200
#: Most actors the facets name (the most active first).
MAX_ACTOR_FACETS = 500


@dataclass(frozen=True)
class AuditLogFilters:
    """The filters of the audit log list and its facets.

    Each faceted dimension (entity type, action, actor subject) takes any number of values to
    include (``entity_type``: the entry has one of them) and to exclude (``entity_type_not``: it
    has none of them); empty means no filter. ``entity_id`` is exact and ``entity_id_not`` its
    exclusion, ``entity_id_contains`` a substring and ``entity_id_not_contains`` its exclusion; ``search`` a substring of the entity id, the actor subject, or the actor's name or
    e-mail."""

    entity_type: tuple[AuditEntityType, ...] = ()
    entity_type_not: tuple[AuditEntityType, ...] = ()
    action: tuple[AuditAction, ...] = ()
    action_not: tuple[AuditAction, ...] = ()
    actor: tuple[str, ...] = ()
    actor_not: tuple[str, ...] = ()
    entity_id: str | None = None
    entity_id_not: str | None = None
    entity_id_contains: str | None = None
    entity_id_not_contains: str | None = None
    from_date: datetime | None = None
    to_date: datetime | None = None
    search: str | None = None


#: Entity types the model keeps for old rows but the database enum no longer has.
_RETIRED_ENTITY_TYPES = frozenset({AuditEntityType.FRONT_DOOR_PROFILE})
_MAX_ROW_ID = 2**31 - 1


class InvalidCursor(ValueError):
    """The cursor is not one this service handed out."""


def encode_cursor(created_at: datetime, row_id: int) -> str:
    """An opaque cursor for the entry after ``(created_at, row_id)`` in the list's order."""
    raw = json.dumps({"at": created_at.isoformat(), "id": row_id}, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[datetime, int]:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        data = json.loads(raw)
        created_at = datetime.fromisoformat(data["at"])
        row_id = int(data["id"])
    except (binascii.Error, ValueError, KeyError, TypeError):
        raise InvalidCursor("cursor is not valid") from None
    if created_at.tzinfo is None:
        raise InvalidCursor("cursor is not valid")
    if not 0 < row_id <= _MAX_ROW_ID:  # audit_logs.id is SERIAL; a bigger id fails the query
        raise InvalidCursor("cursor is not valid")
    return created_at, row_id


class AuditService:
    """Service for managing audit logs."""

    async def log_action(
        self,
        db: AsyncSession,
        actor: User,
        entity_type: AuditEntityType,
        entity_id: str,
        action: AuditAction,
        changes: dict[str, Any] | None = None,
    ) -> AuditLog:
        """Log an audit action.

        Args:
            db: Database session
            actor: The user performing the action
            entity_type: Type of entity being modified
            entity_id: ID of the entity being modified
            action: The action being performed
            changes: Dictionary with 'before' and 'after' state

        Returns:
            The created audit log entry
        """
        query = text("""
            INSERT INTO audit_logs (actor_sub, entity_type, entity_id, action, changes)
            VALUES (:actor_sub, :entity_type, :entity_id, :action, :changes)
            RETURNING id, actor_sub, entity_type, entity_id, action, changes, created_at
        """)

        try:
            result = await db.execute(
                query,
                {
                    "actor_sub": actor.sub,
                    "entity_type": entity_type.value,
                    "entity_id": str(entity_id),
                    "action": action.value,
                    "changes": json.dumps(changes or {}),
                },
            )
            row = result.mappings().first()

            if row is None:
                raise RuntimeError("Failed to create audit log entry")

            logger.info(f"Audit: {actor.sub} performed {action.value} on {entity_type.value}:{entity_id}")

            return AuditLog(
                id=row["id"],
                actor_sub=row["actor_sub"],
                entity_type=AuditEntityType(row["entity_type"]),
                entity_id=row["entity_id"],
                action=AuditAction(row["action"]),
                changes=row["changes"],
                created_at=row["created_at"],
            )
        except Exception as e:
            logger.error(f"Failed to log audit action: {e}")
            raise

    async def list_logs(
        self,
        db: AsyncSession,
        filters: AuditLogFilters | None = None,
        limit: int = DEFAULT_LIMIT,
        cursor: str | None = None,
    ) -> tuple[list[AuditLog], str | None]:
        """Entries matching ``filters``, newest first, and the cursor of the next page (or None).

        Keyset-paginated on ``(created_at, id)``, the list's own order: a page starts strictly
        after the last entry of the one before, so entries written meanwhile neither repeat nor
        shift a row out of the next page. No total is counted here (see :meth:`facets`).

        Raises :class:`InvalidCursor` for a cursor this service did not hand out.
        """
        limit = max(1, min(int(limit), MAX_LIMIT))
        dimensions, common, params = _filter_sql(filters or AuditLogFilters())
        conditions = [*dimensions.values(), *common]
        if cursor:
            created_at, row_id = decode_cursor(cursor)
            # Spelled with a bare upper bound on created_at so its index bounds the scan; the
            # tie on equal timestamps is broken by id.
            conditions.append("created_at <= :cursor_at AND (created_at < :cursor_at OR id < :cursor_id)")
            params["cursor_at"] = created_at
            params["cursor_id"] = row_id
        params["limit"] = limit + 1
        where_clause = "WHERE " + " AND ".join(conditions) if conditions else ""

        # The actor is joined onto the page only (users.sub is unique), so the filters and the
        # keyset stay on audit_logs alone.
        data_query = text(f"""
            SELECT a.id, a.actor_sub, a.entity_type, a.entity_id, a.action, a.changes, a.created_at,
                   u.id AS actor_id,
                   NULLIF(btrim(concat_ws(' ', u.first_name, u.last_name)), '') AS actor_name,
                   NULLIF(u.email, '') AS actor_email,
                   u.is_service_account AS actor_is_service_account
            FROM (
                SELECT id, actor_sub, entity_type, entity_id, action, changes, created_at
                FROM audit_logs
                {where_clause}
                ORDER BY created_at DESC, id DESC
                LIMIT :limit
            ) a
            LEFT JOIN users u ON u.sub = a.actor_sub
            ORDER BY a.created_at DESC, a.id DESC
        """)

        try:
            rows = (await db.execute(data_query, params)).mappings().all()
        except Exception as e:
            # The exception text would carry the bound parameters (a search term).
            logger.error("Failed to list audit logs (%s)", type(e).__name__)
            raise

        page = rows[:limit]
        next_cursor = encode_cursor(page[-1]["created_at"], page[-1]["id"]) if len(rows) > limit else None
        logs = [
            AuditLog(
                id=row["id"],
                actor_sub=row["actor_sub"],
                entity_type=AuditEntityType(row["entity_type"]),
                entity_id=row["entity_id"],
                action=AuditAction(row["action"]),
                changes=row["changes"],
                created_at=row["created_at"],
                actor_id=row["actor_id"],
                actor_name=row["actor_name"],
                actor_email=row["actor_email"],
                actor_is_service_account=row["actor_is_service_account"],
            )
            for row in page
        ]
        return logs, next_cursor

    async def facets(self, db: AsyncSession, filters: AuditLogFilters | None = None) -> AuditLogFacets:
        """The entity types, actions and actors of the entries matching ``filters``, with counts,
        and how many entries match.

        Each facet is counted under every filter but its own, so a filter list offers the values
        it can switch to (picking an action does not empty the action list). One scan: the
        filters no facet ignores bound the rows, the three dimension filters become per-facet
        ``FILTER`` clauses, and ``GROUPING SETS`` aggregates all four answers at once.
        """
        dimensions, common, params = _filter_sql(filters or AuditLogFilters())
        type_c = dimensions.get("entity_type", "TRUE")
        action_c = dimensions.get("action", "TRUE")
        actor_c = dimensions.get("actor", "TRUE")
        where_clause = "WHERE " + " AND ".join(common) if common else ""
        query = text(f"""
            SELECT entity_type::text AS entity_type, action::text AS action, actor_sub,
                   GROUPING(entity_type, action, actor_sub) AS grouping,
                   count(*) FILTER (WHERE {action_c} AND {actor_c}) AS n_entity_type,
                   count(*) FILTER (WHERE {type_c} AND {actor_c}) AS n_action,
                   count(*) FILTER (WHERE {type_c} AND {action_c}) AS n_actor,
                   count(*) FILTER (WHERE {type_c} AND {action_c} AND {actor_c}) AS n_total
            FROM audit_logs
            {where_clause}
            GROUP BY GROUPING SETS ((entity_type), (action), (actor_sub), ())
        """)
        try:
            rows = (await db.execute(query, params)).mappings().all()
        except Exception as e:
            logger.error("Failed to count audit log facets (%s)", type(e).__name__)
            raise

        entity_types: list[AuditEntityTypeFacet] = []
        actions: list[AuditActionFacet] = []
        actor_counts: list[tuple[str, int]] = []
        total = 0
        # GROUPING() sets a bit per column NOT grouped in the row's set (entity_type highest).
        for row in rows:
            grouping = row["grouping"]
            if grouping == 0b011 and row["n_entity_type"]:
                entity_types.append(
                    AuditEntityTypeFacet(value=AuditEntityType(row["entity_type"]), count=row["n_entity_type"])
                )
            elif grouping == 0b101 and row["n_action"]:
                actions.append(AuditActionFacet(value=AuditAction(row["action"]), count=row["n_action"]))
            elif grouping == 0b110 and row["n_actor"]:
                actor_counts.append((row["actor_sub"], row["n_actor"]))
            elif grouping == 0b111:
                total = row["n_total"]
        entity_types.sort(key=lambda f: (-f.count, f.value.value))
        actions.sort(key=lambda f: (-f.count, f.value.value))
        actor_counts.sort(key=lambda a: (-a[1], a[0]))
        actor_counts = actor_counts[:MAX_ACTOR_FACETS]

        known: dict[str, Any] = {}
        if actor_counts:
            users = await db.execute(
                text("""
                    SELECT sub, id,
                           NULLIF(btrim(concat_ws(' ', first_name, last_name)), '') AS name,
                           NULLIF(email, '') AS email,
                           is_service_account
                    FROM users
                    WHERE sub = ANY(:subs)
                """),
                {"subs": [sub for sub, _ in actor_counts]},
            )
            known = {row["sub"]: row for row in users.mappings().all()}
        actors = [
            AuditActorFacet(
                sub=sub,
                count=count,
                user_id=known[sub]["id"] if sub in known else None,
                name=known[sub]["name"] if sub in known else None,
                email=known[sub]["email"] if sub in known else None,
                is_service_account=known[sub]["is_service_account"] if sub in known else None,
            )
            for sub, count in actor_counts
        ]
        return AuditLogFacets(entity_types=entity_types, actions=actions, actors=actors, total=total)


def _in_list(column: str, name: str, values: list[str], params: dict[str, Any], negate: bool = False) -> str:
    """``column IN (:name_0, :name_1, …)`` (or ``NOT IN``) with each value bound on its own: an
    enum column compares as the enum, so ``idx_audit_entity`` still serves an include filter."""
    keys = [f"{name}_{i}" for i in range(len(values))]
    params.update(zip(keys, values, strict=True))
    return f"{column} {'NOT IN' if negate else 'IN'} ({', '.join(':' + k for k in keys)})"


def _dimension_sql(
    column: str, name: str, include: list[str] | None, exclude: list[str], params: dict[str, Any]
) -> str | None:
    """One faceted dimension's condition: its include list AND its exclude list (columns are
    NOT NULL, so a bare NOT IN is exact). ``include`` None means no include filter; an empty
    list means one whose every value was dropped, which matches nothing."""
    parts: list[str] = []
    if include is not None:
        parts.append(_in_list(column, name, include, params) if include else "FALSE")
    if exclude:
        parts.append(_in_list(column, f"{name}_not", exclude, params, negate=True))
    return " AND ".join(parts) if parts else None


def _filter_sql(filters: AuditLogFilters) -> tuple[dict[str, str], list[str], dict[str, Any]]:
    """The SQL conditions of ``filters`` on ``audit_logs`` (unqualified columns): those on a
    faceted dimension by name (``entity_type``, ``action``, ``actor``; include and exclude
    together, so a facet ignores both), the rest as a list, and the bound parameters of both."""
    dimensions: dict[str, str] = {}
    common: list[str] = []
    params: dict[str, Any] = {}

    def live_types(types: tuple[AuditEntityType, ...]) -> list[str]:
        # A retired type is known to the model (old rows read) but not to a fresh database enum:
        # binding it would fail the query, and no row of a fresh database can have it.
        return [t.value for t in dict.fromkeys(types) if t not in _RETIRED_ENTITY_TYPES]

    def values(items: tuple[Any, ...]) -> list[str]:
        return [getattr(v, "value", v) for v in dict.fromkeys(items)]

    for name, column, include, exclude in (
        ("entity_type", "entity_type", live_types(filters.entity_type), live_types(filters.entity_type_not)),
        ("action", "action", values(filters.action), values(filters.action_not)),
        ("actor", "actor_sub", values(filters.actor), values(filters.actor_not)),
    ):
        asked = bool(getattr(filters, name))
        condition = _dimension_sql(column, name, include if asked else None, exclude, params)
        if condition:
            dimensions[name] = condition

    if filters.entity_id:
        common.append("entity_id = :entity_id")
        params["entity_id"] = filters.entity_id
    if filters.entity_id_contains:
        common.append(like_clause("entity_id", param="entity_id_contains"))
        params["entity_id_contains"] = like_contains(filters.entity_id_contains)
    if filters.entity_id_not:
        common.append("entity_id <> :entity_id_not")
        params["entity_id_not"] = filters.entity_id_not
    if filters.entity_id_not_contains:
        common.append("NOT " + like_clause("entity_id", param="entity_id_not_contains"))
        params["entity_id_not_contains"] = like_contains(filters.entity_id_not_contains)
    if filters.from_date:
        common.append("created_at >= :from_date")
        params["from_date"] = filters.from_date
    if filters.to_date:
        common.append("created_at <= :to_date")
        params["to_date"] = filters.to_date
    if filters.search:
        # `changes` is deliberately not searched: it is a JSONB blob on the
        # largest table, and matching it would detoast and cast every row.
        # The actor is matched through `users` as a semi-join so the data
        # query needs no join; subs with no user row (service accounts) are
        # still found by the `actor_sub` match itself.
        common.append(
            "("
            + like_clause("entity_id", "actor_sub")
            + " OR actor_sub IN (SELECT u.sub FROM users u WHERE "
            + like_clause("u.email", "concat_ws(' ', u.first_name, u.last_name)")
            + "))"
        )
        params["search"] = like_contains(filters.search)
    return dimensions, common, params
