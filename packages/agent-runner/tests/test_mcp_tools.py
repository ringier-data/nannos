"""agent.mcp_tools — shared catalogue + call-time bearer tokens for scheduled runs.

Mirrors ``agent-common/tests/test_dynamic_agent.py::
test_with_a_token_provider_tools_are_token_free_and_mint_per_call`` for the runner.
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import mcp
import pytest
from agent_common.core.catalogue_ingest import (
    StatelessListError,
    StatelessListUnsupported,
    reset_stateless_memo,
    stateless_supported,
)
from agent_common.core.token_provider import UserTokenProvider
from agent_common.core.tool_catalogue import (
    CatalogueTool,
    LazyMcpTool,
    ServerCatalogue,
    ToolCard,
)

from ringier_a2a_sdk.tools import GatanaGateway, GatewayServer

from agent.mcp_tools import McpToolResolver

GATEWAY_URL = "https://gateway.example/mcp"
CONSOLE_URL = "https://console.example/mcp"


def _jwt(aud: str, ttl: float = 900) -> str:
    def seg(o: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(o).encode()).rstrip(b"=").decode()

    return f"{seg({'alg': 'none'})}.{seg({'exp': time.time() + ttl, 'aud': aud})}.sig"


def _entry(name: str, server: str = "gateway") -> CatalogueTool:
    """One catalogue entry, for tests that stub ``fetch_catalogue`` instead of serving HTTP."""
    return CatalogueTool(
        card=ToolCard(name=name, description=f"{name} description", param_names=("q",), server_name=server),
        schema_bytes=b'{"type": "object", "properties": {"q": {"type": "string"}}}',
    )


def _tools_list_reply(names: list[str]) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "tools": [
                {
                    "name": n,
                    "description": f"{n} does things",
                    "inputSchema": {"type": "object", "properties": {"q": {"type": "string"}}},
                }
                for n in names
            ]
        },
    }


@pytest.fixture(autouse=True)
def _fresh_memo():
    reset_stateless_memo()
    yield
    reset_stateless_memo()


@pytest.fixture
def exchanges() -> list[str]:
    return []


@pytest.fixture
def provider(exchanges: list[str]) -> UserTokenProvider:
    minted: dict[str, str] = {}

    async def exchange(*, subject_token: str, target_client_id: str, requested_scopes: list[str]) -> str:
        assert subject_token == "user-token"
        exchanges.append(target_client_id)
        return minted.setdefault(target_client_id, _jwt(target_client_id))

    return UserTokenProvider("user-token", exchange)


def _resolver(provider: UserTokenProvider, **kw: Any) -> McpToolResolver:
    return McpToolResolver(
        token_provider=provider,
        gateway=GatanaGateway(url=GATEWAY_URL, audience="gatana"),
        console_mcp_url=CONSOLE_URL,
        console_client_id="agent-console",
        timeout=timedelta(seconds=5),
        **kw,
    )


def _serve(catalogues: dict[str, list[str]], seen: list[httpx.Request]):
    """An httpx transport answering stateless tools/list per URL with the given tool names."""

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert json.loads(request.content)["method"] == "tools/list"
        return httpx.Response(200, json=_tools_list_reply(catalogues[str(request.url)]))

    return httpx.MockTransport(handler)


def _patch_http(transport: httpx.MockTransport):
    real = httpx.AsyncClient
    return patch("agent.mcp_tools.httpx.AsyncClient", lambda **kw: real(transport=transport, **kw))


class TestStatelessListing:
    @pytest.mark.asyncio
    async def test_tools_are_token_free_lazy_and_mint_per_call(self, provider, exchanges):
        """The listing carries the exchanged bearer; the tools it yields carry none and an
        auth slot mints one per request (memoised until leeway, so one exchange per audience)."""
        seen: list[httpx.Request] = []
        transport = _serve({GATEWAY_URL: ["github_search", "jira_list"], CONSOLE_URL: ["console_create_skill"]}, seen)
        with _patch_http(transport):
            tools = {t.name: t for t in await _resolver(provider).resolve(["github_search", "console_create_skill"])}

        assert set(tools) == {"github_search", "console_create_skill"}, "whitelist filtering kept"
        assert exchanges == ["gatana", "agent-console"], "one exchange per audience, via the provider"
        listed = {str(r.url): r.headers["Authorization"] for r in seen}
        assert listed[GATEWAY_URL].startswith("Bearer ") and listed[CONSOLE_URL].startswith("Bearer ")

        for tool in tools.values():
            assert isinstance(tool, LazyMcpTool)
            assert not tool.schema_decoded, "schemas decode lazily"
            assert not (tool._connection.get("headers") or {}), "no Authorization header on the tool connection"

        def audience(token: str) -> str:
            payload = token.split(".")[1]
            return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))["aud"]

        assert audience(await tools["github_search"]._connection["auth"].token(None)) == "gatana"
        assert audience(await tools["console_create_skill"]._connection["auth"].token(None)) == "agent-console"
        assert exchanges == ["gatana", "agent-console"], "memoised: the auth slot asked the provider, no new exchange"

        assert stateless_supported(GATEWAY_URL) is True
        assert stateless_supported(CONSOLE_URL) is True

    @pytest.mark.asyncio
    async def test_no_mcp_types_retained_after_discovery(self, provider):
        transport = _serve({GATEWAY_URL: ["github_search"]}, [])
        with _patch_http(transport):
            (tool,) = await _resolver(provider).resolve(["github_search"])
        import gc

        import mcp.types

        gc.collect()
        assert not [o for o in gc.get_objects() if isinstance(o, mcp.types.Tool)]
        assert tool.catalogue_entry.decode_schema()["properties"] == {"q": {"type": "string"}}

    @pytest.mark.asyncio
    async def test_leeway_above_token_lifetime_forces_one_exchange_per_call(self, provider, exchanges):
        """The MCP_TOKEN_LEEWAY_SECONDS QA lever from #170: memoised tokens never count as fresh."""
        provider._leeway = 100_000
        with _patch_http(_serve({GATEWAY_URL: ["github_search"]}, [])):
            (tool,) = await _resolver(provider).resolve(["github_search"])

        await tool._connection["auth"].token(None)
        await tool._connection["auth"].token(None)
        assert exchanges == ["gatana"] * 4, "up-front + listing + one exchange per call"

    @pytest.mark.asyncio
    async def test_only_needed_servers_are_listed(self, provider, exchanges):
        seen: list[httpx.Request] = []
        with _patch_http(_serve({GATEWAY_URL: ["github_search"]}, seen)):
            resolver = _resolver(provider)
            tools = await resolver.resolve(["github_search", "not_offered"])
        assert [t.name for t in tools] == ["github_search"]
        assert {str(r.url) for r in seen} == {GATEWAY_URL}, "console not touched"
        assert exchanges == ["gatana"]
        assert resolver.stats["unresolved"] == ["not_offered"]

    @pytest.mark.asyncio
    async def test_every_run_lists_with_its_own_token_and_never_binds_another_users_view(self, provider):
        """A Gatana profile can hide tools per user: a name offered by another run's listing must
        not be bound for a user whose own listing does not offer it."""
        seen: list[httpx.Request] = []
        with _patch_http(_serve({GATEWAY_URL: ["github_search", "jira_list"]}, seen)):
            await _resolver(provider).resolve(["github_search", "jira_list"])
        assert len(seen) == 1

        async def exchange_b(**kw: Any) -> str:
            return _jwt("gatana")

        with _patch_http(_serve({GATEWAY_URL: ["github_search"]}, seen)):  # user B's view lacks jira_list
            resolver = _resolver(UserTokenProvider("user-b-token", exchange_b))
            tools = await resolver.resolve(["github_search", "jira_list"])
        assert len(seen) == 2, "the second run listed again with its own token"
        assert [t.name for t in tools] == ["github_search"]
        assert resolver.stats["unresolved"] == ["jira_list"]

    @pytest.mark.asyncio
    async def test_scheduler_tools_are_console_tools(self, provider, exchanges):
        seen: list[httpx.Request] = []
        with _patch_http(_serve({CONSOLE_URL: ["scheduler_list_jobs"]}, seen)):
            (tool,) = await _resolver(provider).resolve(["scheduler_list_jobs"])
        assert {str(r.url) for r in seen} == {CONSOLE_URL} and exchanges == ["agent-console"]
        assert tool._connection["url"] == CONSOLE_URL

    @pytest.mark.asyncio
    async def test_a_failing_exchange_fails_discovery_even_after_an_earlier_listing(self, provider):
        with _patch_http(_serve({GATEWAY_URL: ["github_search"]}, [])):
            await _resolver(provider).resolve(["github_search"])

        async def broken(**kw: Any) -> str:
            raise RuntimeError("invalid_grant")

        with pytest.raises(RuntimeError, match="invalid_grant"):
            await _resolver(UserTokenProvider("user-token", broken)).resolve(["github_search"])

    @pytest.mark.asyncio
    async def test_listing_honours_the_run_mcp_timeout(self, provider):
        captured: dict[str, Any] = {}
        real = httpx.AsyncClient

        def factory(**kw: Any) -> httpx.AsyncClient:
            captured.update(kw)
            return real(transport=_serve({GATEWAY_URL: ["github_search"]}, []), **kw)

        with patch("agent.mcp_tools.httpx.AsyncClient", factory):
            await _resolver(provider).resolve(["github_search"])
        assert captured["timeout"] == 5.0 and captured["follow_redirects"] is True


class TestSdkFallback:
    @pytest.mark.asyncio
    async def test_refusal_marks_endpoint_and_falls_back_to_sdk(self, provider, caplog):
        fallback = AsyncMock()
        with (
            patch("agent_common.core.catalogue_ingest.fetch_catalogue_stateless", side_effect=StatelessListUnsupported("HTTP 400")),
            patch("agent_common.core.catalogue_ingest.fetch_catalogue_mcp", fallback),
            patch("agent.mcp_tools.mcp_client") as client_cls,
        ):
            from agent_common.core.tool_catalogue import build_server_catalogue, make_catalogue_tool

            fallback.return_value = build_server_catalogue(
                "gateway",
                [
                    make_catalogue_tool(
                        server_name="gateway", name="github_search", description="", input_schema={"type": "object"}
                    )
                ],
                source="mcp",
            )
            resolver = _resolver(provider)
            (tool,) = await resolver.resolve(["github_search"])
            fallback.call_args.args[0]()  # the session factory the SDK fallback was handed
            listing_connection = client_cls.call_args.args[0]

        assert stateless_supported(GATEWAY_URL) is False
        assert "refuses stateless tools/list" in caplog.text
        assert listing_connection["headers"]["Authorization"].startswith("Bearer "), "the SDK listing used the bearer"
        assert not (tool._connection.get("headers") or {}), "the tool still has no credential"
        assert resolver.stats["source"] == {"gateway": "mcp"}

    @pytest.mark.asyncio
    async def test_transient_error_falls_back_without_marking_endpoint(self, provider):
        from agent_common.core.tool_catalogue import build_server_catalogue, make_catalogue_tool

        cat = build_server_catalogue(
            "gateway",
            [
                make_catalogue_tool(
                    server_name="gateway", name="github_search", description="", input_schema={"type": "object"}
                )
            ],
            source="mcp",
        )
        with (
            patch("agent_common.core.catalogue_ingest.fetch_catalogue_stateless", side_effect=StatelessListError("502")),
            patch("agent_common.core.catalogue_ingest.fetch_catalogue_mcp", AsyncMock(return_value=cat)),
        ):
            (tool,) = await _resolver(provider).resolve(["github_search"])
        assert tool.name == "github_search"
        assert stateless_supported(GATEWAY_URL) is None

    @pytest.mark.asyncio
    async def test_stateless_disabled_goes_straight_to_sdk(self, provider):
        from agent_common.core.tool_catalogue import build_server_catalogue, make_catalogue_tool

        cat = build_server_catalogue(
            "gateway",
            [
                make_catalogue_tool(
                    server_name="gateway", name="github_search", description="", input_schema={"type": "object"}
                )
            ],
            source="mcp",
        )
        with (
            patch("agent_common.core.catalogue_ingest.fetch_catalogue_stateless", side_effect=AssertionError("must not be called")),
            patch("agent_common.core.catalogue_ingest.fetch_catalogue_mcp", AsyncMock(return_value=cat)),
        ):
            (tool,) = await _resolver(provider, stateless_list=False).resolve(["github_search"])
        assert tool.name == "github_search"


class TestRunnerWiring:
    def test_core_delegates_resolution_and_never_lists_the_whole_gateway(self):
        """The runner builds the shared sub-agent and lets it resolve tools.

        It used to own an ``McpToolResolver``; ADR-0009 converged it onto
        ``DynamicLocalAgentRunnable``, which lists per-user and hands back lazy tools
        bound to a call-time bearer. What must stay true either way is the thing this
        test was written for: nothing here asks the gateway for its whole tool list.
        """
        import inspect

        import agent.core as core

        src = inspect.getsource(core)
        assert "MultiServerMCPClient" not in src and "get_tools()" not in src
        assert "DynamicLocalAgentRunnable(" in src
        # The per-run provider still belongs to the runner: it owns the user's token and
        # the leeway, and hands them to the shared runnable rather than the reverse.
        assert "UserTokenProvider(" in src


class TestListingSurvivesATransientGateway:
    """A transient gateway must not fail a whole scheduled run on the first try.

    Nobody is watching a scheduled run, so a blip an interactive user would shrug off by
    asking again arrived as the job's own failure. The orchestrator has retried its
    listings all along (``_get_catalogue_with_retry``); this is the same policy from the
    same ``is_retryable_mcp_error`` predicate.

    These patch ``fetch_catalogue`` rather than serving HTTP, because the retried unit is
    one full listing: ``fetch_catalogue`` answers a failed stateless POST by falling back
    to the SDK session on its own, so a raw 503 never reaches the retry loop — what does
    is the error raised once both paths are exhausted.
    """

    @staticmethod
    def _transient() -> Exception:
        """What a 503 looks like by the time the MCP client (mcp 2.x) is done with it: the SDK
        test ``test_a_gateway_error_on_a_real_listing_is_retryable_and_says_so`` pins the shape."""
        return mcp.MCPError(-32603, "Server returned an error response")

    @pytest.mark.asyncio
    async def test_a_transient_failure_is_retried_and_then_succeeds(self, provider, monkeypatch):
        monkeypatch.setattr("agent_common.core.catalogue_ingest.asyncio.sleep", AsyncMock())
        calls: list[str] = []

        async def flaky(*, server_slug: str, **kw: Any) -> ServerCatalogue:
            calls.append(server_slug)
            if len(calls) == 1:
                raise TestListingSurvivesATransientGateway._transient()
            return ServerCatalogue(
                server_name=server_slug,
                tools={"github_search": _entry("github_search")},
                interface_hash="h",
                source="stateless",
            )

        monkeypatch.setattr("agent.mcp_tools.fetch_catalogue", flaky)
        tools = await _resolver(provider).resolve(["github_search"])

        assert [t.name for t in tools] == ["github_search"]
        assert len(calls) == 2, "the transient failure was retried rather than failing the run"

    @pytest.mark.asyncio
    async def test_a_non_retryable_failure_fails_immediately(self, provider, monkeypatch):
        """A rejected token is not a blip — retrying only delays the auth error."""
        sleep = AsyncMock()
        monkeypatch.setattr("agent_common.core.catalogue_ingest.asyncio.sleep", sleep)
        calls: list[str] = []

        async def forbidden(*, server_slug: str, **kw: Any) -> ServerCatalogue:
            calls.append(server_slug)
            response = httpx.Response(403, request=httpx.Request("POST", GATEWAY_URL))
            raise httpx.HTTPStatusError("403", request=response.request, response=response)

        monkeypatch.setattr("agent.mcp_tools.fetch_catalogue", forbidden)
        with pytest.raises(httpx.HTTPStatusError):
            await _resolver(provider).resolve(["github_search"])

        assert len(calls) == 1, "a 403 must not be retried"
        sleep.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_gateway_that_stays_down_gives_up_after_three_attempts(self, provider, monkeypatch):
        monkeypatch.setattr("agent_common.core.catalogue_ingest.asyncio.sleep", AsyncMock())
        calls: list[str] = []

        async def down(*, server_slug: str, **kw: Any) -> ServerCatalogue:
            calls.append(server_slug)
            raise TestListingSurvivesATransientGateway._transient()

        monkeypatch.setattr("agent.mcp_tools.fetch_catalogue", down)
        with pytest.raises(mcp.MCPError):
            await _resolver(provider).resolve(["github_search"])

        assert len(calls) == 3, "bounded: a gateway that is down is not a gateway that is blipping"


class TestBothServersAreListedConcurrently:
    """The two listings are independent endpoints, so the run pays the slower, not the sum.

    Discovery was measured as the largest contributor to time-to-first-token in the
    orchestrator, which gathers for this reason. A scheduled run has no warm parent
    registry to inherit from (``_pre_resolved_tools_for`` has no analogue here), so it
    pays a full listing on every run.
    """

    @pytest.mark.asyncio
    async def test_the_two_listings_overlap(self, provider, monkeypatch):
        in_flight = 0
        peak = 0

        async def slow(*, server_slug: str, **kw: Any) -> ServerCatalogue:
            nonlocal in_flight, peak
            in_flight += 1
            peak = max(peak, in_flight)
            try:
                await asyncio.sleep(0.05)
                name = "console_create_skill" if server_slug == "console" else "github_search"
                return ServerCatalogue(
                    server_name=server_slug,
                    tools={name: _entry(name, server_slug)},
                    interface_hash="h",
                    source="stateless",
                )
            finally:
                in_flight -= 1

        monkeypatch.setattr("agent.mcp_tools.fetch_catalogue", slow)
        tools = await _resolver(provider).resolve(["github_search", "console_create_skill"])

        assert {t.name for t in tools} == {"github_search", "console_create_skill"}
        assert peak == 2, "the gateway and console listings ran at the same time"

    @pytest.mark.asyncio
    async def test_the_process_wide_cap_bounds_concurrent_runs(self, provider, monkeypatch):
        """What the semaphore is actually for — the peak ACROSS runs, not within one.

        One run lists two servers, so per-run concurrency was never the risk. The
        scheduler claims up to ``claim_limit`` jobs a tick and dispatches them together,
        and agent-runner is the service that gets OOMKilled — so listing the two servers
        concurrently doubled what the process holds open at the peak. The orchestrator
        learned the same lesson at ~31 concurrent fetches; its cap is process-wide for
        exactly this reason, since a per-run limit still allows limit x N.
        """
        monkeypatch.setattr("agent.mcp_tools._DISCOVERY_CONCURRENCY", 3)
        monkeypatch.setattr("agent_common.core.catalogue_ingest._DISCOVERY_SEMAPHORE", None)
        in_flight = 0
        peak = 0

        async def slow(*, server_slug: str, **kw: Any) -> ServerCatalogue:
            nonlocal in_flight, peak
            in_flight += 1
            peak = max(peak, in_flight)
            try:
                await asyncio.sleep(0.02)
                name = "console_create_skill" if server_slug == "console" else "github_search"
                return ServerCatalogue(
                    server_name=server_slug,
                    tools={name: _entry(name, server_slug)},
                    interface_hash="h",
                    source="stateless",
                )
            finally:
                in_flight -= 1

        monkeypatch.setattr("agent.mcp_tools.fetch_catalogue", slow)
        # Five concurrent runs, two listings each: ten fetches wanting to be in flight.
        await asyncio.gather(
            *(
                _resolver(provider).resolve(["github_search", "console_create_skill"])
                for _ in range(5)
            )
        )

        assert peak <= 3, f"the process-wide cap did not hold (peak={peak})"


class TestAFailedListingLeavesNoOrphan:
    """One server failing must not leave the other listing running past the HTTP client.

    ``asyncio.gather`` does not cancel siblings when one raises. The surviving listing
    outlived the ``async with httpx.AsyncClient(...)`` that closes the client under it,
    retried against a closed client, and ended with nobody retrieving its exception —
    asyncio then logs "Task exception was never retrieved". Harmless to the run's outcome
    and pure noise in the logs of the service whose logs matter most during an outage.

    Deliberately does NOT stub ``asyncio.sleep``: the other tests here patch it through
    ``catalogue_ingest.asyncio``, which is the global module, so the stub would swallow
    this test's own sleep and the sibling would finish instantly whether or not it was
    awaited — the assertion would hold either way. Nothing retries here anyway (a 403 is
    not retryable), so there is no backoff to skip.
    """

    @staticmethod
    def _forbidden() -> httpx.HTTPStatusError:
        request = httpx.Request("POST", GATEWAY_URL)
        return httpx.HTTPStatusError("403", request=request, response=httpx.Response(403, request=request))

    @pytest.mark.asyncio
    async def test_the_sibling_is_awaited_before_the_failure_propagates(self, provider, monkeypatch):
        finished: list[str] = []

        async def one_fails(*, server_slug: str, **kw: Any) -> ServerCatalogue:
            if server_slug == "gateway":
                raise TestAFailedListingLeavesNoOrphan._forbidden()
            # Genuinely still in flight when the gateway's failure propagates.
            await asyncio.sleep(0.05)
            finished.append(server_slug)
            return ServerCatalogue(
                server_name=server_slug,
                tools={"console_create_skill": _entry("console_create_skill", server_slug)},
                interface_hash="h",
                source="stateless",
            )

        monkeypatch.setattr("agent.mcp_tools.fetch_catalogue", one_fails)

        with pytest.raises(httpx.HTTPStatusError):
            await _resolver(provider).resolve(["github_search", "console_create_skill"])

        # Checked at the moment the failure surfaces: with a bare gather the sibling is
        # still sleeping here, and goes on to use a client that is already closing.
        assert finished == ["console"], "the sibling listing was not awaited before the failure propagated"

    @pytest.mark.asyncio
    async def test_the_failure_still_propagates_rather_than_degrading(self, provider, monkeypatch):
        """Awaiting the sibling must not turn a failed listing into a partial catalogue.

        Fail-don't-degrade is ADR-0009's stated policy for discovery: a partial catalogue
        is a silently less capable run, not a smaller one.
        """

        async def one_fails(*, server_slug: str, **kw: Any) -> ServerCatalogue:
            if server_slug == "gateway":
                raise TestAFailedListingLeavesNoOrphan._forbidden()
            return ServerCatalogue(
                server_name=server_slug,
                tools={"console_create_skill": _entry("console_create_skill", server_slug)},
                interface_hash="h",
                source="stateless",
            )

        monkeypatch.setattr("agent.mcp_tools.fetch_catalogue", one_fails)

        # Not "the console half of the catalogue" — an error.
        with pytest.raises(httpx.HTTPStatusError):
            await _resolver(provider).resolve(["github_search", "console_create_skill"])


class _ListedGatana(GatanaGateway):
    """Gatana with a fixed server list (no HTTP for /api/v1/mcp-servers)."""

    def __init__(self, slugs: list[str], **kw: Any):
        super().__init__(url=GATEWAY_URL, audience="gatana", **kw)
        self._slugs = slugs

    async def list_servers(self, token_for):
        await token_for(self.audience)
        return [GatewayServer(slug=s, gateway=self.name) for s in self._slugs]


class TestToolIdentity:
    """ADR-0018: gateway tools carry their (server, tool) key; whitelists are keys."""

    @pytest.mark.asyncio
    async def test_a_key_selects_its_tool_and_stamps_the_ref(self, provider):
        with _patch_http(_serve({GATEWAY_URL: ["github_search", "jira_list"]}, [])):
            resolver = _resolver(provider)
            (tool,) = await resolver.resolve(["github/search"])
        assert tool.name == "github_search", "the model-facing name is unchanged"
        assert tool.metadata["tool_ref"] == "github/search"
        assert tool.metadata["server_name"] == "github"
        assert resolver.stats["unresolved"] == []

    @pytest.mark.asyncio
    async def test_full_catalogue_splits_aggregate_names_with_the_listed_servers(self, provider):
        with _patch_http(
            _serve({GATEWAY_URL: ["alloy-riad_getHealth", "alloy_getHealth", "stray"], CONSOLE_URL: ["console_x"]}, [])
        ):
            resolver = McpToolResolver(
                token_provider=provider,
                gateway=_ListedGatana(["alloy", "alloy-riad"]),
                console_mcp_url=CONSOLE_URL,
                console_client_id="agent-console",
                timeout=timedelta(seconds=5),
            )
            tools = {t.name: t for t in await resolver.resolve_all()}
        assert tools["alloy-riad_getHealth"].metadata["tool_ref"] == "alloy-riad/getHealth"
        assert tools["alloy_getHealth"].metadata["tool_ref"] == "alloy/getHealth"
        assert "tool_ref" not in tools["stray"].metadata, "no served slug prefixes it: no identity is invented"
        assert "tool_ref" not in tools["console_x"].metadata

    @pytest.mark.asyncio
    async def test_upstream_headers_are_added_per_call_for_the_tools_server(self, provider):
        calls: list[tuple[str, Any]] = []

        async def upstream(server: str, user_ctx: Any) -> dict[str, str]:
            calls.append((server, user_ctx))
            return {"x-mcp-github-authorization": "Bearer upstream"}

        with _patch_http(_serve({GATEWAY_URL: ["github_search"]}, [])):
            (tool,) = await _resolver(provider, upstream_headers=upstream).resolve(["github/search"])

        seen: dict[str, str] = {}

        async def send(extra) -> str:
            seen.update(extra)
            return "ok"

        await tool._gateway_call(send, listed_name="github_search")
        # Once for the listing (a gateway may need the credential to list) and once for the call.
        assert calls == [("github", provider), ("github", provider)]
        # Gatana's bearer is the connection's auth slot, minted per request; the call adds the rest.
        assert "Authorization" not in seen and (await tool._connection["auth"].token(None))
        assert seen == {"x-mcp-github-authorization": "Bearer upstream"}


class TestTwoGateways:
    """Gatana next to LiteLLM: a full catalogue lists both, a name both serve once (ADR-0018)."""

    PROXY = "http://proxy.example"

    def _resolver(self, provider: UserTokenProvider, litellm_servers: tuple[str, ...]) -> McpToolResolver:
        from ringier_a2a_sdk.tools import GatewayRegistry, LiteLLMGateway, LiteLLMUserAccess

        async def key_source(token_for):
            return LiteLLMUserAccess(api_key="sk-user", servers=litellm_servers)

        gatana = _ListedGatana(["compression", "github"])
        litellm = LiteLLMGateway(url=self.PROXY, key_source=key_source)
        return McpToolResolver(
            token_provider=provider,
            gateway=gatana,
            more_gateways=[litellm],
            registry=GatewayRegistry([gatana, litellm]),
            console_mcp_url=CONSOLE_URL,
            console_client_id="agent-console",
            timeout=timedelta(seconds=5),
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("granted", [True, False])
    async def test_a_name_both_serve_comes_from_the_users_copy(self, provider, granted):
        catalogues = {
            GATEWAY_URL: ["compression_search", "github_get_me"],
            f"{self.PROXY}/mcp/": ["compression-search", "hello-hi"] if granted else ["hello-hi"],
            CONSOLE_URL: [],
        }
        with _patch_http(_serve(catalogues, [])):
            resolver = self._resolver(provider, ("compression", "hello") if granted else ("hello",))
            tools = await resolver.resolve_all()
        by_key = {t.metadata["tool_ref"]: t for t in tools if "tool_ref" in t.metadata}
        assert sorted(by_key) == ["compression/search", "github/get_me", "hello/hi"]
        compression = by_key["compression/search"]
        assert compression.name == ("compression-search" if granted else "compression_search")
        assert compression._connection["url"] == (f"{self.PROXY}/mcp/" if granted else GATEWAY_URL)
