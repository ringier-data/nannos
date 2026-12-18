"""The tool-call log (ADR-0018 Amendment 10): one row per call, the gateway's own data.

A table ``tool_calls`` in the gateway's own schema (``TOOL_GATEWAY_DB_SCHEMA``, default
``tool_gateway``) of the shared PostgreSQL, created by the package's rambler migrations. One
row per tool call and one per code-mode script (``server`` ``code``, ``tool`` ``execute``),
tied together by ``script_id``. Typed columns, never values: argument NAMES only, a script's
length but never its code.

* **Writes never fail a call**: an error is logged (ids only) and the call's result goes back.
* **Reads** (:meth:`ToolCallLog.query`): exact filters, ``q`` (a substring of server or tool),
  newest first, keyset-paginated by an opaque cursor over ``(at, id)``.
* **Retention**: rows older than ``TOOL_CALL_RETENTION_DAYS`` are deleted periodically, in
  batches (:meth:`ToolCallLog.purge`).
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import (
    ARRAY,
    BigInteger,
    Column,
    DateTime,
    Integer,
    MetaData,
    Table,
    Text,
    and_,
    delete,
    insert,
    not_,
    or_,
    select,
    true,
)
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from .config import PostgresConfig

logger = logging.getLogger(__name__)

MAX_LIMIT = 200
DEFAULT_LIMIT = 50
PURGE_BATCH = 10_000
#: Most distinct values per facet.
MAX_FACETS = 500

metadata = MetaData()

#: Unqualified: the engine maps it into the configured schema (``schema_translate_map``).
tool_calls = Table(
    "tool_calls",
    metadata,
    Column("id", BigInteger, primary_key=True),
    Column("at", DateTime(timezone=True), nullable=False),
    Column("user_id", Text),
    Column("channel", Text, nullable=False),
    Column("client", Text),
    Column("conversation", Text),
    Column("client_request", Text),
    Column("script_id", Text),
    Column("gateway", Text),
    Column("server", Text),
    Column("tool", Text),
    Column("outcome", Text, nullable=False),
    Column("elapsed_ms", Integer),
    Column("arg_keys", ARRAY(Text)),
    Column("calls_started", Integer),
    Column("code_chars", Integer),
    Column("tool_set", Text),
)

#: The exact-match filters of the query API; each also takes ``<name>__not`` (none of the values).
FILTERS = (
    "user_id",
    "channel",
    "client",
    "server",
    "tool",
    "outcome",
    "conversation",
    "client_request",
    "script_id",
    "tool_set",
)

#: The filters that also take ``<name>__contains`` (a case-insensitive substring) and
#: ``<name>__not_contains`` (its exclusion).
CONTAINS_FILTERS = ("conversation", "client_request", "script_id", "tool_set")


@dataclass
class ToolCallRecord:
    """One row to write. ``at`` defaults to now."""

    channel: str
    outcome: str
    user_id: str | None = None
    client: str | None = None
    conversation: str | None = None
    client_request: str | None = None
    script_id: str | None = None
    gateway: str | None = None
    server: str | None = None
    tool: str | None = None
    elapsed_ms: int | None = None
    arg_keys: list[str] | None = None
    calls_started: int | None = None
    code_chars: int | None = None
    #: The slug of the tool set the call came through; None off a set's URL.
    tool_set: str | None = None
    at: datetime = field(default_factory=lambda: datetime.now(UTC))


@dataclass(frozen=True)
class ToolCallQuery:
    """``filters``: a row has one of the values; ``exclude``: none of them (a row without a value
    is kept); ``contains``: its value contains the substring; ``not_contains``: it does not (a row
    without a value is kept). Keys are names of :data:`FILTERS`."""

    filters: dict[str, tuple[str, ...]] = field(default_factory=dict)
    exclude: dict[str, tuple[str, ...]] = field(default_factory=dict)
    contains: dict[str, str] = field(default_factory=dict)
    not_contains: dict[str, str] = field(default_factory=dict)
    since: datetime | None = None
    until: datetime | None = None
    q: str | None = None
    limit: int = DEFAULT_LIMIT
    cursor: str | None = None


class InvalidCursor(ValueError):
    """The cursor is not one this service handed out."""


def encode_cursor(at: datetime, row_id: int) -> str:
    raw = json.dumps({"at": at.isoformat(), "id": row_id}, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[datetime, int]:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        data = json.loads(raw)
        at = datetime.fromisoformat(data["at"])
        row_id = int(data["id"])
    except (binascii.Error, ValueError, KeyError, TypeError):
        raise InvalidCursor("cursor is not valid") from None
    if at.tzinfo is None:
        raise InvalidCursor("cursor is not valid")
    return at, row_id


def _values(values: str | tuple[str, ...] | list[str]) -> list[str]:
    return [values] if isinstance(values, str) else list(values)


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def make_engine(cfg: PostgresConfig) -> AsyncEngine:
    # No `ssl` argument: asyncpg then reads PGSSLMODE / PGSSLROOTCERT itself (libpq's variables).
    connect_args: dict[str, Any] = {"server_settings": {"application_name": "tool-gateway"}}
    return create_async_engine(
        cfg.url,
        pool_pre_ping=True,
        pool_size=5,
        max_overflow=5,
        pool_timeout=10,
        connect_args=connect_args,
        execution_options={"schema_translate_map": {None: cfg.schema}},
    )


class ToolCallLog:
    """Writes and reads ``tool_calls`` over one async engine."""

    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine

    async def write(self, record: ToolCallRecord) -> None:
        """Insert one row. Never raises: the call happened, a failed record must not hide it."""
        try:
            async with self.engine.begin() as conn:
                await conn.execute(insert(tool_calls).values(**asdict(record)))
        except Exception as e:  # noqa: BLE001 - logged, never fails the call
            logger.error(
                "Tool-call log: writing a %s/%s call of user %s failed (%s)",
                record.server,
                record.tool,
                record.user_id,
                type(e).__name__,
            )

    async def query(self, query: ToolCallQuery) -> tuple[list[dict[str, Any]], str | None]:
        """Rows matching ``query``, newest first, and the cursor of the next page (or None)."""
        limit = max(1, min(int(query.limit), MAX_LIMIT))
        conditions = []
        for name, values in query.filters.items():
            if name not in FILTERS:
                raise ValueError(f"unknown filter {name}")
            conditions.append(tool_calls.c[name].in_(_values(values)))
        for name, values in query.exclude.items():
            if name not in FILTERS:
                raise ValueError(f"unknown filter {name}")
            # Most of these columns are nullable: a bare NOT IN would drop the rows without a value.
            column = tool_calls.c[name]
            conditions.append(or_(column.is_(None), column.not_in(_values(values))))
        for name, term in query.contains.items():
            if name not in CONTAINS_FILTERS:
                raise ValueError(f"unknown filter {name}__contains")
            conditions.append(tool_calls.c[name].ilike(f"%{_escape_like(term)}%", escape="\\"))
        for name, term in query.not_contains.items():
            if name not in CONTAINS_FILTERS:
                raise ValueError(f"unknown filter {name}__not_contains")
            column = tool_calls.c[name]
            match = column.ilike(f"%{_escape_like(term)}%", escape="\\")
            conditions.append(or_(column.is_(None), not_(match)))
        if query.since is not None:
            conditions.append(tool_calls.c.at >= query.since)
        if query.until is not None:
            conditions.append(tool_calls.c.at < query.until)
        if query.q:
            pattern = f"%{_escape_like(query.q)}%"
            conditions.append(
                or_(
                    tool_calls.c.server.ilike(pattern, escape="\\"),
                    tool_calls.c.tool.ilike(pattern, escape="\\"),
                )
            )
        if query.cursor:
            at, row_id = decode_cursor(query.cursor)
            conditions.append(
                or_(tool_calls.c.at < at, and_(tool_calls.c.at == at, tool_calls.c.id < row_id)),
            )
        statement = (
            select(tool_calls)
            .where(and_(true(), *conditions))
            .order_by(tool_calls.c.at.desc(), tool_calls.c.id.desc())
            .limit(limit + 1)
        )
        async with self.engine.connect() as conn:
            rows = (await conn.execute(statement)).mappings().all()
        page = [dict(r) for r in rows[:limit]]
        next_cursor = encode_cursor(page[-1]["at"], page[-1]["id"]) if len(rows) > limit else None
        return [_as_item(r) for r in page], next_cursor

    async def facets(self, since: datetime | None, until: datetime | None) -> dict[str, list[Any]]:
        """The distinct values of the filterable columns in a time window, for a page's filter
        lists: sorted, each capped at :data:`MAX_FACETS`. Bounded by time (the ``at`` index)."""
        window = [c for c in (since and tool_calls.c.at >= since, until and tool_calls.c.at < until) if c is not None]
        where = and_(true(), *window)

        def distinct(*columns: Any):
            not_null = [c.isnot(None) for c in columns]
            return select(*columns).where(where, *not_null).distinct().order_by(*columns).limit(MAX_FACETS)

        async with self.engine.connect() as conn:
            servers = (await conn.execute(distinct(tool_calls.c.server))).scalars().all()
            tools = (await conn.execute(distinct(tool_calls.c.server, tool_calls.c.tool))).all()
            clients = (await conn.execute(distinct(tool_calls.c.client))).scalars().all()
            channels = (await conn.execute(distinct(tool_calls.c.channel))).scalars().all()
            outcomes = (await conn.execute(distinct(tool_calls.c.outcome))).scalars().all()
        return {
            "servers": list(servers),
            "tools": [{"server": server, "tool": tool} for server, tool in tools],
            "clients": list(clients),
            "channels": list(channels),
            "outcomes": list(outcomes),
        }

    async def purge(self, retention_days: int, *, batch: int = PURGE_BATCH) -> int:
        """Delete rows older than ``retention_days``, in batches; the number deleted."""
        if retention_days <= 0:
            return 0
        cutoff = datetime.now(UTC) - timedelta(days=retention_days)
        total = 0
        while True:
            old = select(tool_calls.c.id).where(tool_calls.c.at < cutoff).limit(batch).scalar_subquery()
            async with self.engine.begin() as conn:
                deleted = (await conn.execute(delete(tool_calls).where(tool_calls.c.id.in_(old)))).rowcount or 0
            total += deleted
            if deleted < batch:
                return total


def _as_item(row: dict[str, Any]) -> dict[str, Any]:
    item = dict(row)
    item["id"] = str(row["id"])
    item["at"] = row["at"].isoformat()
    item["arg_keys"] = list(row["arg_keys"]) if row["arg_keys"] is not None else None
    return item
