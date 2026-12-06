"""The MCP front door for outside chat clients (ADR-0018 point 9).

Runs the real front door (routes, authentication, MCP transport, service, repositories)
against the test database. The identity provider is a mocked JWKS (an RSA key the test
signs tokens with); the tool gateway is a test gateway whose MCP server is mocked with
respx; the vaulted offline token and the Nannos-held connections are fakes.
"""

from __future__ import annotations

import contextlib
import json
import time
from typing import Any

import httpx
import jwt
import pytest
import pytest_asyncio
import respx
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt import PyJWKSet
from jwt.algorithms import RSAAlgorithm
from pydantic import SecretStr, ValidationError
from ringier_a2a_sdk.auth import InvalidAudienceError
from ringier_a2a_sdk.auth.need_credentials import NeedCredentials, NeedCredentialsReason
from ringier_a2a_sdk.tools import GatewayRegistry, GatewayServer, McpEndpoint, ToolGateway, ToolRef
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.applications import Starlette

import console_backend.utils.jwt_validators as jwt_validators
from console_backend.config import FrontDoorConfig, OidcConfig, config
from console_backend.models.front_door import (
    FrontDoorClientCreate,
    FrontDoorClientUpdate,
    FrontDoorProfileCreate,
    FrontDoorProfileUpdate,
    selector_matches,
)
from console_backend.models.user import User, UserRole, UserStatus
from console_backend.repositories.front_door_repository import (
    FrontDoorClientRepository,
    FrontDoorProfileRepository,
)
from console_backend.repositories.usage_repository import UsageRepository
from console_backend.routers.front_door_mcp import FrontDoorMcp
from console_backend.routers.mcp_router import list_gateway_raw_tools
from console_backend.services.audit_service import AuditService
from console_backend.services.connection_service import NeedCredentialsRefusal
from console_backend.services.front_door_service import (
    FrontDoorCaller,
    FrontDoorService,
    ResolvedClient,
    estimate_risk,
    front_door_tool_name,
)
from console_backend.services.scheduler_token_service import NoOfflineTokenError

ISSUER = "https://idp.example.test/realms/nannos"
CONSOLE = "https://console.example.test"
RESOURCE = f"{CONSOLE}/mcp/front-door"
CONSOLE_CLIENT = "agent-console"
TOOLS_URL = "https://tools.example.test/mcp"
HELD_URL = "https://held.example.test/mcp"
CHATGPT = "https://chatgpt.com/oauth/client.json"

_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_JWK = {**json.loads(RSAAlgorithm.to_jwk(_KEY.public_key())), "kid": "test-key", "use": "sig", "alg": "RS256"}


class _JwkClient:
    """What the identity provider's JWKS endpoint serves, as PyJWKClient would answer."""

    def __init__(self) -> None:
        self._set = PyJWKSet.from_dict({"keys": [_JWK]})

    def get_signing_key_from_jwt(self, token: str):
        return self._set[jwt.get_unverified_header(token)["kid"]]


class _Fetcher:
    async def get_jwk_client(self) -> _JwkClient:
        return _JwkClient()


def _token(sub: str = "fd-sub", azp: str = CHATGPT, aud: Any = RESOURCE, **extra: Any) -> str:
    now = int(time.time())
    claims = {"iss": ISSUER, "sub": sub, "azp": azp, "aud": aud, "iat": now, "exp": now + 300, "sid": "s", **extra}
    return jwt.encode(claims, _KEY, algorithm="RS256", headers={"kid": "test-key"})


@pytest.fixture(autouse=True)
def front_door_config(monkeypatch):
    monkeypatch.setattr(config, "frontend_url", CONSOLE)
    monkeypatch.setattr(
        config,
        "oidc",
        OidcConfig(client_id=CONSOLE_CLIENT, client_secret=SecretStr("x"), issuer=ISSUER),
    )
    monkeypatch.setattr(config, "front_door", FrontDoorConfig(enabled=True, scopes=["nannos-front-door"]))
    jwt_validators.clear_jwt_validator_cache()
    jwt_validators._jwks_fetchers[ISSUER] = _Fetcher()  # type: ignore[assignment]
    yield
    jwt_validators.clear_jwt_validator_cache()


# ----------------------------------------------------------------------------- fakes


class FakeTokens:
    """The vault: a user's offline token minted into a gateway token."""

    def __init__(self, missing: bool = False) -> None:
        self.missing = missing
        self.minted: list[tuple[str, str]] = []

    async def get_exchanged_token_response(self, db, user_id: str, audience: str) -> dict:
        if self.missing:
            raise NoOfflineTokenError("no token")
        self.minted.append((user_id, audience))
        return {"access_token": f"gw-token-for-{user_id}", "expires_in": 300}

    async def mark_expired(self, db, user_id, stored_at) -> None:  # pragma: no cover - not reached
        pass


class FakeConnections:
    """Nannos-held connections: connected, or a NeedCredentials answer."""

    def __init__(self, connected: bool) -> None:
        self.connected = connected
        self.asked: list[tuple[str, str, str | None]] = []
        self.forced: list[bool] = []

    async def cached_access_token(self, db, user, slug, body, caller):
        return await self.access_token(db, user, slug, body, caller)

    async def access_token(self, db, user, slug, body, caller):
        self.asked.append((user.id, slug, body.tool))
        self.forced.append(body.force_refresh)
        if not self.connected:
            raise NeedCredentialsRefusal(
                NeedCredentials(
                    server=slug,
                    tool=body.tool,
                    reason=NeedCredentialsReason.NOT_CONNECTED,
                    connect_url=f"{CONSOLE}/api/v1/connections/{slug}/authorize",
                    holder="nannos",
                    message=f"Connect your {slug} account in Nannos to use this tool.",
                )
            )

        class _Token:
            access_token = "fresh-token" if body.force_refresh else "upstream-token"

        return _Token()


class FakeKeycloak:
    def __init__(self, clients: dict[str, list[str]]) -> None:
        self.clients = clients
        self.reads = 0

    async def get_client_redirect_uris(self, client_id: str) -> list[str] | None:
        self.reads += 1
        return self.clients.get(client_id)


class IdentityGateway(ToolGateway):
    """A gateway with fixed servers that identifies the user, as Gatana and LiteLLM do, and
    forwards a Nannos-held credential as the server's ``Authorization``."""

    name = "test"
    forwards_upstream_credentials = True

    def __init__(self, servers: list[dict]) -> None:
        self._servers = {s["slug"]: McpEndpoint(url=s["url"]) for s in servers}

    async def list_servers(self, token_for):
        return [GatewayServer(slug=slug, gateway=self.name) for slug in self._servers]

    def endpoint(self, server):
        return self._servers[server]

    async def auth_headers(self, server, token_for):
        return {"X-Gateway-User": await token_for("tool-gateway")}

    def tool_ref(self, server, listed_name):
        return ToolRef(server, listed_name)

    def listed_name(self, ref):
        return ref.tool

    def upstream_credential_headers(self, server, access_token):
        return {"Authorization": f"Bearer {access_token}"}


def _registry() -> GatewayRegistry:
    gateway = IdentityGateway(
        [{"slug": "crm", "url": TOOLS_URL}, {"slug": "held", "url": HELD_URL}],
    )
    gateway.holder_overrides = {"held": "nannos"}
    return GatewayRegistry([gateway])


CRM_TOOLS = [
    {
        "name": "list_accounts",
        "description": "List accounts",
        "inputSchema": {"type": "object", "properties": {"q": {"type": "string"}}},
        "annotations": {"readOnlyHint": True},
    },
    {"name": "update_account", "description": "Update an account", "inputSchema": {"type": "object"}},
    {"name": "delete_account", "description": "Delete an account", "inputSchema": {"type": "object"}},
    {"name": "getReport", "description": "A report", "inputSchema": {"type": "object"}},
]
HELD_TOOLS = [{"name": "search_issues", "description": "Search", "inputSchema": {"type": "object"}}]


def _rpc_reply(result: dict) -> httpx.Response:
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})


def _mock_tools(router: respx.MockRouter, calls: list[dict]) -> None:
    def handler(server_tools: list[dict]):
        def answer(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            if body["method"] == "tools/list":
                return _rpc_reply({"tools": server_tools})
            calls.append({"url": str(request.url), "headers": dict(request.headers), "params": body["params"]})
            return _rpc_reply({"content": [{"type": "text", "text": "done"}], "structuredContent": {"ok": True}})

        return answer

    router.post(TOOLS_URL).mock(side_effect=handler(CRM_TOOLS))
    router.post(HELD_URL).mock(side_effect=handler(HELD_TOOLS))


# --------------------------------------------------------------------------- fixtures


async def _add_user(db: AsyncSession, suffix: str, status: str = "active") -> User:
    user = User(
        id=f"fd-user-{suffix}",
        sub=f"fd-sub-{suffix}",
        email=f"fd-{suffix}@example.test",
        first_name="F",
        last_name="D",
        is_administrator=False,
        role=UserRole.MEMBER,
        status=UserStatus(status),
    )
    await db.execute(
        text(
            "INSERT INTO users (id, sub, email, first_name, last_name, is_administrator, role, status) "
            "VALUES (:id, :sub, :email, 'F', 'D', false, 'member', :status)"
        ),
        {"id": user.id, "sub": user.sub, "email": user.email, "status": status},
    )
    await db.commit()
    return user


class FakeUsers:
    async def get_user_by_sub(self, db: AsyncSession, sub: str) -> User | None:
        row = (await db.execute(text("SELECT * FROM users WHERE sub = :sub"), {"sub": sub})).mappings().first()
        if row is None:
            return None
        return User(
            id=row["id"],
            sub=row["sub"],
            email=row["email"],
            first_name=row["first_name"],
            last_name=row["last_name"],
            is_administrator=row["is_administrator"],
            role=UserRole(row["role"]),
            status=UserStatus(row["status"]),
        )


def _service(*, tokens=None, connections=None, keycloak=None) -> FrontDoorService:
    audit = AuditService()
    profiles = FrontDoorProfileRepository()
    profiles.set_audit_service(audit)
    clients = FrontDoorClientRepository()
    clients.set_audit_service(audit)
    return FrontDoorService(
        profile_repo=profiles,
        client_repo=clients,
        audit_service=audit,
        usage_repository=UsageRepository(),
        token_service=tokens or FakeTokens(),
        connection_service=connections or FakeConnections(connected=True),
        keycloak_admin_service=keycloak,
        registry=_registry,
        raw_lister=list_gateway_raw_tools,
    )


@pytest_asyncio.fixture
async def user(pg_session) -> User:
    return await _add_user(pg_session, "a")


async def _assign(
    service: FrontDoorService,
    db: AsyncSession,
    admin: User,
    *,
    tools: list[str],
    ceiling: float = 0.4,
    kind: str = "client_id",
    value: str = CHATGPT,
    name: str = "chatgpt",
) -> int:
    profile = await service.create_profile(
        db, admin, FrontDoorProfileCreate(name=f"{name}-profile", tools=tools, risk_ceiling=ceiling)
    )
    client = await service.create_client(
        db,
        admin,
        FrontDoorClientCreate(display_name=name, match_kind=kind, match_value=value, profile_id=profile.id),
    )
    await db.commit()
    return client.id


class FrontDoorHarness:
    """The front door's routes in an app of their own, called over ASGI."""

    def __init__(self, service: FrontDoorService, db: AsyncSession) -> None:
        @contextlib.asynccontextmanager
        async def same_session():
            yield db

        self.mcp = FrontDoorMcp(session_factory=same_session)
        self.app = Starlette(routes=self.mcp.routes())
        self.app.state.front_door_service = service
        self.app.state.user_service = FakeUsers()

    @contextlib.asynccontextmanager
    async def client(self):
        self.app.state.front_door_session_manager = self.mcp.session_manager()
        async with self.app.state.front_door_session_manager.run():
            transport = httpx.ASGITransport(app=self.app)
            async with httpx.AsyncClient(transport=transport, base_url=CONSOLE) as http:
                yield http


async def _rpc(http: httpx.AsyncClient, method: str, params: dict | None = None, token: str | None = None):
    headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    response = await http.post(
        "/mcp/front-door",
        headers=headers,
        json={"jsonrpc": "2.0", "id": 7, "method": method, "params": params or {}},
    )
    if response.status_code != 200:
        return response, None
    from console_backend.services.mcp_tool_client import parse_envelope

    return response, parse_envelope(response, expect_id=7)


async def _audit_rows(db: AsyncSession) -> list[dict]:
    result = await db.execute(
        text("SELECT actor_sub, entity_id, changes FROM audit_logs WHERE action = 'tool_call' ORDER BY created_at")
    )
    return [dict(r) for r in result.mappings().all()]


# ----------------------------------------------------------------- discovery and auth


@pytest.mark.asyncio
async def test_protected_resource_metadata_is_served_at_both_locations(pg_session):
    harness = FrontDoorHarness(_service(), pg_session)
    async with harness.client() as http:
        for path in (
            "/mcp/front-door/.well-known/oauth-protected-resource",
            "/.well-known/oauth-protected-resource/mcp/front-door",
        ):
            response = await http.get(path)
            assert response.status_code == 200
            body = response.json()
            assert body["resource"] == RESOURCE
            assert body["authorization_servers"] == [ISSUER]
            assert body["scopes_supported"] == ["nannos-front-door"]
            assert body["bearer_methods_supported"] == ["header"]


@pytest.mark.asyncio
async def test_disabled_front_door_is_not_found(pg_session, monkeypatch):
    monkeypatch.setattr(config, "front_door", FrontDoorConfig(enabled=False))
    harness = FrontDoorHarness(_service(), pg_session)
    async with harness.client() as http:
        assert (await http.get("/mcp/front-door/.well-known/oauth-protected-resource")).status_code == 404
        response, _ = await _rpc(http, "tools/list", token=_token())
        assert response.status_code == 404


@pytest.mark.asyncio
async def test_unauthenticated_request_is_challenged_with_the_metadata_url(pg_session):
    harness = FrontDoorHarness(_service(), pg_session)
    async with harness.client() as http:
        response, _ = await _rpc(http, "initialize")
    assert response.status_code == 401
    challenge = response.headers["www-authenticate"]
    assert challenge.startswith("Bearer ")
    assert f'resource_metadata="{RESOURCE}/.well-known/oauth-protected-resource"' in challenge
    assert 'scope="nannos-front-door"' in challenge
    assert "error=" not in challenge


@pytest.mark.parametrize(
    "token",
    [
        pytest.param(lambda: _token(aud=CONSOLE_CLIENT), id="console-audience"),
        pytest.param(lambda: _token(aud="gatana"), id="other-audience"),
        pytest.param(lambda: _token(exp=int(time.time()) - 120), id="expired"),
        pytest.param(lambda: _token(iss="https://evil.example.test/realms/x"), id="other-issuer"),
        pytest.param(lambda: _token(preferred_username="service-account-x"), id="service-account"),
        pytest.param(lambda: _token(typ="ID"), id="id-token"),
        pytest.param(lambda: "not-a-jwt", id="garbage"),
    ],
)
@pytest.mark.asyncio
async def test_a_token_not_minted_for_the_front_door_is_refused(pg_session, user, token):
    harness = FrontDoorHarness(_service(), pg_session)
    async with harness.client() as http:
        response, _ = await _rpc(http, "tools/list", token=token())
    assert response.status_code == 401
    assert 'error="invalid_token"' in response.headers["www-authenticate"]


@pytest.mark.asyncio
async def test_unknown_or_suspended_user_is_forbidden(pg_session):
    await _add_user(pg_session, "s", status="suspended")
    harness = FrontDoorHarness(_service(), pg_session)
    async with harness.client() as http:
        unknown, _ = await _rpc(http, "tools/list", token=_token(sub="nobody"))
        suspended, _ = await _rpc(http, "tools/list", token=_token(sub="fd-sub-s"))
    assert unknown.status_code == 403
    assert "sign in to its console once" in unknown.json()["error_description"]
    assert suspended.status_code == 403


# ------------------------------------------------------------------------ tools/list


@pytest.mark.asyncio
async def test_unassigned_client_sees_nothing_and_its_calls_are_refused_and_audited(pg_session, user):
    harness = FrontDoorHarness(_service(), pg_session)
    with respx.mock(assert_all_called=False) as router:
        calls: list[dict] = []
        _mock_tools(router, calls)
        async with harness.client() as http:
            _, listed = await _rpc(http, "tools/list", token=_token(sub=user.sub))
            _, called = await _rpc(
                http, "tools/call", {"name": "crm_list_accounts", "arguments": {"q": "x"}}, token=_token(sub=user.sub)
            )
    assert listed["result"]["tools"] == []
    assert called["result"]["isError"] is True
    assert "not been enabled" in called["result"]["content"][0]["text"]
    assert calls == []
    [row] = await _audit_rows(pg_session)
    assert row["changes"]["outcome"] == "refused_no_profile"
    assert row["entity_id"] == CHATGPT


@pytest.mark.asyncio
async def test_listing_is_the_users_tools_narrowed_by_profile_and_risk(pg_session, user, test_admin_user_db):
    tokens = FakeTokens()
    service = _service(tokens=tokens)
    await _assign(service, pg_session, test_admin_user_db, tools=["crm/*"])
    harness = FrontDoorHarness(service, pg_session)
    with respx.mock(assert_all_called=False) as router:
        _mock_tools(router, [])
        async with harness.client() as http:
            _, listed = await _rpc(http, "tools/list", token=_token(sub=user.sub))
    tools = {t["name"]: t for t in listed["result"]["tools"]}
    # Reads below the default ceiling (0.4); the write (0.6) and the delete (0.9) are not
    # served; "held" is not in the profile.
    assert set(tools) == {"crm_list_accounts", "crm_getReport"}
    assert tools["crm_list_accounts"]["annotations"]["readOnlyHint"] is True
    assert tools["crm_list_accounts"]["inputSchema"]["properties"]["q"]["type"] == "string"
    # The gateway identified the user with a token minted from their vaulted sign-in.
    assert tokens.minted == [(user.id, "tool-gateway")]


@pytest.mark.asyncio
async def test_a_higher_ceiling_serves_writes_but_never_destructive_tools(pg_session, user, test_admin_user_db):
    service = _service()
    await _assign(service, pg_session, test_admin_user_db, tools=["crm/*", "held/search_issues"], ceiling=0.8)
    caller = FrontDoorCaller(
        user=user, oauth_client_id=CHATGPT, client=await service.resolve_client(pg_session, CHATGPT)
    )
    with respx.mock(assert_all_called=False) as router:
        _mock_tools(router, [])
        listed = await service.list_tools(pg_session, caller)
    assert {t.name for t in listed} == {
        "crm_list_accounts",
        "crm_update_account",
        "crm_getReport",
        "held_search_issues",
    }


@pytest.mark.asyncio
async def test_a_recorded_risk_score_and_its_argument_patterns_decide(pg_session, user, test_admin_user_db):
    await pg_session.execute(
        text(
            "INSERT INTO tool_risk_scores (tool_name, server_slug, base_score, risk_factors) VALUES "
            '(\'list_accounts\', \'crm\', 0.1, \'{"scope": {"risky_values": {"all": 0.85}, "default_contribution": 0}}\'),'
            "('update_account', 'crm', 0.2, '{}')"
        )
    )
    await pg_session.commit()
    service = _service()
    await _assign(service, pg_session, test_admin_user_db, tools=["crm/*"], ceiling=0.8)
    caller = FrontDoorCaller(
        user=user, oauth_client_id=CHATGPT, client=await service.resolve_client(pg_session, CHATGPT)
    )
    with respx.mock(assert_all_called=False) as router:
        _mock_tools(router, [])
        listed = {t.name: t for t in await service.list_tools(pg_session, caller)}
    # list_accounts can reach 0.85 with some arguments: above the ceiling for every call.
    assert "crm_list_accounts" not in listed
    assert listed["crm_update_account"].risk == pytest.approx(0.2)
    assert listed["crm_update_account"].risk_known is True


@pytest.mark.asyncio
async def test_without_a_vaulted_sign_in_the_listing_says_how_to_fix_it(pg_session, user, test_admin_user_db):
    service = _service(tokens=FakeTokens(missing=True))
    await _assign(service, pg_session, test_admin_user_db, tools=["crm/*"])
    harness = FrontDoorHarness(service, pg_session)
    with respx.mock(assert_all_called=False) as router:
        _mock_tools(router, [])
        async with harness.client() as http:
            _, listed = await _rpc(http, "tools/list", token=_token(sub=user.sub))
    assert "error" in listed
    assert f"{CONSOLE}/api/v1/auth/login" in listed["error"]["message"]


# ------------------------------------------------------------------------ tools/call


@pytest.mark.asyncio
async def test_a_call_is_forwarded_as_the_user_and_recorded_without_values(pg_session, user, test_admin_user_db):
    service = _service()
    rule = await _assign(service, pg_session, test_admin_user_db, tools=["crm/list_accounts"])
    harness = FrontDoorHarness(service, pg_session)
    calls: list[dict] = []
    with respx.mock(assert_all_called=False) as router:
        _mock_tools(router, calls)
        async with harness.client() as http:
            _, called = await _rpc(
                http,
                "tools/call",
                {"name": "crm_list_accounts", "arguments": {"q": "secret-customer"}},
                token=_token(sub=user.sub),
            )
    assert called["result"]["isError"] is False
    assert called["result"]["structuredContent"] == {"ok": True}
    [call] = calls
    assert call["params"] == {"name": "list_accounts", "arguments": {"q": "secret-customer"}}
    assert call["headers"]["x-gateway-user"] == f"gw-token-for-{user.id}"
    # The outside client's own token never leaves the front door.
    assert "authorization" not in call["headers"]

    [row] = await _audit_rows(pg_session)
    assert row["actor_sub"] == user.sub
    assert row["entity_id"] == str(rule)
    changes = row["changes"]
    assert changes["outcome"] == "ok"
    assert (changes["server"], changes["tool"], changes["arg_keys"]) == ("crm", "list_accounts", ["q"])
    assert "secret-customer" not in json.dumps(changes)
    usage = (
        (
            await pg_session.execute(
                text(
                    "SELECT u.service, u.total_cost_usd, b.billing_unit, b.unit_count "
                    "FROM usage_logs u JOIN usage_billing_units b ON b.usage_log_id = u.id WHERE u.user_id = :u"
                ),
                {"u": user.id},
            )
        )
        .mappings()
        .all()
    )
    assert [(r["service"], float(r["total_cost_usd"]), r["billing_unit"], r["unit_count"]) for r in usage] == [
        ("front_door", 0.0, "tool_calls", 1)
    ]


@pytest.mark.asyncio
async def test_a_tool_outside_the_listing_is_refused(pg_session, user, test_admin_user_db):
    service = _service()
    await _assign(service, pg_session, test_admin_user_db, tools=["crm/*"])
    caller = FrontDoorCaller(
        user=user, oauth_client_id=CHATGPT, client=await service.resolve_client(pg_session, CHATGPT)
    )
    calls: list[dict] = []
    with respx.mock(assert_all_called=False) as router:
        _mock_tools(router, calls)
        deleted = await service.call_tool(pg_session, caller, "crm_delete_account", {"id": "1"})
        held = await service.call_tool(pg_session, caller, "held_search_issues", {})
    assert deleted.is_error and held.is_error
    assert calls == []
    assert [r["changes"]["outcome"] for r in await _audit_rows(pg_session)] == ["refused_unknown", "refused_unknown"]


@pytest.mark.asyncio
async def test_a_score_raised_after_listing_refuses_the_call(pg_session, user, test_admin_user_db):
    service = _service()
    await _assign(service, pg_session, test_admin_user_db, tools=["crm/*"])
    caller = FrontDoorCaller(
        user=user, oauth_client_id=CHATGPT, client=await service.resolve_client(pg_session, CHATGPT)
    )
    calls: list[dict] = []
    with respx.mock(assert_all_called=False) as router:
        _mock_tools(router, calls)
        await service.list_tools(pg_session, caller)  # cached now
        await pg_session.execute(
            text(
                "INSERT INTO tool_risk_scores (tool_name, server_slug, base_score) VALUES ('list_accounts', 'crm', 0.7)"
            )
        )
        await pg_session.commit()
        result = await service.call_tool(pg_session, caller, "crm_list_accounts", {})
    assert result.is_error
    assert "cannot ask you to approve" in result.content[0].text
    assert calls == []
    [row] = await _audit_rows(pg_session)
    assert row["changes"]["outcome"] == "refused_risk"


@pytest.mark.asyncio
async def test_a_nannos_held_server_gets_the_users_connection(pg_session, user, test_admin_user_db):
    connections = FakeConnections(connected=True)
    service = _service(connections=connections)
    await _assign(service, pg_session, test_admin_user_db, tools=["held/*"])
    caller = FrontDoorCaller(
        user=user, oauth_client_id=CHATGPT, client=await service.resolve_client(pg_session, CHATGPT)
    )
    calls: list[dict] = []
    with respx.mock(assert_all_called=False) as router:
        _mock_tools(router, calls)
        result = await service.call_tool(pg_session, caller, "held_search_issues", {"q": "x"})
    assert not result.is_error
    assert connections.asked == [(user.id, "held", "search_issues")]
    assert calls[0]["headers"]["authorization"] == "Bearer upstream-token"
    assert calls[0]["url"] == HELD_URL


def _held_server(router: respx.MockRouter, rejection: str, calls: list[str]) -> None:
    """The Nannos-held server: ``tools/call`` with the stored token is refused with ``rejection``."""

    def answer(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content)["method"] == "tools/list":
            return _rpc_reply({"tools": HELD_TOOLS})
        token = request.headers.get("authorization", "")
        calls.append(token)
        if token == "Bearer upstream-token":
            return _rpc_reply({"isError": True, "content": [{"type": "text", "text": rejection}]})
        return _rpc_reply({"content": [{"type": "text", "text": "found"}]})

    router.post(TOOLS_URL).mock(return_value=_rpc_reply({"tools": []}))
    router.post(HELD_URL).mock(side_effect=answer)


@pytest.mark.asyncio
async def test_a_rejected_nannos_held_token_is_refreshed_and_the_call_re_run_once(pg_session, user, test_admin_user_db):
    connections = FakeConnections(connected=True)
    service = _service(connections=connections)
    await _assign(service, pg_session, test_admin_user_db, tools=["held/*"])
    caller = FrontDoorCaller(
        user=user, oauth_client_id=CHATGPT, client=await service.resolve_client(pg_session, CHATGPT)
    )
    calls: list[str] = []
    marker = json.dumps({"errorCode": "credentials-rejected", "message": "token revoked"})
    with respx.mock(assert_all_called=False) as router:
        _held_server(router, marker, calls)
        result = await service.call_tool(pg_session, caller, "held_search_issues", {})
    assert not result.is_error and result.content[0].text == "found"
    assert calls == ["Bearer upstream-token", "Bearer fresh-token"]
    assert connections.forced == [False, True]
    [row] = await _audit_rows(pg_session)
    assert row["changes"]["outcome"] == "ok"


@pytest.mark.asyncio
async def test_a_proxy_401_on_a_tool_that_may_write_asks_to_reconnect_without_a_second_call(
    pg_session, user, test_admin_user_db
):
    connections = FakeConnections(connected=True)
    service = _service(connections=connections)
    await _assign(service, pg_session, test_admin_user_db, tools=["held/*"])
    caller = FrontDoorCaller(
        user=user, oauth_client_id=CHATGPT, client=await service.resolve_client(pg_session, CHATGPT)
    )
    calls: list[str] = []
    with respx.mock(assert_all_called=False) as router:
        _held_server(router, "Error: upstream authentication required (HTTP 401)", calls)
        result = await service.call_tool(pg_session, caller, "held_search_issues", {})
    assert result.is_error
    assert result.structured_content["need_credentials"]["reason"] == "rejected"
    assert f"{CONSOLE}/api/v1/connections/held/authorize" in result.content[0].text
    assert calls == ["Bearer upstream-token"] and connections.forced == [False]
    [row] = await _audit_rows(pg_session)
    assert row["changes"]["outcome"] == "need_credentials"


@pytest.mark.asyncio
async def test_a_missing_connection_is_a_tool_error_with_the_connect_link(pg_session, user, test_admin_user_db):
    service = _service(connections=FakeConnections(connected=False))
    await _assign(service, pg_session, test_admin_user_db, tools=["held/*"])
    caller = FrontDoorCaller(
        user=user, oauth_client_id=CHATGPT, client=await service.resolve_client(pg_session, CHATGPT)
    )
    calls: list[dict] = []
    with respx.mock(assert_all_called=False) as router:
        _mock_tools(router, calls)
        result = await service.call_tool(pg_session, caller, "held_search_issues", {})
    assert result.is_error
    message = result.content[0].text
    assert f"{CONSOLE}/api/v1/connections/held/authorize" in message
    assert f"{CONSOLE}/app/connections" in message
    assert result.structured_content["need_credentials"]["reason"] == "not_connected"
    assert calls == []
    [row] = await _audit_rows(pg_session)
    assert row["changes"]["outcome"] == "need_credentials"


@pytest.mark.asyncio
async def test_a_gateway_need_credentials_answer_is_translated(pg_session, user, test_admin_user_db):
    service = _service()
    await _assign(service, pg_session, test_admin_user_db, tools=["crm/*"])
    caller = FrontDoorCaller(
        user=user, oauth_client_id=CHATGPT, client=await service.resolve_client(pg_session, CHATGPT)
    )
    gatana_answer = {
        "isError": True,
        "content": [
            {
                "type": "text",
                "text": json.dumps(
                    {"errorCode": "need-credentials", "authorizeUrl": "https://gw.example.test/authorize/crm"}
                ),
            }
        ],
    }
    with respx.mock(assert_all_called=False) as router:
        router.post(TOOLS_URL).mock(
            side_effect=lambda request: (
                _rpc_reply({"tools": CRM_TOOLS})
                if json.loads(request.content)["method"] == "tools/list"
                else _rpc_reply(gatana_answer)
            )
        )
        router.post(HELD_URL).mock(return_value=_rpc_reply({"tools": []}))
        result = await service.call_tool(pg_session, caller, "crm_list_accounts", {})
    assert result.is_error
    assert "https://gw.example.test/authorize/crm" in result.content[0].text
    assert result.structured_content["need_credentials"]["holder"] == "gateway"


# ------------------------------------------------------------------ client resolution


@pytest.mark.asyncio
async def test_a_dynamically_registered_client_is_recognised_by_its_redirect_uris(pg_session, test_admin_user_db):
    keycloak = FakeKeycloak(
        {
            "dcr-claude": ["https://claude.ai/api/mcp/auth_callback"],
            "dcr-mixed": ["https://claude.ai/api/mcp/auth_callback", "https://evil.example.test/cb"],
            "dcr-chatgpt": ["https://chatgpt.com/connector_platform_oauth_redirect"],
        }
    )
    service = _service(keycloak=keycloak)
    await _assign(
        service,
        pg_session,
        test_admin_user_db,
        tools=["crm/*"],
        kind="redirect_uri_prefix",
        value="https://claude.ai/",
        name="claude-broad",
    )
    await _assign(
        service,
        pg_session,
        test_admin_user_db,
        tools=["crm/list_accounts"],
        kind="redirect_uri_prefix",
        value="https://claude.ai/api/mcp/auth_callback",
        name="claude",
    )
    claude = await service.resolve_client(pg_session, "dcr-claude")
    assert claude is not None and claude.display_name == "claude"  # the longest prefix
    assert await service.resolve_client(pg_session, "dcr-mixed") is None  # every URI must match
    assert await service.resolve_client(pg_session, "dcr-chatgpt") is None
    assert await service.resolve_client(pg_session, "unknown") is None
    await service.resolve_client(pg_session, "dcr-claude")
    assert keycloak.reads == 4  # cached per client


@pytest.mark.asyncio
async def test_a_switched_off_client_rule_matches_nothing(pg_session, test_admin_user_db):
    service = _service()
    rule = await _assign(service, pg_session, test_admin_user_db, tools=["crm/*"])
    await service.update_client(pg_session, test_admin_user_db, rule, FrontDoorClientUpdate(enabled=False))
    await pg_session.commit()
    assert await service.resolve_client(pg_session, CHATGPT) is None


# ------------------------------------------------------------------------- admin data


@pytest.mark.asyncio
async def test_profile_and_client_writes_are_audited(pg_session, test_admin_user_db):
    service = _service()
    profile = await service.create_profile(
        pg_session, test_admin_user_db, FrontDoorProfileCreate(name="p", tools=["crm/*", " crm/* "])
    )
    assert profile.tools == ["crm/*"]
    await service.update_profile(pg_session, test_admin_user_db, profile.id, FrontDoorProfileUpdate(risk_ceiling=0.8))
    client = await service.create_client(
        pg_session,
        test_admin_user_db,
        FrontDoorClientCreate(display_name="c", match_kind="client_id", match_value=CHATGPT, profile_id=profile.id),
    )
    with pytest.raises(ValueError, match="assigned to a client"):
        await service.delete_profile(pg_session, test_admin_user_db, profile.id)
    with pytest.raises(ValueError, match="already exists"):
        await service.create_client(
            pg_session,
            test_admin_user_db,
            FrontDoorClientCreate(display_name="d", match_kind="client_id", match_value=CHATGPT, profile_id=profile.id),
        )
    assert await service.delete_client(pg_session, test_admin_user_db, client.id)
    assert await service.delete_profile(pg_session, test_admin_user_db, profile.id)
    await pg_session.commit()
    rows = (
        (
            await pg_session.execute(
                text(
                    "SELECT entity_type::text AS t, action::text AS a FROM audit_logs "
                    "WHERE entity_type IN ('front_door_profile', 'front_door_client') ORDER BY created_at"
                )
            )
        )
        .mappings()
        .all()
    )
    assert [(r["t"], r["a"]) for r in rows] == [
        ("front_door_profile", "create"),
        ("front_door_profile", "update"),
        ("front_door_client", "create"),
        ("front_door_client", "delete"),
        ("front_door_profile", "delete"),
    ]


@pytest.mark.asyncio
async def test_a_client_rule_must_name_a_profile_and_a_real_prefix(pg_session, test_admin_user_db):
    service = _service()
    with pytest.raises(ValueError, match="names no profile"):
        await service.create_client(
            pg_session,
            test_admin_user_db,
            FrontDoorClientCreate(display_name="x", match_kind="client_id", match_value="x", profile_id=999),
        )
    with pytest.raises(ValueError, match="redirect_uri_prefix"):
        FrontDoorClientCreate(
            display_name="x", match_kind="redirect_uri_prefix", match_value="claude.ai", profile_id=1
        ).checked()


@pytest.mark.parametrize(
    "body",
    [
        {"name": "p", "tools": ["crm"]},
        {"name": "p", "tools": ["Bad Server/x"]},
        {"name": "p", "tools": ["crm/a/b"]},
        {"name": "p", "risk_ceiling": 0.9},
        {"name": "p", "risk_ceiling": 0},
    ],
)
def test_profile_validation(body):
    with pytest.raises(ValidationError):
        FrontDoorProfileCreate(**body)


# ----------------------------------------------------------------------------- units


def test_selectors_compare_tools_in_exposed_form():
    assert selector_matches(["okrs/*"], "okrs", "v1.search")
    assert selector_matches(["okrs/v1_search"], "okrs", "v1.search")
    assert not selector_matches(["okrs/v1_search"], "other", "v1.search")
    assert not selector_matches([], "okrs", "v1.search")


@pytest.mark.parametrize(
    ("tool", "raw", "recorded", "expected"),
    [
        ("list_items", {}, None, 0.3),
        ("getItem", {}, None, 0.3),
        ("lookup", {"annotations": {"readOnlyHint": True}}, None, 0.3),
        ("campaign_sync", {"description": "GET /campaign/{id}/sync"}, None, 0.3),
        ("update_item", {}, None, 0.6),
        ("frobnicate", {}, None, 0.7),
        ("run_query", {}, None, 0.95),
        ("delete_item", {}, None, 0.95),
        ("list_items", {"annotations": {"readOnlyHint": True, "destructiveHint": True}}, None, 0.9),
        ("delete_item", {}, {"base_score": 0.2, "risk_factors": {}}, 0.9),
        ("list_items", {}, {"base_score": 0.2, "risk_factors": {"x": {"risky_values": {"*": 0.5}}}}, 0.5),
    ],
)
def test_estimate_risk(tool, raw, recorded, expected):
    score, known = estimate_risk(ToolRef("s", tool), raw, recorded)
    assert score == pytest.approx(expected)
    assert known is (recorded is not None)


def test_tool_names_are_server_prefixed_and_exposed():
    assert front_door_tool_name(ToolRef("crm", "list_accounts")) == "crm_list_accounts"
    assert front_door_tool_name(ToolRef("okrs-v1", "okrs.v1.search")) == "okrs-v1_okrs_v1_search"


# ------------------------------------------------- the backend's own bearer paths


@pytest.mark.asyncio
async def test_console_bearer_paths_refuse_a_front_door_token():
    validator = jwt_validators.get_jwt_validator(issuer=ISSUER)
    with pytest.raises(InvalidAudienceError):
        await validator.validate(_token(aud=[RESOURCE, "account"]))
    # Addressed to this backend too (an explicit exchange), or not to the front door: accepted.
    assert (await validator.validate(_token(aud=[RESOURCE, CONSOLE_CLIENT])))["sub"] == "fd-sub"
    assert (await validator.validate(_token(aud=CONSOLE_CLIENT)))["sub"] == "fd-sub"
    # The front door's own validator expects exactly that audience.
    front = jwt_validators.get_jwt_validator(issuer=ISSUER, expected_aud=RESOURCE)
    assert (await front.validate(_token()))["aud"] == RESOURCE


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["enforce", "report"])
async def test_validate_console_bearer_refuses_a_front_door_token_in_either_mode(monkeypatch, mode):
    """Report mode accepts (and logs) tokens for other audiences, but never a front-door token."""
    monkeypatch.setattr(config.oidc, "bearer_audience_mode", mode)
    with pytest.raises(InvalidAudienceError):
        await jwt_validators.validate_console_bearer(_token(typ="Bearer"), route="/api/v1/sub-agents")
    # The same person's token exchanged for this backend is a console Bearer like any other.
    claims = await jwt_validators.validate_console_bearer(_token(aud=CONSOLE_CLIENT), route="/api/v1/sub-agents")
    assert claims["sub"] == "fd-sub"


def test_front_door_routes_come_before_the_console_mcp_mount():
    import app as app_module

    paths = [getattr(r, "path", "") for r in app_module.app.router.routes]
    assert paths.index("/mcp/front-door") < paths.index("/mcp")
    assert "/.well-known/oauth-protected-resource/mcp/front-door" in paths


def test_resolved_client_is_hashable_for_the_listing_cache():
    client = ResolvedClient(1, "c", 2, "p", ("crm/*",), 0.4)
    assert hash((client.profile_id, client.tools, client.risk_ceiling))


@pytest.mark.asyncio
async def test_a_server_to_connect_first_is_one_stand_in_pointing_at_the_connections_page(
    pg_session, user, test_admin_user_db
):
    """Granted, Nannos-held, not connected: the outside client sees ``connect_held`` (risk 0)
    instead of the server's tools, and calling it says where to connect — nothing is sent."""
    from ringier_a2a_sdk.auth.need_credentials import NeedCredentials

    need = NeedCredentials(server="held", reason="not_connected", holder="nannos", connect_url="x")

    async def lister(gateway, source, server, *, user_ctx=None, needs=None):
        needs["held"] = need
        return [({"name": "held_search_issues", "inputSchema": {"type": "object"}}, ToolRef("held", "search_issues"))]

    service = _service()
    service._raw_lister = lister
    await _assign(service, pg_session, test_admin_user_db, tools=["held/*"])
    caller = FrontDoorCaller(user=user, oauth_client_id=CHATGPT, client=await service.resolve_client(pg_session, CHATGPT))
    listed = await service.list_tools(pg_session, caller)
    assert [t.name for t in listed] == ["connect_held"]
    assert listed[0].risk == 0.0 and listed[0].as_mcp().annotations.read_only_hint is True

    calls: list[dict] = []
    with respx.mock(assert_all_called=False) as router:
        _mock_tools(router, calls)
        result = await service.call_tool(pg_session, caller, "connect_held", {})
    assert result.is_error and calls == []
    assert f"{CONSOLE}/app/connections" in result.content[0].text


# ------------------------------------------------------------------- takeover by name

NANNOS_CRM_URL = "https://litellm.example.test/mcp/crm"


def _takeover_registry(granted: bool):
    """Gatana-like and LiteLLM-like gateways both serving ``crm`` (the migration state)."""

    def factory() -> GatewayRegistry:
        other = IdentityGateway([{"slug": "crm", "url": TOOLS_URL}])
        other.name = "gatana"
        other.forwards_upstream_credentials = False
        nannos = IdentityGateway([{"slug": "crm", "url": NANNOS_CRM_URL}] if granted else [])
        nannos.name = "litellm"
        nannos.nannos_administered = True
        return GatewayRegistry([other, nannos])

    return factory


@pytest.mark.asyncio
@pytest.mark.parametrize("granted, url", [(True, NANNOS_CRM_URL), (False, TOOLS_URL)])
async def test_a_name_both_gateways_serve_is_listed_and_called_on_the_users_copy(
    pg_session, user, test_admin_user_db, granted, url
):
    """Granted the Nannos copy: listed once, from it, and called there. Not granted: the other
    gateway's copy, as before the takeover. Never a failed listing."""
    service = _service()
    service._registry = _takeover_registry(granted)
    await _assign(service, pg_session, test_admin_user_db, tools=["crm/list_accounts"])
    caller = FrontDoorCaller(user=user, oauth_client_id=CHATGPT, client=await service.resolve_client(pg_session, CHATGPT))
    calls: list[dict] = []
    with respx.mock(assert_all_called=False) as router:
        _mock_tools(router, calls)
        router.post(NANNOS_CRM_URL).mock(side_effect=router.routes[0].side_effect)
        listed = await service.list_tools(pg_session, caller)
        assert [(t.name, t.gateway.name) for t in listed] == [("crm_list_accounts", "litellm" if granted else "gatana")]
        result = await service.call_tool(pg_session, caller, "crm_list_accounts", {})
    assert result.is_error is False
    assert [c["url"] for c in calls] == [url]
