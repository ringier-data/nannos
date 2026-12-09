"""Storage for Nannos-held connections (ADR-0018 point 4).

* ``ConnectionServerRepository``: which servers are Nannos-held and how their
  authorization server is reached. Admin data, an ``AuditedRepository`` like broker
  clients; the encrypted client secret is redacted from the audit trail. The discovery and
  dynamic-registration cache (``connection_server_registrations``) is the upstream's
  answer, not admin data, and is written directly; the admin action that drops it is
  audited.
* ``UserConnectionRepository``: each user's connection and the connects in flight.
  Sign-in state like ``user_offline_tokens`` and ``broker_login_requests``, so not an
  ``AuditedRepository``: what the rows record (connect, disconnect, every token read) is
  audited by ``ConnectionService`` where it happens, without the token columns.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.audit import AuditEntityType
from ..models.user import User
from .base import AuditedRepository

_SERVER_SELECT = """
    SELECT s.*, r.registered_at,
           (SELECT COUNT(*) FROM user_connections uc WHERE uc.server_id = s.id) AS connection_count,
           (SELECT COUNT(*) FROM user_connections uc WHERE uc.server_id = s.id AND uc.state = 'connected')
               AS connected_count,
           (SELECT COUNT(*) FROM user_connections uc WHERE uc.server_id = s.id AND uc.state = 'expired')
               AS expired_count
    FROM connection_servers s
    LEFT JOIN connection_server_registrations r ON r.server_id = s.id
"""


class ConnectionServerRepository(AuditedRepository):
    def __init__(self) -> None:
        super().__init__(
            entity_type=AuditEntityType.CONNECTION_SERVER,
            table_name="connection_servers",
            sensitive_fields={"client_secret_encrypted"},
        )

    async def create_server(self, db: AsyncSession, actor: User, fields: dict[str, Any]) -> int:
        """Insert a server. A slug that is already taken is a ValueError."""
        try:
            async with db.begin_nested():
                return await self.create(db=db, actor=actor, fields=fields)
        except IntegrityError as e:
            raise ValueError("server is already registered") from e

    async def get_by_id(self, db: AsyncSession, server_pk: int) -> dict[str, Any] | None:
        result = await db.execute(text(_SERVER_SELECT + " WHERE s.id = :id"), {"id": server_pk})
        row = result.mappings().first()
        return dict(row) if row else None

    async def get_by_slug(self, db: AsyncSession, server: str) -> dict[str, Any] | None:
        result = await db.execute(text(_SERVER_SELECT + " WHERE s.server = :server"), {"server": server})
        row = result.mappings().first()
        return dict(row) if row else None

    async def list_all(self, db: AsyncSession) -> list[dict[str, Any]]:
        result = await db.execute(text(_SERVER_SELECT + " ORDER BY s.server"))
        return [dict(row) for row in result.mappings().all()]

    async def update_server(
        self, db: AsyncSession, actor: User, server_pk: int, fields: dict[str, Any], *, drop_registration: bool
    ) -> None:
        """Update, and drop the registration cache when the change makes it wrong (the next
        connect then rebuilds it). Users' refreshes run on the stored registration, so a
        drop expires every connection: only a change to how the server is reached may."""
        await self.update(db=db, actor=actor, entity_id=server_pk, fields=fields)
        if drop_registration:
            await self.drop_registration(db, server_pk)

    async def delete_server(self, db: AsyncSession, actor: User, server_pk: int) -> None:
        await self.delete(db=db, actor=actor, entity_id=server_pk, soft=False)

    # ----------------------------------------------------------- registration cache

    async def get_registration(self, db: AsyncSession, server_pk: int) -> dict[str, Any] | None:
        result = await db.execute(
            text("SELECT * FROM connection_server_registrations WHERE server_id = :id"), {"id": server_pk}
        )
        row = result.mappings().first()
        return dict(row) if row else None

    async def save_registration(self, db: AsyncSession, server_pk: int, fields: dict[str, Any]) -> None:
        """Store what discovery and registration found. A concurrent first connect that
        registered too wins or loses as a whole row; either registration works."""
        columns = ["server_id", *fields.keys()]
        await db.execute(
            text(f"""
                INSERT INTO connection_server_registrations ({", ".join(columns)})
                VALUES ({", ".join(f":{c}" for c in columns)})
                ON CONFLICT (server_id) DO UPDATE SET
                    {", ".join(f"{c} = EXCLUDED.{c}" for c in fields)}
            """),
            {"server_id": server_pk, **fields},
        )

    async def set_token_auth_method(self, db: AsyncSession, server_pk: int, method: str, *, registration: bool) -> None:
        """Remember the client authentication the token endpoint accepts (it refused the
        configured one): on the server's own client, or on its discovered registration."""
        table, key = ("connection_server_registrations", "server_id") if registration else ("connection_servers", "id")
        await db.execute(
            text(f"UPDATE {table} SET token_endpoint_auth_method = :method WHERE {key} = :id"),
            {"method": method, "id": server_pk},
        )

    async def drop_registration(self, db: AsyncSession, server_pk: int) -> bool:
        result = await db.execute(
            text("DELETE FROM connection_server_registrations WHERE server_id = :id"), {"id": server_pk}
        )
        return result.rowcount > 0


@dataclass(frozen=True)
class ConnectionLogin:
    """A connect a user started and has not finished."""

    state_hash: str
    user_id: str
    server_id: int
    verifier_salt: bytes
    redirect_uri: str
    oauth_client_id: str
    return_to: str


_CONNECTION_COLUMNS = """
    uc.user_id, uc.server_id, uc.state, uc.holder, uc.oauth_client_id,
    uc.refresh_token_encrypted, uc.access_token_encrypted, uc.access_expires_at,
    uc.refresh_expires_at, uc.scopes, uc.connected_at, uc.refreshed_at, uc.expired_at, uc.updated_at
"""


class UserConnectionRepository:
    # ---------------------------------------------------------------- connections

    async def list_for_user(self, db: AsyncSession, user_id: str) -> list[dict[str, Any]]:
        """Every enabled Nannos-held server, with the user's connection when they have one."""
        result = await db.execute(
            text("""
                SELECT s.server, s.display_name, s.description,
                       uc.state, uc.holder, uc.connected_at, uc.access_expires_at,
                       uc.refresh_expires_at, (uc.refresh_token_encrypted IS NOT NULL) AS has_refresh_token
                FROM connection_servers s
                LEFT JOIN user_connections uc ON uc.server_id = s.id AND uc.user_id = :user_id
                WHERE s.enabled
                ORDER BY s.display_name, s.server
            """),
            {"user_id": user_id},
        )
        return [dict(row) for row in result.mappings().all()]

    async def get(
        self, db: AsyncSession, user_id: str, server_id: int, *, for_update: bool = False
    ) -> dict[str, Any] | None:
        """The connection row. With *for_update*, row-locked until the transaction ends:
        the one refresh per (user, server) across replicas."""
        lock = " FOR UPDATE" if for_update else ""
        result = await db.execute(
            text(
                f"SELECT {_CONNECTION_COLUMNS} FROM user_connections uc "
                f"WHERE uc.user_id = :user_id AND uc.server_id = :server_id{lock}"
            ),
            {"user_id": user_id, "server_id": server_id},
        )
        row = result.mappings().first()
        return dict(row) if row else None

    async def upsert_connected(
        self,
        db: AsyncSession,
        *,
        user_id: str,
        server_id: int,
        oauth_client_id: str,
        refresh_blob: bytes | None,
        access_blob: bytes,
        access_expires_at: datetime | None,
        refresh_expires_at: datetime | None,
        scopes: list[str],
        now: datetime,
    ) -> None:
        """A completed connect: replaces whatever the user had for this server."""
        await db.execute(
            text("""
                INSERT INTO user_connections
                    (user_id, server_id, state, holder, oauth_client_id, refresh_token_encrypted,
                     access_token_encrypted, access_expires_at, refresh_expires_at, scopes,
                     connected_at, refreshed_at, expired_at, updated_at)
                VALUES (:user_id, :server_id, 'connected', 'nannos', :oauth_client_id, :refresh_blob,
                        :access_blob, :access_expires_at, :refresh_expires_at, :scopes,
                        :now, :now, NULL, :now)
                ON CONFLICT (user_id, server_id) DO UPDATE SET
                    state = 'connected',
                    oauth_client_id = EXCLUDED.oauth_client_id,
                    refresh_token_encrypted = EXCLUDED.refresh_token_encrypted,
                    access_token_encrypted = EXCLUDED.access_token_encrypted,
                    access_expires_at = EXCLUDED.access_expires_at,
                    refresh_expires_at = EXCLUDED.refresh_expires_at,
                    scopes = EXCLUDED.scopes,
                    connected_at = EXCLUDED.connected_at,
                    refreshed_at = EXCLUDED.refreshed_at,
                    expired_at = NULL,
                    updated_at = EXCLUDED.updated_at
            """),
            {
                "user_id": user_id,
                "server_id": server_id,
                "oauth_client_id": oauth_client_id,
                "refresh_blob": refresh_blob,
                "access_blob": access_blob,
                "access_expires_at": access_expires_at,
                "refresh_expires_at": refresh_expires_at,
                "scopes": scopes,
                "now": now,
            },
        )

    async def save_refresh(
        self,
        db: AsyncSession,
        *,
        user_id: str,
        server_id: int,
        access_blob: bytes,
        access_expires_at: datetime | None,
        refresh_blob: bytes | None,
        refresh_expires_at: datetime | None,
        scopes: list[str] | None,
        now: datetime,
    ) -> None:
        """A successful refresh. *refresh_blob* None keeps the stored refresh token (the
        server did not rotate it); a rotated one replaces it in this same statement."""
        await db.execute(
            text("""
                UPDATE user_connections SET
                    access_token_encrypted = :access_blob,
                    access_expires_at = :access_expires_at,
                    refresh_token_encrypted = COALESCE(:refresh_blob, refresh_token_encrypted),
                    refresh_expires_at = CASE WHEN CAST(:refresh_blob AS BYTEA) IS NULL
                                              THEN refresh_expires_at ELSE :refresh_expires_at END,
                    scopes = COALESCE(:scopes, scopes),
                    refreshed_at = :now,
                    updated_at = :now
                WHERE user_id = :user_id AND server_id = :server_id
            """),
            {
                "user_id": user_id,
                "server_id": server_id,
                "access_blob": access_blob,
                "access_expires_at": access_expires_at,
                "refresh_blob": refresh_blob,
                "refresh_expires_at": refresh_expires_at,
                "scopes": scopes,
                "now": now,
            },
        )

    async def mark_expired(self, db: AsyncSession, user_id: str, server_id: int, now: datetime) -> None:
        """The authorization server refused the refresh token, or there is none: the
        connection stays listed as expired, and its tokens are dropped."""
        await db.execute(
            text("""
                UPDATE user_connections SET
                    state = 'expired', expired_at = :now, updated_at = :now,
                    access_token_encrypted = NULL, access_expires_at = NULL,
                    refresh_token_encrypted = NULL
                WHERE user_id = :user_id AND server_id = :server_id
            """),
            {"user_id": user_id, "server_id": server_id, "now": now},
        )

    async def delete(self, db: AsyncSession, user_id: str, server_id: int) -> dict[str, Any] | None:
        """Remove one connection, returning its row (for revocation) or None."""
        result = await db.execute(
            text("""
                DELETE FROM user_connections WHERE user_id = :user_id AND server_id = :server_id
                RETURNING user_id, server_id, oauth_client_id, refresh_token_encrypted, access_token_encrypted
            """),
            {"user_id": user_id, "server_id": server_id},
        )
        row = result.mappings().first()
        return dict(row) if row else None

    async def delete_for_user(self, db: AsyncSession, user_id: str) -> list[dict[str, Any]]:
        """Remove every connection of a user, returning the rows (for revocation)."""
        result = await db.execute(
            text("""
                DELETE FROM user_connections WHERE user_id = :user_id
                RETURNING user_id, server_id, oauth_client_id, refresh_token_encrypted, access_token_encrypted
            """),
            {"user_id": user_id},
        )
        return [dict(row) for row in result.mappings().all()]

    async def list_for_server(self, db: AsyncSession, server_id: int) -> list[dict[str, Any]]:
        result = await db.execute(
            text("""
                SELECT user_id, server_id, oauth_client_id, refresh_token_encrypted, access_token_encrypted
                FROM user_connections WHERE server_id = :server_id
            """),
            {"server_id": server_id},
        )
        return [dict(row) for row in result.mappings().all()]

    # -------------------------------------------------------------- connects in flight

    async def purge_expired_logins(self, db: AsyncSession, before: datetime) -> None:
        await db.execute(text("DELETE FROM connection_login_requests WHERE expires_at < :before"), {"before": before})

    async def create_login(
        self,
        db: AsyncSession,
        *,
        state_hash: str,
        user_id: str,
        server_id: int,
        verifier_salt: bytes,
        redirect_uri: str,
        oauth_client_id: str,
        return_to: str,
        now: datetime,
        expires_at: datetime,
    ) -> None:
        await db.execute(
            text("""
                INSERT INTO connection_login_requests
                    (state_hash, user_id, server_id, verifier_salt, redirect_uri, oauth_client_id,
                     return_to, created_at, expires_at)
                VALUES (:state_hash, :user_id, :server_id, :verifier_salt, :redirect_uri, :oauth_client_id,
                        :return_to, :now, :expires_at)
            """),
            {
                "state_hash": state_hash,
                "user_id": user_id,
                "server_id": server_id,
                "verifier_salt": verifier_salt,
                "redirect_uri": redirect_uri,
                "oauth_client_id": oauth_client_id,
                "return_to": return_to,
                "now": now,
                "expires_at": expires_at,
            },
        )

    async def consume_login(self, db: AsyncSession, state_hash: str, now: datetime) -> ConnectionLogin | None:
        """Complete the connect for this state, once: unknown, expired and already-used
        states all answer None. One statement, so two callbacks cannot both win."""
        result = await db.execute(
            text("""
                UPDATE connection_login_requests SET completed_at = :now
                WHERE state_hash = :state_hash AND completed_at IS NULL AND expires_at > :now
                RETURNING state_hash, user_id, server_id, verifier_salt, redirect_uri, oauth_client_id, return_to
            """),
            {"state_hash": state_hash, "now": now},
        )
        row = result.mappings().first()
        if row is None:
            return None
        return ConnectionLogin(
            state_hash=row["state_hash"],
            user_id=row["user_id"],
            server_id=row["server_id"],
            verifier_salt=bytes(row["verifier_salt"]),
            redirect_uri=row["redirect_uri"],
            oauth_client_id=row["oauth_client_id"],
            return_to=row["return_to"],
        )

    # ------------------------------------------------------------------ parked runs

    async def parked_runs_of(self, db: AsyncSession, user_id: str) -> list[dict[str, Any]]:
        """The user's scheduled runs parked on an authorization (ADR-0009) that is still
        unanswered, with the ask they carry. Read-only; the scheduler resumes them."""
        result = await db.execute(
            text("""
                SELECT r.id AS run_id, r.subscription_id AS job_id, r.parked_payload
                FROM scheduled_job_runs r
                JOIN scheduled_job_subscriptions s ON s.id = r.subscription_id
                WHERE s.user_id = :user_id AND s.deleted_at IS NULL
                  AND r.status = 'auth_required' AND r.parked_task_id IS NOT NULL
                ORDER BY r.id
            """),
            {"user_id": user_id},
        )
        runs = []
        for row in result.mappings().all():
            payload = row["parked_payload"]
            if isinstance(payload, str):
                payload = json.loads(payload)
            runs.append({"run_id": row["run_id"], "job_id": row["job_id"], "parked_payload": payload})
        return runs
