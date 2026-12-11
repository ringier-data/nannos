"""Nannos-owned tool access and per-user LiteLLM keys (ADR-0018 point 5, Amendment 1).

The service runs against the test database; the LiteLLM proxy's key API is a fake that
records every call and keeps the keys it minted, and encryption is a transparent fake.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest
import pytest_asyncio
from fastapi import HTTPException
from pydantic import ValidationError
from ringier_a2a_sdk.tools import LiteLLMKeyError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

import console_backend.routers.tool_gateway_router as key_router
from console_backend.models.tool_access import ToolServerGrantWrite
from console_backend.models.user import BulkUserOperation, User, UserRole, UserStatus
from console_backend.repositories.tool_access_repository import (
    GroupToolGrantRepository,
    UserGatewayKeyRepository,
    union_of,
)
from console_backend.routers.connection_router import ConnectionCaller
from console_backend.services.audit_service import AuditService
from console_backend.services.litellm_key_client import (
    MCP_INFERENCE_ROUTES,
    NO_DEFAULT_MODELS,
    NO_MCP_SERVERS,
    LiteLLMProxyError,
)
from console_backend.services.tool_access_service import ToolAccessService, project
from console_backend.services.tool_gateways import LocalLiteLLMKeySource

SERVED = frozenset({"alpha", "beta_tools", "gamma"})


class FakeCrypto:
    async def seal(self, plaintext: str) -> bytes:
        return b"sealed:" + plaintext.encode()

    async def unseal(self, blob: bytes) -> str:
        assert blob.startswith(b"sealed:")
        return blob[len(b"sealed:") :].decode()


class FakeProxy:
    """The proxy's key API: what was asked, and the keys that exist."""

    def __init__(self, served: frozenset[str] = SERVED) -> None:
        self.served = served
        self.keys: dict[str, dict] = {}
        self.calls: list[tuple[str, dict]] = []
        self.fail: set[str] = set()
        self._n = 0

    async def served_servers(self, *, fresh: bool = False) -> frozenset[str]:
        if "served" in self.fail:
            raise LiteLLMProxyError("down")
        return self.served

    async def generate(
        self, *, user_id: str, key_alias: str, object_permission: dict, duration_seconds: int | None = None
    ) -> str:
        self.calls.append(
            (
                "generate",
                {"user_id": user_id, "key_alias": key_alias, "op": object_permission, "duration": duration_seconds},
            )
        )
        if "generate" in self.fail:
            raise LiteLLMProxyError("down")
        self._n += 1
        key = f"sk-{user_id}-{self._n}"
        self.keys[key] = {
            "user_id": user_id,
            "op": object_permission,
            "models": [NO_DEFAULT_MODELS],
            "allowed_routes": [MCP_INFERENCE_ROUTES],
        }
        return key

    async def update(self, *, key: str, object_permission: dict) -> None:
        self.calls.append(("update", {"key": key, "op": object_permission}))
        if "update" in self.fail:
            raise LiteLLMProxyError("down")
        self.keys[key]["op"] = object_permission

    async def delete(self, *, key: str) -> None:
        self.calls.append(("delete", {"key": key}))
        if "delete" in self.fail:
            raise LiteLLMProxyError("down")
        self.keys.pop(key, None)

    def of(self, kind: str) -> list[dict]:
        return [c for k, c in self.calls if k == kind]


@pytest.fixture
def proxy() -> FakeProxy:
    return FakeProxy()


def _service(proxy, pg_session, **lifetime) -> ToolAccessService:
    audit = AuditService()
    grants = GroupToolGrantRepository()
    grants.set_audit_service(audit)

    @asynccontextmanager
    async def same_session():
        yield pg_session

    return ToolAccessService(
        grants=grants,
        keys=UserGatewayKeyRepository(),
        audit_service=audit,
        crypto=FakeCrypto(),
        proxy=proxy,
        server_names={},
        cache_seconds=60,
        session_factory=same_session,
        **lifetime,
    )


@pytest.fixture
def service(proxy, pg_session) -> ToolAccessService:
    return _service(proxy, pg_session)


@pytest.fixture
def expiring(proxy, pg_session) -> ToolAccessService:
    """Keys that live an hour and are renewed with ten minutes left (the defaults)."""
    return _service(proxy, pg_session, key_duration_seconds=3600, key_renew_before_seconds=600)


async def _add_user(db: AsyncSession, suffix: str, status: str = "active") -> User:
    user = User(
        id=f"ta-user-{suffix}",
        sub=f"ta-sub-{suffix}",
        email=f"ta-{suffix}@example.test",
        first_name="T",
        last_name="A",
        role=UserRole.MEMBER,
        status=UserStatus(status),
    )
    await db.execute(
        text(
            "INSERT INTO users (id, sub, email, first_name, last_name, is_administrator, role, status) "
            "VALUES (:id, :sub, :email, 'T', 'A', false, 'member', :status)"
        ),
        {"id": user.id, "sub": user.sub, "email": user.email, "status": status},
    )
    await db.commit()
    return user


async def _group(db: AsyncSession, name: str, members: list[User]) -> int:
    gid = (await db.execute(text("INSERT INTO user_groups (name) VALUES (:n) RETURNING id"), {"n": name})).scalar_one()
    for member in members:
        await db.execute(
            text("INSERT INTO user_group_members (user_id, user_group_id, group_role) VALUES (:u, :g, 'read')"),
            {"u": member.id, "g": gid},
        )
    await db.commit()
    return gid


async def _key_row(db: AsyncSession, user_id: str) -> dict | None:
    row = (
        (
            await db.execute(
                text("SELECT * FROM user_gateway_keys WHERE user_id = :u AND state = 'active'"), {"u": user_id}
            )
        )
        .mappings()
        .first()
    )
    return dict(row) if row else None


async def _audits(db: AsyncSession, entity_type: str) -> list[dict]:
    rows = (
        (
            await db.execute(
                text("SELECT action, entity_id, changes FROM audit_logs WHERE entity_type = :t ORDER BY id"),
                {"t": entity_type},
            )
        )
        .mappings()
        .all()
    )
    return [dict(r) for r in rows]


@pytest_asyncio.fixture
async def alice(pg_session) -> User:
    return await _add_user(pg_session, "alice")


@pytest_asyncio.fixture
async def bob(pg_session) -> User:
    return await _add_user(pg_session, "bob")


# ----------------------------------------------------------------------------- pure


class TestUnionAndProjection:
    def test_union_adds_up(self):
        union = union_of(
            [
                ("alpha", ["whoami"]),
                ("alpha", ["search"]),
                ("beta-tools", None),
                ("beta-tools", ["echo"]),
                ("gamma", ["x"]),
                ("gamma", None),
            ]
        )
        assert union == {"alpha": frozenset({"whoami", "search"}), "beta-tools": None, "gamma": None}

    def test_projection_onto_served_names(self):
        p = project({"alpha": frozenset({"whoami"}), "beta-tools": None, "gatana-only": None}, SERVED, {})
        assert p.object_permission == {
            "mcp_servers": ["alpha", "beta_tools"],
            "mcp_tool_permissions": {"alpha": ["whoami"]},
        }
        assert p.servers == ["alpha", "beta-tools"]

    def test_nothing_granted_is_the_opt_out_never_an_empty_list(self):
        # An empty mcp_servers means EVERY server to LiteLLM.
        assert project({}, SERVED, {}).object_permission["mcp_servers"] == [NO_MCP_SERVERS]
        # A grant of servers the proxy does not serve (it would drop the names) is nothing too.
        assert project({"elsewhere": None}, SERVED, {}).object_permission["mcp_servers"] == [NO_MCP_SERVERS]

    def test_explicit_names_and_digest(self):
        a = project({"a-b": None}, frozenset({"ab_custom"}), {"a-b": "ab_custom"})
        b = project({"a-b": None}, frozenset({"ab_custom"}), {"a-b": "ab_custom"})
        assert a.object_permission["mcp_servers"] == ["ab_custom"]
        assert a.digest == b.digest
        assert project({"a-b": frozenset({"t"})}, frozenset({"ab_custom"}), {"a-b": "ab_custom"}).digest != a.digest

    def test_two_slugs_on_one_name_is_refused(self):
        with pytest.raises(ValueError):
            project({"a-b": None, "a_b": None}, frozenset({"a_b"}), {})

    def test_grant_body_validation(self):
        assert ToolServerGrantWrite(tools=None).tools is None
        assert ToolServerGrantWrite(tools=["b", "a", "a"]).tools == ["a", "b"]
        for bad in ([], [""], ["x/y"]):
            with pytest.raises(ValidationError):
                ToolServerGrantWrite(tools=bad)


# ----------------------------------------------------------------------------- policy


class TestPolicy:
    @pytest.mark.asyncio
    async def test_grants_are_audited_admin_data(self, service, pg_session, test_admin_user_db, alice):
        gid = await _group(pg_session, "sales", [alice])
        grant, created = await service.put_grant(pg_session, test_admin_user_db, gid, "alpha", ["whoami"])
        assert created and grant.tools == ["whoami"]
        grant, created = await service.put_grant(pg_session, test_admin_user_db, gid, "alpha", None)
        assert not created and grant.tools is None
        assert await service.delete_grant(pg_session, test_admin_user_db, gid, "alpha")
        assert not await service.delete_grant(pg_session, test_admin_user_db, gid, "alpha")
        await pg_session.commit()
        assert [a["action"] for a in await _audits(pg_session, "tool_server_grant")] == ["create", "update", "delete"]

    @pytest.mark.asyncio
    async def test_effective_access_is_the_union_over_live_groups(self, service, pg_session, test_admin_user_db, alice):
        g1 = await _group(pg_session, "g1", [alice])
        g2 = await _group(pg_session, "g2", [alice])
        g3 = await _group(pg_session, "g3", [alice])
        await service.put_grant(pg_session, test_admin_user_db, g1, "alpha", ["whoami"])
        await service.put_grant(pg_session, test_admin_user_db, g2, "alpha", ["search"])
        await service.put_grant(pg_session, test_admin_user_db, g2, "beta-tools", None)
        await service.put_grant(pg_session, test_admin_user_db, g3, "gamma", None)
        await pg_session.execute(text("UPDATE user_groups SET deleted_at = NOW() WHERE id = :g"), {"g": g3})
        await pg_session.commit()
        access = await service.effective_access(pg_session, alice.id)
        assert [(a.server, a.tools) for a in access.servers] == [("alpha", ["search", "whoami"]), ("beta-tools", None)]
        # Why: each granting live group with its own choice (g3 is deleted and grants nothing).
        alpha, beta = access.servers
        assert [(g.group_name, g.tools) for g in alpha.groups] == [("g1", ["whoami"]), ("g2", ["search"])]
        assert [(g.group_name, g.tools) for g in beta.groups] == [("g2", None)]
        assert alpha.connection is None

    @pytest.mark.asyncio
    async def test_the_route_adds_the_users_connection_state_for_nannos_held_servers(
        self, service, pg_session, test_admin_user_db, alice, monkeypatch
    ):
        from unittest.mock import AsyncMock

        import console_backend.routers.admin_tool_access_router as admin
        from console_backend.config import config
        from console_backend.models.connection import ConnectionState, UserConnection

        monkeypatch.setattr(config.connections, "enabled", True)
        g1 = await _group(pg_session, "g1", [alice])
        await service.put_grant(pg_session, test_admin_user_db, g1, "alpha", None)
        await service.put_grant(pg_session, test_admin_user_db, g1, "gamma", None)
        await pg_session.commit()
        request = MagicMock()
        request.app.state.tool_access_service = service
        request.app.state.user_service.get_user = AsyncMock(return_value=alice)
        request.app.state.connection_service.list_connections = AsyncMock(
            return_value=[
                UserConnection(server="alpha", display_name="Alpha", state=ConnectionState.EXPIRED, holder="nannos")
            ]
        )
        access = await admin.get_user_tool_access(alice.id, request, pg_session, test_admin_user_db)
        assert [(a.server, a.connection) for a in access.servers] == [
            ("alpha", ConnectionState.EXPIRED),
            ("gamma", None),
        ]


# ----------------------------------------------------------------------------- keys


class TestKeys:
    @pytest.mark.asyncio
    async def test_minted_once_on_first_need_with_the_users_grant(
        self, service, proxy, pg_session, test_admin_user_db, alice
    ):
        gid = await _group(pg_session, "g", [alice])
        await service.put_grant(pg_session, test_admin_user_db, gid, "beta-tools", ["echo"])
        await pg_session.commit()

        first = await service.access_for(pg_session, alice)
        await pg_session.commit()
        second = await service.access_for(pg_session, alice)
        await pg_session.commit()

        assert first.api_key == second.api_key
        assert first.servers == ["beta-tools"] and first.cache_seconds == 60
        [minted] = proxy.of("generate")
        assert minted["user_id"] == alice.id
        assert minted["op"] == {"mcp_servers": ["beta_tools"], "mcp_tool_permissions": {"beta_tools": ["echo"]}}
        assert proxy.keys[first.api_key]["models"] == [NO_DEFAULT_MODELS]
        assert proxy.keys[first.api_key]["allowed_routes"] == [MCP_INFERENCE_ROUTES]
        assert not proxy.of("update")
        row = await _key_row(pg_session, alice.id)
        assert bytes(row["key_encrypted"]) == b"sealed:" + first.api_key.encode()
        [audit] = await _audits(pg_session, "gateway_key")
        assert audit["action"] == "create" and first.api_key not in str(audit["changes"])

    @pytest.mark.asyncio
    async def test_a_user_with_no_grant_gets_a_key_that_reaches_nothing(self, service, proxy, pg_session, alice):
        access = await service.access_for(pg_session, alice)
        assert access.servers == []
        assert proxy.keys[access.api_key]["op"]["mcp_servers"] == [NO_MCP_SERVERS]

    @pytest.mark.asyncio
    async def test_servers_for_user_reads_the_grant_without_minting(
        self, service, proxy, pg_session, test_admin_user_db, alice
    ):
        # Which gateway serves a server for a user with no token at hand (the pre-flight
        # next to Gatana): the servers the key would be handed out with, no key involved.
        gid = await _group(pg_session, "g", [alice])
        await service.put_grant(pg_session, test_admin_user_db, gid, "beta-tools", None)
        await service.put_grant(pg_session, test_admin_user_db, gid, "not-served", None)
        await pg_session.commit()
        assert await service.servers_for_user(alice.id) == ("beta-tools",)
        assert not proxy.of("generate") and not proxy.of("update")
        proxy.fail.add("served")
        with pytest.raises(LiteLLMKeyError):
            await service.servers_for_user(alice.id)

    @pytest.mark.asyncio
    async def test_inactive_users_get_no_key(self, service, pg_session):
        suspended = await _add_user(pg_session, "sus", status="suspended")
        with pytest.raises(Exception) as err:
            await service.access_for(pg_session, suspended)
        assert getattr(err.value, "status_code", None) == 403

    @pytest.mark.asyncio
    async def test_proxy_down_is_a_503_and_nothing_is_stored(self, service, proxy, pg_session, alice):
        proxy.fail.add("served")
        with pytest.raises(Exception) as err:
            await service.access_for(pg_session, alice)
        assert getattr(err.value, "status_code", None) == 503
        await pg_session.rollback()
        assert await _key_row(pg_session, alice.id) is None

    @pytest.mark.asyncio
    async def test_a_key_that_cannot_be_stored_is_deleted_at_the_proxy(self, service, proxy, pg_session, alice):
        async def broken_seal(_plaintext):
            raise RuntimeError("kms down")

        service._crypto.seal = broken_seal  # type: ignore[method-assign]
        with pytest.raises(RuntimeError):
            await service.access_for(pg_session, alice)
        assert len(proxy.of("generate")) == 1
        assert proxy.of("delete") and not proxy.keys

    @pytest.mark.asyncio
    async def test_policy_change_is_projected_after_commit(
        self, service, proxy, pg_session, test_admin_user_db, alice, bob
    ):
        gid = await _group(pg_session, "g", [alice])
        await _group(pg_session, "other", [bob])
        a = (await service.access_for(pg_session, alice)).api_key
        b = (await service.access_for(pg_session, bob)).api_key
        await pg_session.commit()

        await service.put_grant(pg_session, test_admin_user_db, gid, "alpha", None)
        await pg_session.commit()
        assert (await _key_row(pg_session, alice.id))["grant_digest"] is None  # marked, not yet written
        assert (await _key_row(pg_session, bob.id))["grant_digest"] is not None
        assert await service.project_dirty() == 1
        assert proxy.keys[a]["op"] == {"mcp_servers": ["alpha"], "mcp_tool_permissions": {}}
        assert proxy.keys[b]["op"]["mcp_servers"] == [NO_MCP_SERVERS]
        # Nothing left to do: no second write.
        assert await service.project_dirty() == 0
        assert len(proxy.of("update")) == 1

        # Narrowing to a subset is projected the same way.
        await service.put_grant(pg_session, test_admin_user_db, gid, "alpha", ["whoami"])
        await pg_session.commit()
        await service.project_dirty()
        assert proxy.keys[a]["op"] == {"mcp_servers": ["alpha"], "mcp_tool_permissions": {"alpha": ["whoami"]}}

        await service.delete_grant(pg_session, test_admin_user_db, gid, "alpha")
        await pg_session.commit()
        await service.project_dirty()
        assert proxy.keys[a]["op"]["mcp_servers"] == [NO_MCP_SERVERS]

    @pytest.mark.asyncio
    async def test_a_rolled_back_change_never_reaches_the_proxy(
        self, service, proxy, pg_session, test_admin_user_db, alice
    ):
        gid = await _group(pg_session, "g", [alice])
        await service.access_for(pg_session, alice)
        await pg_session.commit()
        await service.put_grant(pg_session, test_admin_user_db, gid, "alpha", None)
        await pg_session.rollback()
        assert await service.project_dirty() == 0
        assert not proxy.of("update")

    @pytest.mark.asyncio
    async def test_membership_changes_mark_keys(
        self, service, proxy, pg_session, test_admin_user_db, user_group_service, alice
    ):
        user_group_service.set_tool_access_service(service)
        group = await user_group_service.create_group(pg_session, test_admin_user_db, "tools-group")
        await service.put_grant(pg_session, test_admin_user_db, group.id, "gamma", None)
        await pg_session.commit()
        key = (await service.access_for(pg_session, alice)).api_key
        await pg_session.commit()

        await user_group_service.add_members(pg_session, test_admin_user_db, group.id, [alice.id])
        await pg_session.commit()
        await service.project_dirty()
        assert proxy.keys[key]["op"]["mcp_servers"] == ["gamma"]

        await user_group_service.remove_members(pg_session, test_admin_user_db, group.id, [alice.id])
        await pg_session.commit()
        await service.project_dirty()
        assert proxy.keys[key]["op"]["mcp_servers"] == [NO_MCP_SERVERS]

    @pytest.mark.asyncio
    async def test_a_deleted_group_grants_nothing(
        self, service, proxy, pg_session, test_admin_user_db, user_group_service, alice
    ):
        user_group_service.set_tool_access_service(service)
        group = await user_group_service.create_group(pg_session, test_admin_user_db, "doomed")
        await user_group_service.add_members(pg_session, test_admin_user_db, group.id, [alice.id])
        await service.put_grant(pg_session, test_admin_user_db, group.id, "gamma", None)
        await pg_session.commit()
        key = (await service.access_for(pg_session, alice)).api_key
        await pg_session.commit()
        assert proxy.keys[key]["op"]["mcp_servers"] == ["gamma"]

        await user_group_service.delete_group(pg_session, test_admin_user_db, group.id, force=True)
        await pg_session.commit()
        await service.project_dirty()
        assert proxy.keys[key]["op"]["mcp_servers"] == [NO_MCP_SERVERS]

    @pytest.mark.asyncio
    async def test_the_key_route_reprojects_a_stale_key_before_handing_it_out(
        self, service, proxy, pg_session, test_admin_user_db, alice
    ):
        gid = await _group(pg_session, "g", [alice])
        key = (await service.access_for(pg_session, alice)).api_key
        await pg_session.commit()
        # A change no code path marked (written straight into the table).
        await pg_session.execute(
            text("INSERT INTO group_tool_grants (group_id, server) VALUES (:g, 'alpha')"), {"g": gid}
        )
        await pg_session.commit()
        access = await service.access_for(pg_session, alice)
        assert access.api_key == key and access.servers == ["alpha"]
        assert proxy.keys[key]["op"]["mcp_servers"] == ["alpha"]

    @pytest.mark.asyncio
    async def test_reconcile_catches_unmarked_changes(self, service, proxy, pg_session, alice):
        gid = await _group(pg_session, "g", [alice])
        key = (await service.access_for(pg_session, alice)).api_key
        await pg_session.commit()
        await pg_session.execute(
            text("INSERT INTO group_tool_grants (group_id, server) VALUES (:g, 'gamma')"), {"g": gid}
        )
        await pg_session.commit()
        assert await service.project_dirty() == 0  # nobody marked it
        result = await service.reconcile()
        assert result["projected"] == 1
        assert proxy.keys[key]["op"]["mcp_servers"] == ["gamma"]

    @pytest.mark.asyncio
    async def test_rotation_is_generate_then_delete(self, service, proxy, pg_session, test_admin_user_db, alice):
        old = (await service.access_for(pg_session, alice)).api_key
        await pg_session.commit()
        assert await service.rotate(pg_session, test_admin_user_db, alice.id)
        await pg_session.commit()
        assert old in proxy.keys  # deleted only after commit, by the projector
        assert await service.flush_revocations() == 1
        assert old not in proxy.keys
        new = (await service.access_for(pg_session, alice)).api_key
        assert new != old and new in proxy.keys
        actions = [a["action"] for a in await _audits(pg_session, "gateway_key")]
        assert actions == ["create", "create", "rotate"]
        assert not await service.rotate(pg_session, test_admin_user_db, "nobody")


# ----------------------------------------------------------------------------- key lifetime


async def _set_expiry(db: AsyncSession, user_id: str, seconds_from_now: float | None) -> None:
    await db.execute(
        text(
            "UPDATE user_gateway_keys SET expires_at = "
            "CASE WHEN CAST(:s AS FLOAT) IS NULL THEN NULL ELSE NOW() + make_interval(secs => CAST(:s AS FLOAT)) END "
            "WHERE user_id = :u AND state = 'active'"
        ),
        {"u": user_id, "s": seconds_from_now},
    )
    await db.commit()


async def _rows(db: AsyncSession, user_id: str) -> list[dict]:
    result = await db.execute(
        text("SELECT id, state, expires_at, revoke_not_before FROM user_gateway_keys WHERE user_id = :u ORDER BY id"),
        {"u": user_id},
    )
    return [dict(r) for r in result.mappings().all()]


class TestKeyLifetime:
    def test_durations(self):
        from console_backend.services.tool_access_service import (
            key_lifetime,
            parse_duration,
        )

        assert [parse_duration(v) for v in ("30s", "15m", "1h", "2d", "90", " 1H ")] == [
            30,
            900,
            3600,
            172800,
            90,
            3600,
        ]
        assert [parse_duration(v) for v in ("", "never", "none", "0", None)] == [None] * 5
        with pytest.raises(ValueError):
            parse_duration("an hour")
        assert key_lifetime("1h", "10m", 60) == (3600, 600)
        # The margin covers the callers' cache, and stays below the duration.
        assert key_lifetime("1h", "30s", 60) == (3600, 120)
        assert key_lifetime("5m", "10m", 60) == (300, 150)
        assert key_lifetime("never", "10m", 60) == (None, 600)

    @pytest.mark.asyncio
    async def test_a_key_is_minted_with_the_duration_and_cached_at_most_until_renewal(
        self, expiring, proxy, pg_session, alice
    ):
        access = await expiring.access_for(pg_session, alice)
        await pg_session.commit()
        [minted] = proxy.of("generate")
        assert minted["duration"] == 3600
        [row] = await _rows(pg_session, alice.id)
        left = (row["expires_at"] - datetime.now(UTC)).total_seconds()
        assert 3590 < left <= 3600
        assert access.cache_seconds == 60
        # 10 min 30 s left: the caller may keep it 30 s, until the renewal margin begins.
        await _set_expiry(pg_session, alice.id, 630)
        again = await expiring.access_for(pg_session, alice)
        await pg_session.commit()
        assert again.api_key == access.api_key and 25 <= again.cache_seconds <= 30

    @pytest.mark.asyncio
    async def test_a_key_near_its_expiry_is_renewed_and_the_old_one_lives_until_it_expires(
        self, expiring, proxy, pg_session, alice
    ):
        old = (await expiring.access_for(pg_session, alice)).api_key
        await pg_session.commit()
        await _set_expiry(pg_session, alice.id, 300)  # inside the 10 min margin
        renewed = await expiring.access_for(pg_session, alice)
        await pg_session.commit()
        assert renewed.api_key != old and renewed.cache_seconds == 60
        retiring, active = await _rows(pg_session, alice.id)
        assert retiring["state"] == "revoking" and retiring["revoke_not_before"] == retiring["expires_at"]
        assert active["state"] == "active"
        # Holders of the old key keep using it: it is not deleted before it expires by itself.
        assert await expiring.flush_revocations() == 0 and old in proxy.keys
        await pg_session.execute(
            text("UPDATE user_gateway_keys SET revoke_not_before = NOW() - interval '1 second' WHERE id = :id"),
            {"id": retiring["id"]},
        )
        await pg_session.commit()
        assert await expiring.flush_revocations() == 1 and old not in proxy.keys
        # A renewal is a routine hand-out: the first mint is audited, the renewal is not.
        assert [a["changes"]["why"] for a in await _audits(pg_session, "gateway_key")] == ["first_use"]

    @pytest.mark.asyncio
    async def test_a_key_without_expiry_is_renewed_into_one_that_has(self, service, expiring, proxy, pg_session, alice):
        old = (await service.access_for(pg_session, alice)).api_key  # minted before keys expired
        await pg_session.commit()
        assert proxy.of("generate")[0]["duration"] is None
        assert (await _rows(pg_session, alice.id))[0]["expires_at"] is None
        renewed = (await expiring.access_for(pg_session, alice)).api_key
        await pg_session.commit()
        assert renewed != old and proxy.of("generate")[1]["duration"] == 3600
        retiring, active = await _rows(pg_session, alice.id)
        # The old key never expires by itself: it is deleted once the margin has passed.
        left = (retiring["revoke_not_before"] - datetime.now(UTC)).total_seconds()
        assert 590 < left <= 600 and active["expires_at"] is not None

    @pytest.mark.asyncio
    async def test_a_suspension_deletes_a_retiring_key_at_once_too(
        self, expiring, proxy, pg_session, test_admin_user_db, alice
    ):
        old = (await expiring.access_for(pg_session, alice)).api_key
        await pg_session.commit()
        await _set_expiry(pg_session, alice.id, 60)
        new = (await expiring.access_for(pg_session, alice)).api_key
        await pg_session.commit()
        await expiring.revoke_user(pg_session, test_admin_user_db, alice.id, why="user_suspended")
        await pg_session.commit()
        assert await expiring.flush_revocations() == 2
        assert old not in proxy.keys and new not in proxy.keys

    @pytest.mark.asyncio
    async def test_reconcile_deletes_keys_that_expired_unused(self, expiring, proxy, pg_session, alice):
        old = (await expiring.access_for(pg_session, alice)).api_key
        await pg_session.commit()
        await _set_expiry(pg_session, alice.id, -5)
        result = await expiring.reconcile()
        assert result["expired"] == 1 and result["flushed"] == 1 and old not in proxy.keys
        assert await _rows(pg_session, alice.id) == []
        fresh = (await expiring.access_for(pg_session, alice)).api_key
        assert fresh != old

    @pytest.mark.asyncio
    async def test_an_admin_rotation_still_revokes_at_once(
        self, expiring, proxy, pg_session, test_admin_user_db, alice
    ):
        old = (await expiring.access_for(pg_session, alice)).api_key
        await pg_session.commit()
        assert await expiring.rotate(pg_session, test_admin_user_db, alice.id)
        await pg_session.commit()
        assert await expiring.flush_revocations() == 1 and old not in proxy.keys

    @pytest.mark.asyncio
    async def test_a_caller_that_must_keep_the_key_gets_one_that_lasts(self, expiring, proxy, pg_session, alice):
        """A voice call cannot renew once the caller's token has expired: with min_ttl_seconds,
        a key with less left is renewed into one that lasts it (plus headroom to be reused)."""
        first = (await expiring.access_for(pg_session, alice)).api_key
        await pg_session.commit()
        assert proxy.of("generate")[0]["duration"] == 3600
        kept = (await expiring.access_for(pg_session, alice, min_ttl_seconds=3600)).api_key
        await pg_session.commit()
        assert kept != first and proxy.of("generate")[1]["duration"] == 3600 + 2 * 600
        # Long enough now: handed out again, not renewed again.
        again = (await expiring.access_for(pg_session, alice, min_ttl_seconds=3600)).api_key
        assert again == kept and len(proxy.of("generate")) == 2
        # A larger ask is clamped to the configured ceiling (7200 by default): no 24 h keys.
        await _set_expiry(pg_session, alice.id, 300)
        await expiring.access_for(pg_session, alice, min_ttl_seconds=24 * 3600)
        assert proxy.of("generate")[2]["duration"] == 7200 + 2 * 600

    @pytest.mark.asyncio
    async def test_a_failed_renewal_hands_out_the_still_valid_key_uncached(self, expiring, proxy, pg_session, alice):
        current = (await expiring.access_for(pg_session, alice)).api_key
        await pg_session.commit()
        await _set_expiry(pg_session, alice.id, 300)  # inside the margin, still valid
        proxy.fail.add("generate")
        handed = await expiring.access_for(pg_session, alice)
        await pg_session.commit()
        assert handed.api_key == current and handed.cache_seconds == 0
        [row] = await _rows(pg_session, alice.id)
        assert row["state"] == "active"  # not left half-renewed

    @pytest.mark.asyncio
    async def test_a_rotation_also_deletes_the_key_renewal_retired_moments_ago(
        self, expiring, proxy, pg_session, test_admin_user_db, alice
    ):
        """The leaked key may be the one renewal just retired: it must not run out its margin."""
        retired = (await expiring.access_for(pg_session, alice)).api_key
        await pg_session.commit()
        await _set_expiry(pg_session, alice.id, 300)
        current = (await expiring.access_for(pg_session, alice)).api_key
        await pg_session.commit()
        assert await expiring.rotate(pg_session, test_admin_user_db, alice.id)
        await pg_session.commit()
        assert await expiring.flush_revocations() == 2
        assert retired not in proxy.keys and current not in proxy.keys

    @pytest.mark.asyncio
    async def test_a_grant_change_deletes_a_retired_key_carrying_the_old_grant(self, expiring, proxy, pg_session, alice):
        retired = (await expiring.access_for(pg_session, alice)).api_key
        await pg_session.commit()
        await _set_expiry(pg_session, alice.id, 300)
        await expiring.access_for(pg_session, alice)
        await pg_session.commit()
        await expiring.memberships_changed(pg_session, [alice.id])
        await pg_session.commit()
        assert await expiring.flush_revocations() == 1 and retired not in proxy.keys


# ----------------------------------------------------------------------------- deletion cascade


class TestRevocation:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("path", ["single", "bulk", "suspend"])
    async def test_deleting_or_suspending_a_user_revokes_their_key(
        self, service, proxy, pg_session, user_service, test_admin_user_db, alice, path
    ):
        user_service.set_tool_access_service(service)
        key = (await service.access_for(pg_session, alice)).api_key
        await pg_session.commit()
        if path == "single":
            await user_service.update_user_status(pg_session, alice.id, test_admin_user_db, UserStatus.DELETED)
        elif path == "bulk":
            [result] = await user_service.bulk_update_users(
                pg_session, test_admin_user_db, [BulkUserOperation(user_id=alice.id, action="delete")]
            )
            assert result.success
        else:
            await user_service.update_user_status(pg_session, alice.id, test_admin_user_db, UserStatus.SUSPENDED)
        await pg_session.commit()
        assert await _key_row(pg_session, alice.id) is None
        assert key in proxy.keys  # the proxy is written only after commit
        assert await service.flush_revocations() == 1
        assert key not in proxy.keys
        assert (await pg_session.execute(text("SELECT COUNT(*) FROM user_gateway_keys"))).scalar() == 0
        revoke = [a for a in await _audits(pg_session, "gateway_key") if a["action"] == "revoke"]
        assert revoke and revoke[0]["changes"]["why"] in ("user_deleted", "user_suspended")

    @pytest.mark.asyncio
    async def test_scim_delete_revokes_through_the_same_path(self, service, proxy, pg_session, user_service, alice):
        from console_backend.services.scim_service import ScimUserService

        user_service.set_tool_access_service(service)
        key = (await service.access_for(pg_session, alice)).api_key
        await pg_session.commit()
        scim = ScimUserService()
        scim.set_user_service(user_service)
        await scim.delete_user(pg_session, alice.id)
        await pg_session.commit()
        await service.flush_revocations()
        assert key not in proxy.keys

    @pytest.mark.asyncio
    async def test_a_refused_delete_is_retried(self, service, proxy, pg_session, test_admin_user_db, alice):
        key = (await service.access_for(pg_session, alice)).api_key
        await pg_session.commit()
        await service.revoke_user(pg_session, test_admin_user_db, alice.id, why="admin")
        await pg_session.commit()
        proxy.fail.add("delete")
        assert await service.flush_revocations() == 0
        row = (await pg_session.execute(text("SELECT revoke_attempts FROM user_gateway_keys"))).scalar_one()
        assert row == 1
        proxy.fail.discard("delete")
        assert await service.flush_revocations() == 1
        assert key not in proxy.keys

    @pytest.mark.asyncio
    async def test_reconcile_revokes_keys_of_users_suspended_elsewhere(self, service, proxy, pg_session, alice):
        key = (await service.access_for(pg_session, alice)).api_key
        await pg_session.commit()
        # SCIM PATCH active=false writes the status directly.
        await pg_session.execute(text("UPDATE users SET status = 'suspended' WHERE id = :id"), {"id": alice.id})
        await pg_session.commit()
        result = await service.reconcile()
        assert result["revoked"] == 1 and result["flushed"] == 1
        assert key not in proxy.keys

    @pytest.mark.asyncio
    async def test_a_hard_deleted_users_key_is_still_found_and_revoked(self, service, proxy, pg_session, alice):
        key = (await service.access_for(pg_session, alice)).api_key
        await pg_session.commit()
        await pg_session.execute(text("DELETE FROM audit_logs"))
        await pg_session.execute(text("DELETE FROM users WHERE id = :id"), {"id": alice.id})
        await pg_session.commit()
        await service.reconcile()
        assert key not in proxy.keys


# ----------------------------------------------------------------------------- HTTP + local source


class TestRoutes:
    def _request(self, service):
        request = MagicMock()
        request.app.state.tool_access_service = service
        request.app.state.connection_service = None
        return request

    @pytest.mark.asyncio
    async def test_key_route_answers_no_store(self, service, pg_session, alice):
        response = await key_router.litellm_key(
            self._request(service), pg_session, ConnectionCaller(user=alice, client_id="orchestrator")
        )
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        assert b'"api_key"' in response.body and b'"servers"' in response.body

    @pytest.mark.asyncio
    async def test_key_route_is_404_when_litellm_is_not_used(self, service, pg_session, alice):
        service.enabled = False
        with pytest.raises(HTTPException) as err:
            await key_router.litellm_key(
                self._request(service), pg_session, ConnectionCaller(user=alice, client_id="orchestrator")
            )
        assert err.value.status_code == 404


class TestLocalKeySource:
    @pytest.mark.asyncio
    async def test_validates_the_token_and_caches_per_user(self, monkeypatch):
        import console_backend.utils.jwt_validators as validators

        validator = MagicMock()

        async def validate(token):
            if token != "good":
                raise ValueError("bad")
            return {"sub": "ta-sub-x"}

        validator.validate = validate
        monkeypatch.setattr(validators, "get_jwt_validator", MagicMock(return_value=validator))
        resolved: list[str] = []

        async def resolve(sub):
            resolved.append(sub)
            from ringier_a2a_sdk.tools import LiteLLMUserAccess

            return LiteLLMUserAccess(api_key="sk", servers=("alpha",))

        source = LocalLiteLLMKeySource(resolve=resolve, cache_seconds=60)

        async def good(_aud):
            return "good"

        async def bad(_aud):
            return "forged"

        assert (await source(good)).api_key == "sk"
        await source(good)
        assert resolved == ["ta-sub-x"]
        with pytest.raises(LiteLLMKeyError):
            await source(bad)


class TestNothingSecretIsLogged:
    @pytest.mark.asyncio
    async def test_keys_never_reach_the_log(self, service, proxy, pg_session, test_admin_user_db, alice, caplog):
        caplog.set_level(logging.DEBUG)
        key = (await service.access_for(pg_session, alice)).api_key
        await pg_session.commit()
        await service.rotate(pg_session, test_admin_user_db, alice.id)
        await pg_session.commit()
        await service.flush_revocations()
        assert key not in caplog.text
        assert alice.email not in caplog.text


class TestAdminRoutes:
    def _request(self, service):
        request = MagicMock()
        request.app.state.tool_access_service = service
        request.app.state.connection_service = None
        return request

    @pytest.mark.asyncio
    async def test_grant_lifecycle_projects_right_after_commit(
        self, service, proxy, pg_session, test_admin_user_db, alice
    ):
        from fastapi import Response

        import console_backend.routers.admin_tool_access_router as admin

        gid = await _group(pg_session, "g", [alice])
        key = (await service.access_for(pg_session, alice)).api_key
        await pg_session.commit()
        request = self._request(service)

        response = Response()
        grant = await admin.put_tool_grant(
            gid, "beta-tools", ToolServerGrantWrite(tools=["echo"]), request, response, pg_session, test_admin_user_db
        )
        assert response.status_code == 201 and grant.tools == ["echo"]
        # Projected by the route itself, after its commit.
        assert proxy.keys[key]["op"] == {
            "mcp_servers": ["beta_tools"],
            "mcp_tool_permissions": {"beta_tools": ["echo"]},
        }

        response = Response()
        await admin.put_tool_grant(
            gid, "beta-tools", ToolServerGrantWrite(tools=None), request, response, pg_session, test_admin_user_db
        )
        assert response.status_code != 201
        listed = await admin.list_tool_grants(gid, request, pg_session, test_admin_user_db)
        assert [(g.server, g.tools) for g in listed.grants] == [("beta-tools", None)]
        access = await admin.get_user_tool_access(alice.id, request, pg_session, test_admin_user_db)
        assert [(a.server, a.tools, [g.group_id for g in a.groups]) for a in access.servers] == [
            ("beta-tools", None, [gid])
        ]

        await admin.delete_tool_grant(gid, "beta-tools", request, pg_session, test_admin_user_db)
        assert proxy.keys[key]["op"]["mcp_servers"] == [NO_MCP_SERVERS]
        with pytest.raises(HTTPException) as err:
            await admin.delete_tool_grant(gid, "beta-tools", request, pg_session, test_admin_user_db)
        assert err.value.status_code == 404
        with pytest.raises(HTTPException) as err:
            await admin.put_tool_grant(
                gid, "Bad Slug", ToolServerGrantWrite(), request, Response(), pg_session, test_admin_user_db
            )
        assert err.value.status_code == 422
        with pytest.raises(HTTPException) as err:
            await admin.list_tool_grants(999999, request, pg_session, test_admin_user_db)
        assert err.value.status_code == 404

    @pytest.mark.asyncio
    async def test_key_admin_never_shows_the_key_and_revokes_at_once(
        self, service, proxy, pg_session, test_admin_user_db, alice
    ):
        import console_backend.routers.admin_tool_access_router as admin

        key = (await service.access_for(pg_session, alice)).api_key
        await pg_session.commit()
        request = self._request(service)
        status = await admin.get_user_gateway_key(alice.id, request, pg_session, test_admin_user_db)
        assert key not in status.model_dump_json()
        [row] = status.keys
        assert row.state == "active" and row.projected

        await admin.rotate_user_gateway_key(alice.id, request, pg_session, test_admin_user_db)
        assert key not in proxy.keys, "the old key is gone at the proxy right after the rotation commits"
        await admin.revoke_user_gateway_key(alice.id, request, pg_session, test_admin_user_db)
        assert not proxy.keys
        with pytest.raises(HTTPException) as err:
            await admin.revoke_user_gateway_key(alice.id, request, pg_session, test_admin_user_db)
        assert err.value.status_code == 404
