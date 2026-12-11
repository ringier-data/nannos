"""The front-door token trade, ``POST /api/v1/tool-gateway/front-door/token`` (ADR-0018
Amendment 10).

The route runs in a small app against the test database (users, audit records). The identity
provider is a mocked JWKS: an RSA key the test signs both tokens with (the tool-gateway's own
client-credentials token and the outside app's front-door token). The vault is a fake.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qs

import httpx
import jwt
import pytest
import pytest_asyncio
import respx
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from jwt import PyJWKSet
from jwt.algorithms import RSAAlgorithm
from pydantic import SecretStr
from ringier_a2a_sdk.auth import InvalidAudienceError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

import console_backend.utils.jwt_validators as jwt_validators
from console_backend.config import OidcConfig, ToolGatewayConfig, config
from console_backend.db.session import get_db_session
from console_backend.routers.tool_gateway_router import router as tool_gateway_router
from console_backend.services.audit_service import AuditService
from console_backend.services.front_door_token_service import FrontDoorTokenService
from console_backend.services.scheduler_token_service import (
    NoOfflineTokenError,
    OfflineTokenExpiredError,
    SchedulerTokenService,
)
from console_backend.services.user_service import UserService

ISSUER = "https://idp.example.test/realms/nannos"
CONSOLE = "https://console.example.test"
FRONT_DOOR = "https://mcp.example.test/mcp"
CONSOLE_CLIENT = "agent-console"
GATEWAY_CLIENT = "tool-gateway"
CHATGPT = "https://chatgpt.com/oauth/client.json"
ROUTE = "/api/v1/tool-gateway/front-door/token"

_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_JWK = {**json.loads(RSAAlgorithm.to_jwk(_KEY.public_key())), "kid": "test-key", "use": "sig", "alg": "RS256"}


class _JwkClient:
    def __init__(self) -> None:
        self._set = PyJWKSet.from_dict({"keys": [_JWK]})

    def get_signing_key_from_jwt(self, token: str):
        return self._set[jwt.get_unverified_header(token)["kid"]]


class _Fetcher:
    async def get_jwk_client(self) -> _JwkClient:
        return _JwkClient()


async def _client_name(client_id: str) -> str | None:
    """The metadata documents' names, without the network."""
    return {CHATGPT: "ChatGPT"}.get(client_id)


def _sign(claims: dict[str, Any], key: Any = _KEY) -> str:
    now = int(time.time())
    return jwt.encode(
        {"iss": ISSUER, "iat": now, "exp": now + 300, "typ": "Bearer", **claims},
        key,
        algorithm="RS256",
        headers={"kid": "test-key"},
    )


def _caller_token(client: str = GATEWAY_CLIENT, **extra: Any) -> str:
    """A client's own client-credentials token for this backend (no ``sid``)."""
    return _sign(
        {
            "sub": f"svc-{client}",
            "azp": client,
            "aud": [CONSOLE_CLIENT],
            "preferred_username": f"service-account-{client}",
            **extra,
        }
    )


def _person_caller_token() -> str:
    """A person's token issued to the gateway's client: never a caller."""
    return _sign({"sub": "fd-sub-a", "azp": GATEWAY_CLIENT, "aud": [CONSOLE_CLIENT], "sid": "s"})


def _front_door_token(sub: str = "fd-sub-a", **extra: Any) -> str:
    return _sign({"sub": sub, "azp": CHATGPT, "aud": FRONT_DOOR, "sid": "s", **extra})


@pytest.fixture(autouse=True)
def tool_gateway_config(monkeypatch):
    monkeypatch.setattr(config, "frontend_url", CONSOLE)
    monkeypatch.setattr(
        config, "oidc", OidcConfig(client_id=CONSOLE_CLIENT, client_secret=SecretStr("x"), issuer=ISSUER)
    )
    monkeypatch.setattr(config.oidc, "bearer_audience_mode", "enforce")
    monkeypatch.setattr(
        config,
        "tool_gateway",
        ToolGatewayConfig(
            front_door_audience_override=FRONT_DOOR,
            front_door_token_callers=[GATEWAY_CLIENT],
            audience="tool-gateway",
            scope="nannos-tool-gateway",
        ),
    )
    jwt_validators.clear_jwt_validator_cache()
    jwt_validators._jwks_fetchers[ISSUER] = _Fetcher()  # type: ignore[assignment]
    yield
    jwt_validators.clear_jwt_validator_cache()


class FakeVault:
    """The vaulted offline token, minted into a token for an audience."""

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.minted: list[tuple[str, Any, str | None]] = []
        self.expired: list[str] = []

    async def get_exchanged_token_response(self, db, user_id: str, audience, scope: str | None = None) -> dict:
        if self.error is not None:
            raise self.error
        self.minted.append((user_id, audience, scope))
        return {"access_token": f"tg-token-for-{user_id}", "expires_in": 300}

    async def mark_expired(self, db, user_id, stored_at) -> None:
        self.expired.append(user_id)


async def _add_user(db: AsyncSession, suffix: str, status: str = "active") -> None:
    await db.execute(
        text(
            "INSERT INTO users (id, sub, email, first_name, last_name, is_administrator, role, status) "
            "VALUES (:id, :sub, :email, 'F', 'D', false, 'member', :status)"
        ),
        {"id": f"fd-user-{suffix}", "sub": f"fd-sub-{suffix}", "email": f"fd-{suffix}@example.test", "status": status},
    )
    await db.commit()


class Harness:
    def __init__(self, db: AsyncSession, vault: Any) -> None:
        self.db = db
        self.vault = vault
        app = FastAPI()
        app.include_router(tool_gateway_router)
        app.state.front_door_token_service = FrontDoorTokenService(
            user_service=UserService(),
            token_service=vault,
            audit_service=AuditService(),
            client_name=_client_name,
        )

        async def same_session():
            yield db

        app.dependency_overrides[get_db_session] = same_session
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://console")

    async def trade(self, front_door_token: str | None, caller: str | None = None) -> httpx.Response:
        headers = {"Authorization": f"Bearer {caller}"} if caller else {}
        body = {"token": front_door_token} if front_door_token is not None else {}
        return await self.client.post(ROUTE, json=body, headers=headers)

    async def audit_rows(self) -> list[dict]:
        rows = await self.db.execute(
            text(
                "SELECT actor_sub, entity_type, entity_id, action, changes FROM audit_logs "
                "WHERE entity_type = 'front_door_client' ORDER BY id"
            )
        )
        return [dict(r) for r in rows.mappings()]


@pytest_asyncio.fixture
async def harness(pg_session):
    await _add_user(pg_session, "a")
    h = Harness(pg_session, FakeVault())
    yield h
    await h.client.aclose()


def _error(response: httpx.Response) -> tuple[int, str]:
    body = response.json()
    assert set(body) == {"code", "message"}, body
    assert response.headers["cache-control"] == "no-store"
    return response.status_code, body["code"]


# ------------------------------------------------------------------------------ minting


@pytest.mark.asyncio
async def test_a_valid_trade_mints_the_users_gateway_token_and_audits_it(harness):
    response = await harness.trade(_front_door_token(), _caller_token())

    assert response.status_code == 200, response.text
    assert response.json() == {"access_token": "tg-token-for-fd-user-a", "expires_in": 300, "user_id": "fd-user-a"}
    assert response.headers["cache-control"] == "no-store"
    assert harness.vault.minted == [("fd-user-a", "tool-gateway", "nannos-tool-gateway")]

    rows = await harness.audit_rows()
    assert len(rows) == 1
    row = rows[0]
    assert (row["actor_sub"], row["entity_id"], row["action"]) == ("fd-sub-a", CHATGPT, "token_issue")
    changes = row["changes"] if isinstance(row["changes"], dict) else json.loads(row["changes"])
    assert changes == {"oauth_client": CHATGPT, "audience": "tool-gateway", "client_name": "ChatGPT"}
    recorded = json.dumps(row, default=str)
    assert "tg-token" not in recorded and "@example.test" not in recorded


@pytest.mark.asyncio
async def test_the_exchange_names_the_gateway_audience_and_its_optional_scope(pg_session, monkeypatch):
    """The real vault's exchange: audience ``tool-gateway`` AND ``scope=nannos-tool-gateway``
    (agent-console's optional client scope, so none of its other tokens change)."""
    await _add_user(pg_session, "a")
    vault = SchedulerTokenService(oidc_issuer=ISSUER, oidc_client_id=CONSOLE_CLIENT, oidc_client_secret="secret")

    async def refreshed(db, user_id):
        return "users-fresh-access-token"

    monkeypatch.setattr(vault, "_refresh_access_token", refreshed)
    h = Harness(pg_session, vault)
    token_url = f"{ISSUER}/protocol/openid-connect/token"
    with respx.mock(assert_all_called=True) as router:
        exchange = router.post(token_url).mock(
            return_value=httpx.Response(200, json={"access_token": "minted", "expires_in": 120})
        )
        response = await h.trade(_front_door_token(), _caller_token())
    await h.client.aclose()

    assert response.status_code == 200, response.text
    assert response.json()["access_token"] == "minted"
    form = parse_qs(exchange.calls[0].request.content.decode())
    assert form["grant_type"] == ["urn:ietf:params:oauth:grant-type:token-exchange"]
    assert form["subject_token"] == ["users-fresh-access-token"]
    assert form["audience"] == ["tool-gateway"]
    assert form["scope"] == ["nannos-tool-gateway"]


# ------------------------------------------------------------------------------ the caller


@pytest.mark.asyncio
async def test_no_caller_token_is_401(harness):
    assert _error(await harness.trade(_front_door_token())) == (401, "caller_unauthenticated")


@pytest.mark.asyncio
async def test_another_clients_own_token_is_refused(harness):
    response = await harness.trade(_front_door_token(), _caller_token(client="orchestrator"))
    assert _error(response) == (403, "caller_forbidden")
    assert harness.vault.minted == []


@pytest.mark.asyncio
async def test_a_persons_token_is_never_a_caller(harness):
    response = await harness.trade(_front_door_token(), _person_caller_token())
    assert _error(response) == (403, "caller_forbidden")
    assert harness.vault.minted == []


@pytest.mark.asyncio
async def test_the_callers_own_token_for_another_audience_is_refused(harness):
    response = await harness.trade(_front_door_token(), _caller_token(aud=["tool-gateway"]))
    assert response.status_code in (401, 403)
    assert harness.vault.minted == []


# ----------------------------------------------------------------------- the front-door token


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "token",
    [
        pytest.param(_sign({"sub": "fd-sub-a", "azp": CHATGPT, "aud": FRONT_DOOR}, key=_OTHER_KEY), id="bad-signature"),
        pytest.param("not-a-jwt", id="garbage"),
        pytest.param(_front_door_token(aud=CONSOLE_CLIENT), id="console-audience"),
        pytest.param(_front_door_token(aud=[FRONT_DOOR, "account"]), id="further-audience"),
        pytest.param(_front_door_token(aud="https://mcp.other.test/mcp"), id="another-front-door"),
        pytest.param(_front_door_token(iss="https://idp.other.test/realms/x"), id="foreign-issuer"),
        pytest.param(_front_door_token(exp=int(time.time()) - 60), id="expired"),
        pytest.param(_front_door_token(typ="ID"), id="id-token"),
        pytest.param(_front_door_token(typ="Refresh"), id="refresh-token"),
        pytest.param(_front_door_token(azp=None), id="no-azp"),
        pytest.param(
            _front_door_token(sub="svc-x", preferred_username="service-account-chatgpt"), id="service-account"
        ),
    ],
)
async def test_an_invalid_front_door_token_is_401(harness, token):
    assert _error(await harness.trade(token, _caller_token())) == (401, "invalid_front_door_token")
    assert harness.vault.minted == []
    assert await harness.audit_rows() == []


@pytest.mark.asyncio
async def test_an_unknown_user_is_404_with_the_sign_in_link(harness):
    response = await harness.trade(_front_door_token(sub="nobody"), _caller_token())
    assert _error(response) == (404, "user_unknown")
    assert config.console_sign_in_url in response.json()["message"]


@pytest.mark.asyncio
async def test_an_inactive_user_is_403_naming_the_status(harness):
    await _add_user(harness.db, "b", status="suspended")
    response = await harness.trade(_front_door_token(sub="fd-sub-b"), _caller_token())
    assert _error(response) == (403, "user_inactive")
    assert "suspended" in response.json()["message"]
    assert harness.vault.minted == []


# ----------------------------------------------------------------------------- the vault


@pytest.mark.asyncio
async def test_no_vaulted_token_is_409_sign_in_required(harness):
    harness.vault.error = NoOfflineTokenError("none")
    response = await harness.trade(_front_door_token(), _caller_token())
    assert _error(response) == (409, "sign_in_required")
    assert config.console_sign_in_url in response.json()["message"]
    assert await harness.audit_rows() == []


@pytest.mark.asyncio
async def test_an_expired_vaulted_token_is_marked_and_409(harness):
    harness.vault.error = OfflineTokenExpiredError("dead", datetime.now(timezone.utc))
    response = await harness.trade(_front_door_token(), _caller_token())
    assert _error(response) == (409, "sign_in_required")
    assert harness.vault.expired == ["fd-user-a"]


@pytest.mark.asyncio
async def test_an_unreachable_identity_provider_is_502(harness):
    harness.vault.error = httpx.ConnectError("down")
    response = await harness.trade(_front_door_token(), _caller_token())
    assert _error(response) == (502, "identity_provider_unavailable")
    assert await harness.audit_rows() == []


@pytest.mark.asyncio
async def test_a_refused_exchange_is_502_and_invalid_grant_is_409(harness):
    request = httpx.Request("POST", f"{ISSUER}/protocol/openid-connect/token")
    harness.vault.error = httpx.HTTPStatusError(
        "403", request=request, response=httpx.Response(403, json={"error": "access_denied"}, request=request)
    )
    assert _error(await harness.trade(_front_door_token(), _caller_token())) == (
        502,
        "identity_provider_unavailable",
    )
    harness.vault.error = httpx.HTTPStatusError(
        "400", request=request, response=httpx.Response(400, json={"error": "invalid_grant"}, request=request)
    )
    assert _error(await harness.trade(_front_door_token(), _caller_token())) == (409, "sign_in_required")


# ------------------------------------------------- the backend's own bearer paths


@pytest.mark.asyncio
async def test_console_bearer_paths_refuse_a_front_door_token():
    validator = jwt_validators.get_jwt_validator(issuer=ISSUER)
    with pytest.raises(InvalidAudienceError):
        await validator.validate(_front_door_token(aud=[FRONT_DOOR, "account"]))
    # Addressed to this backend too (an explicit exchange), or not to the front door: accepted.
    assert (await validator.validate(_front_door_token(aud=[FRONT_DOOR, CONSOLE_CLIENT])))["sub"] == "fd-sub-a"
    assert (await validator.validate(_front_door_token(aud=CONSOLE_CLIENT)))["sub"] == "fd-sub-a"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["enforce", "report"])
async def test_validate_console_bearer_refuses_a_front_door_token_in_either_mode(monkeypatch, mode):
    """Report mode accepts (and logs) tokens for other audiences, but never a front-door token."""
    monkeypatch.setattr(config.oidc, "bearer_audience_mode", mode)
    with pytest.raises(InvalidAudienceError):
        await jwt_validators.validate_console_bearer(_front_door_token(), route="/api/v1/sub-agents")
    claims = await jwt_validators.validate_console_bearer(
        _front_door_token(aud=CONSOLE_CLIENT), route="/api/v1/sub-agents"
    )
    assert claims["sub"] == "fd-sub-a"


def test_the_default_front_door_audience_is_the_mcp_host_of_the_console(monkeypatch):
    monkeypatch.setattr(config.tool_gateway, "front_door_audience_override", "")
    monkeypatch.setattr(config, "frontend_url", "https://d.nannos.example.test")
    assert config.front_door_audience == "https://mcp.d.nannos.example.test/mcp"
    monkeypatch.setattr(config, "frontend_url", "http://localhost:5173")
    assert config.front_door_audience == "http://mcp.localhost:5173/mcp"


def test_connections_token_callers_name_the_tool_gateway(monkeypatch):
    from console_backend.config import _default_connection_token_callers

    monkeypatch.delenv("CONNECTIONS_TOKEN_CALLERS", raising=False)
    assert "tool-gateway" in _default_connection_token_callers()
    monkeypatch.delenv("FRONT_DOOR_TOKEN_CALLERS", raising=False)
    assert ToolGatewayConfig().front_door_token_callers == ["tool-gateway"]
