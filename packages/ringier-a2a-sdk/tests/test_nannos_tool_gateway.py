"""The tool-gateway service as an agent's only gateway (ADR-0018 Amendment 11)."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ringier_a2a_sdk.tools import (
    GatewayConfigError,
    NannosToolGateway,
    ToolRef,
    agent_gateways_from_env,
    build_gateways_from_env,
    exchange_scopes_for,
)


async def _token_for(audience: str) -> str:
    return f"tok-{audience}"


GW = NannosToolGateway(url="http://tool-gateway:8080/", audience="tool-gateway")


def test_endpoints_are_the_internal_paths_only():
    assert GW.endpoint(None).url == "http://tool-gateway:8080/internal/mcp"
    assert GW.endpoint("crm").url == "http://tool-gateway:8080/internal/mcp?server=crm"
    assert GW.servers_url == "http://tool-gateway:8080/internal/v1/servers"
    assert GW.has_aggregate_endpoint


def test_identifies_the_user_by_a_bearer_for_its_audience_and_forwards_no_upstream_credential():
    assert GW.identity_audience == "tool-gateway"
    assert not GW.forwards_upstream_credentials
    assert GW.connections_holder == "gateway"
    assert GW.records_conversation


@pytest.mark.asyncio
async def test_auth_headers():
    assert await GW.auth_headers("crm", _token_for) == {"Authorization": "Bearer tok-tool-gateway"}


def test_names_are_server_prefixed_and_round_trip():
    ref = ToolRef("my-crm", "list.accounts")
    assert GW.listed_name(ref) == "my-crm_list.accounts"
    assert GW.tool_ref("my-crm", "my-crm_list.accounts") == ref
    assert GW.tool_ref_from_aggregate("my-crm_list.accounts", ["my", "my-crm"]) == ref
    assert GW.tool_ref_from_aggregate("other_x", ["my-crm"]) is None


@pytest.mark.asyncio
async def test_list_servers():
    response = MagicMock()
    response.raise_for_status = MagicMock()
    response.json.return_value = {"servers": [{"slug": "crm"}, {"slug": ""}, {"nope": 1}, {"slug": "held"}]}
    client = MagicMock()
    client.get = AsyncMock(return_value=response)
    with patch("httpx.AsyncClient") as cls:
        cls.return_value.__aenter__.return_value = client
        servers = await GW.list_servers(_token_for)
    assert client.get.call_args.args[0] == "http://tool-gateway:8080/internal/v1/servers"
    assert client.get.call_args.kwargs["headers"] == {"Authorization": "Bearer tok-tool-gateway"}
    assert [(s.slug, s.gateway) for s in servers] == [("crm", "tool-gateway"), ("held", "tool-gateway")]


def test_needs_its_url():
    with pytest.raises(GatewayConfigError, match="TOOL_GATEWAY_URL"):
        NannosToolGateway(url="")


def test_switch_off_by_default_leaves_tool_gateways(monkeypatch):
    monkeypatch.delenv("AGENT_TOOLS_VIA_TOOL_GATEWAY", raising=False)
    monkeypatch.setenv("TOOL_GATEWAYS", "gatana")
    monkeypatch.setenv("MCP_GATEWAY_URL", "https://gw/mcp")
    assert agent_gateways_from_env() is None
    assert [g.name for g in build_gateways_from_env()] == ["gatana"]


@pytest.mark.parametrize("value", ["true", "1", "on", "TRUE"])
def test_switch_on_makes_the_service_the_only_gateway(monkeypatch, value):
    monkeypatch.setenv("AGENT_TOOLS_VIA_TOOL_GATEWAY", value)
    monkeypatch.setenv("TOOL_GATEWAYS", '[{"name": "litellm", "connections_holder": "nannos"}, "gatana"]')
    monkeypatch.setenv("TOOL_GATEWAY_URL", "http://tool-gateway:8080")
    monkeypatch.delenv("TOOL_GATEWAY_AUDIENCE", raising=False)
    registry = build_gateways_from_env()
    assert [g.name for g in registry] == ["tool-gateway"]
    assert not registry.uses_nannos_connections
    assert registry.gateway_for("crm") is registry.get("tool-gateway")
    assert registry.get("tool-gateway").audience == "tool-gateway"


def test_switch_on_without_url_fails_loudly(monkeypatch):
    monkeypatch.setenv("AGENT_TOOLS_VIA_TOOL_GATEWAY", "true")
    monkeypatch.delenv("TOOL_GATEWAY_URL", raising=False)
    with pytest.raises(GatewayConfigError):
        agent_gateways_from_env()


def test_only_the_service_audience_asks_for_its_scope(monkeypatch):
    monkeypatch.delenv("TOOL_GATEWAY_AUDIENCE", raising=False)
    monkeypatch.delenv("TOOL_GATEWAY_SCOPE", raising=False)
    assert exchange_scopes_for("tool-gateway") == ["nannos-tool-gateway"]
    assert exchange_scopes_for("agent-console") == []
    assert exchange_scopes_for("gatana") == []
    monkeypatch.setenv("TOOL_GATEWAY_AUDIENCE", "tg")
    monkeypatch.setenv("TOOL_GATEWAY_SCOPE", "custom-scope")
    assert exchange_scopes_for("tg") == ["custom-scope"]
    assert exchange_scopes_for("tool-gateway") == []


@pytest.mark.asyncio
async def test_the_turns_entitlement_stamp_is_named_on_every_request():
    """The tool-gateway caches a user's listing per stamp; without it a server connected since
    the last turn would stay hidden behind the cached connect stand-in."""
    from ringier_a2a_sdk.tools import ENTITLEMENT_HEADER, current_entitlement_version

    async def token_for(audience: str) -> str:
        return "tok"

    gateway = NannosToolGateway(url="http://tool-gateway")
    assert ENTITLEMENT_HEADER not in await gateway.auth_headers(None, token_for)
    reset = current_entitlement_version.set("stamp-7")
    try:
        assert (await gateway.auth_headers("crm", token_for))[ENTITLEMENT_HEADER] == "stamp-7"
    finally:
        current_entitlement_version.reset(reset)
