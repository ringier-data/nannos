"""ADR-0018 agent-side seam: whitelists by (server, tool) key, risk identity, per-call identity.

Covers ``agent_common.core.tool_gateways`` and the sub-agent discovery built on it
(``DynamicLocalAgentRunnable._discover_mcp_tools``).
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langchain_core.tools import StructuredTool
from ringier_a2a_sdk.tools import DirectGateway, GatanaGateway, GatewayRegistry, ToolRef

from agent_common.a2a.models import LocalLangGraphSubAgentConfig
from agent_common.agents.dynamic_agent import DynamicLocalAgentRunnable
from agent_common.core import tool_gateways
from agent_common.core.tool_catalogue import build_server_catalogue, make_catalogue_tool
from agent_common.core.tool_gateways import (
    bypass_rule_key,
    default_upstream_headers,
    gateway_interceptor,
    risk_identity,
    select_by_entries,
    set_default_upstream_headers,
    tool_key,
)


def _tool(name: str, ref: str | None = None, server: str | None = None) -> StructuredTool:
    metadata: dict[str, Any] = {}
    if server:
        metadata["server_name"] = server
    if ref:
        metadata["tool_ref"] = ref
    return StructuredTool.from_function(func=lambda: None, name=name, description="d", metadata=metadata)


class Req(SimpleNamespace):
    def override(self, **kw: Any) -> Req:
        return Req(**{**self.__dict__, **kw})


class TestSelection:
    def test_keys_select_by_identity_and_console_names_by_name(self):
        tools = [
            _tool("github_get_me", "github/get_me", "github"),
            _tool("alloy-riad_getHealth", "alloy-riad/getHealth", "alloy-riad"),
            _tool("console_create_skill", server="console"),
        ]
        selected, unmatched = select_by_entries(["github/get_me", "console_create_skill", "jira/x"], tools)
        assert set(selected) == {"github_get_me", "console_create_skill"}
        assert unmatched == {"jira/x"}

    def test_unmigrated_name_still_selects(self):
        selected, _ = select_by_entries(["github_get_me"], [_tool("github_get_me", "github/get_me", "github")])
        assert set(selected) == {"github_get_me"}

    def test_a_key_never_selects_by_model_name(self):
        # A direct server's tool exposed as "github_get_me" is not "github/get_me".
        selected, _ = select_by_entries(["github/get_me"], [_tool("github_get_me", "cockpit/github_get_me", "cockpit")])
        assert selected == {}

    def test_folded_key_matches_dotted_upstream(self):
        tool = _tool("atp_okrs_v1_search", "atp/okrs.v1.search", "atp")
        assert select_by_entries(["atp/okrs_v1_search"], [tool])[0] == {"atp_okrs_v1_search": tool}

    def test_tool_key(self):
        assert tool_key(_tool("github_get_me", "github/get_me")) == "github/get_me"
        assert tool_key(_tool("console_x")) == "console_x"


class TestRiskIdentity:
    def test_gateway_tool_is_keyed_by_server_and_upstream_name(self):
        tool = _tool("github_get_me", "github/get_me", "github")
        assert risk_identity("github_get_me", "github", tool) == ("get_me", "github")
        assert bypass_rule_key("github_get_me", "github", tool) == "get_me::github"

    def test_same_identity_without_the_instance(self):
        # The bypass check may only know the name and server; the Gatana naming gives the same key.
        assert risk_identity("github_get_me", "github") == ("get_me", "github")
        assert risk_identity("alloy-riad_getHealth", "alloy-riad") == ("getHealth", "alloy-riad")

    def test_dotted_tool_is_folded(self):
        tool = _tool("atp_okrs_v1_search", "atp/okrs.v1.search", "atp")
        assert risk_identity("atp_okrs_v1_search", "atp", tool) == ("okrs_v1_search", "atp")

    def test_console_and_local_tools_are_unchanged(self):
        assert risk_identity("console_create_skill", "console") == ("console_create_skill", "console")
        assert risk_identity("docstore_search", "_self") == ("docstore_search", "_self")

    def test_direct_server_tool(self):
        tool = _tool("get_campaign", "cockpit/get_campaign", "cockpit")
        assert risk_identity("get_campaign", "cockpit", tool) == ("get_campaign", "cockpit")
        assert risk_identity("get_campaign", "cockpit") == ("get_campaign", "cockpit")


class TestInterceptor:
    @pytest.mark.asyncio
    async def test_gatana_identity_and_upstream_headers_per_call(self):
        minted: list[str] = []

        async def token_for(audience: str) -> str:
            minted.append(audience)
            return f"tok-{len(minted)}"

        async def upstream(server: str, user_ctx: Any) -> dict[str, str]:
            return {"x-mcp-github-authorization": f"Bearer up-{user_ctx}"}

        interceptor = gateway_interceptor(
            GatanaGateway(url="https://gw/mcp"), "github", token_for, upstream_headers=upstream, user_ctx="u1"
        )
        seen: list[dict[str, str]] = []

        async def handler(req: Req) -> str:
            seen.append(dict(req.headers))
            return "ok"

        await interceptor(Req(server_name="github", headers={"x-nannos-context": "c"}), handler)
        await interceptor(Req(server_name="github", headers=None), handler)
        assert minted == ["gatana", "gatana"], "identity is evaluated per call"
        assert seen[0] == {
            "x-nannos-context": "c",
            "Authorization": "Bearer tok-1",
            "x-mcp-github-authorization": "Bearer up-u1",
        }
        assert seen[1]["Authorization"] == "Bearer tok-2"

    @pytest.mark.asyncio
    async def test_direct_server_adds_nothing_by_default(self):
        gw = DirectGateway([{"slug": "cockpit", "url": "http://c/mcp", "headers": {"Authorization": "Bearer s"}}])
        interceptor = gateway_interceptor(gw, "cockpit", AsyncMock(return_value="unused"))
        req = Req(server_name="cockpit", headers=None)
        handler = AsyncMock(return_value="ok")
        await interceptor(req, handler)
        handler.assert_awaited_once_with(req)  # untouched: the connection carries the static credential

    def test_process_default_provider(self):
        from ringier_a2a_sdk.tools import no_upstream_headers

        assert default_upstream_headers() is no_upstream_headers

        async def provider(server, user_ctx):
            return {}

        try:
            set_default_upstream_headers(provider)
            assert default_upstream_headers() is provider
        finally:
            set_default_upstream_headers(None)
        assert tool_gateways.default_upstream_headers() is no_upstream_headers


def _catalogue(server: str, names: list[str]):
    return build_server_catalogue(
        server,
        [
            make_catalogue_tool(server_name=server, name=n, description="d", input_schema={"type": "object"})
            for n in names
        ],
        source="stateless",
    )


class TestSubAgentDiscovery:
    """A sub-agent resolves keys on the server's own endpoint of the gateway that serves it."""

    def _runnable(self, mcp_tools: list[str], *, gateways: GatewayRegistry, provider: Any = None, upstream=None):
        oauth2_client = MagicMock()
        oauth2_client.exchange_token = AsyncMock(side_effect=lambda **kw: f"tok-{kw['target_client_id']}")
        config = LocalLangGraphSubAgentConfig(
            type="langgraph", name="g", description="x", system_prompt="x", mcp_tools=mcp_tools
        )
        return DynamicLocalAgentRunnable(
            config=config,
            model=MagicMock(),
            oauth2_client=oauth2_client,
            user_token="user-token",
            gateways=gateways,
            token_provider=provider,
            upstream_headers=upstream,
        )

    @pytest.mark.asyncio
    async def test_keys_list_their_server_and_carry_their_ref(self):
        gateways = GatewayRegistry(
            [
                GatanaGateway(url="https://gw.example/mcp"),
                DirectGateway([{"slug": "cockpit", "url": "http://cockpit/mcp", "headers": {"X-Key": "k"}}]),
            ]
        )
        runnable = self._runnable(["github/get_me", "cockpit/get_campaign"], gateways=gateways)
        catalogues = {
            "https://gw.example/mcp?includeOnlyServerSlugs=github": _catalogue("x", ["github_get_me", "github_other"]),
            "http://cockpit/mcp": _catalogue("x", ["get_campaign", "delete_campaign"]),
        }
        listed: dict[str, Any] = {}

        async def fake_fetch(*, server_slug, url, headers, http_client, session_factory, **kw):
            listed[url] = headers
            return catalogues[url]

        with (
            patch("agent_common.agents.dynamic_agent.fetch_catalogue", side_effect=fake_fetch),
            patch("agent_common.agents.dynamic_agent.MultiServerMCPClient") as client_cls,
        ):
            client_cls.return_value.callbacks = None
            tools = {t.name: t for t in await runnable._discover_mcp_tools()}

        assert set(tools) == {"github_get_me", "get_campaign"}, "model-facing names are today's"
        assert tools["github_get_me"].metadata["tool_ref"] == "github/get_me"
        assert tools["github_get_me"].metadata["server_name"] == "github"
        assert tools["get_campaign"].metadata["tool_ref"] == "cockpit/get_campaign"
        assert listed["https://gw.example/mcp?includeOnlyServerSlugs=github"] == {"Authorization": "Bearer tok-gatana"}
        assert listed["http://cockpit/mcp"] == {"X-Key": "k"}, "a direct server lists with its static headers only"

    @pytest.mark.asyncio
    async def test_unmigrated_names_still_use_the_aggregate_endpoint(self):
        runnable = self._runnable(
            ["github_get_me"], gateways=GatewayRegistry([GatanaGateway(url="https://gw.example/mcp")])
        )
        urls: list[str] = []

        async def fake_fetch(*, server_slug, url, headers, http_client, session_factory, **kw):
            urls.append(url)
            return _catalogue("gatana", ["github_get_me", "jira_x"])

        with (
            patch("agent_common.agents.dynamic_agent.fetch_catalogue", side_effect=fake_fetch),
            patch("agent_common.agents.dynamic_agent.MultiServerMCPClient") as client_cls,
        ):
            client_cls.return_value.callbacks = None
            (tool,) = await runnable._discover_mcp_tools()
        assert urls == ["https://gw.example/mcp"]
        assert tool.name == "github_get_me"

    @pytest.mark.asyncio
    async def test_pre_resolved_tools_are_matched_by_key(self):
        held = _tool("github_get_me", "github/get_me", "github")
        runnable = self._runnable(["github/get_me"], gateways=GatewayRegistry([GatanaGateway(url="https://gw/mcp")]))
        runnable.pre_resolved_tools = {"github_get_me": held}
        with patch("agent_common.agents.dynamic_agent.MultiServerMCPClient") as client_cls:
            (tool,) = await runnable._discover_mcp_tools()
        client_cls.assert_not_called()
        assert tool.name == "github_get_me"

    @pytest.mark.asyncio
    async def test_provider_mode_tools_are_token_free_and_add_upstream_headers(self):
        from agent_common.core.token_provider import UserTokenProvider

        async def exchange(*, subject_token, target_client_id, requested_scopes):
            return f"tok-{target_client_id}"

        provider = UserTokenProvider("user-token", exchange)
        calls: list[tuple[str, Any]] = []

        async def upstream(server: str, user_ctx: Any) -> dict[str, str]:
            calls.append((server, user_ctx))
            return {"x-upstream": "1"}

        runnable = self._runnable(
            ["github/get_me"],
            gateways=GatewayRegistry([GatanaGateway(url="https://gw.example/mcp")]),
            provider=provider,
            upstream=upstream,
        )

        async def fake_fetch(**kw):
            return _catalogue("x", ["github_get_me"])

        with (
            patch("agent_common.agents.dynamic_agent.fetch_catalogue", side_effect=fake_fetch),
            patch("agent_common.agents.dynamic_agent.MultiServerMCPClient") as client_cls,
        ):
            client_cls.return_value.callbacks = None
            (tool,) = await runnable._discover_mcp_tools()

        assert "headers" not in tool._connection, "no credential on the tool's connection"
        seen: dict[str, str] = {}

        async def handler(req: Req) -> str:
            seen.update(req.headers)
            return "ok"

        await tool._interceptors[0](Req(server_name="github", headers=None), handler)
        assert seen == {"Authorization": "Bearer tok-gatana", "x-upstream": "1"}
        # Asked once for the listing (a gateway may need the credential to list) and once per call.
        assert calls == [("github", provider), ("github", provider)]

    @pytest.mark.asyncio
    async def test_ref_derivation_matches_tool_ref(self):
        # The stored key and the gateway's translation agree (no ad-hoc parsing).
        gw = GatanaGateway(url="https://gw/mcp")
        assert gw.tool_ref("github", "github_get_me") == ToolRef.parse("github/get_me")


class TestBypassRules:
    def test_migrated_bypass_key_covers_the_gatana_named_call(self):
        from agent_common.middleware.conditional_hitl import ConditionalHumanInTheLoopMiddleware as M

        rules = {"get_me::github": {"bypass_all": True}}
        assert M._is_bypassed("github_get_me", "github", {}, rules)
        assert not M._is_bypassed("github_get_you", "github", {}, rules)
        assert M._is_bypassed("console_x", "console", {}, {"console_x::console": {"bypass_all": True}})

    def test_new_bypass_rules_are_written_under_the_identity(self):
        from agent_common.middleware.conditional_hitl import ConditionalHumanInTheLoopMiddleware as M

        ctx = SimpleNamespace(tool_bypass_rules={}, _pending_bypass_rules=[])
        M._apply_bypass_rule("github_get_me", "github", True, None, ctx)
        assert set(ctx.tool_bypass_rules) == {"get_me::github"}
        assert ctx._pending_bypass_rules[0]["key"] == "get_me::github"
