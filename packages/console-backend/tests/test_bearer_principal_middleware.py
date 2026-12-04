"""BearerPrincipalMiddleware: a managed service account acts only as itself (ADR-0019)."""

from __future__ import annotations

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
from console_backend.models.service_account import ServiceAccount
from console_backend.models.user import User, UserRole, UserStatus

NOW = datetime.now(timezone.utc)


def _account(**o) -> ServiceAccount:
    f = dict(
        id=3,
        client_id="sa-ci",
        name="CI",
        owner_id="u-1",
        is_administrator=False,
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
        get_by_client_id=AsyncMock(return_value=account), touch=AsyncMock()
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
    touch = app.state.service_account_repository.touch
    assert touch.await_args.args[1:] == (3, "sa-user")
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
