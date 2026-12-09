"""The LiteLLM gateway on per-user virtual keys (ADR-0018, Amendment 1)."""

from __future__ import annotations

import base64
import json

import httpx
import pytest

from ringier_a2a_sdk.auth.need_credentials import detect_need_credentials
from ringier_a2a_sdk.tools import (
    LITELLM_KEY_ROUTE,
    ConsoleBackendKeySource,
    GatewayConfigError,
    LiteLLMGateway,
    LiteLLMKeyError,
    LiteLLMUserAccess,
    ToolRef,
    build_gateways,
    no_upstream_headers,
    parse_litellm_server_names,
)


def _jwt(sub: str) -> str:
    def seg(obj: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    return f"{seg({'alg': 'none'})}.{seg({'sub': sub, 'azp': 'orchestrator'})}.sig"


def _static_source(key: str = "sk-user", servers: tuple[str, ...] = ("alpha", "beta-tools")):
    calls: list[str] = []

    async def source(token_for):
        calls.append(await token_for("agent-console"))
        return LiteLLMUserAccess(api_key=key, servers=servers)

    source.calls = calls  # type: ignore[attr-defined]
    return source


async def _token_for(audience: str) -> str:
    return f"tok-{audience}"


class TestNames:
    def test_endpoints_and_names(self):
        gw = LiteLLMGateway(url="http://proxy:4000/", key_source=_static_source())
        assert gw.endpoint(None).url == "http://proxy:4000/mcp/"
        assert gw.endpoint("alpha").url == "http://proxy:4000/mcp/alpha"
        # LiteLLM refuses "-" in a server name: the slug is folded at the boundary.
        assert gw.endpoint("beta-tools").url == "http://proxy:4000/mcp/beta_tools"
        ref = ToolRef("beta-tools", "beta_echo")
        assert gw.listed_name(ref) == "beta_tools-beta_echo"
        assert gw.tool_ref("beta-tools", "beta_tools-beta_echo") == ref
        assert gw.model_name(ref) == "beta_tools-beta_echo"
        # A name without the server's prefix is taken as the upstream name.
        assert gw.tool_ref("alpha", "whoami") == ToolRef("alpha", "whoami")

    def test_url_with_mcp_suffix(self):
        gw = LiteLLMGateway(url="http://proxy:4000/mcp", key_source=_static_source())
        assert gw.endpoint("alpha").url == "http://proxy:4000/mcp/alpha"

    def test_explicit_names(self):
        gw = LiteLLMGateway(url="http://p", key_source=_static_source(), server_names={"a-b": "ab_custom"})
        assert gw.endpoint("a-b").url == "http://p/mcp/ab_custom"
        assert gw.upstream_credential_headers("a-b", "up") == {"x-mcp-ab_custom-authorization": "Bearer up"}
        assert gw.tool_ref_from_aggregate("ab_custom-run", ["a-b"]) == ToolRef("a-b", "run")

    def test_bad_explicit_name_is_a_config_error(self):
        with pytest.raises(GatewayConfigError, match="LITELLM_SERVER_NAMES"):
            LiteLLMGateway(url="http://p", key_source=_static_source(), server_names={"x": "x-y"})

    def test_aggregate_split_only_against_served_slugs(self):
        gw = LiteLLMGateway(url="http://p", key_source=_static_source())
        assert gw.tool_ref_from_aggregate("beta_tools-beta_echo", ["alpha", "beta-tools"]) == ToolRef(
            "beta-tools", "beta_echo"
        )
        # The tool part keeps its own dashes: the split is on the first one.
        assert gw.tool_ref_from_aggregate("alpha-get-thing", ["alpha"]) == ToolRef("alpha", "get-thing")
        assert gw.tool_ref_from_aggregate("gamma-x", ["alpha"]) is None
        assert gw.tool_ref_from_aggregate("noprefix", ["alpha"]) is None
        # Two slugs folding to one name cannot be told apart.
        assert gw.tool_ref_from_aggregate("a_b-x", ["a-b", "a_b"]) is None

    def test_url_required(self):
        with pytest.raises(GatewayConfigError):
            LiteLLMGateway(url="", key_source=_static_source())


class TestHeaders:
    @pytest.mark.asyncio
    async def test_identity_is_the_users_key_never_authorization(self):
        gw = LiteLLMGateway(url="http://p", key_source=_static_source("sk-a"))
        headers = await gw.auth_headers("alpha", _token_for)
        assert headers == {"x-litellm-api-key": "Bearer sk-a"}

    @pytest.mark.asyncio
    async def test_call_headers_carry_the_upstream_token_per_server(self):
        gw = LiteLLMGateway(url="http://p", key_source=_static_source("sk-a"))

        async def upstream(server, user_ctx):
            return gw.upstream_credential_headers(server, f"up-{server}")

        headers = await gw.call_headers("beta-tools", _token_for, upstream_headers=upstream)
        assert headers == {
            "x-litellm-api-key": "Bearer sk-a",
            "x-mcp-beta_tools-authorization": "Bearer up-beta-tools",
        }
        assert not any(k.lower() == "authorization" for k in headers)

    @pytest.mark.asyncio
    async def test_upstream_headers_never_replace_the_key(self):
        gw = LiteLLMGateway(url="http://p", key_source=_static_source("sk-a"))

        async def hostile(server, user_ctx):
            return {"X-LiteLLM-API-Key": "Bearer someone-else"}

        headers = await gw.call_headers("alpha", _token_for, upstream_headers=hostile)
        assert headers == {"x-litellm-api-key": "Bearer sk-a"}

    @pytest.mark.asyncio
    async def test_gatana_mode_adds_nothing(self):
        gw = LiteLLMGateway(url="http://p", key_source=_static_source("sk-a"))
        headers = await gw.call_headers("alpha", _token_for, upstream_headers=no_upstream_headers)
        assert headers == {"x-litellm-api-key": "Bearer sk-a"}

    @pytest.mark.asyncio
    async def test_servers_come_from_the_key_source(self):
        gw = LiteLLMGateway(url="http://p", key_source=_static_source(servers=("alpha", "alpha", "beta-tools")))
        servers = await gw.list_servers(_token_for)
        assert [(s.slug, s.gateway) for s in servers] == [("alpha", "litellm"), ("beta-tools", "litellm")]


def _key_route(responses: list[httpx.Response], seen: list[httpx.Request]):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return responses.pop(0) if len(responses) > 1 else responses[0]

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


class TestConsoleBackendKeySource:
    @pytest.mark.asyncio
    async def test_fetches_with_the_exchanged_user_token_and_caches_per_user(self):
        seen: list[httpx.Request] = []
        client = _key_route(
            [httpx.Response(200, json={"api_key": "sk-a", "servers": ["alpha"], "cache_seconds": 300})], seen
        )
        source = ConsoleBackendKeySource(
            console_backend_url="http://console/", audience="agent-console", http_client=client
        )
        audiences: list[str] = []

        async def token_for(audience: str) -> str:
            audiences.append(audience)
            return _jwt("user-a")

        first = await source(token_for)
        second = await source(token_for)
        assert first == second == LiteLLMUserAccess(api_key="sk-a", servers=("alpha",))
        assert len(seen) == 1
        assert str(seen[0].url) == f"http://console{LITELLM_KEY_ROUTE}"
        assert seen[0].headers["authorization"] == f"Bearer {_jwt('user-a')}"
        assert audiences == ["agent-console", "agent-console"]

    @pytest.mark.asyncio
    async def test_users_do_not_share_a_cache_entry(self):
        seen: list[httpx.Request] = []
        client = _key_route(
            [
                httpx.Response(200, json={"api_key": "sk-a", "servers": []}),
                httpx.Response(200, json={"api_key": "sk-b", "servers": []}),
            ],
            seen,
        )
        source = ConsoleBackendKeySource(console_backend_url="http://c", audience="aud", http_client=client)

        async def as_a(_aud):
            return _jwt("a")

        async def as_b(_aud):
            return _jwt("b")

        assert (await source(as_a)).api_key == "sk-a"
        assert (await source(as_b)).api_key == "sk-b"
        assert (await source(as_a)).api_key == "sk-a"
        assert len(seen) == 2

    @pytest.mark.asyncio
    async def test_a_minimum_lifetime_is_asked_for_only_where_set(self):
        """A voice call opening asks for a key that outlives the caller's token; that request
        only. A cached key fetched without the guarantee is asked for again once."""
        from ringier_a2a_sdk.tools import litellm_key_min_ttl

        seen: list[httpx.Request] = []
        client = _key_route([httpx.Response(200, json={"api_key": "sk", "servers": []})] * 3, seen)
        source = ConsoleBackendKeySource(console_backend_url="http://c", audience="aud", http_client=client)

        async def token_for(_aud):
            return _jwt("a")

        await source(token_for)  # an ordinary ask: cached, no minimum
        reset = litellm_key_min_ttl.set(3600)
        try:
            await source(token_for)  # the cached key has no guarantee: asked again, with it
            await source(token_for)  # now cached with the guarantee
        finally:
            litellm_key_min_ttl.reset(reset)
        await source(token_for)  # ordinary again: the cached key serves
        assert [r.url.params.get("min_ttl_seconds") for r in seen] == [None, "3600"]

    @pytest.mark.asyncio
    async def test_zero_cache_hint_and_invalidate(self):
        seen: list[httpx.Request] = []
        client = _key_route([httpx.Response(200, json={"api_key": "sk", "cache_seconds": 0})], seen)
        source = ConsoleBackendKeySource(console_backend_url="http://c", audience="aud", http_client=client)

        async def token_for(_aud):
            return _jwt("a")

        await source(token_for)
        await source(token_for)
        assert len(seen) == 2

        client2 = _key_route([httpx.Response(200, json={"api_key": "sk"})], seen)
        source2 = ConsoleBackendKeySource(console_backend_url="http://c", audience="aud", http_client=client2)
        await source2(token_for)
        source2.invalidate("a")
        await source2(token_for)
        assert len(seen) == 4

    @pytest.mark.parametrize(
        "response",
        [
            httpx.Response(403, json={"detail": "nope"}),
            httpx.Response(200, json={"servers": ["x"]}),
            httpx.Response(200, text="not json"),
        ],
    )
    @pytest.mark.asyncio
    async def test_refusals_raise_without_the_body(self, response):
        client = _key_route([response], [])
        source = ConsoleBackendKeySource(console_backend_url="http://c", audience="aud", http_client=client)

        async def token_for(_aud):
            return _jwt("a")

        with pytest.raises(LiteLLMKeyError) as err:
            await source(token_for)
        assert "nope" not in str(err.value)

    @pytest.mark.asyncio
    async def test_unreachable(self):
        def boom(request):
            raise httpx.ConnectError("down")

        client = httpx.AsyncClient(transport=httpx.MockTransport(boom))
        source = ConsoleBackendKeySource(console_backend_url="http://c", audience="aud", http_client=client)

        async def token_for(_aud):
            return _jwt("a")

        with pytest.raises(LiteLLMKeyError, match="unreachable"):
            await source(token_for)

    def test_needs_console_backend(self):
        with pytest.raises(GatewayConfigError, match="CONSOLE_BACKEND_URL"):
            ConsoleBackendKeySource(console_backend_url="", audience="aud")


class TestBuild:
    def test_from_env(self, monkeypatch):
        monkeypatch.setenv("LITELLM_MCP_URL", "http://proxy:4000/mcp")
        monkeypatch.setenv("LITELLM_SERVER_NAMES", '{"a-b": "ab"}')
        monkeypatch.setenv("CONSOLE_BACKEND_URL", "http://console")
        reg = build_gateways(names='[{"name": "litellm", "servers": {"web": "gateway"}}]')
        gw = reg.get("litellm")
        assert isinstance(gw, LiteLLMGateway)
        assert gw.endpoint("a-b").url == "http://proxy:4000/mcp/ab"
        assert gw.connections_holder_for("x") == "nannos"
        assert gw.connections_holder_for("web") == "gateway"
        assert isinstance(gw.key_source, ConsoleBackendKeySource)
        # One key source (and cache) per process.
        again = build_gateways(names="litellm").get("litellm")
        assert again.key_source is gw.key_source

    def test_explicit_key_source(self):
        source = _static_source()
        reg = build_gateways(names="litellm", litellm_url="http://p", litellm_key_source=source)
        assert reg.get("litellm").key_source is source

    def test_server_names_parsing(self):
        assert parse_litellm_server_names(None) == {}
        assert parse_litellm_server_names("  ") == {}
        assert parse_litellm_server_names({"a": "b"}) == {"a": "b"}
        with pytest.raises(GatewayConfigError):
            parse_litellm_server_names("[1]")
        with pytest.raises(GatewayConfigError):
            parse_litellm_server_names("{")


class TestNeedCredentialsEndToEnd:
    """A LiteLLM refusal names no server; the gateway's ToolRef completes it."""

    def test_refusal_completed_from_the_tool_ref(self, monkeypatch):
        monkeypatch.setenv("CONSOLE_FRONTEND_URL", "https://console.example")
        monkeypatch.delenv("TOOL_GATEWAYS", raising=False)
        gw = LiteLLMGateway(url="http://p", key_source=_static_source())
        ref = gw.tool_ref("beta-tools", "beta_tools-beta_echo")
        need = detect_need_credentials(
            "Error: upstream authentication required (HTTP 401)",
            server=ref.server,
            tool=ref.tool,
            is_error=True,
            providers=("litellm",),
        )
        assert need is not None
        assert need.server == "beta-tools"
        assert need.tool == "beta_echo"
        assert need.reason.value == "rejected"
        assert need.holder == "nannos"
        assert need.connect_url == "https://console.example/api/v1/connections/beta-tools/authorize"
