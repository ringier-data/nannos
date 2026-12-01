"""The tool-gateway seam: Gatana and direct implementations, merging, Contract 4 hook."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ringier_a2a_sdk.tools import (
    DirectGateway,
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
    """A dynamic gateway (no static slug list) for merge tests."""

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


class TestDirect:
    def test_from_json_skips_malformed(self):
        gw = DirectGateway.from_json(
            '[{"slug":"a","url":"http://a/mcp","headers":{"X-Key":"k"}}, {"slug":"b"}, {"slug":"c","url":"u","headers":1}]'
        )
        assert gw.slugs == ["a"]
        assert gw.endpoint("a") == McpEndpoint(url="http://a/mcp", headers={"X-Key": "k"})

    def test_invalid_json_is_empty(self):
        assert DirectGateway.from_json("{not json").slugs == []
        assert DirectGateway.from_json('{"slug": "a"}').slugs == []

    @pytest.mark.asyncio
    async def test_static_headers_are_the_credential(self):
        gw = DirectGateway([{"slug": "a", "url": "http://a", "headers": {"Authorization": "Bearer static"}}])
        assert await gw.auth_headers("a", _token_for) == {}
        headers = await gw.call_headers("a", _token_for)
        assert headers == {"Authorization": "Bearer static"}

    def test_names_are_unprefixed(self):
        gw = DirectGateway([{"slug": "a", "url": "http://a"}])
        ref = gw.tool_ref("a", "get_thing")
        assert ref == ToolRef("a", "get_thing")
        assert gw.model_name(ref) == "get_thing"


class TestRegistry:
    @pytest.mark.asyncio
    async def test_merges_gateways(self):
        reg = GatewayRegistry([_StaticGateway("one", ["a", "b"]), DirectGateway([{"slug": "c", "url": "http://c"}])])
        listing = await reg.list_servers(_token_for)
        assert {slug: gw.name for slug, (gw, _) in listing.servers.items()} == {"a": "one", "b": "one", "c": "direct"}
        assert listing.failures == {}

    @pytest.mark.asyncio
    async def test_duplicate_slug_is_a_configuration_error(self):
        reg = GatewayRegistry([_StaticGateway("one", ["a"]), _StaticGateway("two", ["a"])])
        with pytest.raises(GatewayConfigError, match="served by two gateways"):
            await reg.list_servers(_token_for)

    def test_duplicate_static_slug_fails_at_construction(self):
        with pytest.raises(GatewayConfigError):
            GatewayRegistry(
                [
                    DirectGateway([{"slug": "a", "url": "http://a"}]),
                    _StaticDirect("direct2", [{"slug": "a", "url": "http://b"}]),
                ]
            )

    def test_console_slug_is_reserved(self):
        with pytest.raises(GatewayConfigError, match="reserved"):
            GatewayRegistry([DirectGateway([{"slug": "console", "url": "http://x"}])])

    @pytest.mark.asyncio
    async def test_failure_is_recorded_not_raised(self):
        reg = GatewayRegistry([_StaticGateway("one", ["a"], fail=True), DirectGateway([{"slug": "c", "url": "u"}])])
        listing = await reg.list_servers(_token_for)
        assert set(listing.servers) == {"c"}
        assert isinstance(listing.failures["one"], RuntimeError)

    def test_gateway_for_without_listing(self):
        direct = DirectGateway([{"slug": "c", "url": "u"}])
        one = _StaticGateway("one", [])
        reg = GatewayRegistry([one, direct])
        assert reg.gateway_for("c") is direct
        assert reg.gateway_for("anything-else") is one
        # Two dynamic gateways: unknowable without listing.
        assert GatewayRegistry([one, _StaticGateway("two", [])]).gateway_for("x") is None


class _StaticDirect(DirectGateway):
    def __init__(self, name, servers):
        super().__init__(servers)
        self.name = name


class TestBuild:
    def test_default_is_todays_configuration(self):
        reg = build_gateways(gatana_url="https://gw/mcp", direct_servers="")
        assert [g.name for g in reg] == ["gatana"]
        reg = build_gateways(gatana_url="https://gw/mcp", direct_servers='[{"slug":"a","url":"u"}]')
        assert [g.name for g in reg] == ["gatana", "direct"]
        assert not build_gateways(gatana_url="", direct_servers="")

    def test_explicit_list(self):
        reg = build_gateways(names="direct", gatana_url="https://gw/mcp", direct_servers='[{"slug":"a","url":"u"}]')
        assert [g.name for g in reg] == ["direct"]

    def test_unknown_gateway(self):
        with pytest.raises(GatewayConfigError, match="unknown tool gateway"):
            build_gateways(names="nope")

    def test_gatana_without_url(self):
        with pytest.raises(GatewayConfigError):
            build_gateways(names="gatana", gatana_url="")

    def test_litellm_is_built_only_when_listed(self, monkeypatch):
        monkeypatch.setenv("LLM_GATEWAY_URL", "http://proxy:4000")
        monkeypatch.setenv("CONSOLE_BACKEND_URL", "http://console")
        # Never inferred: today's configuration stays Gatana (+ direct).
        assert [g.name for g in build_gateways(gatana_url="https://gw/mcp")] == ["gatana"]
        reg = build_gateways(names="gatana,litellm", gatana_url="https://gw/mcp")
        assert [g.name for g in reg] == ["gatana", "litellm"]
        assert reg.get("litellm").connections_holder == "nannos"


DIRECT = '[{"slug":"fn","url":"http://fn/mcp"},{"slug":"web","url":"http://web/mcp"}]'


class TestConnectionsHolder:
    def test_defaults_keep_todays_configuration(self):
        reg = build_gateways(gatana_url="https://gw/mcp", direct_servers=DIRECT)
        assert [(g.name, g.connections_holder) for g in reg] == [("gatana", "gateway"), ("direct", "gateway")]
        assert reg.connections_holder_for("fn") == "gateway"
        assert not reg.uses_nannos_connections

    def test_comma_names_get_default_holders(self):
        assert parse_tool_gateways("gatana, direct, litellm") == [
            GatewaySpec("gatana", "gateway"),
            GatewaySpec("direct", "gateway"),
            GatewaySpec("litellm", "nannos"),
        ]

    def test_json_entries_with_per_server_override(self):
        raw = (
            '[{"name": "direct", "connections_holder": "nannos",'
            ' "servers": {"web": {"connections_holder": "gateway"}}}, "gatana"]'
        )
        reg = build_gateways(names=raw, gatana_url="https://gw/mcp", direct_servers=DIRECT)
        assert reg.uses_nannos_connections
        assert reg.connections_holder_for("fn") == "nannos"
        assert reg.connections_holder_for("web") == "gateway"
        # Gatana is the one dynamic gateway: it owns every other slug.
        assert reg.connections_holder_for("github") == "gateway"

    def test_override_alone_turns_nannos_on(self):
        reg = build_gateways(names='[{"name": "direct", "servers": {"fn": "nannos"}}]', direct_servers=DIRECT)
        assert reg.uses_nannos_connections
        assert (reg.connections_holder_for("fn"), reg.connections_holder_for("web")) == ("nannos", "gateway")

    @pytest.mark.parametrize(
        "raw,match",
        [
            ('[{"name": "gatana", "connections_holder": "nannos"}]', "cannot forward"),
            ('[{"name": "gatana", "servers": {"github": "nannos"}}]', "cannot forward"),
            ('[{"name": "direct", "connections_holder": "vault"}]', "connections_holder must be"),
            ('[{"name": "direct", "servers": ["fn"]}]', "servers must map"),
            ('[{"connections_holder": "nannos"}]', "needs a gateway name"),
            ("[not json", "not valid JSON"),
            ("direct,direct", "listed twice"),
        ],
    )
    def test_misconfiguration_fails_loudly(self, raw, match):
        with pytest.raises(GatewayConfigError, match=match):
            build_gateways(names=raw, gatana_url="https://gw/mcp", direct_servers=DIRECT)

    def test_spec_from_env(self, monkeypatch):
        monkeypatch.setenv("TOOL_GATEWAYS", '[{"name": "litellm", "servers": {"a": "gateway"}}]')
        spec = gateway_spec_from_env("litellm")
        assert (spec.holder_for("a"), spec.holder_for("b")) == ("gateway", "nannos")
        assert gateway_spec_from_env("gatana") == GatewaySpec("gatana", "gateway")
        monkeypatch.delenv("TOOL_GATEWAYS")
        assert gateway_spec_from_env("litellm").connections_holder == "nannos"

    def test_direct_forwards_as_authorization(self):
        gw = DirectGateway([{"slug": "fn", "url": "http://fn/mcp"}])
        assert gw.forwards_upstream_credentials
        assert gw.upstream_credential_headers("fn", "up") == {"Authorization": "Bearer up"}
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
