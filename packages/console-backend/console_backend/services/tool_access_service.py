"""Nannos-owned tool access, projected onto per-user LiteLLM keys (ADR-0018 point 5, Amendment 1).

Policy
------
Groups grant tool servers (``group_tool_grants``): all of a server's tools, or a subset. A
user's access is the UNION over their live groups. This is the source of truth for the
LiteLLM gateway; the Gatana gateway keeps its own team/profile projection (outbound SCIM and
``mcp_gateway_server_access_service``), which this module does not touch.

Keys
----
Every user who calls a tool through LiteLLM has one LiteLLM virtual key, minted here with
the proxy's master key on first need (``access_for``), confined to the MCP data plane and to
no model, carrying the user's union as its ``object_permission``. Nannos services get it per
call from ``POST /api/v1/tool-gateway/litellm/key`` and cache it briefly; the key never
reaches a browser, a log or the audit trail.

* **Projection** happens only from COMMITTED rows. A group, membership or policy change marks
  the affected keys (``grant_digest = NULL``) inside its own transaction; the projector
  (:meth:`project_dirty`, every few seconds, and right after an admin write) writes the proxy
  and then the digest. The key route re-projects a stale key before handing it out, and the
  periodic :meth:`reconcile` recomputes every key, so a change made by a path that forgot to
  mark still converges.
* **Revocation** is a delete at the proxy, which refuses the key on its next request. It is
  marked in the caller's transaction (``state = 'revoking'``) and carried out after commit by
  :meth:`flush_revocations`, retried until the proxy confirms. A user's deletion revokes;
  so does a suspension (the key is minted again on reactivation).
* **Rotation** is generate-then-delete (``/key/regenerate`` is Enterprise).
* **Lifetime.** A key expires at the proxy after ``LITELLM_USER_KEY_DURATION`` (default
  ``1h``; ``never``: no expiry). The key route hands a key out only while more than
  ``LITELLM_USER_KEY_RENEW_BEFORE`` (default ``10m``) of it is left, and tells the caller to
  cache it no longer than that: a key with less left is replaced first (*renewal*, logged, not
  audited: a routine hand-out, not a change), and the old one is deleted at the proxy only once
  it has expired by itself (``revoke_not_before``), so a holder's cached copy or a call in
  flight never meets a dead key. A key of a user who stopped calling simply expires; the
  reconcile deletes it and the next call mints a new one. A key minted without expiry is
  renewed into one that has.

Server names: LiteLLM refuses ``-`` in a server name, so slugs are translated through
``LiteLLMServerNames`` (``LITELLM_SERVER_NAMES`` overrides). The proxy drops names it does not
serve from an ``object_permission``, and an empty list means every server, so only served
names are projected and an empty projection is the ``no-mcp-servers`` opt-out.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import secrets
import time
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from ringier_a2a_sdk.tools import LiteLLMKeyError, LiteLLMServerNames, LiteLLMUserAccess
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.audit import AuditAction, AuditEntityType
from ..models.tool_access import (
    EffectiveGrantSource,
    EffectiveServerAccess,
    EffectiveToolAccess,
    GatewayKeyStatus,
    LiteLLMKeyResponse,
    ToolServerGrant,
)
from ..models.user import User, UserRole, UserStatus
from ..repositories.tool_access_repository import (
    GroupToolGrantRepository,
    Union,
    UserGatewayKeyRepository,
    union_of,
)
from .audit_service import AuditService
from .connection_crypto import TokenCrypto
from .entitlement_version import touch_group_member_entitlements
from .litellm_key_client import NO_MCP_SERVERS, LiteLLMKeyClient, LiteLLMProxyError

logger = logging.getLogger(__name__)

GATEWAY = "litellm"

#: The actor of what the projector and the reconcile do on their own (audit only; no FK).
SYSTEM_ACTOR = User(
    id="tool-access-reconciler",
    sub="tool-access-reconciler",
    email="",
    first_name="Tool access",
    last_name="Reconciler",
    role=UserRole.ADMIN,
    status=UserStatus.ACTIVE,
)


_DURATION = re.compile(r"^\s*(\d+)\s*([smhd]?)\s*$")
_UNITS = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}


def parse_duration(raw: str | None) -> int | None:
    """``30s``, ``15m``, ``1h``, ``2d`` (a bare number: seconds) as seconds; ``never``,
    ``none``, ``0`` or empty: ``None`` (no expiry). Anything else is refused."""
    text_value = (raw or "").strip().lower()
    if text_value in ("", "never", "none", "0"):
        return None
    match = _DURATION.match(text_value)
    if match is None:
        raise ValueError(f"not a duration: {raw!r} (use e.g. 30s, 15m, 1h, 1d, or never)")
    seconds = int(match.group(1)) * _UNITS[match.group(2)]
    return seconds or None


def key_lifetime(duration: str | None, renew_before: str | None, cache_seconds: int) -> tuple[int | None, int]:
    """``(duration, renew_before)`` in seconds from the configuration, made consistent: the
    margin is at least the callers' cache time plus a minute, and below the duration (else
    half of it, logged)."""
    seconds = parse_duration(duration)
    margin = parse_duration(renew_before) or 0
    margin = max(margin, cache_seconds + 60)
    if seconds is not None and margin >= seconds:
        logger.error(
            "LITELLM_USER_KEY_RENEW_BEFORE (%ss) must be shorter than LITELLM_USER_KEY_DURATION (%ss); using %ss",
            margin,
            seconds,
            seconds // 2,
        )
        margin = seconds // 2
    return seconds, margin


class ToolAccessError(RuntimeError):
    """A key could not be handed out. ``status_code`` is what the route answers."""

    def __init__(self, message: str, status_code: int = 503) -> None:
        super().__init__(message)
        self.status_code = status_code


class Projection:
    """A user's union as the proxy sees it."""

    def __init__(self, object_permission: dict[str, Any], servers: list[str]) -> None:
        self.object_permission = object_permission
        #: The slugs of the projected servers (what the user may see behind LiteLLM).
        self.servers = servers
        self.digest = hashlib.sha256(json.dumps(object_permission, sort_keys=True).encode()).hexdigest()


def project(union: Union, served: frozenset[str], server_names: Mapping[str, str]) -> Projection:
    """``union`` onto the names the proxy serves.

    Raises ``ValueError`` when two granted slugs land on one LiteLLM name (a configuration
    error ``LITELLM_SERVER_NAMES`` must resolve).
    """
    names = LiteLLMServerNames(union, server_names)
    mcp_servers: list[str] = []
    tool_permissions: dict[str, list[str]] = {}
    slugs: list[str] = []
    for slug in sorted(union):
        name = names.litellm_name(slug)
        if name not in served:
            continue
        mcp_servers.append(name)
        slugs.append(slug)
        tools = union[slug]
        if tools is not None:
            tool_permissions[name] = sorted(tools)
    # Both fields always: the proxy merges an update field by field, so a field left out
    # would keep the previous projection's value.
    return Projection(
        {"mcp_servers": mcp_servers or [NO_MCP_SERVERS], "mcp_tool_permissions": tool_permissions},
        slugs,
    )


class ToolAccessService:
    def __init__(
        self,
        *,
        grants: GroupToolGrantRepository,
        keys: UserGatewayKeyRepository,
        audit_service: AuditService,
        crypto: TokenCrypto,
        proxy: LiteLLMKeyClient,
        server_names: Mapping[str, str] | None = None,
        enabled: bool = True,
        cache_seconds: int = 60,
        session_factory: Callable[[], Any] | None = None,
        key_duration_seconds: int | None = None,
        key_renew_before_seconds: int = 600,
        max_min_ttl_seconds: int = 7200,
    ) -> None:
        self._grants = grants
        self._keys = keys
        self._audit = audit_service
        self._crypto = crypto
        self._proxy = proxy
        self._server_names = dict(server_names or {})
        self.enabled = enabled
        self._cache_seconds = cache_seconds
        self._session_factory = session_factory
        #: How long a minted key lives at the proxy (None: no expiry).
        self._key_duration = key_duration_seconds
        #: A key with less than this left is renewed before it is handed out.
        self._renew_before = timedelta(seconds=key_renew_before_seconds)
        #: The longest lifetime a caller may ask a key to keep (``min_ttl_seconds``).
        self._max_min_ttl = max_min_ttl_seconds

    # ------------------------------------------------------------------ policy

    @staticmethod
    def _grant(row: dict[str, Any]) -> ToolServerGrant:
        return ToolServerGrant(
            id=row["id"],
            group_id=row["group_id"],
            server=row["server"],
            tools=list(row["tools"]) if row["tools"] is not None else None,
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    async def list_grants(self, db: AsyncSession, group_id: int) -> list[ToolServerGrant]:
        return [self._grant(row) for row in await self._grants.list_for_group(db, group_id)]

    async def put_grant(
        self, db: AsyncSession, actor: User, group_id: int, server: str, tools: list[str] | None
    ) -> tuple[ToolServerGrant, bool]:
        """Create or replace a group's grant; its members' keys are marked for re-projection."""
        grant_id, created = await self._grants.put(db, actor, group_id, server, tools)
        await self._policy_changed(db, group_id)
        row = await self._grants.get(db, group_id, server)
        assert row is not None and row["id"] == grant_id
        return self._grant(row), created

    async def delete_grant(self, db: AsyncSession, actor: User, group_id: int, server: str) -> bool:
        removed = await self._grants.remove(db, actor, group_id, server)
        if removed:
            await self._policy_changed(db, group_id)
        return removed

    async def _policy_changed(self, db: AsyncSession, group_id: int) -> None:
        await self._keys.mark_group_dirty(db, group_id)
        # The orchestrator re-discovers the members' tools on their next turn.
        await touch_group_member_entitlements(db, group_id)

    async def effective_access(self, db: AsyncSession, user_id: str) -> EffectiveToolAccess:
        """Per server: the union over the user's live groups and the groups granting it.
        The connection state is the caller's to add (it needs the connections service)."""
        rows = await self._grants.grants_for_user(db, user_id)
        union = union_of((row["server"], row["tools"]) for row in rows)
        sources: dict[str, list[EffectiveGrantSource]] = {}
        for row in rows:
            sources.setdefault(row["server"], []).append(
                EffectiveGrantSource(
                    group_id=row["group_id"],
                    group_name=row["group_name"],
                    tools=list(row["tools"]) if row["tools"] is not None else None,
                )
            )
        return EffectiveToolAccess(
            user_id=user_id,
            servers=[
                EffectiveServerAccess(
                    server=server, tools=sorted(tools) if tools is not None else None, groups=sources[server]
                )
                for server, tools in sorted(union.items())
            ],
        )

    # ------------------------------------------------------------------ hooks (in the caller's transaction)

    async def memberships_changed(self, db: AsyncSession, user_ids: Iterable[str]) -> None:
        """Users joined or left a group: their keys are re-projected after commit, and a key
        renewal retired (still carrying the old grant) is deleted instead of running out."""
        users = list(dict.fromkeys(user_ids))
        await self._keys.mark_dirty(db, users)
        await self._keys.retire_renewed_now(db, users)

    async def group_changed(self, db: AsyncSession, group_id: int) -> None:
        """A group was deleted (or its grants changed): its members' keys are re-projected, and
        their renewal-retired keys deleted (see :meth:`memberships_changed`)."""
        await self._keys.mark_group_dirty(db, group_id)
        await self._keys.retire_group_renewed_now(db, group_id)

    async def revoke_user(self, db: AsyncSession, actor: User, user_id: str, why: str) -> int:
        """Mark a user's key for revocation in the caller's transaction; the proxy delete follows
        after commit (:meth:`flush_revocations`). Returns how many keys were marked."""
        ids = await self._keys.revoke_user(db, user_id)
        for key_id in ids:
            await self._audit.log_action(
                db=db,
                actor=actor,
                entity_type=AuditEntityType.GATEWAY_KEY,
                entity_id=user_id,
                action=AuditAction.REVOKE,
                changes={"gateway": GATEWAY, "key_id": key_id, "why": why},
            )
        if ids:
            logger.info("Gateway key of user %s marked for revocation (%s)", user_id, why)
        return len(ids)

    # ------------------------------------------------------------------ keys

    async def _projection(self, union: Union) -> Projection:
        try:
            served = await self._proxy.served_servers()
        except LiteLLMProxyError as e:
            raise ToolAccessError("the tool gateway cannot be reached") from e
        try:
            return project(union, served, self._server_names)
        except ValueError as e:
            logger.error("Tool access cannot be projected onto LiteLLM: %s", e)
            raise ToolAccessError("the tool gateway's server names are misconfigured", 500) from None

    async def access_for(
        self, db: AsyncSession, user: User, *, min_ttl_seconds: int | None = None
    ) -> LiteLLMKeyResponse:
        """The user's key and servers: minted on first need, re-projected when stale.

        ``min_ttl_seconds``: the caller keeps the key that long without asking again (a voice
        call cannot renew once the caller's token has expired), so a key with less left is
        renewed, and the new one lasts at least that long past the renewal margin.

        Holds a per-user advisory lock until the caller's transaction ends, so two replicas
        never mint two keys for one user. The caller commits.
        """
        if not self.enabled:
            raise ToolAccessError("the LiteLLM tool gateway is not configured here", 404)
        if user.status != UserStatus.ACTIVE:
            raise ToolAccessError("the user is not active", 403)
        await self._keys.lock_user(db, user.id)
        projection = await self._projection(await self._grants.union_for_user(db, user.id))
        row = await self._keys.get_active(db, user.id)
        now = datetime.now(UTC)
        if min_ttl_seconds:
            min_ttl_seconds = min(min_ttl_seconds, self._max_min_ttl)
        duration = self._duration_for(min_ttl_seconds)
        if row is None:
            key, expires_at = await self._mint(db, user, user.id, projection, why="first_use", duration=duration)
        elif self._due_for_renewal(row, now, min_ttl_seconds):
            # The old key stays valid for whoever holds it until it expires by itself; only
            # then is it deleted at the proxy. A key without expiry is given the margin.
            old_expiry = row["expires_at"] or now + self._renew_before
            try:
                async with db.begin_nested():
                    await self._keys.mark_revoking(db, row["id"], not_before=old_expiry)
                    key, expires_at = await self._mint(
                        db, user, user.id, projection, why="renewal", audit=False, duration=duration
                    )
            except ToolAccessError:
                if row["expires_at"] is not None and row["expires_at"] <= now:
                    raise
                # The proxy would not mint a new key, but the current one is still valid: hand
                # it out, to be asked for again at once (cache 0), instead of failing the call.
                logger.warning("Renewing the LiteLLM tool key of user %s failed; the current key is kept", user.id)
                key = await self._crypto.unseal(bytes(row["key_encrypted"]))
                return LiteLLMKeyResponse(api_key=key, servers=projection.servers, cache_seconds=0)
        else:
            key, expires_at = await self._crypto.unseal(bytes(row["key_encrypted"])), row["expires_at"]
            if row["grant_digest"] != projection.digest:
                try:
                    await self._proxy.update(key=key, object_permission=projection.object_permission)
                except LiteLLMProxyError as e:
                    raise ToolAccessError("the tool gateway refused the user's grant") from e
                await self._keys.set_projected(db, row["id"], projection.digest)
        return LiteLLMKeyResponse(
            api_key=key, servers=projection.servers, cache_seconds=self._cache_for(expires_at, now)
        )

    def _due_for_renewal(self, row: Mapping[str, Any], now: datetime, min_ttl_seconds: int | None = None) -> bool:
        """Whether a key must be replaced before it is handed out: less than the margin left, or
        no expiry while keys are configured to have one. A caller that keeps the key for
        ``min_ttl_seconds`` (a voice call opening) needs that much, plus its cache, left: the
        renewal margin is for holders that ask again, which it will not."""
        expires_at = row.get("expires_at")
        if expires_at is None:
            return self._key_duration is not None
        if min_ttl_seconds:
            return expires_at - now <= timedelta(seconds=min_ttl_seconds + self._cache_seconds)
        return expires_at - now <= self._renew_before

    def _duration_for(self, min_ttl_seconds: int | None) -> int | None:
        """A new key's lifetime: the configured one, longer when a caller needs it for
        ``min_ttl_seconds``: two margins more, so calls opening in the next ~20 minutes reuse it
        instead of each renewing the user's key. Keys that never expire stay so."""
        if self._key_duration is None or not min_ttl_seconds:
            return self._key_duration
        return max(self._key_duration, min_ttl_seconds + 2 * int(self._renew_before.total_seconds()))

    def _cache_for(self, expires_at: datetime | None, now: datetime) -> int:
        """How long a caller may keep this key: never into the renewal margin."""
        if expires_at is None:
            return self._cache_seconds
        left = (expires_at - now - self._renew_before).total_seconds()
        return max(0, min(self._cache_seconds, int(left)))

    async def granted_servers(self, db: AsyncSession, user_id: str) -> set[str] | None:
        """The servers (slugs) the user's live groups grant, from Nannos's own rows (no proxy
        call). None when tool access is not managed here (every server stays listed)."""
        if not self.enabled:
            return None
        return set(await self._grants.union_for_user(db, user_id))

    async def servers_for_user(self, user_id: str) -> tuple[str, ...]:
        """The LiteLLM servers (slugs) ``user_id`` may reach: their grant as the proxy serves
        it, exactly the ``servers`` their key is handed out with, but read without minting or
        re-projecting a key. For console-backend's callers that hold no token for the user
        (the scheduled-job pre-flight), deciding which gateway serves a server."""
        if not self.enabled:
            return ()
        async with self._session() as db:
            union = await self._grants.union_for_user(db, user_id)
        try:
            projection = await self._projection(union)
        except ToolAccessError as e:
            raise LiteLLMKeyError(str(e)) from None
        return tuple(projection.servers)

    async def access_by_sub(self, sub: str) -> tuple[LiteLLMUserAccess, float]:
        """:meth:`access_for` in a session of its own, for console-backend's own tool calls
        (watch checks, the console's tool listing), whose user is named by a validated token.
        With how long the key may be cached (never into the renewal margin)."""
        async with self._session() as db:
            row = (
                await db.execute(
                    text("SELECT id, status::text AS status FROM users WHERE sub = :sub AND deleted_at IS NULL"),
                    {"sub": sub},
                )
            ).first()
            if row is None:
                raise LiteLLMKeyError("unknown user")
            user = User(id=row.id, sub=sub, email="", first_name="", last_name="", status=UserStatus(row.status))
            try:
                result = await self.access_for(db, user)
            except ToolAccessError as e:
                await db.rollback()
                raise LiteLLMKeyError(str(e)) from None
            await db.commit()
        return LiteLLMUserAccess(api_key=result.api_key, servers=tuple(result.servers)), float(result.cache_seconds)

    async def _mint(
        self,
        db: AsyncSession,
        actor: User,
        user_id: str,
        projection: Projection,
        *,
        why: str,
        audit: bool = True,
        duration: int | None | Literal["configured"] = "configured",
    ) -> tuple[str, datetime | None]:
        """A new key at the proxy and its row: ``(key, expires_at)``. ``expires_at`` is taken
        before the proxy is asked, so it is never later than the proxy's own expiry."""
        seconds = self._key_duration if duration == "configured" else duration
        alias = f"nannos-tools-{user_id}-{secrets.token_hex(4)}"
        expires_at = datetime.now(UTC) + timedelta(seconds=seconds) if seconds is not None else None
        try:
            key = await self._proxy.generate(
                user_id=user_id,
                key_alias=alias,
                object_permission=projection.object_permission,
                duration_seconds=seconds,
            )
        except LiteLLMProxyError as e:
            raise ToolAccessError("the tool gateway could not mint a key") from e
        try:
            async with db.begin_nested():
                await self._keys.insert_active(
                    db,
                    user_id=user_id,
                    key_encrypted=await self._crypto.seal(key),
                    key_alias=alias,
                    grant_digest=projection.digest,
                    expires_at=expires_at,
                )
                if audit:
                    await self._audit.log_action(
                        db=db,
                        actor=actor,
                        entity_type=AuditEntityType.GATEWAY_KEY,
                        entity_id=user_id,
                        action=AuditAction.CREATE,
                        changes={"gateway": GATEWAY, "key_alias": alias, "why": why},
                    )
        except Exception:
            # Never leave a live key at the proxy that no row records.
            try:
                await self._proxy.delete(key=key)
            except LiteLLMProxyError:
                logger.error("A key minted for user %s could not be stored nor deleted (alias %s)", user_id, alias)
            raise
        logger.info("Minted a LiteLLM tool key %s for user %s (%s)", alias, user_id, why)
        return key, expires_at

    async def rotate(self, db: AsyncSession, actor: User, user_id: str) -> bool:
        """Replace a user's key: a new one with the current grant, the old one revoked after
        commit. ``False`` when the user has no key (the next use mints one)."""
        await self._keys.lock_user(db, user_id)
        row = await self._keys.get_active(db, user_id)
        if row is None:
            return False
        projection = await self._projection(await self._grants.union_for_user(db, user_id))
        await self._keys.mark_revoking(db, row["id"])
        # A key renewal retired a moment ago may be the leaked one: it goes now, not at expiry.
        await self._keys.retire_renewed_now(db, [user_id])
        await self._mint(db, actor, user_id, projection, why="rotation")
        await self._audit.log_action(
            db=db,
            actor=actor,
            entity_type=AuditEntityType.GATEWAY_KEY,
            entity_id=user_id,
            action=AuditAction.ROTATE,
            changes={"gateway": GATEWAY, "replaced_key_id": row["id"]},
        )
        return True

    async def key_status(self, db: AsyncSession, user_id: str) -> list[GatewayKeyStatus]:
        return [
            GatewayKeyStatus(
                user_id=row["user_id"],
                state=row["state"],
                key_alias=row["key_alias"],
                projected=row["grant_digest"] is not None,
                projected_at=row["projected_at"],
                created_at=row["created_at"],
            )
            for row in await self._keys.list_for_user(db, user_id)
        ]

    # ------------------------------------------------------------------ after commit

    def _session(self) -> Any:
        if self._session_factory is None:
            raise RuntimeError("ToolAccessService has no session factory")
        return self._session_factory()

    async def project_dirty(self, limit: int = 100) -> int:
        """Re-project the keys marked by committed changes. Returns how many were written."""
        if not self.enabled:
            return 0
        written = 0
        async with self._session() as db:
            for row in await self._keys.claim_dirty(db, limit):
                if await self._reproject(db, row):
                    written += 1
            await db.commit()
        return written

    async def _reproject(self, db: AsyncSession, row: dict[str, Any]) -> bool:
        try:
            projection = await self._projection(await self._grants.union_for_user(db, row["user_id"]))
            if row["grant_digest"] == projection.digest:
                return False
            key = await self._crypto.unseal(bytes(row["key_encrypted"]))
            await self._proxy.update(key=key, object_permission=projection.object_permission)
        except (ToolAccessError, LiteLLMProxyError) as e:
            # Stays marked; the next pass retries.
            logger.warning("Could not project the grant of user %s onto LiteLLM (%s)", row["user_id"], e)
            return False
        await self._keys.set_projected(db, row["id"], projection.digest)
        return True

    async def flush_revocations(self, limit: int = 100) -> int:
        """Delete at the proxy every key marked for revocation. Returns how many are gone."""
        if not self.enabled:
            return 0
        gone = 0
        async with self._session() as db:
            for row in await self._keys.claim_revoking(db, limit):
                try:
                    await self._proxy.delete(key=await self._crypto.unseal(bytes(row["key_encrypted"])))
                except LiteLLMProxyError:
                    await self._keys.revoke_failed(db, row["id"])
                    logger.warning("LiteLLM key %s not revoked yet (attempt %d)", row["id"], row["revoke_attempts"] + 1)
                    continue
                await self._keys.delete(db, row["id"])
                gone += 1
            await db.commit()
        if gone:
            logger.info("Revoked %d LiteLLM tool key(s) at the proxy", gone)
        return gone

    async def reconcile(self, page: int = 200) -> dict[str, int]:
        """Recompute every active key: revoke those of users who are gone or inactive, delete the
        ones that expired unused, re-project those whose grant changed by a path that did not
        mark them, then flush revocations."""
        if not self.enabled:
            return {"revoked": 0, "projected": 0, "flushed": 0}
        revoked = projected = expired = 0
        after = 0
        while True:
            async with self._session() as db:
                rows = await self._keys.claim_active(db, after, page)
                if not rows:
                    break
                for row in rows:
                    after = max(after, row["id"])
                    if row["user_id"] is None or row["user_deleted_at"] is not None or row["user_status"] != "active":
                        await self._keys.mark_revoking(db, row["id"])
                        await self._audit.log_action(
                            db=db,
                            actor=SYSTEM_ACTOR,
                            entity_type=AuditEntityType.GATEWAY_KEY,
                            entity_id=row["user_id"] or f"key:{row['id']}",
                            action=AuditAction.REVOKE,
                            changes={"gateway": GATEWAY, "key_id": row["id"], "why": "user_inactive"},
                        )
                        revoked += 1
                    elif row.get("expires_at") is not None and row["expires_at"] <= datetime.now(UTC):
                        # Expired at the proxy already: its row goes, the next call mints anew.
                        await self._keys.mark_revoking(db, row["id"])
                        expired += 1
                    elif await self._reproject(db, row):
                        projected += 1
                await db.commit()
        flushed = await self.flush_revocations()
        if revoked or projected or expired:
            logger.info(
                "Tool access reconcile: %d key(s) revoked, %d expired, %d re-projected", revoked, expired, projected
            )
        return {"revoked": revoked, "projected": projected, "expired": expired, "flushed": flushed}

    async def run_forever(self, *, interval_seconds: float, reconcile_interval_seconds: float) -> None:
        """The projector: dirty keys and pending revocations every ``interval_seconds``, a full
        reconcile every ``reconcile_interval_seconds``. Never dies."""
        next_reconcile = time.monotonic()
        while True:
            try:
                if time.monotonic() >= next_reconcile:
                    await self.reconcile()
                    next_reconcile = time.monotonic() + reconcile_interval_seconds
                else:
                    await self.project_dirty()
                    await self.flush_revocations()
            except Exception:
                logger.exception("Tool access projection pass failed")
            await asyncio.sleep(interval_seconds)

    async def after_commit(self) -> None:
        """Run the projector once now (an admin write, a deletion): best effort, the loop retries."""
        try:
            await self.project_dirty()
            await self.flush_revocations()
        except Exception:
            logger.warning("Tool access projection after commit failed; the projector retries", exc_info=True)
