"""Discovering an MCP server's settings from its URL (prefill for the MCP Servers form)."""

from __future__ import annotations

import json

import httpx
import pytest
import respx

from console_backend.services.mcp_server_discovery import DiscoveryRefused, McpServerProber


def _prober(local: bool = False) -> McpServerProber:
    return McpServerProber(local=local, client_factory=lambda: httpx.AsyncClient(follow_redirects=False))


GH = "https://api.mcp.example.com/mcp/"
GH_PRM = "https://api.mcp.example.com/.well-known/oauth-protected-resource/mcp/"


@pytest.mark.asyncio
async def test_a_github_like_server_needs_a_registered_oauth_app():
    """401 with resource_metadata; the provider has no registration endpoint."""
    with respx.mock(assert_all_called=False) as mock:
        mock.post(GH).respond(401, headers={"WWW-Authenticate": f'Bearer resource_metadata="{GH_PRM}"'})
        mock.get(GH_PRM).respond(
            200,
            json={
                "resource": GH,
                "resource_name": "Example MCP Server",
                "authorization_servers": ["https://login.example.com/login/oauth"],
                "scopes_supported": ["repo", "read:user"],
            },
        )
        mock.get("https://login.example.com/.well-known/oauth-authorization-server/login/oauth").respond(
            200,
            json={
                "issuer": "https://login.example.com/login/oauth",
                "authorization_endpoint": "https://login.example.com/login/oauth/authorize",
                "token_endpoint": "https://login.example.com/login/oauth/access_token",
                "token_endpoint_auth_methods_supported": ["client_secret_post"],
            },
        )
        found = await _prober().discover(GH)
    assert (found.transport, found.auth) == ("http", "user_login")
    assert found.resource_name == "Example MCP Server" and found.scopes_supported == ["repo", "read:user"]
    assert found.authorize_url == "https://login.example.com/login/oauth/authorize"
    assert found.token_url == "https://login.example.com/login/oauth/access_token"
    assert found.revocation_url is None and found.registration_supported is False
    assert found.suggested_display_name == "Example MCP Server"
    registration = next(s for s in found.steps if s.step == "registration")
    assert registration.ok is False and "register an OAuth app" in registration.detail


DCR = "https://tools.example.com/demo/mcp"


@pytest.mark.asyncio
async def test_a_server_whose_provider_registers_clients_suggests_mcp_oauth():
    """No header: the well-known path is probed; the provider offers dynamic registration."""
    with respx.mock(assert_all_called=False) as mock:
        mock.post(DCR).respond(401)
        mock.get("https://tools.example.com/.well-known/oauth-protected-resource/demo/mcp").respond(
            200, json={"resource": DCR, "authorization_servers": ["https://as.example.com/nannos"]}
        )
        mock.get("https://as.example.com/.well-known/oauth-authorization-server/nannos").respond(404)
        mock.get("https://as.example.com/.well-known/openid-configuration/nannos").respond(
            200,
            json={
                "authorization_endpoint": "https://as.example.com/nannos/authorize",
                "token_endpoint": "https://as.example.com/nannos/token",
                "revocation_endpoint": "https://as.example.com/nannos/revoke",
                "registration_endpoint": "https://as.example.com/nannos/register",
            },
        )
        found = await _prober().discover(DCR)
    assert found.auth == "user_login" and found.registration_supported is True
    assert found.revocation_url == "https://as.example.com/nannos/revoke"


NOAUTH = "https://hello.example.com/mcp"


@pytest.mark.asyncio
async def test_a_server_without_login_is_named_and_its_tools_previewed():
    calls: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        calls.append(body.get("method"))
        if body.get("method") == "initialize":
            return httpx.Response(
                200,
                headers={"mcp-session-id": "s-1"},
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {"serverInfo": {"name": "Hello Tools", "title": "Hello"}, "capabilities": {}},
                },
            )
        assert request.headers["mcp-session-id"] == "s-1"
        if body.get("method") == "notifications/initialized":
            return httpx.Response(202)
        events = (
            'event: message\ndata: {"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"greet"},{"name":"add"}]}}\n\n'
        )
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=events)

    with respx.mock() as mock:
        mock.post(NOAUTH).mock(side_effect=answer)
        found = await _prober().discover(NOAUTH)
    assert (found.transport, found.auth, found.tools) == ("http", "none", ["greet", "add"])
    assert (found.suggested_name, found.suggested_display_name) == ("hello-tools", "Hello")
    assert calls == ["initialize", "notifications/initialized", "tools/list"]


@pytest.mark.asyncio
async def test_a_401_without_metadata_says_so():
    with respx.mock(assert_all_called=False) as mock:
        mock.post("https://keyed.example.com/mcp").respond(401)
        mock.get(url__startswith="https://keyed.example.com/.well-known/").respond(404)
        found = await _prober().discover("https://keyed.example.com/mcp")
    assert found.auth is None and "no sign-in details" in (found.note or "")


@pytest.mark.asyncio
async def test_an_sse_server_is_recognised_when_http_is_not_answered():
    with respx.mock() as mock:
        mock.post("https://sse.example.com/sse").respond(405)
        mock.get("https://sse.example.com/sse").respond(
            200, headers={"content-type": "text/event-stream"}, text="event: endpoint\ndata: /messages\n\n"
        )
        found = await _prober().discover("https://sse.example.com/sse")
    assert (found.transport, found.auth) == ("sse", "none")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    ["ftp://files.example.com/mcp", "http://10.0.0.5/mcp", "http://169.254.169.254/latest", "http://console.svc/mcp"],
)
async def test_internal_or_non_http_urls_are_refused_before_any_request(url):
    with respx.mock() as mock:
        with pytest.raises(DiscoveryRefused):
            await _prober().discover(url)
        assert not mock.calls


@pytest.mark.asyncio
async def test_local_development_probes_host_docker_internal_as_localhost():
    with respx.mock() as mock:
        route = mock.post("http://localhost:42450/mcp").respond(401)
        mock.get(url__startswith="http://localhost:42450/.well-known/").respond(404)
        found = await _prober(local=True).discover("http://host.docker.internal:42450/mcp")
    assert route.called and found.url == "http://host.docker.internal:42450/mcp"


@pytest.mark.asyncio
async def test_a_connection_failure_is_a_step_not_an_error():
    with respx.mock() as mock:
        mock.post("https://down.example.com/mcp").mock(side_effect=httpx.ConnectError("refused"))
        mock.get("https://down.example.com/mcp").mock(side_effect=httpx.ConnectError("refused"))
        found = await _prober().discover("https://down.example.com/mcp")
    assert found.transport is None and found.auth is None
    assert [s.ok for s in found.steps if s.step in ("initialize", "sse")] == [False, False]
    assert "ConnectError" in found.steps[0].detail
