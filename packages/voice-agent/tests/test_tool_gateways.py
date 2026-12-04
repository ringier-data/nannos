"""The voice agent on the tool-gateway seam and Nannos-held connections (ADR-0018).

Servers of a gateway without an aggregate endpoint (direct servers) get MCP sessions of
their own; everything else goes through the aggregate endpoint exactly as before. A
server whose logins Nannos holds is called with the caller's upstream token from the
Contract-4 provider, a missing connection is the same ``mcp_auth_failed`` (SMS) event as
a gateway's refusal, and a rejected token is refreshed and the call re-run once.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import httpx2
import pytest
from ringier_a2a_sdk.auth.need_credentials import NeedCredentials, NeedCredentialsError, NeedCredentialsReason
from ringier_a2a_sdk.tools import NannosConnectionsProvider, build_gateways

from voice_agent import tool_gateways
from voice_agent.a2a_agent import VoiceAgent
from voice_agent.agent import GeminiLiveAgent, ToolSession
from voice_agent.tool_gateways import (
    ServerEndpoint,
    UpstreamCredentialsAuth,
    VoiceUserTokens,
    plan_call,
    server_endpoints,
)

DIRECT = json.dumps([{"slug": "fn", "url": "http://fn.test/mcp"}])
NANNOS_DIRECT = '[{"name": "direct", "connections_holder": "nannos"}, "gatana"]'
MARKER = json.dumps({"errorCode": "credentials-rejected", "message": "no"})


@pytest.fixture(autouse=True)
def fresh_registry():
    tool_gateways.reset_for_tests()
    yield
    tool_gateways.reset_for_tests()


def _registry():
    return build_gateways(names=NANNOS_DIRECT, gatana_url="https://gw.test/mcp", direct_servers=DIRECT)


def _text(value: str) -> SimpleNamespace:
    return SimpleNamespace(type="text", text=value)


class Provider:
    """A refreshable Contract-4 provider; ``connected=False`` raises need-credentials."""

    def __init__(self, connected: bool = True) -> None:
        self.connected = connected
        self.current = 1
        self.refreshes = 0

    async def __call__(self, server: str, user_ctx: Any) -> dict[str, str]:
        if not self.connected:
            raise NeedCredentialsError(
                NeedCredentials(
                    server=server,
                    reason=NeedCredentialsReason.NOT_CONNECTED,
                    holder="nannos",
                    connect_url=f"https://console.test/api/v1/connections/{server}/authorize",
                )
            )
        return {"Authorization": f"Bearer t-{self.current}"}

    async def refresh(self, server: str, user_ctx: Any) -> dict[str, str]:
        self.refreshes += 1
        self.current += 1
        return await self(server, user_ctx)


class TestPlan:
    def test_direct_servers_get_their_own_session_and_the_rest_the_aggregate(self):
        plan = plan_call(_registry(), ["fn/search", "github/get_me", "gcal_list_events"])
        assert plan.aggregate is True
        assert [(g.name, s) for g, s in plan.servers] == [("direct", "fn")]

    def test_only_direct_servers_need_no_aggregate(self):
        plan = plan_call(_registry(), ["fn/search"])
        assert plan.aggregate is False and len(plan.servers) == 1

    def test_without_tool_gateways_everything_is_the_aggregate_as_before(self):
        plan = plan_call(build_gateways(gatana_url="https://gw.test/mcp"), ["fn/search", "gcal_list_events"])
        assert plan.aggregate is True and plan.servers == ()

    @pytest.mark.asyncio
    async def test_a_direct_endpoint_carries_its_static_headers_and_asks_for_no_identity(self):
        registry = build_gateways(
            names="direct", direct_servers=json.dumps([{"slug": "fn", "url": "http://fn/mcp", "headers": {"x-k": "v"}}])
        )
        [endpoint] = await server_endpoints(plan_call(registry, ["fn/search"]))
        assert (endpoint.server, endpoint.url, endpoint.headers) == ("fn", "http://fn/mcp", {"x-k": "v"})


class TestCallSetup:
    async def _create(self, monkeypatch, mcp_tools: list[str]):
        monkeypatch.setenv("TOOL_GATEWAYS", NANNOS_DIRECT)
        monkeypatch.setenv("MCP_GATEWAY_URL", "https://gw.test/mcp")
        monkeypatch.setenv("MCP_DIRECT_SERVERS", DIRECT)
        monkeypatch.setenv("CONSOLE_BACKEND_URL", "http://console-backend")
        voice = VoiceAgent()
        voice._credential_injector = MagicMock(get_headers=AsyncMock(return_value={"Authorization": "Bearer gw"}))
        with (
            patch("voice_agent.a2a_agent.GeminiLiveAgent") as live_cls,
            patch("voice_agent.a2a_agent._MCP_GATEWAY_URL", "https://gw.test/mcp"),
        ):
            live_cls.return_value.run = AsyncMock()
            await voice._create_audio_session(
                session_key="k", system_prompt=None, voice_name=None, mcp_tools=mcp_tools, access_token="user-tok"
            )
        return voice, live_cls.call_args.kwargs

    @pytest.mark.asyncio
    async def test_a_nannos_held_direct_server_gets_a_session_and_the_provider(self, monkeypatch):
        voice, kwargs = await self._create(monkeypatch, ["fn/search"])
        assert kwargs["mcp_gateway_url"] is None and kwargs["mcp_headers"] is None
        voice._credential_injector.get_headers.assert_not_called()  # no gateway token to mint
        [endpoint] = kwargs["mcp_endpoints"]
        assert (endpoint.server, endpoint.url) == ("fn", "http://fn.test/mcp")
        assert isinstance(kwargs["upstream_headers"], NannosConnectionsProvider)
        assert kwargs["user_ctx"].subject_token == "user-tok"

    @pytest.mark.asyncio
    async def test_gatana_tools_still_go_through_the_aggregate_endpoint(self, monkeypatch):
        _, kwargs = await self._create(monkeypatch, ["github/get_me"])
        assert kwargs["mcp_gateway_url"] == "https://gw.test/mcp"
        assert kwargs["mcp_headers"] == {"Authorization": "Bearer gw"}
        assert kwargs["mcp_endpoints"] == [] and kwargs["upstream_headers"] is None


def _direct_session(results: list[Any]) -> tuple[ToolSession, MagicMock]:
    session = MagicMock()
    session.list_tools_mcp = AsyncMock(
        return_value=SimpleNamespace(
            tools=[
                SimpleNamespace(name="search", description="d", input_schema={}, annotations=None),
                SimpleNamespace(name="other", description="d", input_schema={}, annotations=None),
            ]
        )
    )
    session.call_tool_mcp = AsyncMock(side_effect=results)
    gateway = _registry().get("direct")
    endpoint = ServerEndpoint(gateway=gateway, server="fn", url="http://fn.test/mcp")
    return ToolSession(session, endpoint), session


async def _call(provider: Provider, results: list[Any]) -> tuple[str, list[dict], MagicMock, GeminiLiveAgent]:
    tool_session, session = _direct_session(results)
    agent = GeminiLiveAgent(tool_map={}, mcp_tool_filter=["fn/search"], upstream_headers=provider, user_ctx=object())
    events: asyncio.Queue[dict] = asyncio.Queue()
    with patch("voice_agent.agent._score_tool_risk", AsyncMock(return_value=0.0)):
        await agent._init_mcp_tools([tool_session], events, MagicMock())
    reply = await agent.tool_map["search"]({"q": "x"})
    drained = []
    while not events.empty():
        drained.append(events.get_nowait())
    return reply, drained, session, agent


class TestNannosHeldCalls:
    @pytest.mark.asyncio
    async def test_tools_of_a_server_session_are_selected_by_key(self):
        _, _, _, agent = await _call(Provider(), [SimpleNamespace(is_error=False, content=[_text("ok")])])
        assert "search" in agent.tool_map and "other" not in agent.tool_map
        assert agent.unknown_tools == {}

    @pytest.mark.asyncio
    async def test_not_connected_is_the_sms_ask_with_the_connect_link_and_no_call(self):
        reply, events, session, _ = await _call(Provider(connected=False), [])
        assert reply.startswith("TOOL_AUTH_REQUIRED")
        assert events[0]["type"] == "mcp_auth_failed"
        assert events[0]["authorize_url"] == "https://console.test/api/v1/connections/fn/authorize"
        session.call_tool_mcp.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_rejected_token_is_refreshed_and_the_call_re_run_once(self):
        provider = Provider()
        reply, events, session, _ = await _call(
            provider,
            [
                SimpleNamespace(is_error=True, content=[_text(MARKER)]),
                SimpleNamespace(is_error=False, content=[_text("ok")]),
            ],
        )
        assert reply == "ok" and events == []
        assert session.call_tool_mcp.await_count == 2 and provider.refreshes == 1


class TestUpstreamAuth:
    @pytest.mark.asyncio
    async def test_each_request_carries_the_current_token(self):
        provider = Provider()
        seen: list[str | None] = []

        def handler(request: httpx2.Request) -> httpx2.Response:
            seen.append(request.headers.get("authorization"))
            return httpx2.Response(200)

        auth = UpstreamCredentialsAuth("fn", provider, object())
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler), auth=auth) as client:
            await client.post("http://fn.test/mcp")
            await provider.refresh("fn", None)
            await client.post("http://fn.test/mcp")
        assert seen == ["Bearer t-1", "Bearer t-2"]

    @pytest.mark.asyncio
    async def test_the_token_leaves_the_request_once_it_is_sent(self):
        """httpx2 attaches the request to the errors it raises: they must not carry the token."""

        def handler(request: httpx2.Request) -> httpx2.Response:
            assert request.headers.get("authorization") == "Bearer t-1"
            return httpx2.Response(500)

        auth = UpstreamCredentialsAuth("fn", Provider(), object())
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler), auth=auth) as client:
            response = await client.post("http://fn.test/mcp")
        with pytest.raises(httpx2.HTTPStatusError) as exc:
            response.raise_for_status()
        assert "authorization" not in exc.value.request.headers

    @pytest.mark.asyncio
    async def test_a_user_who_is_not_connected_still_lists(self):
        seen: list[str | None] = []

        def handler(request: httpx2.Request) -> httpx2.Response:
            seen.append(request.headers.get("authorization"))
            return httpx2.Response(200)

        auth = UpstreamCredentialsAuth("fn", Provider(connected=False), object())
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler), auth=auth) as client:
            await client.post("http://fn.test/mcp")
        assert seen == [None]

    @pytest.mark.asyncio
    async def test_the_callers_token_is_exchanged_once_per_audience(self):
        oidc = MagicMock(exchange_token=AsyncMock(return_value="exchanged"))
        tokens = VoiceUserTokens("user-tok", oidc)
        assert await tokens.get("agent-console") == "exchanged"
        assert await tokens.get("agent-console") == "exchanged"
        oidc.exchange_token.assert_awaited_once_with(subject_token="user-tok", target_client_id="agent-console")


# ------------------------------------------------------------------ the LiteLLM gateway (Amendment 1)

PROXY_401 = "Error: upstream authentication required (HTTP 401)"


def _litellm_registry(names: str = "litellm", servers: tuple[str, ...] = ("crm-api",)):
    from ringier_a2a_sdk.tools import LiteLLMUserAccess

    asked: list[str] = []

    async def key_source(token_for):
        asked.append(await token_for("agent-console"))
        return LiteLLMUserAccess(api_key="sk-user", servers=servers)

    registry = build_gateways(
        names=names,
        gatana_url="https://gw.test/mcp",
        litellm_url="http://proxy:4000",
        litellm_key_source=key_source,
    )
    return registry, asked


async def _exchanged(audience: str) -> str:
    return f"exchanged-{audience}"


class TestLiteLLM:
    @pytest.mark.asyncio
    async def test_litellm_servers_get_their_own_session_with_the_users_key(self):
        registry, asked = _litellm_registry()
        plan = plan_call(registry, ["crm-api/search"])
        assert plan.aggregate is False and [(g.name, s) for g, s in plan.servers] == [("litellm", "crm-api")]
        [endpoint] = await server_endpoints(plan, _exchanged)
        assert endpoint.url == "http://proxy:4000/mcp/crm_api"
        assert endpoint.headers == {"x-litellm-api-key": "Bearer sk-user"}
        assert not any(k.lower() == "authorization" for k in endpoint.headers)
        assert asked == ["exchanged-agent-console"]

    @pytest.mark.asyncio
    async def test_next_to_gatana_the_users_key_places_litellm_servers(self):
        registry, _ = _litellm_registry("gatana,litellm")
        keys = ["crm-api/search", "github/get_me", "gcal_list_events"]
        assert plan_call(registry, keys).servers == ()  # two dynamic gateways: unknown without listing
        owners = await tool_gateways.litellm_owners(registry, keys, _exchanged)
        assert list(owners) == ["crm-api"]
        plan = plan_call(registry, keys, owners)
        assert plan.aggregate is True  # github and the legacy name stay on Gatana's endpoint
        assert [(g.name, s) for g, s in plan.servers] == [("litellm", "crm-api")]
        # Without a caller (an inbound call) nothing is listed: everything as before.
        assert await tool_gateways.litellm_owners(registry, keys, None) == {}

    @pytest.mark.asyncio
    async def test_the_provider_sends_the_token_only_in_the_servers_litellm_header(self):
        registry, _ = _litellm_registry()

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"access_token": "up-crm", "expires_in": 3600})

        provider = NannosConnectionsProvider(
            console_backend_url="http://console-backend",
            console_audience="agent-console",
            gateways=registry,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )
        user = VoiceUserTokens("h.eyJzdWIiOiJ1LTEifQ.s", MagicMock(exchange_token=AsyncMock(return_value="ex")))
        seen: list[dict[str, str]] = []

        def tool_server(request: httpx2.Request) -> httpx2.Response:
            seen.append(dict(request.headers))
            return httpx2.Response(200)

        auth = UpstreamCredentialsAuth("crm-api", provider, user)
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(tool_server), auth=auth) as client:
            await client.post("http://proxy:4000/mcp/crm_api", headers={"x-litellm-api-key": "Bearer sk-user"})
        assert seen[0]["x-mcp-crm_api-authorization"] == "Bearer up-crm"
        assert seen[0]["x-litellm-api-key"] == "Bearer sk-user"
        assert "authorization" not in seen[0]

    @pytest.mark.asyncio
    async def test_a_proxy_401_on_a_read_only_tool_is_refreshed_and_re_run(self):
        registry, _ = _litellm_registry()
        gateway = registry.get("litellm")
        session = MagicMock()
        session.list_tools_mcp = AsyncMock(
            return_value=SimpleNamespace(
                tools=[
                    SimpleNamespace(
                        name="crm_api-search", description="d", input_schema={}, annotations={"readOnlyHint": True}
                    )
                ]
            )
        )
        session.call_tool_mcp = AsyncMock(
            side_effect=[
                SimpleNamespace(is_error=True, content=[_text(PROXY_401)]),
                SimpleNamespace(is_error=False, content=[_text("ok")]),
            ]
        )
        endpoint = ServerEndpoint(gateway=gateway, server="crm-api", url="http://proxy:4000/mcp/crm_api")
        provider = Provider()
        agent = GeminiLiveAgent(
            tool_map={}, mcp_tool_filter=["crm-api/search"], upstream_headers=provider, user_ctx=object()
        )
        events: asyncio.Queue[dict] = asyncio.Queue()
        with patch("voice_agent.agent._score_tool_risk", AsyncMock(return_value=0.0)):
            await agent._init_mcp_tools([ToolSession(session, endpoint)], events, MagicMock())
        name = gateway.model_name(gateway.tool_ref("crm-api", "crm_api-search"))
        reply = await agent.tool_map[name]({"q": "x"})
        assert reply == "ok" and events.empty()
        assert session.call_tool_mcp.await_count == 2 and provider.refreshes == 1
        assert session.call_tool_mcp.await_args.args[0] == "crm_api-search"

    @pytest.mark.asyncio
    async def test_call_setup_on_litellm_alone_mints_no_gatana_token(self, monkeypatch):
        registry, _ = _litellm_registry()
        monkeypatch.setattr(tool_gateways, "_registry", registry)
        monkeypatch.setenv("CONSOLE_BACKEND_URL", "http://console-backend")
        voice = VoiceAgent()
        voice._credential_injector = MagicMock(get_headers=AsyncMock(return_value={"Authorization": "Bearer gw"}))
        voice._oauth2_client = MagicMock(exchange_token=AsyncMock(return_value="ex"))
        with (
            patch("voice_agent.a2a_agent.GeminiLiveAgent") as live_cls,
            patch("voice_agent.a2a_agent._MCP_GATEWAY_URL", "https://gw.test/mcp"),
        ):
            live_cls.return_value.run = AsyncMock()
            await voice._create_audio_session(
                session_key="k", system_prompt=None, voice_name=None, mcp_tools=["crm-api/search"], access_token="t"
            )
        kwargs = live_cls.call_args.kwargs
        assert kwargs["mcp_gateway_url"] is None and kwargs["mcp_headers"] is None
        voice._credential_injector.get_headers.assert_not_called()
        [endpoint] = kwargs["mcp_endpoints"]
        assert (endpoint.server, endpoint.url) == ("crm-api", "http://proxy:4000/mcp/crm_api")
        assert endpoint.headers == {"x-litellm-api-key": "Bearer sk-user"}
        assert isinstance(kwargs["upstream_headers"], NannosConnectionsProvider)
