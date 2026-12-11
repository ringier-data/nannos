"""BearerPrincipalMiddleware: a managed service account acts only as itself (ADR-0019)."""

from __future__ import annotations

import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import jwt
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from ringier_a2a_sdk.auth import JWTValidationError

import console_backend.middleware.bearer_principal_middleware as mw
from console_backend.config import config
from console_backend.models.service_account import PlatformRole, ServiceAccount
from console_backend.models.user import User, UserRole, UserStatus

NOW = datetime.now(timezone.utc)


def _account(**o) -> ServiceAccount:
    f = dict(
        id=3,
        client_id="sa-ci",
        name="CI",
        owner_id="u-1",
        platform_role=PlatformRole.NONE,
        enabled=True,
        created_by="u-1",
        created_at=NOW,
        updated_at=NOW,
    )
    return ServiceAccount(**(f | o))


def _user(**o) -> User:
    f = dict(
        id="sa-user",
        sub="sa-sub",
        email="",
        first_name="CI",
        last_name="",
        is_administrator=False,
        role=UserRole.MEMBER,
        status=UserStatus.ACTIVE,
        created_at=NOW,
        updated_at=NOW,
        is_service_account=True,
    )
    return User(**(f | o))


def _token(claims: dict) -> str:
    """A JWT-shaped token: the middleware peeks at it unverified; validation is mocked."""
    return jwt.encode(claims, "test-only-key-of-sufficient-length-32b", algorithm="HS256")


def _app(monkeypatch, claims: dict | None, account: ServiceAccount | None, user: User | None = None):
    validate = AsyncMock(side_effect=JWTValidationError("bad") if claims is None else None, return_value=claims)
    monkeypatch.setattr(mw, "validate_console_bearer", validate)

    @asynccontextmanager
    async def session():
        db = MagicMock()
        db.commit = AsyncMock()
        yield db

    monkeypatch.setattr(mw, "get_async_session_factory", lambda: session)

    app = FastAPI()
    app.state.validate = validate
    app.state.service_account_repository = MagicMock(
        get_by_client_id=AsyncMock(return_value=account), touch=AsyncMock(), link_user=AsyncMock()
    )
    app.state.user_service = MagicMock(
        upsert_user=AsyncMock(return_value=user or _user()), get_user_by_sub=AsyncMock(return_value=user)
    )
    app.state.audit_service = MagicMock(log_action=AsyncMock())
    app.add_middleware(mw.BearerPrincipalMiddleware)

    @app.api_route("/{path:path}", methods=["GET", "POST", "DELETE"])
    async def echo(request: Request, path: str):
        bu = request.state.bearer_user
        sa = request.state.service_account
        return {"bearer_user": bu.id if bu else None, "service_account": sa.client_id if sa else None}

    return app


def _sa_claims(**o) -> dict:
    """A managed account's own client-credentials token for this backend: no sid, the
    account's own service-account username, the console in aud."""
    return {
        "sub": "sa-sub",
        "azp": "sa-ci",
        "preferred_username": "service-account-sa-ci",
        "aud": [config.oidc.client_id],
    } | o


def _auth(claims: dict) -> dict:
    return {"Authorization": f"Bearer {_token(claims)}"}


def test_an_enabled_account_is_resolved_and_its_write_is_audited(monkeypatch):
    app = _app(monkeypatch, _sa_claims(), _account())
    with TestClient(app) as c:
        r = c.post("/api/v1/sub-agents/7", headers=_auth(_sa_claims()))
    assert r.json() == {"bearer_user": "sa-user", "service_account": "sa-ci"}
    repository = app.state.service_account_repository
    assert repository.touch.await_args.args[1:] == (3,)
    assert repository.link_user.await_args.args[1] == 3
    assert repository.link_user.await_args.args[2].id == "sa-user"
    call = app.state.audit_service.log_action.await_args.kwargs
    assert call["entity_id"] == "POST /api/v1/sub-agents/7" and call["changes"]["status"] == 200


def test_a_known_account_user_row_is_not_upserted_again(monkeypatch):
    app = _app(monkeypatch, _sa_claims(), _account(), user=_user())
    with TestClient(app) as c:
        c.get("/api/v1/sub-agents", headers=_auth(_sa_claims()))
    app.state.user_service.upsert_user.assert_not_awaited()


def test_a_read_is_not_audited(monkeypatch):
    app = _app(monkeypatch, _sa_claims(), _account())
    with TestClient(app) as c:
        c.get("/api/v1/sub-agents", headers=_auth(_sa_claims()))
    app.state.audit_service.log_action.assert_not_awaited()


@pytest.mark.parametrize("account", [None, _account(enabled=False)])
def test_a_disabled_or_unknown_account_is_refused_everywhere(monkeypatch, account):
    app = _app(monkeypatch, _sa_claims(), account)
    with TestClient(app) as c:
        r = c.get("/api/v1/sub-agents", headers=_auth(_sa_claims()))
    assert r.status_code == 401


@pytest.mark.parametrize(
    "claims",
    [
        pytest.param(_sa_claims(aud=["agent-runner"]), id="another-audience"),
        pytest.param(_sa_claims(sid="s-1"), id="a-user-session-token"),
        pytest.param(_sa_claims(preferred_username="someone"), id="not-the-accounts-own"),
    ],
)
@pytest.mark.parametrize("mode", ["enforce", "report"])
def test_a_token_naming_an_account_that_is_not_its_own_console_token_is_refused(monkeypatch, claims, mode):
    """Report mode admits foreign audiences elsewhere; never for a service account."""
    monkeypatch.setattr(config.oidc, "bearer_audience_mode", mode)
    app = _app(monkeypatch, claims, _account())
    with TestClient(app) as c:
        r = c.get("/api/v1/admin/service-accounts", headers=_auth(claims))
    assert r.status_code == 401
    app.state.service_account_repository.get_by_client_id.assert_not_awaited()


@pytest.mark.parametrize(
    "claims",
    [
        pytest.param(
            {"sub": "orch", "azp": "orchestrator", "preferred_username": "service-account-orchestrator"},
            id="platform-service",
        ),
        pytest.param({"sub": "p-sub", "azp": "nannos-cli", "sid": "s", "aud": ["agent-console"]}, id="person"),
    ],
)
@pytest.mark.parametrize("path", ["/api/v1/sub-agents", "/api/v1/admin/service-accounts"])
def test_other_tokens_pass_untouched_and_unvalidated(monkeypatch, claims, path):
    app = _app(monkeypatch, claims, None)
    with TestClient(app) as c:
        r = c.get(path, headers=_auth(claims))
    assert r.json() == {"bearer_user": None, "service_account": None}
    app.state.validate.assert_not_awaited()
    app.state.service_account_repository.get_by_client_id.assert_not_awaited()


def test_an_invalid_token_is_left_to_the_route(monkeypatch):
    app = _app(monkeypatch, None, None)
    with TestClient(app) as c:
        r = c.get("/api/v1/admin/x", headers=_auth(_sa_claims()))
    assert r.json() == {"bearer_user": None, "service_account": None}


def test_a_malformed_token_is_left_to_the_route(monkeypatch):
    app = _app(monkeypatch, _sa_claims(), _account())
    with TestClient(app) as c:
        r = c.get("/api/v1/admin/x", headers={"Authorization": "Bearer not-a-jwt"})
    assert r.json() == {"bearer_user": None, "service_account": None}
    app.state.validate.assert_not_awaited()


# -- a platform administrator from the CLI (ADR-0019 point 5) ------------------------------------

CLI = "nannos-cli"


def _person(**o) -> User:
    return _user(**({"id": "p-1", "sub": "p-sub", "is_service_account": False, "first_name": "P"} | o))


def _cli_claims(**o) -> dict:
    """A person's token from the CLI, signed in with ``nannos auth login --admin``."""
    return {
        "sub": "p-sub",
        "azp": CLI,
        "sid": "s-1",
        "auth_time": int(time.time()) - 60,  # signed in with --admin a minute ago
        "typ": "Bearer",
        "scope": "openid profile email console:admin",
        "preferred_username": "person@example.com",
        "aud": ["agent-console"],  # _cli_app sets OIDC_CLIENT_ID to this
    } | o


def _cli_app(monkeypatch, claims: dict, user: User | None, mode: str = "enforce"):
    """The middleware with the real ``validate_console_bearer`` (only the signature check is
    stubbed), so report mode behaves as in production."""
    import console_backend.utils.jwt_validators as jv
    from console_backend.dependencies import is_admin_mode, require_admin, require_identity_admin

    monkeypatch.setattr(config.oidc, "client_id", "agent-console")
    monkeypatch.setattr(config.oidc, "cli_client_id", CLI)
    monkeypatch.setattr(config.oidc, "bearer_audience_mode", mode)
    validator = MagicMock(validate=AsyncMock(return_value=claims))
    monkeypatch.setattr(jv, "get_jwt_validator", lambda **_: validator)

    @asynccontextmanager
    async def session():
        db = MagicMock()
        db.commit = AsyncMock()
        yield db

    monkeypatch.setattr(mw, "get_async_session_factory", lambda: session)

    app = FastAPI()
    app.state.service_account_repository = MagicMock(get_by_client_id=AsyncMock(), touch=AsyncMock(), link_user=AsyncMock())
    app.state.user_service = MagicMock(get_user_by_sub=AsyncMock(return_value=user), upsert_user=AsyncMock())
    app.state.audit_service = MagicMock(log_action=AsyncMock())
    app.add_middleware(mw.BearerPrincipalMiddleware)

    from fastapi import Depends

    @app.api_route("/api/v1/admin/users", methods=["GET", "POST"])
    async def admin_route(request: Request, admin: User = Depends(require_admin)):
        return {"admin": admin.id, "admin_mode": is_admin_mode(request, admin)}

    @app.post("/api/v1/admin/service-accounts")
    async def identity_route(admin: User = Depends(require_identity_admin)):
        return {"admin": admin.id}

    @app.get("/api/v1/sub-agents")
    async def plain_route(request: Request):
        return {"cli_admin_user": getattr(request.state.cli_admin_user, "id", None)}

    return app


def _headers(claims: dict, admin_mode: bool) -> dict:
    return _auth(claims) | ({"X-Admin-Mode": "true"} if admin_mode else {})


ADMIN = _person(is_administrator=True, role=UserRole.ADMIN)


@pytest.mark.parametrize("admin_mode", [False, True])
@pytest.mark.parametrize("mode", ["enforce", "report"])
def test_a_cli_admin_token_of_an_administrator_acts_as_owner_and_is_audited(monkeypatch, mode, admin_mode):
    """The scope is the CLI's admin mode: the header neither helps nor widens anything."""
    app = _cli_app(monkeypatch, _cli_claims(), ADMIN, mode)
    with TestClient(app) as c:
        read = c.get("/api/v1/admin/users", headers=_headers(_cli_claims(), admin_mode))
        identity = c.post("/api/v1/admin/service-accounts", headers=_headers(_cli_claims(), admin_mode))
    assert read.status_code == 200 and read.json() == {"admin": "p-1", "admin_mode": False}
    assert identity.status_code == 200 and identity.json() == {"admin": "p-1"}  # owner: identities too

    calls = [call.kwargs for call in app.state.audit_service.log_action.await_args_list]
    assert [(c["entity_id"], c["action"].value) for c in calls] == [
        ("GET /api/v1/admin/users", "read"),
        ("POST /api/v1/admin/service-accounts", "create"),
    ]
    for call in calls:
        assert call["actor"] is ADMIN
        assert call["changes"] == {"status": 200, "channel": "cli", "client": CLI}


def test_a_cli_admin_token_on_a_plain_route_is_not_an_admin_call(monkeypatch):
    app = _cli_app(monkeypatch, _cli_claims(), ADMIN)
    with TestClient(app) as c:
        r = c.get("/api/v1/sub-agents", headers=_auth(_cli_claims()))
    assert r.json() == {"cli_admin_user": "p-1"}
    app.state.audit_service.log_action.assert_not_awaited()


@pytest.mark.parametrize(
    ("method", "path"), [("GET", "/api/v1/admin/users"), ("POST", "/api/v1/admin/service-accounts")]
)
@pytest.mark.parametrize("admin_mode", [False, True])
@pytest.mark.parametrize("mode", ["enforce", "report"])
def test_a_plain_cli_login_on_an_admin_route_is_told_how_to_elevate(monkeypatch, mode, admin_mode, method, path):
    """Signed in, just not elevated: 403 with the command, not the session check's 401, in
    either audience mode, with or without X-Admin-Mode, on an admin and an owner-only route."""
    claims = _cli_claims(scope="openid profile email")
    app = _cli_app(monkeypatch, claims, ADMIN, mode)
    with TestClient(app) as c:
        r = c.request(method, path, headers=_headers(claims, admin_mode))
    assert r.status_code == 403
    assert "nannos auth login --admin" in r.json()["detail"]
    app.state.audit_service.log_action.assert_not_awaited()


REFUSED_TOKENS = [
    pytest.param(_cli_claims(azp="agent-console"), id="broker-minted-console-azp"),
    pytest.param(_cli_claims(azp="cockpit-backend"), id="another-client"),
    pytest.param(
        _cli_claims(sid=None, preferred_username=f"service-account-{CLI}"), id="client-credentials-with-scope"
    ),
    pytest.param(_cli_claims(preferred_username="service-account-x"), id="a-service-accounts-token"),
    pytest.param(_cli_claims(aud=["cockpit-backend"]), id="another-audience"),
    pytest.param(_cli_claims(typ="ID"), id="an-id-token"),
]


@pytest.mark.parametrize("claims", REFUSED_TOKENS)
@pytest.mark.parametrize("admin_mode", [False, True])
@pytest.mark.parametrize("mode", ["enforce", "report"])
def test_any_other_persons_token_stays_refused_on_admin_routes(monkeypatch, claims, mode, admin_mode):
    """The scope counts only from the CLI client, on a person's token for this backend; the
    person being an administrator changes nothing, and neither does the header."""
    claims = {k: v for k, v in claims.items() if v is not None}
    app = _cli_app(monkeypatch, claims, ADMIN, mode)
    with TestClient(app) as c:
        read = c.get("/api/v1/admin/users", headers=_headers(claims, admin_mode))
        identity = c.post("/api/v1/admin/service-accounts", headers=_headers(claims, admin_mode))
    assert read.status_code == 401 and identity.status_code == 401
    app.state.audit_service.log_action.assert_not_awaited()


@pytest.mark.parametrize(
    "user",
    [
        pytest.param(_person(), id="not-an-administrator"),
        pytest.param(_person(is_administrator=True, status=UserStatus.SUSPENDED), id="suspended-administrator"),
        pytest.param(_person(is_administrator=True, is_service_account=True), id="a-machine-row"),
    ],
)
@pytest.mark.parametrize("admin_mode", [False, True])
@pytest.mark.parametrize("mode", ["enforce", "report"])
def test_the_scope_without_a_platform_administrator_is_403(monkeypatch, user, mode, admin_mode):
    app = _cli_app(monkeypatch, _cli_claims(), user, mode)
    with TestClient(app) as c:
        r = c.get("/api/v1/admin/users", headers=_headers(_cli_claims(), admin_mode))
    assert r.status_code == 403
    app.state.audit_service.log_action.assert_not_awaited()


def test_admin_is_read_per_request_so_a_demoted_administrator_is_refused_at_once(monkeypatch):
    """The same, still valid token stops working once the person is no longer an administrator."""
    app = _cli_app(monkeypatch, _cli_claims(), ADMIN)
    with TestClient(app) as c:
        assert c.get("/api/v1/admin/users", headers=_auth(_cli_claims())).status_code == 200
        app.state.user_service.get_user_by_sub.return_value = _person(is_administrator=False)
        assert c.get("/api/v1/admin/users", headers=_auth(_cli_claims())).status_code == 403


def test_a_person_unknown_to_the_console_is_not_onboarded_here(monkeypatch):
    app = _cli_app(monkeypatch, _cli_claims(), None)
    with TestClient(app) as c:
        r = c.get("/api/v1/admin/users", headers=_auth(_cli_claims()))
    assert r.status_code == 401
    app.state.user_service.upsert_user.assert_not_awaited()


def test_the_cli_client_id_is_configurable(monkeypatch):
    claims = _cli_claims(azp="acme-cli")
    app = _cli_app(monkeypatch, claims, ADMIN)
    monkeypatch.setattr(config.oidc, "cli_client_id", "acme-cli")
    with TestClient(app) as c:
        assert c.get("/api/v1/admin/users", headers=_auth(claims)).status_code == 200
        assert c.get("/api/v1/admin/users", headers=_auth(_cli_claims())).status_code == 401


# -- the elevation lasts OIDC_CLI_ADMIN_MAX_AGE_SECONDS from sign-in (ADR-0019) -----------------


@pytest.mark.parametrize("age", [0, 60, 899])
def test_a_fresh_admin_sign_in_is_accepted(monkeypatch, age):
    claims = _cli_claims(auth_time=int(time.time()) - age)
    app = _cli_app(monkeypatch, claims, ADMIN)
    with TestClient(app) as c:
        assert c.get("/api/v1/admin/users", headers=_auth(claims)).status_code == 200


@pytest.mark.parametrize(
    "claims",
    [
        pytest.param(_cli_claims(auth_time=int(time.time()) - 901), id="older-than-15-minutes"),
        pytest.param({k: v for k, v in _cli_claims().items() if k != "auth_time"}, id="no-auth-time"),
        pytest.param(_cli_claims(auth_time="yesterday"), id="not-a-timestamp"),
    ],
)
def test_a_stale_or_undated_admin_sign_in_is_401_with_a_way_out(monkeypatch, claims):
    """The token itself may still be valid; the elevation is not."""
    app = _cli_app(monkeypatch, claims, ADMIN)
    with TestClient(app) as c:
        r = c.post("/api/v1/admin/service-accounts", headers=_auth(claims))
    assert r.status_code == 401
    assert r.headers["WWW-Authenticate"] == "Bearer"
    assert "nannos auth login --admin" in r.json()["detail"] and "15 minutes" in r.json()["detail"]
    app.state.audit_service.log_action.assert_not_awaited()


def test_the_configured_max_age_is_respected(monkeypatch):
    claims = _cli_claims(auth_time=int(time.time()) - 120)
    app = _cli_app(monkeypatch, claims, ADMIN)
    with TestClient(app) as c:
        monkeypatch.setattr(config.oidc, "cli_admin_max_age_seconds", 300)
        assert c.get("/api/v1/admin/users", headers=_auth(claims)).status_code == 200
        monkeypatch.setattr(config.oidc, "cli_admin_max_age_seconds", 90)
        r = c.get("/api/v1/admin/users", headers=_auth(claims))
    assert r.status_code == 401 and "90 seconds" in r.json()["detail"]


def test_a_stale_admin_sign_in_still_works_on_plain_routes(monkeypatch):
    claims = _cli_claims(auth_time=int(time.time()) - 86400)
    app = _cli_app(monkeypatch, claims, ADMIN)
    with TestClient(app) as c:
        r = c.get("/api/v1/sub-agents", headers=_auth(claims))
    assert r.status_code == 200


# -- a person's CLI login acting by a resource grant (ADR-0019, MCP servers) ----------------------


def _grant_app(monkeypatch, claims: dict, user: User | None, held):
    """``_cli_app`` with a route on one MCP server that a ``viewer`` grant opens."""
    import console_backend.dependencies as deps
    from console_backend.db.session import get_db_session
    from console_backend.models.service_account import GrantRole

    app = _cli_app(monkeypatch, claims, user)
    monkeypatch.setattr(deps, "granted_role_for_user", AsyncMock(return_value=held))

    from fastapi import Depends

    @app.get("/api/v1/admin/mcp-servers/{name}")
    async def server_route(caller=Depends(deps.require_mcp_server_role(GrantRole.VIEWER))):
        return {"user": caller.user.id, "role": caller.role.value}

    async def db():
        yield MagicMock()

    app.dependency_overrides[get_db_session] = db
    return app


def test_a_plain_cli_login_admitted_by_a_grant_is_audited_on_the_cli_channel(monkeypatch):
    from console_backend.models.service_account import GrantRole

    claims = _cli_claims(scope="openid profile email")
    person = _person()
    app = _grant_app(monkeypatch, claims, person, GrantRole.VIEWER)
    with TestClient(app) as c:
        r = c.get("/api/v1/admin/mcp-servers/crm", headers=_auth(claims))
    assert r.status_code == 200 and r.json() == {"user": "p-1", "role": "viewer"}
    (call,) = app.state.audit_service.log_action.await_args_list
    assert call.kwargs["actor"] is person
    assert call.kwargs["entity_id"] == "GET /api/v1/admin/mcp-servers/crm"
    assert call.kwargs["changes"] == {"status": 200, "channel": "cli", "client": CLI}


def test_a_plain_cli_login_without_a_grant_is_refused_and_not_audited(monkeypatch):
    claims = _cli_claims(scope="openid profile email")
    app = _grant_app(monkeypatch, claims, _person(), None)
    with TestClient(app) as c:
        r = c.get("/api/v1/admin/mcp-servers/crm", headers=_auth(claims))
    assert r.status_code == 403
    assert "nannos auth login --admin" in r.json()["detail"]  # an administrator learns how to elevate
    app.state.audit_service.log_action.assert_not_awaited()


@pytest.mark.parametrize("claims", REFUSED_TOKENS)
def test_a_grant_never_reaches_a_token_another_client_holds(monkeypatch, claims):
    from console_backend.models.service_account import GrantRole

    claims = {k: v for k, v in claims.items() if v is not None} | {"scope": "openid"}
    app = _grant_app(monkeypatch, claims, _person(), GrantRole.OWNER)
    with TestClient(app) as c:
        r = c.get("/api/v1/admin/mcp-servers/crm", headers=_auth(claims))
    # 401, or 403 where the token names the CLI client and is told how to elevate.
    assert r.status_code in (401, 403)
    app.state.audit_service.log_action.assert_not_awaited()
