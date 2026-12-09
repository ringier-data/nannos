"""Service accounts and resource grants (ADR-0019)."""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import text

from console_backend.config import config
from console_backend.dependencies import (
    managed_service_account_client,
    own_client_credentials_client,
    require_admin,
    require_admin_or_orchestrator,
    require_identity_admin,
)
from console_backend.models.broker import BrokerClientCreate
from console_backend.models.service_account import (
    GrantRole,
    PlatformRole,
    PrincipalType,
    ResourceGrantCreate,
    ResourceType,
    ServiceAccount,
    ServiceAccountCreate,
    ServiceAccountUpdate,
)
from console_backend.models.user import User, UserRole, UserStatus
from console_backend.repositories.service_account_repository import (
    ResourceGrantRepository,
    ServiceAccountRepository,
    granted_role_for_user,
    granted_roles_for_user,
)
from console_backend.services.audit_service import AuditService
from console_backend.services.service_account_service import ServiceAccountService


def _keycloak() -> MagicMock:
    kc = MagicMock()
    kc.create_service_client = AsyncMock(return_value=("uuid-1", "s3cret-1"))
    kc.rotate_client_secret = AsyncMock(return_value="s3cret-2")
    kc.set_client_enabled = AsyncMock()
    kc.delete_client = AsyncMock()
    return kc


@pytest_asyncio.fixture
async def svc():
    audit = AuditService()
    accounts, grants = ServiceAccountRepository(), ResourceGrantRepository()
    accounts.set_audit_service(audit)
    grants.set_audit_service(audit)
    return ServiceAccountService(accounts=accounts, grants=grants, keycloak=_keycloak())


async def _audit_rows(db, entity_type: str) -> list:
    result = await db.execute(text("SELECT action, changes FROM audit_logs WHERE entity_type = :t"), {"t": entity_type})
    return result.all()


class TestLifecycle:
    @pytest.mark.asyncio
    async def test_create_returns_the_secret_once_and_stores_none(self, svc, pg_session, test_admin_user_db):
        out = await svc.create(pg_session, test_admin_user_db, ServiceAccountCreate(slug="ci-deploy", name="CI deploy"))
        await pg_session.commit()
        assert out.client_id == "sa-ci-deploy" and out.client_secret == "s3cret-1"
        assert out.token_url.endswith("/protocol/openid-connect/token")
        svc.keycloak.create_service_client.assert_awaited_once()
        assert svc.keycloak.create_service_client.await_args.kwargs["audience"]  # the console's client id
        row = (await pg_session.execute(text("SELECT * FROM service_accounts"))).mappings().one()
        assert "s3cret-1" not in str(dict(row))
        assert row["owner_id"] == test_admin_user_db.id and row["idp_client_uuid"] == "uuid-1"
        audits = await _audit_rows(pg_session, "service_account")
        assert audits and all("s3cret" not in str(a) for a in audits)

    @pytest.mark.asyncio
    async def test_an_unknown_owner_is_refused_before_the_provider_is_asked(self, svc, pg_session, test_admin_user_db):
        with pytest.raises(HTTPException) as exc:
            await svc.create(
                pg_session, test_admin_user_db, ServiceAccountCreate(slug="orphan", name="Orphan", owner_id="nobody")
            )
        assert exc.value.status_code == 422
        svc.keycloak.create_service_client.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_its_first_call_creates_a_service_account_row_and_links_it_audited(
        self, svc, pg_session, test_admin_user_db
    ):
        """REST and the chat socket share this path: whichever the first call takes, the row is
        a service account's and the account points at it (a socket-first account once got a
        person's row and no link)."""
        from console_backend.repositories.user_repository import UserRepository
        from console_backend.services.service_account_service import resolve_service_account_user
        from console_backend.services.user_service import UserService

        repo = UserRepository()
        repo.set_audit_service(AuditService())
        users = UserService(user_repository=repo, audit_service=AuditService())
        out = await svc.create(pg_session, test_admin_user_db, ServiceAccountCreate(slug="sock", name="Sock"))
        account = out.service_account
        user = await resolve_service_account_user(
            pg_session, account=account, sub="sock-sub", user_service=users, repository=svc.accounts
        )
        assert user.is_service_account is True and user.first_name == "Sock"
        assert await svc.accounts.user_id(pg_session, account.id) == user.id
        links = await pg_session.execute(
            text("SELECT COUNT(*) FROM audit_logs WHERE entity_type = 'service_account' AND entity_id = :id"),
            {"id": str(account.id)},
        )
        before = links.scalar_one()
        # A second call finds the same row and writes no second link.
        again = await resolve_service_account_user(
            pg_session, account=account, sub="sock-sub", user_service=users, repository=svc.accounts
        )
        assert again.id == user.id
        links = await pg_session.execute(
            text("SELECT COUNT(*) FROM audit_logs WHERE entity_type = 'service_account' AND entity_id = :id"),
            {"id": str(account.id)},
        )
        assert links.scalar_one() == before

    @pytest.mark.asyncio
    async def test_delete_retires_the_accounts_user_row(self, svc, pg_session, test_admin_user_db):
        """Found on dev: a deleted account stayed an active user on the Users page."""
        from console_backend.repositories.user_repository import UserRepository
        from console_backend.services.user_service import UserService

        repo = UserRepository()
        repo.set_audit_service(AuditService())
        users = UserService(user_repository=repo, audit_service=AuditService())
        svc.set_user_service(users)

        out = await svc.create(pg_session, test_admin_user_db, ServiceAccountCreate(slug="gone", name="Gone"))
        account_id = out.service_account.id
        # Its first call: the middleware creates its user row and links it.
        row = await users.upsert_user(
            pg_session, sub="gone-sub", email="", first_name="Gone", last_name="", is_service_account=True
        )
        await svc.accounts.link_user(pg_session, account_id, row)
        await pg_session.commit()

        await svc.delete(pg_session, test_admin_user_db, account_id)
        await pg_session.commit()
        user = (
            (await pg_session.execute(text("SELECT status, deleted_at FROM users WHERE id = :id"), {"id": row.id}))
            .mappings()
            .one()
        )
        assert user["status"] == UserStatus.DELETED.value and user["deleted_at"] is not None

    @pytest.mark.asyncio
    async def test_client_id_carries_the_environment_prefix(self, svc, pg_session, test_admin_user_db, monkeypatch):
        # One realm serves every environment: the same slug must stay free in each of them.
        from console_backend.config import config

        monkeypatch.setattr(config.keycloak_admin, "group_name_prefix", "dev-")
        out = await svc.create(pg_session, test_admin_user_db, ServiceAccountCreate(slug="ci-deploy", name="CI deploy"))
        assert out.client_id == "sa-dev-ci-deploy"
        assert svc.keycloak.create_service_client.await_args.args[0] == "sa-dev-ci-deploy"

    @pytest.mark.asyncio
    async def test_too_long_client_id_is_refused_before_the_identity_provider(
        self, svc, pg_session, test_admin_user_db, monkeypatch
    ):
        from fastapi import HTTPException

        from console_backend.config import config

        monkeypatch.setattr(config.keycloak_admin, "group_name_prefix", "x" * 20 + "-")
        with pytest.raises(HTTPException) as e:
            await svc.create(pg_session, test_admin_user_db, ServiceAccountCreate(slug="a" * 50, name="Long"))
        assert e.value.status_code == 422
        svc.keycloak.create_service_client.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_failed_insert_removes_the_identity_provider_client(
        self, svc, pg_session, test_admin_user_db, monkeypatch
    ):
        monkeypatch.setattr(svc.accounts, "create_account", AsyncMock(side_effect=RuntimeError("db down")))
        with pytest.raises(RuntimeError):
            await svc.create(pg_session, test_admin_user_db, ServiceAccountCreate(slug="ci-x", name="x"))
        svc.keycloak.delete_client.assert_awaited_once_with("uuid-1")

    @pytest.mark.asyncio
    async def test_a_taken_client_id_is_409_before_the_identity_provider_is_asked(
        self, svc, pg_session, test_admin_user_db
    ):
        await svc.create(pg_session, test_admin_user_db, ServiceAccountCreate(slug="dup", name="a"))
        svc.keycloak.create_service_client.reset_mock()
        with pytest.raises(HTTPException) as exc:
            await svc.create(pg_session, test_admin_user_db, ServiceAccountCreate(slug="dup", name="b"))
        assert exc.value.status_code == 409
        svc.keycloak.create_service_client.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_rotate_disable_and_delete_follow_the_identity_provider(self, svc, pg_session, test_admin_user_db):
        out = await svc.create(pg_session, test_admin_user_db, ServiceAccountCreate(slug="ops", name="Ops"))
        pk = out.service_account.id
        rotated = await svc.rotate(pg_session, test_admin_user_db, pk)
        assert rotated.client_secret == "s3cret-2"
        svc.keycloak.rotate_client_secret.assert_awaited_once_with("uuid-1")

        account = await svc.update(pg_session, test_admin_user_db, pk, ServiceAccountUpdate(enabled=False))
        assert account.enabled is False
        svc.keycloak.set_client_enabled.assert_awaited_once_with("uuid-1", False)

        await svc.grants.create_grant(
            pg_session,
            test_admin_user_db,
            ResourceGrantCreate(
                principal_type=PrincipalType.SERVICE_ACCOUNT,
                principal_id=str(pk),
                role=GrantRole.MAINTAINER,
                resource_type=ResourceType.MCP_SERVER,
                resource_id="pv-x",
            ),
        )
        await svc.delete(pg_session, test_admin_user_db, pk)
        assert await svc.accounts.get(pg_session, pk) is None
        assert await svc.grants.list(pg_session, principal_type=PrincipalType.SERVICE_ACCOUNT) == []
        svc.keycloak.delete_client.assert_awaited_once_with("uuid-1")

    @pytest.mark.asyncio
    async def test_without_the_identity_providers_admin_client_creation_is_503(
        self, svc, pg_session, test_admin_user_db
    ):
        svc.keycloak = None
        with pytest.raises(HTTPException) as exc:
            await svc.create(pg_session, test_admin_user_db, ServiceAccountCreate(slug="nokc", name="x"))
        assert exc.value.status_code == 503

    def test_a_slug_that_is_not_a_client_id_is_refused(self):
        with pytest.raises(ValueError):
            ServiceAccountCreate(slug="Bad Slug!", name="x")


class TestGrants:
    @pytest.mark.asyncio
    async def test_the_highest_role_from_the_user_their_groups_or_their_account_counts(
        self, svc, pg_session, test_admin_user_db, test_user_db
    ):
        uid = test_user_db.id
        gid = (await pg_session.execute(text("INSERT INTO user_groups (name) VALUES ('g') RETURNING id"))).scalar_one()
        await pg_session.execute(
            text("INSERT INTO user_group_members (user_group_id, user_id, group_role) VALUES (:g, :u, 'read')"),
            {"g": gid, "u": uid},
        )

        async def grant(ptype, pid, role, rid="7"):
            await svc.grants.create_grant(
                pg_session,
                test_admin_user_db,
                ResourceGrantCreate(
                    principal_type=ptype,
                    principal_id=pid,
                    role=role,
                    resource_type=ResourceType.SUB_AGENT,
                    resource_id=rid,
                ),
            )

        assert await granted_role_for_user(pg_session, uid, ResourceType.SUB_AGENT, "7") is None
        await grant(PrincipalType.USER, uid, GrantRole.VIEWER)
        assert await granted_role_for_user(pg_session, uid, ResourceType.SUB_AGENT, "7") is GrantRole.VIEWER
        await grant(PrincipalType.GROUP, str(gid), GrantRole.MAINTAINER, rid="*")
        assert await granted_role_for_user(pg_session, uid, ResourceType.SUB_AGENT, "7") is GrantRole.MAINTAINER
        # A second grant for the same principal and resource replaces the role.
        await grant(PrincipalType.USER, uid, GrantRole.OWNER)
        assert await granted_role_for_user(pg_session, uid, ResourceType.SUB_AGENT, "7") is GrantRole.OWNER
        assert len(await svc.grants.list(pg_session, principal_type=PrincipalType.USER, principal_id=uid)) == 1

    @pytest.mark.asyncio
    async def test_a_deleted_groups_grant_admits_no_former_member(
        self, svc, pg_session, test_admin_user_db, test_user_db
    ):
        """A group delete is soft: its members stay, so the grant lookup must skip it."""
        uid = test_user_db.id
        gid = (await pg_session.execute(text("INSERT INTO user_groups (name) VALUES ('gone') RETURNING id"))).scalar_one()
        await pg_session.execute(
            text("INSERT INTO user_group_members (user_group_id, user_id, group_role) VALUES (:g, :u, 'read')"),
            {"g": gid, "u": uid},
        )
        await svc.grants.create_grant(
            pg_session,
            test_admin_user_db,
            ResourceGrantCreate(
                principal_type=PrincipalType.GROUP,
                principal_id=str(gid),
                role=GrantRole.OWNER,
                resource_type=ResourceType.SUB_AGENT,
                resource_id="7",
            ),
        )
        assert await granted_role_for_user(pg_session, uid, ResourceType.SUB_AGENT, "7") is GrantRole.OWNER
        await pg_session.execute(text("UPDATE user_groups SET deleted_at = NOW() WHERE id = :g"), {"g": gid})
        assert await granted_role_for_user(pg_session, uid, ResourceType.SUB_AGENT, "7") is None
        assert await granted_roles_for_user(pg_session, uid, ResourceType.SUB_AGENT, ["7"]) == {}

    @pytest.mark.asyncio
    async def test_the_batch_lookup_gives_each_resource_its_highest_role(
        self, svc, pg_session, test_admin_user_db, test_user_db
    ):
        uid = test_user_db.id
        for rid, role in (("*", GrantRole.VIEWER), ("8", GrantRole.MAINTAINER)):
            await svc.grants.create_grant(
                pg_session,
                test_admin_user_db,
                ResourceGrantCreate(
                    principal_type=PrincipalType.USER,
                    principal_id=uid,
                    role=role,
                    resource_type=ResourceType.SUB_AGENT,
                    resource_id=rid,
                ),
            )
        assert await granted_roles_for_user(pg_session, uid, ResourceType.SUB_AGENT, ["7", "8"]) == {
            "7": GrantRole.VIEWER,
            "8": GrantRole.MAINTAINER,
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("role", "read", "write", "manage"),
        [
            (GrantRole.VIEWER, True, False, False),
            (GrantRole.MAINTAINER, True, True, False),
            (GrantRole.OWNER, True, True, True),
        ],
    )
    async def test_a_grant_reads_writes_and_manages_by_role_and_never_approves(
        self, svc, pg_session, test_admin_user_db, test_user_db, role, read, write, manage
    ):
        """What owner adds over maintainer (ADR-0019): deleting and re-sharing ("manage").
        Approval checks group access only (include_grants=False)."""
        from types import SimpleNamespace

        from console_backend.services.sub_agent_service import SubAgentService

        await svc.grants.create_grant(
            pg_session,
            test_admin_user_db,
            ResourceGrantCreate(
                principal_type=PrincipalType.USER,
                principal_id=test_user_db.id,
                role=role,
                resource_type=ResourceType.SUB_AGENT,
                resource_id="7",
            ),
        )
        agents = SubAgentService()
        agent = SimpleNamespace(owner_user_id="someone-else", is_public=False, deleted_at=None)

        async def can(permission: str, **kw) -> bool:
            return await agents.check_user_permission(
                pg_session, 7, test_user_db.id, permission, sub_agent=agent, **kw
            )

        assert (await can("read"), await can("write"), await can("manage")) == (read, write, manage)
        assert await can("read", include_grants=False) is False
        # A soft-deleted agent keeps its grant rows, which then give nothing.
        agent.deleted_at = datetime.now(timezone.utc)
        assert (await can("read"), await can("write"), await can("manage")) == (False, False, False)

    @pytest.mark.asyncio
    async def test_an_accounts_grant_reaches_its_user_row_only_while_enabled(
        self, svc, pg_session, test_admin_user_db, test_user_db
    ):
        out = await svc.create(pg_session, test_admin_user_db, ServiceAccountCreate(slug="bot", name="Bot"))
        pk = out.service_account.id
        await svc.accounts.link_user(pg_session, pk, test_user_db)  # its user row, linked on first call
        await svc.grants.create_grant(
            pg_session,
            test_admin_user_db,
            ResourceGrantCreate(
                principal_type=PrincipalType.SERVICE_ACCOUNT,
                principal_id=str(pk),
                role=GrantRole.MAINTAINER,
                resource_type=ResourceType.SUB_AGENT,
                resource_id="9",
            ),
        )
        assert (
            await granted_role_for_user(pg_session, test_user_db.id, ResourceType.SUB_AGENT, "9")
            is GrantRole.MAINTAINER
        )
        await svc.update(pg_session, test_admin_user_db, pk, ServiceAccountUpdate(enabled=False))
        assert await granted_role_for_user(pg_session, test_user_db.id, ResourceType.SUB_AGENT, "9") is None


def _user(**overrides) -> User:
    fields = dict(
        id="u-1",
        sub="sub-1",
        email="",
        first_name="A",
        last_name="B",
        is_administrator=False,
        role=UserRole.MEMBER,
        status=UserStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )
    return User(**(fields | overrides))


def _account(**overrides) -> ServiceAccount:
    now = datetime.now(timezone.utc)
    fields = dict(
        id=1,
        client_id="sa-x",
        name="x",
        owner_id="u-1",
        platform_role=PlatformRole.NONE,
        enabled=True,
        created_by="u-1",
        created_at=now,
        updated_at=now,
    )
    return ServiceAccount(**(fields | overrides))


def _bearer_request(user: User | None, account: ServiceAccount | None = None, *, admin_mode: bool = False) -> MagicMock:
    """A request as BearerPrincipalMiddleware leaves it: no session user; the account and its
    user row set only for a managed service account."""
    request = MagicMock()
    request.state.user = None
    request.state.original_user = None
    request.state.bearer_user = user
    request.state.service_account = account
    request.state.cli_admin_user = None
    request.state.bearer_azp = account.client_id if account else "agent-console"
    request.headers = {"X-Admin-Mode": "true"} if admin_mode else {}
    return request


def _session_request(user: User, *, admin_mode: bool = True) -> MagicMock:
    request = MagicMock()
    request.state.user = user
    request.state.original_user = None
    request.headers = {"X-Admin-Mode": "true"} if admin_mode else {}
    return request


class TestAdminByBearer:
    @pytest.mark.parametrize("admin_mode", [False, True])
    def test_a_service_account_reaches_admin_routes_only_with_a_platform_role(self, admin_mode):
        """The admin-mode header changes nothing for a service account, either way."""
        sa_user = _user(is_service_account=True)
        with pytest.raises(HTTPException) as exc:
            require_admin(_bearer_request(sa_user, _account(), admin_mode=admin_mode))
        assert exc.value.status_code == 403
        for role in (PlatformRole.EDITOR, PlatformRole.OWNER):
            request = _bearer_request(sa_user, _account(platform_role=role), admin_mode=admin_mode)
            assert require_admin(request) is sa_user

    @pytest.mark.parametrize("admin_mode", [False, True])
    def test_only_an_owner_account_manages_identities(self, admin_mode):
        """An editor has every admin route but those that manage identities (ADR-0019)."""
        sa_user = _user(is_service_account=True)
        owner = _bearer_request(sa_user, _account(platform_role=PlatformRole.OWNER), admin_mode=admin_mode)
        assert require_identity_admin(owner) is sa_user
        for role in (PlatformRole.EDITOR, PlatformRole.NONE):
            with pytest.raises(HTTPException) as exc:
                require_identity_admin(_bearer_request(sa_user, _account(platform_role=role), admin_mode=admin_mode))
            assert exc.value.status_code == 403

    def test_a_browser_administrator_in_admin_mode_manages_identities(self):
        admin = _user(is_administrator=True, role=UserRole.ADMIN)
        assert require_identity_admin(_session_request(admin)) is admin
        with pytest.raises(HTTPException) as exc:
            require_identity_admin(_session_request(admin, admin_mode=False))
        assert exc.value.status_code == 403

    @pytest.mark.parametrize("admin_mode", [False, True])
    def test_a_persons_bearer_token_never_reaches_admin_routes(self, admin_mode):
        """A platform administrator's Bearer token (possibly broker-minted, held by a client)
        has no session: 401, with or without the admin-mode header. Only a CLI admin token
        resolves a person (test_bearer_principal_middleware)."""
        admin = _user(is_administrator=True, role=UserRole.ADMIN)
        with pytest.raises(HTTPException) as exc:
            require_admin(_bearer_request(None, admin_mode=admin_mode))
        assert exc.value.status_code == 401
        request = _bearer_request(None, admin_mode=admin_mode)
        request.state.bearer_user = admin  # even if something resolved the person
        with pytest.raises(HTTPException) as exc:
            require_admin(request)
        assert exc.value.status_code == 401

    def test_a_disabled_user_row_of_an_account_with_a_role_is_403(self):
        sa_user = _user(is_service_account=True, status=UserStatus.SUSPENDED)
        with pytest.raises(HTTPException) as exc:
            require_admin(_bearer_request(sa_user, _account(platform_role=PlatformRole.OWNER)))
        assert exc.value.status_code == 403

    @pytest.mark.asyncio
    async def test_an_editor_account_passes_require_admin_or_orchestrator(self, monkeypatch):
        import console_backend.dependencies as deps

        sa_user = _user(is_service_account=True)
        monkeypatch.setattr(deps, "get_token_claims_from_request", AsyncMock(return_value=_sa_claims()))
        request = _bearer_request(sa_user, _account(platform_role=PlatformRole.EDITOR))
        assert await require_admin_or_orchestrator(request, MagicMock()) is sa_user


def _dependency_calls(dependant) -> set:
    calls = set()
    for dep in dependant.dependencies:
        calls.add(dep.call)
        calls |= _dependency_calls(dep)
    return calls


class TestGrantTargets:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("resource_id", ["crm-agent", "404"])
    async def test_a_sub_agent_grant_names_an_existing_agent_by_id(self, resource_id):
        """A name or a deleted id was stored and listed while granting nothing."""
        from console_backend.routers.service_account_router import put_resource_grant

        request = MagicMock()
        request.app.state.sub_agent_service.get_sub_agent_by_id = AsyncMock(return_value=None)
        request.app.state.resource_grant_repository.create_grant = AsyncMock()
        body = ResourceGrantCreate(
            principal_type=PrincipalType.USER,
            principal_id="u-1",
            role=GrantRole.VIEWER,
            resource_type=ResourceType.SUB_AGENT,
            resource_id=resource_id,
        )
        with pytest.raises(HTTPException) as exc:
            await put_resource_grant(body, request, _db(), _user())
        assert exc.value.status_code == 404
        request.app.state.resource_grant_repository.create_grant.assert_not_awaited()


class TestIdentityRoutes:
    """Every route that manages an identity (service accounts, broker clients, SCIM tokens) or
    access (resource grants) needs ``owner``; reading them (no secret is ever returned on a
    read) needs any admin."""

    @staticmethod
    def _routes():
        from fastapi.routing import APIRoute

        from console_backend.routers.broker_client_router import router as broker_clients
        from console_backend.routers.outbound_scim_router import router as outbound_scim
        from console_backend.routers.scim_token_router import router as scim_tokens
        from console_backend.routers.service_account_router import router as service_accounts

        for router in (service_accounts, broker_clients, scim_tokens, outbound_scim):
            for route in router.routes:
                if isinstance(route, APIRoute):
                    yield route

    def test_every_identity_and_access_write_needs_the_owner_role(self):
        writes = [r for r in self._routes() if r.methods - {"GET", "HEAD"}]
        assert {(m, r.path) for r in writes for m in r.methods} == {
            ("POST", "/api/v1/admin/service-accounts"),
            ("PATCH", "/api/v1/admin/service-accounts/{account_id}"),
            ("POST", "/api/v1/admin/service-accounts/{account_id}/rotate-secret"),
            ("DELETE", "/api/v1/admin/service-accounts/{account_id}"),
            ("PUT", "/api/v1/admin/resource-grants"),
            ("DELETE", "/api/v1/admin/resource-grants/{grant_id}"),
            ("POST", "/api/v1/admin/broker-clients"),
            ("PATCH", "/api/v1/admin/broker-clients/{client_pk}"),
            ("DELETE", "/api/v1/admin/broker-clients/{client_pk}"),
            ("POST", "/api/v1/admin/scim-tokens"),
            ("DELETE", "/api/v1/admin/scim-tokens/{token_id}"),
            # Each sends the stored bearer token to the endpoint URL an editor could change.
            ("POST", "/api/v1/admin/outbound-scim-endpoints"),
            ("PATCH", "/api/v1/admin/outbound-scim-endpoints/{endpoint_id}"),
            ("DELETE", "/api/v1/admin/outbound-scim-endpoints/{endpoint_id}"),
            ("POST", "/api/v1/admin/outbound-scim-endpoints/{endpoint_id}/test"),
            ("POST", "/api/v1/admin/outbound-scim-endpoints/{endpoint_id}/push-all"),
        }
        for route in writes:
            calls = _dependency_calls(route.dependant)
            assert require_identity_admin in calls and require_admin not in calls, route.path

    def test_identity_reads_need_any_admin(self):
        reads = [r for r in self._routes() if not r.methods - {"GET", "HEAD"}]
        assert reads
        for route in reads:
            calls = _dependency_calls(route.dependant)
            assert require_admin in calls and require_identity_admin not in calls, route.path

    def test_every_route_that_can_set_a_platform_admin_power_is_known(self):
        """Any request body, anywhere in the app, that carries the administrator flag, a platform
        role or a system role is either owner-only by route or checked at field level (tested in
        TestEditorCannotWidenPowers). A new one fails here until it is classified."""
        from fastapi.routing import APIRoute
        from pydantic import BaseModel

        from app import app

        def power_fields(model) -> set[str]:
            found = set()
            for name, field in model.model_fields.items():
                ann = field.annotation
                args = getattr(ann, "__args__", ()) or (ann,)
                if name in {"is_administrator", "platform_role"} or UserRole in args or PlatformRole in args:
                    found.add(name)
            return found

        seen = {}
        for route in app.routes:
            if not isinstance(route, APIRoute) or route.body_field is None:
                continue
            model = route.body_field.field_info.annotation
            if isinstance(model, type) and issubclass(model, BaseModel) and power_fields(model):
                for method in route.methods:
                    calls = _dependency_calls(route.dependant)
                    seen[(method, route.path)] = "route" if require_identity_admin in calls else "field"
        assert seen == {
            ("POST", "/api/v1/admin/service-accounts"): "route",
            ("PATCH", "/api/v1/admin/service-accounts/{account_id}"): "route",
            ("PATCH", "/api/v1/admin/users/{user_id}"): "field",
            ("PUT", "/api/v1/admin/users/{user_id}/role"): "field",
        }


def _admin_request(platform_role: PlatformRole, target: User) -> MagicMock:
    """An admin-route request from a service account with *platform_role*, its user service
    returning *target* for every lookup."""
    sa_user = _user(id="sa-u", is_service_account=True)
    request = _bearer_request(sa_user, _account(platform_role=platform_role))
    service = MagicMock()
    for name in ("get_user", "update_user_admin_fields", "update_user_role", "update_user_status"):
        setattr(service, name, AsyncMock(return_value=target))
    from console_backend.models.user import UserWithGroups

    detail = UserWithGroups(**target.model_dump(), groups=[], onboarding=None)
    service.get_user_with_groups = AsyncMock(return_value=detail)
    service.bulk_update_users = AsyncMock(return_value=[])
    request.app.state.user_service = service
    return request


def _db() -> MagicMock:
    db = MagicMock()
    db.commit = AsyncMock()
    return db


class TestEditorCannotWidenPowers:
    """An editor may manage users, but not who is a platform administrator (ADR-0019): not the
    flag, not the admin system role, not an administrator's status. An owner may."""

    PERSON = _user(id="t-1")
    ADMIN = _user(id="t-2", is_administrator=True, role=UserRole.ADMIN)
    ROLE_ADMIN = _user(id="t-3", role=UserRole.ADMIN)
    #: A service account's user row: its status decides whether the account (an owner one,
    #: possibly) can act at all, so an editor must neither switch it off nor back on.
    ACCOUNT_ROW = _user(id="t-4", is_service_account=True)

    @staticmethod
    async def _call(route: str, request, body, target_id: str = "t"):
        from console_backend.models.user import (
            BulkUserOperation,
            BulkUserOperationRequest,
            UserAdminUpdate,
            UserRoleUpdate,
            UserStatusUpdate,
        )
        from console_backend.routers import admin_user_router as r

        admin = request.state.bearer_user
        if route == "flag":
            return await r.update_user(target_id, request, UserAdminUpdate(is_administrator=body), _db(), admin)
        if route == "role":
            return await r.update_user_role(target_id, request, UserRoleUpdate(role=body), _db(), admin)
        if route == "status":
            return await r.update_user_status(target_id, request, UserStatusUpdate(status=body), _db(), admin)
        ops = BulkUserOperationRequest(operations=[BulkUserOperation(user_id=target_id, action=body)])
        return await r.bulk_update_users(request, ops, _db(), admin)

    REFUSED = [
        pytest.param("flag", PERSON, True, id="make-administrator"),
        pytest.param("flag", ADMIN, False, id="remove-administrator"),
        pytest.param("role", PERSON, UserRole.ADMIN, id="grant-admin-role"),
        pytest.param("role", ROLE_ADMIN, UserRole.MEMBER, id="remove-admin-role"),
        pytest.param("status", ADMIN, UserStatus.ACTIVE, id="change-an-administrators-status"),
        pytest.param("status", ROLE_ADMIN, UserStatus.SUSPENDED, id="suspend-an-admin-role-holder"),
        pytest.param("bulk", ADMIN, "activate", id="bulk-on-an-administrator"),
        pytest.param("status", ACCOUNT_ROW, UserStatus.SUSPENDED, id="suspend-a-service-accounts-row"),
        pytest.param("bulk", ACCOUNT_ROW, "activate", id="bulk-on-a-service-accounts-row"),
    ]

    @pytest.mark.parametrize(("route", "target", "body"), REFUSED)
    @pytest.mark.asyncio
    async def test_an_editor_is_refused(self, route, target, body):
        if route == "status" and target.status == body:
            target = target.model_copy(update={"status": UserStatus.SUSPENDED})
        request = _admin_request(PlatformRole.EDITOR, target)
        with pytest.raises(HTTPException) as exc:
            await self._call(route, request, body)
        assert exc.value.status_code == 403
        service = request.app.state.user_service
        for write in ("update_user_admin_fields", "update_user_role", "update_user_status", "bulk_update_users"):
            getattr(service, write).assert_not_awaited()

    @pytest.mark.parametrize(("route", "target", "body"), REFUSED)
    @pytest.mark.asyncio
    async def test_an_owner_may(self, route, target, body):
        if route == "status" and target.status == body:
            target = target.model_copy(update={"status": UserStatus.SUSPENDED})
        await self._call(route, _admin_request(PlatformRole.OWNER, target), body)

    @pytest.mark.parametrize(
        ("route", "target", "body"),
        [
            pytest.param("flag", PERSON, False, id="flag-unchanged"),
            pytest.param("flag", PERSON, None, id="flag-absent"),
            pytest.param("role", PERSON, UserRole.APPROVER, id="member-to-approver"),
            pytest.param("status", PERSON, UserStatus.SUSPENDED, id="suspend-a-person"),
            pytest.param("bulk", PERSON, "suspend", id="bulk-on-a-person"),
        ],
    )
    @pytest.mark.asyncio
    async def test_an_editor_still_manages_users(self, route, target, body):
        await self._call(route, _admin_request(PlatformRole.EDITOR, target), body)


class TestServiceAccountMemberships:
    """A service account's group memberships give it access that outlives a later downgrade
    of its platform role: only an owner changes them. People's memberships stay open."""

    SA_ROW = _user(id="t-sa", is_service_account=True)
    PERSON = _user(id="t-p")

    @staticmethod
    def _request(platform_role: PlatformRole, target: User) -> MagicMock:
        request = _admin_request(platform_role, target)
        groups = MagicMock()
        groups.add_members = AsyncMock(return_value=[])
        groups.remove_members = AsyncMock(return_value=[])
        groups.update_member_role = AsyncMock(return_value=MagicMock())
        request.app.state.user_group_service = groups
        return request

    @staticmethod
    async def _call(route: str, request, target: User):
        from console_backend.models.user import UserGroupRoleUpdate, UserGroupsUpdate
        from console_backend.routers import admin_user_router as r

        admin = request.state.bearer_user
        if route == "role":
            body = UserGroupRoleUpdate(role="write")
            return await r.update_user_group_role(target.id, 5, request, body, _db(), admin)
        body = UserGroupsUpdate(group_ids=[5], operation=route)
        return await r.update_user_groups(target.id, request, body, _db(), admin)

    ROUTES = ["add", "set", "remove", "role"]

    @pytest.mark.parametrize("route", ROUTES)
    @pytest.mark.asyncio
    async def test_an_editor_is_refused_on_a_service_account_row(self, route):
        request = self._request(PlatformRole.EDITOR, self.SA_ROW)
        with pytest.raises(HTTPException) as exc:
            await self._call(route, request, self.SA_ROW)
        assert exc.value.status_code == 403
        groups = request.app.state.user_group_service
        for write in (groups.add_members, groups.remove_members, groups.update_member_role):
            write.assert_not_awaited()

    @pytest.mark.parametrize("route", ROUTES)
    @pytest.mark.parametrize("role", [PlatformRole.EDITOR, PlatformRole.OWNER])
    @pytest.mark.asyncio
    async def test_a_persons_memberships_stay_open(self, route, role):
        await self._call(route, self._request(role, self.PERSON), self.PERSON)

    @pytest.mark.parametrize("route", ROUTES)
    @pytest.mark.asyncio
    async def test_an_owner_may_change_a_service_accounts_memberships(self, route):
        await self._call(route, self._request(PlatformRole.OWNER, self.SA_ROW), self.SA_ROW)

    @pytest.mark.asyncio
    async def test_the_group_side_member_routes_check_every_listed_user(self, pg_session, test_user_db):
        """POST /groups/{id}/members, PUT .../members/{user_id} and .../members/remove use the
        same check on their user ids (they also need a browser session today)."""
        from console_backend.dependencies import ensure_owner_for_service_account_members

        sa_row = (
            await pg_session.execute(
                text(
                    "INSERT INTO users (id, sub, email, first_name, last_name, is_service_account) "
                    "VALUES ('sa-row', 'sa-row-sub', '', 'CI', '', TRUE) RETURNING id"
                )
            )
        ).scalar_one()
        editor = _bearer_request(_user(is_service_account=True), _account(platform_role=PlatformRole.EDITOR))
        owner = _bearer_request(_user(is_service_account=True), _account(platform_role=PlatformRole.OWNER))
        await ensure_owner_for_service_account_members(editor, pg_session, [test_user_db.id])
        await ensure_owner_for_service_account_members(owner, pg_session, [test_user_db.id, sa_row])
        with pytest.raises(HTTPException) as exc:
            await ensure_owner_for_service_account_members(editor, pg_session, [test_user_db.id, sa_row])
        assert exc.value.status_code == 403

    def test_the_group_side_member_routes_are_wired(self):
        import inspect

        from console_backend.routers import group_router

        for handler in (group_router.add_members, group_router.update_member_role, group_router.remove_members):
            assert "ensure_owner_for_service_account_members" in inspect.getsource(handler), handler.__name__


def _sa_claims(client_id: str = "sa-x", **o) -> dict:
    return {
        "sub": "sa-sub",
        "azp": client_id,
        "preferred_username": f"service-account-{client_id}",
        "aud": [config.oidc.client_id],
    } | o


class TestNoCrossover:
    """A managed service account never gains a platform service's powers, and a platform
    service never passes as a managed service account."""

    def test_an_accounts_token_is_no_platform_client(self):
        assert own_client_credentials_client(_sa_claims()) is None
        assert managed_service_account_client(_sa_claims()) == "sa-x"

    def test_a_platform_services_token_is_no_service_account(self, monkeypatch):
        monkeypatch.setattr(config.orchestrator, "client_id", "orchestrator")
        claims = _sa_claims("orchestrator")
        assert own_client_credentials_client(claims) == "orchestrator"
        assert managed_service_account_client(claims) is None

    def test_an_account_named_like_the_orchestrator_is_not_the_orchestrator(self, monkeypatch):
        """Even if the orchestrator were configured with an sa- id, an account's token stays
        out of its gate."""
        monkeypatch.setattr(config.orchestrator, "client_id", "sa-x")
        assert own_client_credentials_client(_sa_claims("sa-x")) is None

    def test_an_accounts_token_needs_the_console_audience(self):
        assert managed_service_account_client(_sa_claims(aud=["agent-runner"])) is None

    def test_a_broker_client_may_not_use_the_service_account_prefix(self):
        with pytest.raises(ValueError):
            BrokerClientCreate(client_id="sa-x", name="x", redirect_uris=["https://x.example/cb"])

    @pytest.mark.asyncio
    async def test_the_broker_gate_refuses_an_accounts_token(self, monkeypatch):
        import console_backend.routers.broker_router as br

        monkeypatch.setattr(br, "get_token_claims_from_request", AsyncMock(return_value=_sa_claims()))
        monkeypatch.setattr(br, "_get_broker_service", lambda request: MagicMock(resolve_client=AsyncMock()))
        with pytest.raises(HTTPException) as exc:
            await br.require_broker_client(MagicMock(), MagicMock())
        assert exc.value.status_code == 403

    @pytest.mark.asyncio
    async def test_an_account_cannot_take_a_platform_clients_id(self, svc, pg_session, test_admin_user_db, monkeypatch):
        monkeypatch.setattr(config.voice_agent, "client_id", "sa-voice")
        with pytest.raises(HTTPException) as exc:
            await svc.create(pg_session, test_admin_user_db, ServiceAccountCreate(slug="voice", name="x"))
        assert exc.value.status_code == 409
        svc.keycloak.create_service_client.assert_not_awaited()


class TestSessionOrServiceAccount:
    """Deleting and sharing an agent: what an owner grant opens. A session or a service
    account's own token reaches them; any other client's token for a person does not."""

    def test_a_session_and_an_account_pass_another_bearer_does_not(self):
        from console_backend.dependencies import require_session_or_service_account

        person = _user(id="p-1")
        assert require_session_or_service_account(_session_request(person)) is person
        row = _user(id="sa-row", is_service_account=True)
        assert require_session_or_service_account(_bearer_request(row, _account())) is row
        with pytest.raises(HTTPException) as exc:
            require_session_or_service_account(_bearer_request(person))  # e.g. the orchestrator's token
        assert exc.value.status_code == 401
