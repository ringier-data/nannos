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
)
from console_backend.models.broker import BrokerClientCreate
from console_backend.models.service_account import (
    GrantRole,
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
    async def test_an_accounts_grant_reaches_its_user_row_only_while_enabled(
        self, svc, pg_session, test_admin_user_db, test_user_db
    ):
        out = await svc.create(pg_session, test_admin_user_db, ServiceAccountCreate(slug="bot", name="Bot"))
        pk = out.service_account.id
        await svc.accounts.touch(pg_session, pk, test_user_db.id)  # its user row, linked on first call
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
        is_administrator=False,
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
    request.state.bearer_azp = account.client_id if account else "agent-console"
    request.headers = {"X-Admin-Mode": "true"} if admin_mode else {}
    return request


class TestAdminByBearer:
    @pytest.mark.parametrize("admin_mode", [False, True])
    def test_a_service_account_reaches_admin_routes_only_when_marked_administrator(self, admin_mode):
        """The admin-mode header changes nothing for a service account, either way."""
        sa_user = _user(is_service_account=True)
        with pytest.raises(HTTPException) as exc:
            require_admin(_bearer_request(sa_user, _account(), admin_mode=admin_mode))
        assert exc.value.status_code == 403
        assert (
            require_admin(_bearer_request(sa_user, _account(is_administrator=True), admin_mode=admin_mode)) is sa_user
        )

    @pytest.mark.parametrize("admin_mode", [False, True])
    def test_a_persons_bearer_token_never_reaches_admin_routes(self, admin_mode):
        """A platform administrator's Bearer token (possibly broker-minted, held by a client)
        has no session: 401, with or without the admin-mode header."""
        admin = _user(is_administrator=True, role=UserRole.ADMIN)
        with pytest.raises(HTTPException) as exc:
            require_admin(_bearer_request(None, admin_mode=admin_mode))
        assert exc.value.status_code == 401
        request = _bearer_request(None, admin_mode=admin_mode)
        request.state.bearer_user = admin  # even if something resolved the person
        with pytest.raises(HTTPException) as exc:
            require_admin(request)
        assert exc.value.status_code == 401

    def test_a_disabled_user_row_of_an_administrator_account_is_403(self):
        sa_user = _user(is_service_account=True, status=UserStatus.SUSPENDED)
        with pytest.raises(HTTPException) as exc:
            require_admin(_bearer_request(sa_user, _account(is_administrator=True)))
        assert exc.value.status_code == 403

    @pytest.mark.asyncio
    async def test_an_administrator_account_passes_require_admin_or_orchestrator(self, monkeypatch):
        import console_backend.dependencies as deps

        sa_user = _user(is_service_account=True)
        monkeypatch.setattr(deps, "get_token_claims_from_request", AsyncMock(return_value=_sa_claims()))
        request = _bearer_request(sa_user, _account(is_administrator=True))
        assert await require_admin_or_orchestrator(request, MagicMock()) is sa_user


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
