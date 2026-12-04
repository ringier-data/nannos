"""Debug sessions of MCP tool-call content logging (ADR-0018 Amendment 3).

By default the tool gateway (LiteLLM) logs a tool call's metadata only — the user's key,
server, tool, status, error class, timing — and never its arguments or result; the proxy's
callback (``packages/litellm-proxy/custom_logger.py``) blanks them on the logged copy. An
admin may switch one server's content logging on for 1, 4 or 24 hours to debug it: while the
session runs, the proxy logs that server's arguments and result text with PII and secrets
masked. A session ends at ``until`` by itself (the proxy compares it with each call's time),
so nothing has to switch it off; an admin may end it early.

Who switched what on or off, for which server and until when, is in the audit log
(``mcp_content_logging``). The proxy reads the running sessions from
``GET /api/v1/tool-gateway/litellm/content-logging`` (routers/tool_gateway_router.py), by
LiteLLM server name.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.audit import AuditAction, AuditEntityType
from ..models.mcp_server_admin import GatewayMcpServerContentLogging
from ..models.user import User
from .audit_service import AuditService

logger = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now(UTC)


class McpContentLogging:
    """The running sessions, one per server at most (``mcp_content_logging``)."""

    def __init__(self, audit_service: AuditService, clock=_now) -> None:
        self._audit = audit_service
        self._clock = clock

    async def active(self, db: AsyncSession) -> dict[str, tuple[str, GatewayMcpServerContentLogging]]:
        """``{server: (gateway, session)}`` for every session that has not ended."""
        rows = await db.execute(
            text(
                "SELECT c.server, c.gateway, c.until, c.enabled_by, c.enabled_at, "
                "NULLIF(TRIM(CONCAT_WS(' ', u.first_name, u.last_name)), '') AS enabled_by_name "
                "FROM mcp_content_logging c LEFT JOIN users u ON u.id = c.enabled_by "
                "WHERE c.until > :now"
            ),
            {"now": self._clock()},
        )
        return {
            row["server"]: (
                row["gateway"],
                GatewayMcpServerContentLogging(
                    until=row["until"],
                    enabled_by=row["enabled_by"],
                    enabled_by_name=row["enabled_by_name"],
                    enabled_at=row["enabled_at"],
                ),
            )
            for row in rows.mappings().all()
        }

    async def enable(
        self, db: AsyncSession, actor: User, server: str, gateway: str, hours: int
    ) -> GatewayMcpServerContentLogging:
        """Start (or replace) ``server``'s session for ``hours``; audited. The caller commits."""
        now = self._clock()
        until = now + timedelta(hours=hours)
        await db.execute(
            text(
                "INSERT INTO mcp_content_logging (server, gateway, until, enabled_by, enabled_at) "
                "VALUES (:server, :gateway, :until, :by, :now) "
                "ON CONFLICT (server) DO UPDATE SET gateway = EXCLUDED.gateway, until = EXCLUDED.until, "
                "enabled_by = EXCLUDED.enabled_by, enabled_at = EXCLUDED.enabled_at"
            ),
            {"server": server, "gateway": gateway, "until": until, "by": actor.id, "now": now},
        )
        await self._audit.log_action(
            db=db,
            actor=actor,
            entity_type=AuditEntityType.MCP_CONTENT_LOGGING,
            entity_id=server,
            action=AuditAction.ACTIVATE,
            changes={"server": server, "gateway": gateway, "hours": hours, "until": until.isoformat()},
        )
        logger.info("Content logging of %s on for %dh by user %s", server, hours, actor.id)
        return GatewayMcpServerContentLogging(
            until=until,
            enabled_by=actor.id,
            enabled_by_name=" ".join(p for p in (actor.first_name, actor.last_name) if p) or None,
            enabled_at=now,
        )

    async def disable(self, db: AsyncSession, actor: User, server: str) -> bool:
        """End ``server``'s session now. False when none was running. The caller commits."""
        result = await db.execute(
            text("DELETE FROM mcp_content_logging WHERE server = :server RETURNING until"),
            {"server": server},
        )
        row = result.first()
        if row is None or row[0] <= self._clock():
            return False
        await self._audit.log_action(
            db=db,
            actor=actor,
            entity_type=AuditEntityType.MCP_CONTENT_LOGGING,
            entity_id=server,
            action=AuditAction.DEACTIVATE,
            changes={"server": server, "was_until": row[0].isoformat()},
        )
        logger.info("Content logging of %s off by user %s", server, actor.id)
        return True

    async def forget(self, db: AsyncSession, server: str) -> None:
        """Drop ``server``'s session with the server itself (deleted at its gateway)."""
        await db.execute(text("DELETE FROM mcp_content_logging WHERE server = :server"), {"server": server})
