"""Gatana next to LiteLLM (the mixed mode servers migrate through, ADR-0018 point 1).

Both gateways list their servers dynamically, so configuration alone cannot say which one
serves a key: ``GatewayRegistry.gateway_for`` answers ``None``. console-backend then asks
per user, as the agents do (``tool_gateways.ServerOwners``):

* with the user's token (a watch check, the console's tool invoke) every gateway is listed
  for the user; a slug both serve goes to LiteLLM's copy when the user is granted it there
  (the takeover rule), else stays Gatana's;
* without one (the scheduled-job pre-flight, the in-process credentials provider) LiteLLM is
  asked in process which servers the user may reach, and the rest are Gatana's.
"""

from __future__ import annotations

import pytest
import respx
from ringier_a2a_sdk.tools import LiteLLMUserAccess

from console_backend.config import config
from console_backend.services import tool_gateways
from console_backend.services.connection_preflight import ConnectionPreflight
from console_backend.services.mcp_tool_client import prepare_call
from console_backend.services.tool_gateways import (
    LocalLiteLLMKeySource,
    ToolRoutingError,
    owners,
    resolve_tool,
    set_litellm_key_source,
    set_litellm_user_servers,
)

GATANA = "https://gatana.test/mcp"
GATANA_SERVERS = "https://gatana.test/api/v1/mcp-servers"
PROXY = "http://litellm-proxy.test"


@pytest.fixture(autouse=True)
def mixed(monkeypatch):
    monkeypatch.setattr(config.mcp_gateway, "url", GATANA)
    monkeypatch.setattr(config.mcp_gateway, "gateways", "gatana,litellm")
    monkeypatch.setattr(config.mcp_gateway, "litellm_mcp_url", PROXY)
    tool_gateways._build.cache_clear()

    class _Validator:
        async def validate(self, token):
            assert token == "console-token"
            return {"sub": "sub-1"}

    monkeypatch.setattr("console_backend.utils.jwt_validators.get_jwt_validator", lambda **_: _Validator())
    keys: list[str] = []
    user_servers: list[str] = []

    async def resolve(sub: str) -> LiteLLMUserAccess:
        keys.append(sub)
        return LiteLLMUserAccess(api_key="sk-user", servers=("fn_hello", "shared"))

    async def servers_for_user(user_id: str) -> tuple[str, ...]:
        user_servers.append(user_id)
        return ("fn_hello", "shared")

    set_litellm_key_source(LocalLiteLLMKeySource(resolve=resolve, cache_seconds=60))
    set_litellm_user_servers(servers_for_user)
    yield {"keys": keys, "user_servers": user_servers}
    set_litellm_key_source(None)
    set_litellm_user_servers(None)
    tool_gateways._build.cache_clear()


async def _token_for(audience: str) -> str:
    return {config.oidc.client_id: "console-token", config.mcp_gateway.client_id: "gatana-token"}[audience]


def _gatana_lists(mock: respx.MockRouter, *slugs: str):
    return mock.get(GATANA_SERVERS).respond(200, json={"servers": [{"slug": s, "isEnabled": True} for s in slugs]})


class TestWithTheUsersToken:
    @pytest.mark.asyncio
    async def test_each_key_goes_to_the_gateway_that_lists_its_server_for_the_user(self):
        with respx.mock() as mock:
            _gatana_lists(mock, "github")
            litellm = await resolve_tool("fn_hello/hello", user_id="u1", token_for=_token_for)
            gatana = await resolve_tool("github/get_me", user_id="u1", token_for=_token_for)
        assert litellm.gateway.name == "litellm" and litellm.call_name == "fn_hello-hello"
        assert gatana.gateway.name == "gatana" and gatana.call_name == "github_get_me"

    @pytest.mark.asyncio
    async def test_the_answer_is_cached_per_user(self, mixed):
        with respx.mock() as mock:
            listed = _gatana_lists(mock, "github")
            await resolve_tool("github/get_me", user_id="u1", token_for=_token_for)
            await resolve_tool("fn_hello/hello", user_id="u1", token_for=_token_for)
            assert listed.call_count == 1
            await resolve_tool("github/get_me", user_id="u2", token_for=_token_for)
            assert listed.call_count == 2

    @pytest.mark.asyncio
    async def test_a_server_both_serve_goes_to_the_nannos_copy_for_a_granted_user(self):
        with respx.mock() as mock:
            _gatana_lists(mock, "github", "shared")
            target = await resolve_tool("shared/do", user_id="u1", token_for=_token_for)
        assert target.gateway.name == "litellm" and target.call_name == "shared-do"

    @pytest.mark.asyncio
    async def test_a_user_not_granted_the_nannos_copy_keeps_gatanas(self):
        async def resolve(sub: str) -> LiteLLMUserAccess:
            return LiteLLMUserAccess(api_key="sk-other", servers=("fn_hello",))

        set_litellm_key_source(LocalLiteLLMKeySource(resolve=resolve, cache_seconds=60))
        with respx.mock() as mock:
            _gatana_lists(mock, "github", "shared")
            target = await resolve_tool("shared/do", user_id="u2", token_for=_token_for)
        assert target.gateway.name == "gatana" and target.call_name == "shared_do"

    @pytest.mark.asyncio
    async def test_a_server_no_gateway_lists_is_not_routed(self):
        with respx.mock() as mock:
            _gatana_lists(mock, "github")
            with pytest.raises(ToolRoutingError, match="'jira' is not available here"):
                await resolve_tool("jira/search", user_id="u1", token_for=_token_for)

    @pytest.mark.asyncio
    async def test_gatana_down_still_routes_what_litellm_serves(self):
        with respx.mock() as mock:
            mock.get(GATANA_SERVERS).respond(503)
            target = await resolve_tool("fn_hello/hello", user_id="u1", token_for=_token_for)
            assert target.gateway.name == "litellm"
            with pytest.raises(ToolRoutingError, match="gatana \\(HTTPStatusError\\) could not be listed"):
                await resolve_tool("github/get_me", user_id="u1", token_for=_token_for)

    @pytest.mark.asyncio
    async def test_a_failed_listing_is_not_cached(self):
        with respx.mock() as mock:
            route = mock.get(GATANA_SERVERS)
            route.side_effect = [
                respx.MockResponse(503),
                respx.MockResponse(200, json={"servers": [{"slug": "github"}]}),
            ]
            await resolve_tool("fn_hello/hello", user_id="u1", token_for=_token_for)
            target = await resolve_tool("github/get_me", user_id="u1", token_for=_token_for)
        assert target.gateway.name == "gatana" and route.call_count == 2

    @pytest.mark.asyncio
    async def test_prepare_call_mints_the_audience_of_the_gateway_it_routed_to(self, monkeypatch):
        from console_backend.services import mcp_tool_client

        audiences: list[str] = []

        async def exchange(token: str, audience: str) -> str:
            audiences.append(audience)
            return await _token_for(audience)

        monkeypatch.setattr(mcp_tool_client, "exchange_for_audience", exchange)
        with respx.mock() as mock:
            _gatana_lists(mock, "github")
            to_litellm = await prepare_call("fn_hello/hello", "subject", user_id="u1")
            to_gatana = await prepare_call("github/get_me", "subject", user_id="u1")
        assert to_litellm.target.gateway.name == "litellm" and to_litellm.token == "console-token"
        assert to_gatana.target.gateway.name == "gatana" and to_gatana.token == "gatana-token"


class TestWithoutAToken:
    """The pre-flight and the in-process credentials provider name only the user."""

    @pytest.mark.asyncio
    async def test_litellm_is_asked_in_process_and_the_rest_is_gatanas(self, mixed):
        with respx.mock() as mock:  # nothing is listed over HTTP
            assert (await owners.gateway_for("fn_hello", user_id="u1")).name == "litellm"
            assert (await owners.gateway_for("github", user_id="u1")).name == "gatana"
            assert not mock.calls
        assert mixed["user_servers"] == ["u1"]  # cached per user

    @pytest.mark.asyncio
    async def test_a_server_both_serve_follows_the_users_litellm_grant(self, mixed):
        assert (await owners.gateway_for("shared", user_id="u1")).name == "litellm"

        async def not_granted(user_id: str) -> tuple[str, ...]:
            return ("fn_hello",)

        set_litellm_user_servers(not_granted)
        assert (await owners.gateway_for("shared", user_id="u2")).name == "gatana"
        preflight = ConnectionPreflight()
        assert await preflight._nannos_held("shared", "u2") is False

    @pytest.mark.asyncio
    async def test_no_user_means_no_answer(self):
        assert await owners.gateway_for("fn_hello", user_id=None) is None

    @pytest.mark.asyncio
    async def test_litellm_unreachable_is_a_routing_error(self):
        async def down(user_id: str) -> tuple[str, ...]:
            raise RuntimeError("proxy down")

        set_litellm_user_servers(down)
        with pytest.raises(ToolRoutingError):
            await owners.gateway_for("fn_hello", user_id="u1")

    @pytest.mark.asyncio
    async def test_the_pre_flight_counts_only_the_litellm_server_as_nannos_held(self):
        preflight = ConnectionPreflight()
        assert await preflight._nannos_held("fn_hello", "u1") is True
        assert await preflight._nannos_held("github", "u1") is False

    @pytest.mark.asyncio
    async def test_the_pre_flight_treats_an_unplaceable_server_as_nannos_held(self):
        async def down(user_id: str) -> tuple[str, ...]:
            raise RuntimeError("proxy down")

        set_litellm_user_servers(down)
        assert await ConnectionPreflight()._nannos_held("fn_hello", "u1") is True


class TestInProcessCredentials:
    @pytest.mark.asyncio
    async def test_a_gatana_server_gets_no_nannos_credential_and_opens_no_session(self):
        from console_backend.services.upstream_credentials import InProcessConnectionsProvider

        def no_session():
            raise AssertionError("a Gatana server needs no connection")

        provider = InProcessConnectionsProvider(
            connection_service=object(), session_factory=no_session, user_service=object()
        )
        assert await provider("github", "u1") == {}


class TestOneDynamicGatewayIsUnchanged:
    @pytest.mark.asyncio
    async def test_gatana_alone_routes_without_listing_or_a_user(self, monkeypatch):
        monkeypatch.setattr(config.mcp_gateway, "gateways", "")
        tool_gateways._build.cache_clear()
        with respx.mock() as mock:
            target = await resolve_tool("github/get_me")
            assert not mock.calls
        assert target.gateway.name == "gatana"


class TestLiteLLMAlone:
    """LiteLLM as the only dynamic gateway is named statically, but serves a user only
    their grant: anything else is not available, said before any call."""

    @pytest.fixture(autouse=True)
    def litellm_only(self, monkeypatch):
        monkeypatch.setattr(config.mcp_gateway, "url", "")
        monkeypatch.setattr(config.mcp_gateway, "gateways", "litellm")
        tool_gateways._build.cache_clear()
        owners.clear()

    @pytest.mark.asyncio
    async def test_a_granted_server_routes_to_litellm(self):
        target = await resolve_tool("shared/search", user_id="user-1")
        assert target.gateway.name == "litellm"

    @pytest.mark.asyncio
    async def test_a_server_outside_the_users_grant_is_not_available(self):
        with pytest.raises(ToolRoutingError, match="'github' is not available here"):
            await resolve_tool("github/get_me", user_id="user-1")

    @pytest.mark.asyncio
    async def test_without_a_user_nothing_is_checked(self):
        target = await resolve_tool("github/get_me")
        assert target.gateway.name == "litellm"


class TestConsoleListing:
    """``GET /api/v1/mcp/tools``: a name both gateways serve is one server, never a 500."""

    @staticmethod
    async def _listing(monkeypatch, litellm_servers: tuple[str, ...]) -> list[tuple[str, str]]:
        from unittest.mock import MagicMock

        from console_backend.routers import mcp_router

        async def resolve(sub: str) -> LiteLLMUserAccess:
            return LiteLLMUserAccess(api_key="sk-user", servers=litellm_servers)

        set_litellm_key_source(LocalLiteLLMKeySource(resolve=resolve, cache_seconds=60))

        async def subject(request, user):
            return "subject"

        async def exchange(token: str, audience: str) -> str:
            return await _token_for(audience)

        async def per_gateway(gateway, token_source, server_slug, *, user_ctx=None, needs=None):
            served = {
                "gatana": [("compression", "search"), ("github", "get_me")],
                "litellm": [(s, "search" if s == "compression" else "do") for s in litellm_servers],
            }[gateway.name]
            return [
                mcp_router.MCPTool(name=f"{server}/{tool}", server=server, tool=tool) for server, tool in served
            ]

        monkeypatch.setattr(mcp_router, "get_user_subject_token", subject)
        monkeypatch.setattr(mcp_router, "exchange_for_audience", exchange)
        monkeypatch.setattr(mcp_router, "_list_gateway_tools", per_gateway)
        monkeypatch.setattr(mcp_router, "_get_console_mcp_tools", lambda request, user: [])
        request = MagicMock()
        request.state.original_user = None
        result = await mcp_router._list_mcp_tools(request, MagicMock(id="u1"))
        return [(t.name, t.server) for t in result.tools]

    @pytest.mark.asyncio
    async def test_a_granted_user_sees_the_nannos_copy_once(self, monkeypatch):
        names = await self._listing(monkeypatch, ("compression",))
        assert sorted(names) == [("compression/search", "compression"), ("github/get_me", "github")]
        # Only one compression/search, and it is LiteLLM's: the call goes there too.
        with respx.mock() as mock:
            _gatana_lists(mock, "compression", "github")
            target = await resolve_tool("compression/search", user_id="granted", token_for=_token_for)
        assert target.gateway.name == "litellm"

    @pytest.mark.asyncio
    async def test_a_user_not_granted_it_sees_gatanas(self, monkeypatch):
        names = await self._listing(monkeypatch, ())
        assert sorted(names) == [("compression/search", "compression"), ("github/get_me", "github")]
        with respx.mock() as mock:
            _gatana_lists(mock, "compression", "github")
            target = await resolve_tool("compression/search", user_id="not-granted", token_for=_token_for)
        assert target.gateway.name == "gatana"
