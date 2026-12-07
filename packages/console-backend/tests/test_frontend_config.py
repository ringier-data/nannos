"""Tests for the GET /api/v1/config frontend configuration endpoint."""

import pytest


@pytest.mark.asyncio
async def test_frontend_config_returns_expected_shape(client):
    """GET /api/v1/config returns all required keys with correct types."""
    response = await client.get("/api/v1/config")
    assert response.status_code == 200

    data = response.json()
    assert "orchestratorUrl" in data
    assert "keycloakBaseUrl" in data
    assert "keycloakRealm" in data
    assert "langsmith" in data
    assert "organizationId" in data["langsmith"]
    assert "projectId" in data["langsmith"]
    assert "autoApprove" in data
    assert isinstance(data["autoApprove"]["maxSystemPromptLength"], int)
    assert isinstance(data["autoApprove"]["maxMcpToolsCount"], int)


@pytest.mark.asyncio
async def test_frontend_config_is_cacheable(client):
    """GET /api/v1/config sets a Cache-Control header for browser caching."""
    response = await client.get("/api/v1/config")
    assert response.status_code == 200
    assert "public" in response.headers.get("cache-control", "")
    assert "max-age=300" in response.headers.get("cache-control", "")


@pytest.mark.asyncio
async def test_frontend_config_no_auth_required(client):
    """GET /api/v1/config is accessible without authentication."""
    # The `client` fixture has no auth headers — a 200 proves the endpoint is public.
    response = await client.get("/api/v1/config")
    assert response.status_code == 200


def test_gatana_ui_url_follows_the_gateway_in_use(monkeypatch):
    from console_backend.config import FrontendConfig, MCPGatewayConfig

    gatana = "https://nannos.gatana.example.test/mcp"
    assert (
        MCPGatewayConfig(url=gatana, gateways='["gatana", "litellm"]').gatana_ui_url
        == "https://nannos.gatana.example.test"
    )
    assert MCPGatewayConfig(url=gatana, gateways="").gatana_ui_url == "https://nannos.gatana.example.test"
    assert MCPGatewayConfig(url=gatana, gateways="litellm").gatana_ui_url == ""
    assert (
        MCPGatewayConfig(url=gatana, gateways="gatana", ui_url_override="https://ui.example.test").gatana_ui_url
        == "https://ui.example.test"
    )
    response = FrontendConfig().build_response(
        oidc_issuer="https://idp.example.test/realms/r",
        orchestrator_base_domain="orch.example.test",
        gatana_ui_url="https://nannos.gatana.example.test",
    )
    assert response["gatanaUiUrl"] == "https://nannos.gatana.example.test"


@pytest.mark.asyncio
async def test_config_tells_api_clients_what_this_console_offers(client, app):
    """The CLI tells "this console doesn't offer that yet" from a real 404 by these operation ids,
    which are exactly the routes tagged `public` (the generated client's operation ids)."""
    from fastapi.routing import APIRoute

    data = (await client.get("/api/v1/config")).json()
    assert data["version"]  # from pyproject.toml, for people to read
    expected = sorted(
        {
            r.operation_id
            for r in app.routes
            if isinstance(r, APIRoute) and "public" in (r.tags or []) and r.operation_id
        }
    )
    assert data["publicApi"]["operations"] == expected
    assert "list_service_accounts" in expected and "put_resource_grant" in expected


def test_every_public_route_names_its_operation_in_snake_case(app):
    """The CLI's generated client is named after these ids, and the config publishes them: a public
    route without an explicit id would get FastAPI's generated one in the spec but not in the
    config, and the CLI would mislabel its 404s."""
    import re

    from fastapi.routing import APIRoute

    public = [r for r in app.routes if isinstance(r, APIRoute) and "public" in (r.tags or [])]
    assert public
    bad = [
        f"{r.path} {sorted(r.methods)}" for r in public if not re.fullmatch(r"[a-z][a-z0-9_]*", r.operation_id or "")
    ]
    assert not bad, f"public routes need an explicit snake_case operation_id: {bad}"
