"""Orchestrator discovery over the tool-gateway seam (ADR-0018).

Gateways are listed and merged; every gateway tool carries its ``(server, tool)`` key; a slug
two gateways serve is the Nannos-administered gateway's (the takeover rule), never an error;
whitelists are keys.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest
from agent_common.core.catalogue_ingest import reset_stateless_memo
from agent_common.core.tool_catalogue import build_server_catalogue, make_catalogue_tool
from pydantic import SecretStr
from ringier_a2a_sdk.tools import (
    GatewayRegistry,
    GatewayServer,
    McpEndpoint,
    ToolGateway,
    ToolRef,
)

from app.core.discovery import DiscoveryReport, ToolDiscoveryService
from app.models.config import AgentSettings, UserConfig
from app.utils import build_runtime_context


class _Gateway(ToolGateway):
    """A dynamic gateway answering a fixed server list, named like Gatana's tools."""

    def __init__(self, name: str, slugs: list[str], *, fail: Exception | None = None, administered: bool = False):
        self.name = name
        self._slugs = slugs
        self._fail = fail
        self.nannos_administered = administered

    async def list_servers(self, token_for):
        if self._fail:
            raise self._fail
        await token_for(self.name)
        return [GatewayServer(slug=s, gateway=self.name) for s in self._slugs]

    def endpoint(self, server):
        return McpEndpoint(url=f"https://{self.name}/mcp/{server}")

    async def auth_headers(self, server, token_for):
        return {"Authorization": f"Bearer {await token_for(self.name)}"}

    def tool_ref(self, server, listed_name):
        prefix = f"{server}_"
        return ToolRef(server, listed_name[len(prefix) :] if listed_name.startswith(prefix) else listed_name)

    def listed_name(self, ref):
        return f"{ref.server}_{ref.tool}"


def _settings() -> Mock:
    config = Mock(spec=AgentSettings)
    config.MCP_GATEWAY_URL = ""
    config.CONSOLE_BACKEND_URL = None
    config.MCP_DISCOVERY_CONCURRENCY = 5
    config.MCP_CATALOGUE_STATELESS_LIST = True
    config.MCP_TOKEN_LEEWAY_SECONDS = 90
    config.TOOL_GATEWAYS = ""
    return config


def _catalogue(names: list[str]):
    return build_server_catalogue(
        "x",
        [make_catalogue_tool(server_name="x", name=n, description="d", input_schema={"type": "object"}) for n in names],
        source="stateless",
    )


async def _discover(gateways: GatewayRegistry, catalogues: dict[str, list[str]], **kw: Any):
    oauth2 = AsyncMock()
    oauth2.exchange_token = AsyncMock(side_effect=lambda **k: f"tok-{k['target_client_id']}")
    service = ToolDiscoveryService(_settings(), oauth2, gateways=gateways, **kw)

    async def fake_fetch(*, server_slug, url, headers, http_client, session_factory, stateless):
        return _catalogue(catalogues[url])

    reset_stateless_memo()
    report = DiscoveryReport()
    with patch("app.core.discovery.fetch_catalogue", side_effect=fake_fetch):
        tools = await service.discover_tools("user-token", report=report)
    return {t.name: t for t in tools}, report


class TestLiteLLMDiscovery:
    """The LiteLLM gateway (ADR-0018 Amendment 1): the user's own key identifies them, their
    upstream token rides only in the per-server header, tools come back as (server, tool)."""

    @pytest.mark.asyncio
    async def test_listing_and_calls_carry_the_users_key_and_upstream_header(self):
        from ringier_a2a_sdk.tools import LiteLLMGateway, LiteLLMUserAccess

        async def key_source(token_for):
            await token_for("agent-console")
            return LiteLLMUserAccess(api_key="sk-user", servers=("crm-api",))

        gateway = LiteLLMGateway(url="http://proxy:4000", key_source=key_source)

        async def upstream(server: str, user_ctx: Any) -> dict[str, str]:
            return gateway.upstream_credential_headers(server, f"up-{server}")

        seen_listing: list[dict] = []
        oauth2 = AsyncMock()
        oauth2.exchange_token = AsyncMock(side_effect=lambda **k: f"tok-{k['target_client_id']}")
        service = ToolDiscoveryService(
            _settings(), oauth2, gateways=GatewayRegistry([gateway]), upstream_headers=upstream
        )

        async def fake_fetch(*, server_slug, url, headers, http_client, session_factory, stateless):
            assert url == "http://proxy:4000/mcp/crm_api"
            seen_listing.append(dict(headers))
            return _catalogue(["crm_api-find_accounts"])

        reset_stateless_memo()
        with patch("app.core.discovery.fetch_catalogue", side_effect=fake_fetch):
            tools = {t.name: t for t in await service.discover_tools("user-token")}

        assert seen_listing == [
            {"x-litellm-api-key": "Bearer sk-user", "x-mcp-crm_api-authorization": "Bearer up-crm-api"}
        ]
        tool = tools["crm_api-find_accounts"]
        assert tool.metadata["tool_ref"] == "crm-api/find_accounts"

        seen: dict[str, str] = {}

        async def send(extra):
            seen.update(extra)
            return "ok"

        await tool._gateway_call(send, listed_name="crm_api-find_accounts")
        assert seen == {"x-litellm-api-key": "Bearer sk-user", "x-mcp-crm_api-authorization": "Bearer up-crm-api"}
        assert "Authorization" not in seen


class TestConnectFirst:
    """A granted server whose login Nannos holds and the user has not connected: one
    ``connect_<server>`` stand-in, never listed, raising the connect card when called."""

    @staticmethod
    def _gateway(servers):
        from ringier_a2a_sdk.tools import LiteLLMGateway, LiteLLMUserAccess

        async def key_source(token_for):
            await token_for("agent-console")
            return LiteLLMUserAccess(api_key="sk-user", servers=servers)

        return LiteLLMGateway(url="http://proxy:4000", key_source=key_source)

    @staticmethod
    def _upstream(connected: set[str]):
        from ringier_a2a_sdk.auth.need_credentials import NeedCredentials, NeedCredentialsError

        async def upstream(server: str, user_ctx: Any) -> dict[str, str]:
            if server not in connected:
                raise NeedCredentialsError(
                    NeedCredentials(
                        server=server,
                        reason="not_connected",
                        holder="nannos",
                        connect_url=f"http://console/api/v1/connections/{server}/authorize",
                    )
                )
            return {f"x-mcp-{server}-authorization": "Bearer up"}

        return upstream

    async def _tools(self, servers, connected, catalogues):
        listed: list[str] = []

        async def fake_fetch(*, server_slug, url, headers, http_client, session_factory, stateless):
            listed.append(url)
            return _catalogue(catalogues[url])

        oauth2 = AsyncMock()
        oauth2.exchange_token = AsyncMock(side_effect=lambda **k: f"tok-{k['target_client_id']}")
        service = ToolDiscoveryService(
            _settings(),
            oauth2,
            gateways=GatewayRegistry([self._gateway(servers)]),
            upstream_headers=self._upstream(connected),
        )
        reset_stateless_memo()
        with patch("app.core.discovery.fetch_catalogue", side_effect=fake_fetch):
            tools = {t.name: t for t in await service.discover_tools("user-token")}
        return tools, listed

    @pytest.mark.asyncio
    async def test_an_unconnected_server_is_one_stand_in_and_is_not_listed(self):
        from agent_common.core.connect_placeholder import is_connect_placeholder

        tools, listed = await self._tools(
            ("demo-oauth", "hello"), {"hello"}, {"http://proxy:4000/mcp/hello": ["hello-greet"]}
        )
        assert set(tools) == {"hello-greet", "connect_demo-oauth"}
        assert listed == ["http://proxy:4000/mcp/hello"], "the unconnected server is never asked"
        stand_in = tools["connect_demo-oauth"]
        assert is_connect_placeholder(stand_in) and "tool_ref" not in stand_in.metadata
        assert stand_in.metadata["annotations"]["readOnlyHint"] is True

    @pytest.mark.asyncio
    async def test_calling_the_stand_in_asks_the_user_to_connect(self):
        from ringier_a2a_sdk.auth.need_credentials import NeedCredentialsError

        tools, _ = await self._tools(("demo-oauth",), set(), {})
        with pytest.raises(NeedCredentialsError) as exc:
            await tools["connect_demo-oauth"].ainvoke({})
        need = exc.value.need_credentials
        assert need.server == "demo-oauth" and need.connect_url.endswith("/connections/demo-oauth/authorize")

    @pytest.mark.asyncio
    async def test_once_connected_the_real_tools_replace_it(self):
        tools, _ = await self._tools(
            ("demo-oauth",), {"demo-oauth"}, {"http://proxy:4000/mcp/demo_oauth": ["demo_oauth-whoami"]}
        )
        assert set(tools) == {"demo_oauth-whoami"}

    @pytest.mark.asyncio
    async def test_a_server_not_granted_gets_nothing(self):
        tools, listed = await self._tools((), set(), {})
        assert tools == {} and listed == []

    @pytest.mark.asyncio
    async def test_a_whitelist_keeps_the_stand_ins_of_the_servers_it_names(self):
        oauth2 = AsyncMock()
        oauth2.exchange_token = AsyncMock(side_effect=lambda **k: f"tok-{k['target_client_id']}")
        service = ToolDiscoveryService(
            _settings(),
            oauth2,
            gateways=GatewayRegistry([self._gateway(("demo-oauth", "other"))]),
            upstream_headers=self._upstream(set()),
        )
        reset_stateless_memo()
        tools = await service.discover_tools("user-token", white_list=["demo-oauth/whoami"])
        assert [t.name for t in tools] == ["connect_demo-oauth"]

    @pytest.mark.asyncio
    async def test_a_whitelist_never_selects_the_stand_in(self):
        from agent_common.core.tool_gateways import select_by_entries

        tools, _ = await self._tools(("demo-oauth",), set(), {})
        selected, _ = select_by_entries(["demo-oauth/whoami", "demo-oauth/connect"], list(tools.values()))
        assert selected == {}


class TestMergedDiscovery:
    @pytest.mark.asyncio
    async def test_gateways_merge_and_every_tool_carries_its_key(self):
        gateways = GatewayRegistry(
            [
                _Gateway("gw", ["github", "alloy-riad"]),
                _Gateway("gw2", ["cockpit"]),
            ]
        )
        tools, report = await _discover(
            gateways,
            {
                "https://gw/mcp/github": ["github_get_me"],
                "https://gw/mcp/alloy-riad": ["alloy-riad_getHealth"],
                "https://gw2/mcp/cockpit": ["cockpit_get_campaign"],
            },
        )
        assert report.complete
        assert {n: t.metadata.get("tool_ref") for n, t in tools.items()} == {
            "github_get_me": "github/get_me",
            "alloy-riad_getHealth": "alloy-riad/getHealth",
            "cockpit_get_campaign": "cockpit/get_campaign",
        }
        assert "headers" not in tools["github_get_me"]._connection, "gateway identity is minted per call"

    @pytest.mark.asyncio
    async def test_a_slug_two_gateways_serve_is_discovered_once_on_the_nannos_copy(self):
        # Gatana listed first, LiteLLM (administered by Nannos) granting the user the same name.
        gateways = GatewayRegistry(
            [_Gateway("gatana", ["github", "compression"]), _Gateway("litellm", ["compression"], administered=True)]
        )
        tools, report = await _discover(
            gateways,
            {
                "https://gatana/mcp/github": ["github_get_me"],
                "https://gatana/mcp/compression": ["compression_search"],
                "https://litellm/mcp/compression": ["compression_search"],
            },
        )
        assert report.complete
        assert {n: t.metadata.get("tool_ref") for n, t in tools.items()} == {
            "github_get_me": "github/get_me",
            "compression_search": "compression/search",
        }
        # Built on (and so called through) the Nannos copy's endpoint.
        assert tools["compression_search"]._connection["url"] == "https://litellm/mcp/compression"

    @pytest.mark.asyncio
    async def test_a_user_without_the_nannos_copy_keeps_gatanas(self):
        gateways = GatewayRegistry(
            [_Gateway("gatana", ["compression"]), _Gateway("litellm", [], administered=True)]
        )
        tools, _ = await _discover(gateways, {"https://gatana/mcp/compression": ["compression_search"]})
        assert tools["compression_search"]._connection["url"] == "https://gatana/mcp/compression"

    @pytest.mark.asyncio
    async def test_any_other_pair_never_fails_discovery(self):
        gateways = GatewayRegistry([_Gateway("one", ["github"]), _Gateway("two", ["github"])])
        tools, report = await _discover(gateways, {"https://one/mcp/github": ["github_get_me"]})
        assert report.complete and set(tools) == {"github_get_me"}

    @pytest.mark.asyncio
    async def test_an_unlistable_gateway_degrades_to_the_others(self):
        gateways = GatewayRegistry(
            [
                _Gateway("gw", [], fail=RuntimeError("down")),
                _Gateway("gw2", ["cockpit"]),
            ]
        )
        tools, report = await _discover(gateways, {"https://gw2/mcp/cockpit": ["cockpit_get_campaign"]})
        assert set(tools) == {"cockpit_get_campaign"}
        assert not report.complete, "a partial catalogue is never cached as the user's whole one"

    @pytest.mark.asyncio
    async def test_upstream_headers_hook_runs_per_call_for_the_tools_server(self):
        calls: list[tuple[str, Any]] = []

        async def upstream(server: str, user_ctx: Any) -> dict[str, str]:
            calls.append((server, user_ctx))
            return {f"x-mcp-{server}-authorization": "Bearer upstream"}

        tools, _ = await _discover(
            GatewayRegistry([_Gateway("gw", ["github"])]),
            {"https://gw/mcp/github": ["github_get_me"]},
            upstream_headers=upstream,
        )
        tool = tools["github_get_me"]

        seen: dict[str, str] = {}

        async def send(extra):
            seen.update(extra)
            return "ok"

        # The gateway call adds this call's identity (a gateway without a bearer audience
        # identifies the user per call) and the upstream headers.
        await tool._gateway_call(send, listed_name="github_get_me")
        assert seen == {"Authorization": "Bearer tok-gw", "x-mcp-github-authorization": "Bearer upstream"}
        # Once for the listing (a gateway may need the credential to list) and once for the call.
        assert [c[0] for c in calls] == ["github", "github"]

    @pytest.mark.asyncio
    async def test_white_list_takes_keys(self):
        gateways = GatewayRegistry([_Gateway("gw", ["github"])])
        oauth2 = AsyncMock()
        oauth2.exchange_token = AsyncMock(return_value="tok")
        service = ToolDiscoveryService(_settings(), oauth2, gateways=gateways)

        async def fake_fetch(**kw):
            return _catalogue(["github_get_me", "github_delete_repo"])

        with patch("app.core.discovery.fetch_catalogue", side_effect=fake_fetch):
            tools = await service.discover_tools("user-token", white_list=["github/get_me"])
        assert [t.name for t in tools] == ["github_get_me"]


def _tool(name: str, ref: str | None = None, server: str | None = None):
    tool = Mock()
    tool.name = name
    tool.metadata = {"server_name": server, "tool_ref": ref} if ref else ({"server_name": server} if server else None)
    return tool


class TestOrchestratorWhitelist:
    def test_stored_keys_select_registry_tools_by_identity(self):
        user_config = UserConfig(
            user_id="u",
            user_sub="s",
            name="n",
            email="e@example.com",
            access_token=SecretStr("t"),
            tools=[
                _tool("github_get_me", "github/get_me", "github"),
                _tool("github_delete_repo", "github/delete_repo", "github"),
                _tool("jira_list", "jira/list", "jira"),
            ],
            tool_names=["github/get_me", "jira_list"],  # a key, and one name the migration could not split
        )
        context = build_runtime_context(user_config)
        assert context.whitelisted_tool_names == {"github_get_me", "jira_list"}
