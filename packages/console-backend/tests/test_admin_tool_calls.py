"""``GET /api/v1/admin/tool-calls``: the tool-gateway's tool-call log, read by console-backend
with its own client-credentials token (ADR-0018 Amendment 10). The gateway and the identity
provider are mocked with respx."""

from __future__ import annotations

from urllib.parse import parse_qs

import httpx
import pytest
import respx
from fastapi import FastAPI, HTTPException

from console_backend.dependencies import require_admin
from console_backend.models.user import User, UserRole, UserStatus
from console_backend.routers.admin_tool_calls_router import router as admin_tool_calls_router
from console_backend.services.tool_call_log_client import ToolCallLogClient

ISSUER = "https://idp.example.test/realms/nannos"
TOKEN_URL = f"{ISSUER}/protocol/openid-connect/token"
GATEWAY = "http://tool-gateway:8080"
CALLS_URL = f"{GATEWAY}/api/v1/tool-calls"
ROUTE = "/api/v1/admin/tool-calls"

PAGE = {
    "items": [
        {
            "id": "c1",
            "at": "2026-12-07T10:00:00Z",
            "user_id": "u1",
            "channel": "front_door",
            "client": "https://chatgpt.com/oauth/client.json",
            "conversation": None,
            "client_request": None,
            "script_id": None,
            "gateway": "gatana",
            "server": "crm",
            "tool": "list_accounts",
            "outcome": "ok",
            "elapsed_ms": 12,
            "arg_keys": ["q"],
            "calls_started": None,
            "code_chars": None,
            "tool_set": "sales",
        }
    ],
    "next_cursor": "abc",
}

_ADMIN = User(
    id="admin-1",
    sub="admin-sub",
    email="admin@example.test",
    first_name="A",
    last_name="D",
    is_administrator=True,
    role=UserRole.ADMIN,
    status=UserStatus.ACTIVE,
)


def _app(client: ToolCallLogClient | None, *, admin: bool = True) -> httpx.AsyncClient:
    app = FastAPI()
    app.include_router(admin_tool_calls_router)
    app.state.tool_call_log_client = client

    def allowed() -> User:
        if not admin:
            raise HTTPException(status_code=403, detail="Admin access required")
        return _ADMIN

    app.dependency_overrides[require_admin] = allowed
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://console")


def _log_client() -> ToolCallLogClient:
    return ToolCallLogClient(
        base_url=GATEWAY,
        issuer=ISSUER,
        client_id="agent-console",
        client_secret="secret",
        scope="nannos-tool-gateway",
    )


@pytest.mark.asyncio
async def test_the_query_goes_through_with_consoles_own_token_and_the_json_comes_back():
    log = _log_client()
    with respx.mock(assert_all_called=True) as router:
        token = router.post(TOKEN_URL).mock(
            return_value=httpx.Response(200, json={"access_token": "cc-token", "expires_in": 300})
        )
        calls = router.get(CALLS_URL).mock(return_value=httpx.Response(200, json=PAGE))
        async with _app(log) as client:
            first = await client.get(
                ROUTE,
                params=[
                    ("server", "crm"),
                    ("server", "jira"),
                    ("outcome__not", "ok"),
                    ("script_id__contains", "7f"),
                    ("q", "acc"),
                    ("limit", "20"),
                    ("cursor", "xyz"),
                ],
            )
            second = await client.get(ROUTE)

    assert first.status_code == 200 and first.json() == PAGE
    assert second.json() == PAGE
    assert first.headers["cache-control"] == "no-store"
    # One client-credentials grant, reused, naming agent-console's optional gateway scope.
    assert token.call_count == 1
    form = parse_qs(token.calls[0].request.content.decode())
    assert form["grant_type"] == ["client_credentials"]
    assert form["client_id"] == ["agent-console"]
    assert form["scope"] == ["nannos-tool-gateway"]
    request = calls.calls[0].request
    assert request.headers["authorization"] == "Bearer cc-token"
    assert parse_qs(request.url.query.decode()) == {
        "server": ["crm", "jira"],
        "outcome__not": ["ok"],
        "script_id__contains": ["7f"],
        "q": ["acc"],
        "limit": ["20"],
        "cursor": ["xyz"],
    }
    assert calls.calls[1].request.url.query == b""


@pytest.mark.asyncio
async def test_a_gateway_refusal_of_the_query_is_passed_on():
    with respx.mock() as router:
        router.post(TOKEN_URL).mock(return_value=httpx.Response(200, json={"access_token": "t", "expires_in": 300}))
        router.get(CALLS_URL).mock(return_value=httpx.Response(422, json={"detail": "bad cursor"}))
        async with _app(_log_client()) as client:
            response = await client.get(ROUTE, params={"cursor": "junk"})
    assert response.status_code == 422 and response.json() == {"detail": "bad cursor"}


@pytest.mark.asyncio
async def test_a_refused_token_is_renewed_once():
    with respx.mock() as router:
        token = router.post(TOKEN_URL).mock(
            return_value=httpx.Response(200, json={"access_token": "t", "expires_in": 300})
        )
        router.get(CALLS_URL).mock(side_effect=[httpx.Response(401), httpx.Response(200, json=PAGE)])
        async with _app(_log_client()) as client:
            response = await client.get(ROUTE)
    assert response.status_code == 200 and response.json() == PAGE
    assert token.call_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "gateway",
    [
        pytest.param(httpx.ConnectError("refused"), id="unreachable"),
        pytest.param(httpx.Response(503, text="down"), id="5xx"),
        pytest.param(httpx.Response(403, json={"detail": "not a reader"}), id="forbidden"),
    ],
)
async def test_an_unavailable_gateway_is_502(gateway):
    with respx.mock() as router:
        router.post(TOKEN_URL).mock(return_value=httpx.Response(200, json={"access_token": "t", "expires_in": 300}))
        route = router.get(CALLS_URL)
        if isinstance(gateway, Exception):
            route.mock(side_effect=gateway)
        else:
            route.mock(return_value=gateway)
        async with _app(_log_client()) as client:
            response = await client.get(ROUTE)
    assert response.status_code == 502


@pytest.mark.asyncio
async def test_no_token_from_the_identity_provider_is_502():
    with respx.mock() as router:
        router.post(TOKEN_URL).mock(return_value=httpx.Response(401, json={"error": "invalid_client"}))
        async with _app(_log_client()) as client:
            response = await client.get(ROUTE)
    assert response.status_code == 502


@pytest.mark.asyncio
async def test_without_a_gateway_url_it_is_404():
    async with _app(None) as client:
        response = await client.get(ROUTE)
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_only_admins_read_it():
    async with _app(_log_client(), admin=False) as client:
        response = await client.get(ROUTE)
    assert response.status_code == 403


def test_the_response_model_is_typed_in_openapi():
    import app as app_module

    schema = app_module.app.openapi()
    get = schema["paths"][ROUTE]["get"]
    ref = get["responses"]["200"]["content"]["application/json"]["schema"]["$ref"]
    assert ref.endswith("/ToolCallPage")
    assert set(schema["components"]["schemas"]["ToolCall"]["properties"]) == set(PAGE["items"][0])
    names = {p["name"] for p in get["parameters"]}
    assert names >= {"user_id", "server", "tool", "since", "until", "limit", "cursor"}
    assert names >= {"server__not", "user_id__not", "conversation__contains", "script_id__contains"}
    assert names >= {"tool_set", "tool_set__not", "tool_set__contains"}
    server = next(p for p in get["parameters"] if p["name"] == "server")
    assert server["schema"]["type"] == "array"


@pytest.mark.asyncio
async def test_facets_go_through_like_the_list():
    facets = {
        "servers": ["crm"],
        "tools": [{"server": "crm", "tool": "list_accounts"}],
        "clients": ["https://chatgpt.com/oauth/client.json"],
        "channels": ["front_door"],
        "outcomes": ["ok"],
    }
    with respx.mock(assert_all_called=True) as router:
        router.post(TOKEN_URL).mock(return_value=httpx.Response(200, json={"access_token": "cc", "expires_in": 300}))
        route = router.get(f"{CALLS_URL}/facets").mock(return_value=httpx.Response(200, json=facets))
        async with _app(_log_client()) as client:
            answer = await client.get(f"{ROUTE}/facets", params={"since": "2026-12-01T00:00:00Z"})
    assert answer.status_code == 200 and answer.json() == facets
    assert parse_qs(route.calls[0].request.url.query.decode()) == {"since": ["2026-12-01T00:00:00Z"]}
