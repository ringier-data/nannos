"""The tool-gateway seam: Gatana and LiteLLM, merging, Contract 4 hook."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ringier_a2a_sdk.tools import (
    GatanaGateway,
    GatewayConfigError,
    GatewayRegistry,
    GatewayServer,
    GatewaySpec,
    McpEndpoint,
    ToolGateway,
    ToolRef,
    build_gateways,
    gateway_spec_from_env,
    no_upstream_headers,
    parse_tool_gateways,
)


async def _token_for(audience: str) -> str:
    return f"tok-{audience}"


class _StaticGateway(ToolGateway):
    """A gateway listing a fixed set of servers, for merge tests."""

    def __init__(self, name: str, slugs: list[str], fail: bool = False):
        self.name = name
        self._slugs = slugs
        self._fail = fail

    async def list_servers(self, token_for):
        if self._fail:
            raise RuntimeError("down")
        return [GatewayServer(slug=s, gateway=self.name) for s in self._slugs]

    def endpoint(self, server):
        return McpEndpoint(url=f"http://{self.name}/{server}")

    async def auth_headers(self, server, token_for):
        return {"Authorization": f"Bearer {await token_for(self.name)}"}

    def tool_ref(self, server, listed_name):
        return ToolRef(server, listed_name)

    def listed_name(self, ref):
        return ref.tool


class TestGatana:
    gw = GatanaGateway(url="https://gw.example/mcp", audience="gatana")

    def test_endpoints(self):
        assert self.gw.endpoint(None).url == "https://gw.example/mcp"
        assert self.gw.endpoint("github").url == "https://gw.example/mcp?includeOnlyServerSlugs=github"
        assert self.gw.has_aggregate_endpoint

    @pytest.mark.parametrize(
        "url,expected",
        [
            ("https://gw.example/mcp", "https://gw.example/api/v1/mcp-servers"),
            ("https://gw.example/mcp/", "https://gw.example/api/v1/mcp-servers"),
            ("https://gw.example", "https://gw.example/api/v1/mcp-servers"),
        ],
    )
    def test_servers_url(self, url, expected):
        assert GatanaGateway(url=url).servers_url == expected

    @pytest.mark.asyncio
    async def test_auth_header_is_a_minted_bearer(self):
        assert await self.gw.auth_headers("github", _token_for) == {"Authorization": "Bearer tok-gatana"}

    def test_names(self):
        ref = self.gw.tool_ref("alloy-riad", "alloy-riad_getHealth")
        assert ref == ToolRef("alloy-riad", "getHealth")
        assert self.gw.listed_name(ref) == "alloy-riad_getHealth"
        assert self.gw.model_name(ref) == "alloy-riad_getHealth"
        # Not prefixed: the upstream name is the listed one.
        assert self.gw.tool_ref("fetch", "web") == ToolRef("fetch", "web")

    def test_dotted_names(self):
        ref = self.gw.tool_ref("atp", "atp_okrs.v1.search")
        assert ref.tool == "okrs.v1.search"
        assert self.gw.listed_name(ref) == "atp_okrs.v1.search"
        assert self.gw.model_name(ref) == "atp_okrs_v1_search"

    def test_aggregate_split(self):
        assert self.gw.tool_ref_from_aggregate("a-b_c_tool", ["a", "a-b", "a-b_c"]) == ToolRef("a-b_c", "tool")

    @pytest.mark.asyncio
    async def test_list_servers_normalizes(self):
        response = MagicMock()
        response.raise_for_status = MagicMock()
        response.json.return_value = {
            "servers": [
                {"slug": "github", "description": "GitHub", "isEnabled": True, "visibility": "org"},
                {"slug": "off", "isEnabled": False},
                {"description": "no slug"},
            ]
        }
        client = MagicMock()
        client.get = AsyncMock(return_value=response)
        with patch("httpx.AsyncClient") as cls:
            cls.return_value.__aenter__.return_value = client
            servers = await self.gw.list_servers(_token_for)
        client.get.assert_awaited_once()
        assert client.get.call_args.kwargs["headers"] == {"Authorization": "Bearer tok-gatana"}
        assert [(s.slug, s.enabled, s.gateway) for s in servers] == [
            ("github", True, "gatana"),
            ("off", False, "gatana"),
        ]
        assert servers[0].description == "GitHub"
        assert servers[0].visibility == "org"


async def _litellm_keys(token_for):
    from ringier_a2a_sdk.tools import LiteLLMUserAccess

    return LiteLLMUserAccess(api_key="sk-user", servers=("fn", "web"))


def _build(names, **kwargs):
    return build_gateways(
        names=names,
        gatana_url="https://gw/mcp",
        litellm_url="http://proxy:4000",
        litellm_key_source=_litellm_keys,
        **kwargs,
    )


class TestRegistry:
    @pytest.mark.asyncio
    async def test_merges_gateways(self):
        reg = GatewayRegistry([_StaticGateway("one", ["a", "b"]), _StaticGateway("two", ["c"])])
        listing = await reg.list_servers(_token_for)
        assert {slug: gw.name for slug, (gw, _) in listing.servers.items()} == {"a": "one", "b": "one", "c": "two"}
        assert listing.failures == {}

    @pytest.mark.asyncio
    async def test_duplicate_slug_is_a_configuration_error(self):
        reg = GatewayRegistry([_StaticGateway("one", ["a"]), _StaticGateway("two", ["a"])])
        with pytest.raises(GatewayConfigError, match="served by two gateways"):
            await reg.list_servers(_token_for)

    @pytest.mark.asyncio
    async def test_console_slug_is_reserved(self):
        reg = GatewayRegistry([_StaticGateway("one", ["console"])])
        with pytest.raises(GatewayConfigError, match="reserved"):
            await reg.list_servers(_token_for)

    def test_a_gateway_listed_twice_fails_at_construction(self):
        with pytest.raises(GatewayConfigError, match="listed twice"):
            GatewayRegistry([_StaticGateway("one", []), _StaticGateway("one", [])])

    @pytest.mark.asyncio
    async def test_failure_is_recorded_not_raised(self):
        reg = GatewayRegistry([_StaticGateway("one", ["a"], fail=True), _StaticGateway("two", ["c"])])
        listing = await reg.list_servers(_token_for)
        assert set(listing.servers) == {"c"}
        assert isinstance(listing.failures["one"], RuntimeError)

    def test_gateway_for_without_listing(self):
        one = _StaticGateway("one", [])
        assert GatewayRegistry([one]).gateway_for("anything") is one
        # Two gateways (Gatana next to LiteLLM): unknowable without listing.
        assert GatewayRegistry([one, _StaticGateway("two", [])]).gateway_for("x") is None


class TestBuild:
    def test_default_is_gatana_when_configured(self):
        assert [g.name for g in build_gateways(gatana_url="https://gw/mcp")] == ["gatana"]
        assert not build_gateways(gatana_url="")

    def test_explicit_list(self):
        assert [g.name for g in _build("litellm")] == ["litellm"]
        assert [g.name for g in _build("gatana,litellm")] == ["gatana", "litellm"]

    def test_unknown_gateway(self):
        with pytest.raises(GatewayConfigError, match="unknown tool gateway"):
            build_gateways(names="nope")

    @pytest.mark.parametrize("names", ["direct", "gatana,direct", '[{"name": "direct"}]'])
    def test_the_removed_direct_gateway_says_where_servers_go_now(self, names):
        with pytest.raises(GatewayConfigError, match="register the server at LiteLLM"):
            _build(names)

    def test_gatana_without_url(self):
        with pytest.raises(GatewayConfigError):
            build_gateways(names="gatana", gatana_url="")

    def test_litellm_is_built_only_when_listed(self, monkeypatch):
        monkeypatch.setenv("LLM_GATEWAY_URL", "http://proxy:4000")
        monkeypatch.setenv("CONSOLE_BACKEND_URL", "http://console")
        assert [g.name for g in build_gateways(gatana_url="https://gw/mcp")] == ["gatana"]
        reg = build_gateways(names="gatana,litellm", gatana_url="https://gw/mcp")
        assert [g.name for g in reg] == ["gatana", "litellm"]
        assert reg.get("litellm").connections_holder == "nannos"


class TestConnectionsHolder:
    def test_defaults(self):
        reg = build_gateways(gatana_url="https://gw/mcp")
        assert [(g.name, g.connections_holder) for g in reg] == [("gatana", "gateway")]
        assert reg.connections_holder_for("github") == "gateway"
        assert not reg.uses_nannos_connections
        assert _build("litellm").uses_nannos_connections

    def test_comma_names_get_default_holders(self):
        assert parse_tool_gateways("gatana, litellm") == [
            GatewaySpec("gatana", "gateway"),
            GatewaySpec("litellm", "nannos"),
        ]

    def test_json_entries_with_per_server_override(self):
        reg = _build('[{"name": "litellm", "servers": {"web": {"connections_holder": "gateway"}}}]')
        assert reg.connections_holder_for("fn") == "nannos"
        assert reg.connections_holder_for("web") == "gateway"

    def test_with_two_gateways_the_holder_is_not_known_without_listing(self):
        reg = _build("gatana,litellm")
        assert reg.connections_holder_for("github") is None
        assert reg.uses_nannos_connections

    @pytest.mark.parametrize(
        "raw,match",
        [
            ('[{"name": "gatana", "connections_holder": "nannos"}]', "cannot forward"),
            ('[{"name": "gatana", "servers": {"github": "nannos"}}]', "cannot forward"),
            ('[{"name": "litellm", "connections_holder": "vault"}]', "connections_holder must be"),
            ('[{"name": "litellm", "servers": ["fn"]}]', "servers must map"),
            ('[{"connections_holder": "nannos"}]', "needs a gateway name"),
            ("[not json", "not valid JSON"),
            ("litellm,litellm", "listed twice"),
        ],
    )
    def test_misconfiguration_fails_loudly(self, raw, match):
        with pytest.raises(GatewayConfigError, match=match):
            _build(raw)

    def test_spec_from_env(self, monkeypatch):
        monkeypatch.setenv("TOOL_GATEWAYS", '[{"name": "litellm", "servers": {"a": "gateway"}}]')
        spec = gateway_spec_from_env("litellm")
        assert (spec.holder_for("a"), spec.holder_for("b")) == ("gateway", "nannos")
        assert gateway_spec_from_env("gatana") == GatewaySpec("gatana", "gateway")
        monkeypatch.delenv("TOOL_GATEWAYS")
        assert gateway_spec_from_env("litellm").connections_holder == "nannos"

    def test_only_litellm_forwards_an_upstream_credential(self):
        gw = _build("litellm").get("litellm")
        assert gw.forwards_upstream_credentials
        assert gw.upstream_credential_headers("fn", "up") == {"x-mcp-fn-authorization": "Bearer up"}
        with pytest.raises(NotImplementedError):
            GatanaGateway(url="https://gw/mcp").upstream_credential_headers("github", "up")


class TestUpstreamHeaders:
    @pytest.mark.asyncio
    async def test_default_adds_nothing(self):
        assert await no_upstream_headers("github", object()) == {}
        gw = GatanaGateway(url="https://gw/mcp")
        assert await gw.call_headers("github", _token_for, upstream_headers=no_upstream_headers) == {
            "Authorization": "Bearer tok-gatana"
        }

    @pytest.mark.asyncio
    async def test_provider_is_called_per_server_with_user_ctx(self):
        seen = []

        async def provider(server, user_ctx):
            seen.append((server, user_ctx))
            return {"x-mcp-github-authorization": "Bearer up", "authorization": "Bearer hijack"}

        gw = GatanaGateway(url="https://gw/mcp")
        headers = await gw.call_headers("github", _token_for, user_ctx="u1", upstream_headers=provider)
        assert seen == [("github", "u1")]
        # Never overrides the gateway's own identification of the user.
        assert headers == {"Authorization": "Bearer tok-gatana", "x-mcp-github-authorization": "Bearer up"}
