"""console-backend's own tool calls carry the user's Nannos-held connection (ADR-0018).

A watch on a server whose logins Nannos holds used to call the tool with no credential:
it parked ``not_connected``, was released when the owner connected, and parked again on
the next poll, for ever. The watch evaluator and the console's tool invoke now ask the
connections service in process (``InProcessConnectionsProvider``) through the same
``upstream_headers`` seam the agents use, and the single refresh-and-retry applies.

The connections service runs against the test database (FakeCrypto, respx for the
authorization server); the tool server sits behind LiteLLM, whose endpoint is mocked with
respx: it takes the user's key and the per-server credential header, which LiteLLM
forwards upstream as ``Authorization``.
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
import respx
from sqlalchemy import text

from console_backend.config import config
from console_backend.models.connection import ConnectionServerCreate
from console_backend.models.scheduled_job import JobType, ScheduledJob, ScheduleKind
from console_backend.services import mcp_tool_client
from console_backend.services.mcp_tool_client import PreparedCall, call_tool
from console_backend.services.tool_gateways import resolve_tool
from console_backend.services.upstream_credentials import InProcessConnectionsProvider
from console_backend.services.watch_evaluator import WatchEvaluator
from tests.test_connections import AS, CONSOLE, TOKENS, _add_user, _connect, _make_service

PROXY = "http://litellm-proxy.test"
CREDENTIAL = "x-mcp-github-authorization"
NOW = datetime.now(UTC)
MISSING = json.dumps({"errorCode": "credentials-missing", "message": "no token"})
REJECTED = json.dumps({"errorCode": "credentials-rejected", "message": "token refused"})


@pytest.fixture(autouse=True)
def nannos_held_github(monkeypatch):
    """``github`` served by LiteLLM, whose logins Nannos may hold (LiteLLM's default); the
    user's key comes from ``LocalLiteLLMKeySource`` (no HTTP round trip to itself)."""
    from ringier_a2a_sdk.tools import LiteLLMUserAccess

    from console_backend.services import tool_gateways
    from console_backend.services.tool_gateways import LocalLiteLLMKeySource, set_litellm_key_source

    monkeypatch.setattr(config, "frontend_url", CONSOLE)
    monkeypatch.setattr(config.mcp_gateway, "url", "")
    monkeypatch.setattr(config.mcp_gateway, "gateways", "litellm")
    monkeypatch.setattr(config.mcp_gateway, "litellm_mcp_url", PROXY)
    monkeypatch.setattr("console_backend.services.watch_evaluator.prepare_call", _console_token)
    tool_gateways._build.cache_clear()

    class _Validator:
        async def validate(self, token):
            assert token == "console-token"
            return {"sub": "watch-sub"}

    monkeypatch.setattr("console_backend.utils.jwt_validators.get_jwt_validator", lambda **_: _Validator())

    async def resolve(sub: str) -> LiteLLMUserAccess:
        RESOLVED.append(sub)
        return LiteLLMUserAccess(api_key="sk-watch", servers=("github",))

    RESOLVED.clear()
    set_litellm_key_source(LocalLiteLLMKeySource(resolve=resolve, cache_seconds=60))
    yield
    set_litellm_key_source(None)
    tool_gateways._build.cache_clear()
    mcp_tool_client.set_upstream_credentials(None)


RESOLVED: list[str] = []


async def _console_token(tool_name: str, access_token: str, *, user_id: str | None = None) -> PreparedCall:
    # This backend's own audience: the token its LiteLLM key source validates.
    return PreparedCall(target=await resolve_tool(tool_name, user_id=user_id), token="console-token")


@pytest.fixture
def service():
    return _make_service()


@pytest_asyncio.fixture
async def user(pg_session):
    return await _add_user(pg_session, "watch")


@pytest_asyncio.fixture
async def github(service, pg_session, test_admin_user_db):
    server = await service.create_server(
        pg_session,
        test_admin_user_db,
        ConnectionServerCreate(
            server="github",
            display_name="GitHub",
            auth_mode="preregistered",
            client_id="nannos-client",
            client_secret="s3cret-client",
            authorize_url=f"{AS}/authorize",
            token_url=f"{AS}/token",
            scopes=["repo"],
        ),
    )
    await pg_session.commit()
    return server


@pytest_asyncio.fixture
async def provider(service, pg_session, user_service):
    @asynccontextmanager
    async def session():
        yield pg_session

    provider = InProcessConnectionsProvider(
        connection_service=service, session_factory=session, user_service=user_service
    )
    mcp_tool_client.set_upstream_credentials(provider)
    return provider


def _watch(user_id: str) -> ScheduledJob:
    return ScheduledJob(
        id=1,
        user_id=user_id,
        name="Open issues",
        job_type=JobType.WATCH,
        schedule_kind=ScheduleKind.INTERVAL,
        interval_seconds=300,
        next_run_at=NOW + timedelta(minutes=5),
        check_tool="github/search_issues",
        check_args={"q": "is:open"},
        cel_expr="result.open > 0",
        enabled=True,
        max_failures=3,
        consecutive_failures=0,
        created_at=NOW,
        updated_at=NOW,
    )


def _tool_server(mock: respx.MockRouter, accepts: str):
    """LiteLLM's endpoint for the tool server: ``accepts`` is the one upstream token the server
    takes (sent as LiteLLM's per-server credential header); any other gets the runtime's markers."""
    seen: list[str | None] = []

    def answer(request):
        headers = {k.lower(): v for k, v in request.headers.items()}
        assert headers["x-litellm-api-key"] == "Bearer sk-watch"
        assert "authorization" not in headers  # the upstream token only in LiteLLM's credential header
        token = headers.get(CREDENTIAL)
        seen.append(token)
        body = json.loads(request.content)
        if token == f"Bearer {accepts}":
            result = {"content": [{"type": "text", "text": json.dumps({"open": 3})}]}
        else:
            marker = MISSING if token is None else REJECTED
            result = {"content": [{"type": "text", "text": marker}], "isError": True}
        return respx.MockResponse(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})

    mock.post(url__startswith=f"{PROXY}/mcp").mock(side_effect=answer)
    return seen

class TestTheWatchLoop:
    @pytest.mark.asyncio
    async def test_a_watch_parks_until_connected_and_then_runs_instead_of_parking_again(
        self, service, pg_session, github, user, provider
    ):
        evaluator = WatchEvaluator()
        job = _watch(user.id)

        # Not connected: parked on the server, before the tool is called at all.
        with respx.mock(assert_all_called=False) as mock:
            seen = _tool_server(mock, accepts="at-1")
            outcome = await evaluator.evaluate(pg_session, job, "owner-access-token")
        assert seen == []
        requirement = outcome.auth_ask["auth_requirement"]
        assert requirement["service"] == "github"  # what the connect releases it by
        assert requirement["auth_methods"][0]["auth_url"] == f"{CONSOLE}/api/v1/connections/github/authorize"

        # The owner connects. The released run's check now carries their token and runs.
        _, outcome_of_connect, _ = await _connect(service, pg_session, user)
        assert outcome_of_connect.connected
        with respx.mock(assert_all_called=False) as mock:
            seen = _tool_server(mock, accepts="at-1")
            outcome = await evaluator.evaluate(pg_session, job, "owner-access-token")
        assert seen == ["Bearer at-1"]
        assert outcome.auth_ask is None and outcome.error is None
        assert outcome.condition_met is True and outcome.check_result == {"open": 3}

    @pytest.mark.asyncio
    async def test_a_rejected_token_is_refreshed_and_the_check_re_run_once(
        self, service, pg_session, github, user, provider
    ):
        await _connect(service, pg_session, user)
        await pg_session.execute(text("UPDATE user_connections SET refreshed_at = NOW() - INTERVAL '1 hour'"))
        await pg_session.commit()
        with respx.mock(assert_all_called=False) as mock:
            seen = _tool_server(mock, accepts="at-2")
            refresh = mock.post(f"{AS}/token").respond(200, json={**TOKENS, "access_token": "at-2"})
            outcome = await WatchEvaluator().evaluate(pg_session, _watch(user.id), "owner-access-token")
        assert seen == ["Bearer at-1", "Bearer at-2"]
        assert refresh.call_count == 1
        assert outcome.condition_met is True and outcome.auth_ask is None

    @pytest.mark.asyncio
    async def test_a_token_rejected_again_parks_as_rejected(self, service, pg_session, github, user, provider):
        await _connect(service, pg_session, user)
        await pg_session.execute(text("UPDATE user_connections SET refreshed_at = NOW() - INTERVAL '1 hour'"))
        await pg_session.commit()
        with respx.mock(assert_all_called=False) as mock:
            seen = _tool_server(mock, accepts="never")
            mock.post(f"{AS}/token").respond(200, json={**TOKENS, "access_token": "at-2"})
            outcome = await WatchEvaluator().evaluate(pg_session, _watch(user.id), "owner-access-token")
        assert len(seen) == 2
        requirement = outcome.auth_ask["auth_requirement"]
        assert requirement["service"] == "github"
        assert "refused" in requirement["auth_methods"][0]["description"]


class TestInvoke:
    @pytest.mark.asyncio
    async def test_the_console_invoke_carries_the_users_connection(self, service, pg_session, github, user, provider):
        await _connect(service, pg_session, user)
        with respx.mock(assert_all_called=False) as mock:
            seen = _tool_server(mock, accepts="at-1")
            call = await call_tool("console-token", "github/search_issues", {"q": "x"}, user_ctx=user)
        assert seen == ["Bearer at-1"] and call.result == {"open": 3}

    @pytest.mark.asyncio
    async def test_without_a_user_nothing_is_forwarded(self, service, pg_session, github, user, provider):
        """A call made as nobody (no ``user_ctx``) is the pre-seam call: no credential."""
        with respx.mock(assert_all_called=False) as mock:
            seen = _tool_server(mock, accepts="at-1")
            call = await call_tool("console-token", "github/search_issues", {})
        assert seen == [None] and call.is_error


    @pytest.mark.asyncio
    async def test_a_server_without_a_connection_server_is_called_without_a_credential(self, pg_session, user, provider):
        """Holder-as-data: Nannos holds a server's logins exactly when a connection server
        exists for it. With none registered, the call goes on with nothing added (a server
        an admin added at runtime with no per-user login), instead of failing."""
        with respx.mock(assert_all_called=False) as mock:
            seen = _tool_server(mock, accepts="at-1")
            call = await call_tool("console-token", "github/search_issues", {}, user_ctx=user)
        assert seen == [None] and call.is_error  # the tool server itself refuses: no token

# ------------------------------------------------------------------ listing (tools/list)


def _listing_server(mock: respx.MockRouter, accepts: str, *, per_server_refuses: bool = False):
    """LiteLLM's ``tools/list``: ``github`` (an upstream that wants a login to list, like
    GitHub's) is listed only with the user's token in its credential header. Without it the
    aggregate endpoint leaves the server out (LiteLLM logs the upstream 401), and the
    server's own endpoint answers 401 when ``per_server_refuses``."""
    seen: list[tuple[str, str | None]] = []

    def answer(request):
        headers = {k.lower(): v for k, v in request.headers.items()}
        assert headers["x-litellm-api-key"] == "Bearer sk-watch"
        assert "authorization" not in headers
        token = headers.get(CREDENTIAL)
        seen.append((request.url.path, token))
        body = json.loads(request.content)
        assert body["method"] == "tools/list"
        if token != f"Bearer {accepts}" and per_server_refuses:
            return respx.MockResponse(401, json={"error": "upstream refused"})
        tools = [{"name": "github-search_issues", "inputSchema": {"type": "object"}}] if token == f"Bearer {accepts}" else []
        return respx.MockResponse(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"tools": tools}})

    mock.post(url__startswith=f"{PROXY}/mcp").mock(side_effect=answer)
    return seen


async def _console_source(audience: str) -> str:
    return "console-token"


class TestListing:
    """A listing carries the user's Nannos-held credential exactly like a call: an upstream
    that wants a login to list (GitHub) is listed only with it."""

    @staticmethod
    def _gateway():
        from console_backend.services.tool_gateways import registry

        return registry().get("litellm")

    @pytest.mark.asyncio
    async def test_the_aggregate_listing_carries_the_users_connection(self, service, pg_session, github, user, provider):
        from console_backend.routers.mcp_router import list_gateway_raw_tools

        await _connect(service, pg_session, user)
        needs: dict = {}
        with respx.mock(assert_all_called=False) as mock:
            seen = _listing_server(mock, accepts="at-1")
            listed = await list_gateway_raw_tools(self._gateway(), _console_source, None, user_ctx=user, needs=needs)
        assert seen == [("/mcp/", "Bearer at-1")]
        assert [ref.key for _, ref in listed] == ["github/search_issues"]
        assert needs == {}

    @pytest.mark.asyncio
    async def test_a_server_the_user_has_not_connected_is_reported_not_failed(self, github, user, provider):
        from console_backend.routers.mcp_router import _needs_connection, list_gateway_raw_tools

        needs: dict = {}
        with respx.mock(assert_all_called=False) as mock:
            seen = _listing_server(mock, accepts="at-1")
            listed = await list_gateway_raw_tools(self._gateway(), _console_source, None, user_ctx=user, needs=needs)
        assert seen == [("/mcp/", None)] and listed == []
        [note] = _needs_connection(needs)
        assert note.server == "github" and note.reason == "not_connected"
        assert note.connect_url == f"{CONSOLE}/api/v1/connections/github/authorize"

    @pytest.mark.asyncio
    async def test_one_servers_listing_carries_the_connection(self, service, pg_session, github, user, provider):
        from console_backend.routers.mcp_router import list_gateway_raw_tools

        await _connect(service, pg_session, user)
        with respx.mock(assert_all_called=False) as mock:
            seen = _listing_server(mock, accepts="at-1", per_server_refuses=True)
            listed = await list_gateway_raw_tools(self._gateway(), _console_source, "github", user_ctx=user)
        assert seen == [("/mcp/github", "Bearer at-1")]
        assert [ref.key for _, ref in listed] == ["github/search_issues"]

    @pytest.mark.asyncio
    async def test_one_unconnected_servers_refusal_is_no_tools_not_an_error(self, github, user, provider):
        from console_backend.routers.mcp_router import list_gateway_raw_tools

        needs: dict = {}
        with respx.mock(assert_all_called=False) as mock:
            _listing_server(mock, accepts="at-1", per_server_refuses=True)
            listed = await list_gateway_raw_tools(
                self._gateway(), _console_source, "github", user_ctx=user, needs=needs
            )
        assert listed == [] and set(needs) == {"github"}

    @pytest.mark.asyncio
    async def test_a_connected_servers_refusal_still_fails_the_listing(self, service, pg_session, github, user, provider):
        """Only a server the user must connect first is excused: any other refusal is the
        gateway's and fails the listing as before."""
        import httpx

        from console_backend.routers.mcp_router import list_gateway_raw_tools

        await _connect(service, pg_session, user)
        with respx.mock(assert_all_called=False) as mock:
            _listing_server(mock, accepts="another-token", per_server_refuses=True)
            with pytest.raises(httpx.HTTPStatusError):
                await list_gateway_raw_tools(self._gateway(), _console_source, "github", user_ctx=user)

    @pytest.mark.asyncio
    async def test_without_a_user_nothing_is_added(self, service, pg_session, github, user, provider):
        """A listing made as nobody (no ``user_ctx``) is the old listing."""
        from console_backend.routers.mcp_router import list_gateway_raw_tools

        await _connect(service, pg_session, user)
        with respx.mock(assert_all_called=False) as mock:
            seen = _listing_server(mock, accepts="at-1")
            await list_gateway_raw_tools(self._gateway(), _console_source, None)
        assert seen == [("/mcp/", None)]


# ------------------------------------------------------------------ on the LiteLLM gateway (Amendment 1)

class TestOnLiteLLM:
    """console-backend's own call through LiteLLM mints its own audience for the user's key."""

    @pytest.mark.asyncio
    async def test_token_for_mints_the_backends_own_audience_for_the_key(self, monkeypatch):
        from console_backend.services import mcp_tool_client as client

        audiences: list[str] = []

        async def exchange(token: str, audience: str) -> str:
            audiences.append(audience)
            return "console-token"

        monkeypatch.setattr(client, "exchange_for_audience", exchange)
        prepared = await client.prepare_call("github/search_issues", "user-token")
        assert prepared.token == "console-token" and prepared.target.gateway.name == "litellm"
        assert audiences == [config.oidc.client_id]
