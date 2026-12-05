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
from ringier_a2a_sdk.tools import GatanaGateway, GatewayRegistry, ToolRef

from agent_common.a2a.models import LocalLangGraphSubAgentConfig
from agent_common.agents.dynamic_agent import DynamicLocalAgentRunnable
from agent_common.core import tool_gateways
from agent_common.core.tool_catalogue import build_server_catalogue, make_catalogue_tool
from agent_common.core.tool_gateways import (
    bypass_rule_key,
    default_upstream_headers,
    gateway_call,
    gateway_connection,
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
        # A server's tool exposed unprefixed as "github_get_me" is not "github/get_me".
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

    def test_unprefixed_server_tool(self):
        tool = _tool("get_campaign", "cockpit/get_campaign", "cockpit")
        assert risk_identity("get_campaign", "cockpit", tool) == ("get_campaign", "cockpit")
        assert risk_identity("get_campaign", "cockpit") == ("get_campaign", "cockpit")


class TestGatewayCall:
    """What a gateway call adds to the tool's connection, per call."""

    @staticmethod
    def _recording_send():
        seen: list[dict[str, str]] = []

        async def send(extra):
            seen.append(dict(extra))
            return "ok"

        return send, seen

    @pytest.mark.asyncio
    async def test_gatana_identity_is_in_the_auth_slot_and_upstream_headers_are_per_call(self):
        from ringier_a2a_sdk.utils.mcp_client import McpAuth

        token_for = AsyncMock(side_effect=AssertionError("Gatana's bearer is minted by the auth slot, not here"))

        async def upstream(server: str, user_ctx: Any) -> dict[str, str]:
            return {"x-mcp-github-authorization": f"Bearer up-{user_ctx}", "Authorization": "Bearer nope"}

        gateway = GatanaGateway(url="https://gw/mcp")
        auth = McpAuth(AsyncMock(return_value="tok"))
        connection = gateway_connection(gateway, "github", bearer_auth_for=lambda audience: auth)
        assert connection == {"url": "https://gw/mcp?includeOnlyServerSlugs=github", "auth": auth}
        call = gateway_call(gateway, "github", token_for, upstream_headers=upstream, user_ctx="u1")
        send, seen = self._recording_send()
        assert await call(send, listed_name="github_get_me") == "ok"
        assert await call(send, listed_name="github_get_me") == "ok"
        # Upstream headers never replace the Authorization the auth slot sets.
        assert seen == [{"x-mcp-github-authorization": "Bearer up-u1"}] * 2

    @pytest.mark.asyncio
    async def test_litellm_identity_is_a_per_call_header(self):
        from ringier_a2a_sdk.tools import LiteLLMGateway, LiteLLMUserAccess

        keys = iter(["sk-1", "sk-2"])

        async def key_source(token_for):
            await token_for("agent-console")
            return LiteLLMUserAccess(api_key=next(keys), servers=("crm",))

        gateway = LiteLLMGateway(url="http://proxy:4000", key_source=key_source)
        connection = gateway_connection(gateway, "crm", bearer_auth_for=lambda a: None)
        assert connection == {"url": "http://proxy:4000/mcp/crm"}, "no bearer audience: no auth slot"
        call = gateway_call(gateway, "crm", AsyncMock(return_value="exchanged"))
        send, seen = self._recording_send()
        await call(send, listed_name="crm-search")
        await call(send, listed_name="crm-search")
        assert seen == [{"x-litellm-api-key": "Bearer sk-1"}, {"x-litellm-api-key": "Bearer sk-2"}]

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
        gateways = GatewayRegistry([GatanaGateway(url="https://gw.example/mcp")])
        runnable = self._runnable(["github/get_me", "cockpit/get_campaign"], gateways=gateways)
        catalogues = {
            "https://gw.example/mcp?includeOnlyServerSlugs=github": _catalogue("x", ["github_get_me", "github_other"]),
            "https://gw.example/mcp?includeOnlyServerSlugs=cockpit": _catalogue(
                "x", ["cockpit_get_campaign", "cockpit_delete_campaign"]
            ),
        }
        listed: dict[str, Any] = {}

        async def fake_fetch(*, server_slug, url, headers, http_client, session_factory, **kw):
            listed[url] = headers
            return catalogues[url]

        with patch("agent_common.agents.dynamic_agent.fetch_catalogue", side_effect=fake_fetch):
            tools = {t.name: t for t in await runnable._discover_mcp_tools()}

        assert set(tools) == {"github_get_me", "cockpit_get_campaign"}, "model-facing names are today's"
        assert tools["github_get_me"].metadata["tool_ref"] == "github/get_me"
        assert tools["github_get_me"].metadata["server_name"] == "github"
        assert tools["cockpit_get_campaign"].metadata["tool_ref"] == "cockpit/get_campaign"
        assert listed["https://gw.example/mcp?includeOnlyServerSlugs=github"] == {"Authorization": "Bearer tok-gatana"}

    @pytest.mark.asyncio
    async def test_unmigrated_names_still_use_the_aggregate_endpoint(self):
        runnable = self._runnable(
            ["github_get_me"], gateways=GatewayRegistry([GatanaGateway(url="https://gw.example/mcp")])
        )
        urls: list[str] = []

        async def fake_fetch(*, server_slug, url, headers, http_client, session_factory, **kw):
            urls.append(url)
            return _catalogue("gatana", ["github_get_me", "jira_x"])

        with patch("agent_common.agents.dynamic_agent.fetch_catalogue", side_effect=fake_fetch):
            (tool,) = await runnable._discover_mcp_tools()
        assert urls == ["https://gw.example/mcp"]
        assert tool.name == "github_get_me"

    @pytest.mark.asyncio
    async def test_the_litellm_aggregate_listing_carries_each_servers_upstream_credential(self):
        """Unmigrated names list on LiteLLM's aggregate endpoint: an upstream that wants a login
        to list (GitHub) is listed only with the user's token for it, so each of the user's
        servers adds its credential header, as a call would."""
        from ringier_a2a_sdk.tools import LiteLLMGateway, LiteLLMUserAccess

        from agent_common.core.token_provider import UserTokenProvider

        async def exchange(*, subject_token, target_client_id, requested_scopes):
            return f"tok-{target_client_id}"

        async def key_source(token_for):
            return LiteLLMUserAccess(api_key="sk-user", servers=("github", "hello"))

        async def upstream(server: str, user_ctx: Any) -> dict[str, str]:
            return {f"x-mcp-{server}-authorization": "Bearer up"} if server == "github" else {}

        runnable = self._runnable(
            ["github_get_me"],
            gateways=GatewayRegistry([LiteLLMGateway(url="http://proxy", key_source=key_source)]),
            provider=UserTokenProvider("user-token", exchange),
            upstream=upstream,
        )
        listed: list[dict[str, str]] = []

        async def fake_fetch(*, server_slug, url, headers, http_client, session_factory, **kw):
            listed.append(headers)
            return _catalogue("litellm", ["github-get_me"])

        with patch("agent_common.agents.dynamic_agent.fetch_catalogue", side_effect=fake_fetch):
            await runnable._discover_mcp_tools()
        assert listed == [{"x-litellm-api-key": "Bearer sk-user", "x-mcp-github-authorization": "Bearer up"}]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("granted", [True, False])
    async def test_a_key_two_gateways_serve_lists_on_the_users_copy(self, granted):
        """Gatana next to LiteLLM, both serving ``compression`` (the takeover by name): a user
        granted it on LiteLLM gets LiteLLM's copy, anyone else keeps Gatana's."""
        from ringier_a2a_sdk.tools import GatewayServer, LiteLLMGateway, LiteLLMUserAccess

        async def key_source(token_for):
            return LiteLLMUserAccess(api_key="sk-user", servers=("compression",) if granted else ())

        gatana = GatanaGateway(url="https://gw.example/mcp")
        gatana.list_servers = AsyncMock(return_value=[GatewayServer(slug="compression", gateway="gatana")])
        litellm = LiteLLMGateway(url="http://proxy", key_source=key_source)
        runnable = self._runnable(["compression/search"], gateways=GatewayRegistry([gatana, litellm]))
        urls: list[str] = []

        async def fake_fetch(*, server_slug, url, headers, http_client, session_factory, **kw):
            urls.append(url)
            return _catalogue("x", ["compression-search" if "proxy" in url else "compression_search"])

        with patch("agent_common.agents.dynamic_agent.fetch_catalogue", side_effect=fake_fetch):
            (tool,) = await runnable._discover_mcp_tools()
        expected = "http://proxy/mcp/compression" if granted else "https://gw.example/mcp?includeOnlyServerSlugs=compression"
        assert urls == [expected]
        assert tool.metadata["tool_ref"] == "compression/search"

    @pytest.mark.asyncio
    async def test_a_whitelisted_server_to_connect_first_is_its_stand_in(self):
        from ringier_a2a_sdk.auth.need_credentials import NeedCredentials, NeedCredentialsError
        from ringier_a2a_sdk.tools import LiteLLMGateway, LiteLLMUserAccess

        from agent_common.core.connect_placeholder import is_connect_placeholder
        from agent_common.core.token_provider import UserTokenProvider

        async def exchange(*, subject_token, target_client_id, requested_scopes):
            return f"tok-{target_client_id}"

        async def key_source(token_for):
            return LiteLLMUserAccess(api_key="sk-user", servers=("github",))

        need = NeedCredentials(server="github", reason="not_connected", holder="nannos")

        async def upstream(server: str, user_ctx: Any) -> dict[str, str]:
            raise NeedCredentialsError(need)

        runnable = self._runnable(
            ["github/get_me"],
            gateways=GatewayRegistry([LiteLLMGateway(url="http://proxy", key_source=key_source)]),
            provider=UserTokenProvider("user-token", exchange),
            upstream=upstream,
        )
        with patch("agent_common.agents.dynamic_agent.fetch_catalogue") as fetch:
            (tool,) = await runnable._discover_mcp_tools()
        fetch.assert_not_called()
        assert is_connect_placeholder(tool) and tool.name == "connect_github"

    @pytest.mark.asyncio
    async def test_pre_resolved_tools_are_matched_by_key(self):
        held = _tool("github_get_me", "github/get_me", "github")
        runnable = self._runnable(["github/get_me"], gateways=GatewayRegistry([GatanaGateway(url="https://gw/mcp")]))
        runnable.pre_resolved_tools = {"github_get_me": held}
        with patch("agent_common.agents.dynamic_agent.fetch_catalogue") as fetch:
            (tool,) = await runnable._discover_mcp_tools()
        fetch.assert_not_called()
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

        with patch("agent_common.agents.dynamic_agent.fetch_catalogue", side_effect=fake_fetch):
            (tool,) = await runnable._discover_mcp_tools()

        from ringier_a2a_sdk.utils.mcp_client import McpAuth

        assert "headers" not in tool._connection, "no credential on the tool's connection"
        assert isinstance(tool._connection["auth"], McpAuth), "the bearer is minted per request in the auth slot"
        assert await tool._connection["auth"].token(None) == "tok-gatana"
        seen: dict[str, str] = {}

        async def send(extra):
            seen.update(extra)
            return "ok"

        await tool._gateway_call(send, listed_name="github_get_me")
        assert seen == {"x-upstream": "1"}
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
