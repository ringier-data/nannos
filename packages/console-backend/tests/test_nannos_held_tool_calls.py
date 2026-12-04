"""console-backend's own tool calls carry the user's Nannos-held connection (ADR-0018).

A watch on a server whose logins Nannos holds used to call the tool with no credential:
it parked ``not_connected``, was released when the owner connected, and parked again on
the next poll, for ever. The watch evaluator and the console's tool invoke now ask the
connections service in process (``InProcessConnectionsProvider``) through the same
``upstream_headers`` seam the agents use, and the single refresh-and-retry applies.

The connections service runs against the test database (FakeCrypto, respx for the
authorization server); the tool server is a direct server mocked with respx.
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

TOOL_URL = "http://github-mcp.test/mcp"
NOW = datetime.now(UTC)
MISSING = json.dumps({"errorCode": "credentials-missing", "message": "no token"})
REJECTED = json.dumps({"errorCode": "credentials-rejected", "message": "token refused"})


@pytest.fixture(autouse=True)
def nannos_held_github(monkeypatch):
    """One direct server, ``github``, whose logins Nannos holds; no Gatana."""
    monkeypatch.setattr(config, "frontend_url", CONSOLE)
    monkeypatch.setattr(config.mcp_gateway, "url", "")
    monkeypatch.setattr(config.mcp_gateway, "direct_servers", json.dumps([{"slug": "github", "url": TOOL_URL}]))
    monkeypatch.setattr(config.mcp_gateway, "gateways", '[{"name": "direct", "connections_holder": "nannos"}]')
    monkeypatch.setattr("console_backend.services.watch_evaluator.prepare_call", _no_identity)
    yield
    mcp_tool_client.set_upstream_credentials(None)


async def _no_identity(tool_name: str, access_token: str, *, user_id: str | None = None) -> PreparedCall:
    # A direct server identifies no user.
    return PreparedCall(target=await resolve_tool(tool_name, user_id=user_id), token="")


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
    """The tool server: ``accepts`` is the one token it takes; any other gets the runtime's markers."""
    seen: list[str | None] = []

    def answer(request):
        token = request.headers.get("authorization")
        seen.append(token)
        body = json.loads(request.content)
        if token == f"Bearer {accepts}":
            result = {"content": [{"type": "text", "text": json.dumps({"open": 3})}]}
        else:
            marker = MISSING if token is None else REJECTED
            result = {"content": [{"type": "text", "text": marker}], "isError": True}
        return respx.MockResponse(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})

    mock.post(TOOL_URL).mock(side_effect=answer)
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
            call = await call_tool("", "github/search_issues", {"q": "x"}, user_ctx=user)
        assert seen == ["Bearer at-1"] and call.result == {"open": 3}

    @pytest.mark.asyncio
    async def test_without_a_user_nothing_is_forwarded(self, service, pg_session, github, user, provider):
        """A call made as nobody (no ``user_ctx``) is the pre-seam call: no credential."""
        with respx.mock(assert_all_called=False) as mock:
            seen = _tool_server(mock, accepts="at-1")
            call = await call_tool("", "github/search_issues", {})
        assert seen == [None] and call.is_error


    @pytest.mark.asyncio
    async def test_a_server_without_a_connection_server_is_called_without_a_credential(self, pg_session, user, provider):
        """Holder-as-data: Nannos holds a server's logins exactly when a connection server
        exists for it. With none registered, the call goes on with nothing added (a server
        an admin added at runtime with no per-user login), instead of failing."""
        with respx.mock(assert_all_called=False) as mock:
            seen = _tool_server(mock, accepts="at-1")
            call = await call_tool("", "github/search_issues", {}, user_ctx=user)
        assert seen == [None] and call.is_error  # the tool server itself refuses: no token

# ------------------------------------------------------------------ on the LiteLLM gateway (Amendment 1)

PROXY = "http://litellm-proxy.test"


class TestOnLiteLLM:
    """console-backend's own call through LiteLLM: the user's key from ``LocalLiteLLMKeySource``
    (no HTTP round trip to itself) and the user's connection from the in-process provider,
    only in LiteLLM's per-server credential header."""

    @pytest.fixture(autouse=True)
    def litellm_held_github(self, monkeypatch):
        from ringier_a2a_sdk.tools import LiteLLMUserAccess

        from console_backend.services import tool_gateways
        from console_backend.services.tool_gateways import LocalLiteLLMKeySource, set_litellm_key_source

        monkeypatch.setattr(config.mcp_gateway, "gateways", "litellm")
        monkeypatch.setattr(config.mcp_gateway, "litellm_mcp_url", PROXY)
        tool_gateways._build.cache_clear()

        class _Validator:
            async def validate(self, token):
                assert token == "console-token"
                return {"sub": "watch-sub"}

        monkeypatch.setattr("console_backend.utils.jwt_validators.get_jwt_validator", lambda **_: _Validator())
        resolved: list[str] = []

        async def resolve(sub: str) -> LiteLLMUserAccess:
            resolved.append(sub)
            return LiteLLMUserAccess(api_key="sk-watch", servers=("github",))

        set_litellm_key_source(LocalLiteLLMKeySource(resolve=resolve, cache_seconds=60))
        self.resolved = resolved
        yield
        set_litellm_key_source(None)
        tool_gateways._build.cache_clear()

    @staticmethod
    def _proxy(mock: respx.MockRouter, accepts: str) -> list[dict]:
        seen: list[dict] = []

        def answer(request):
            headers = {k.lower(): v for k, v in request.headers.items()}
            seen.append(headers)
            body = json.loads(request.content)
            assert headers["x-litellm-api-key"] == "Bearer sk-watch"
            assert body["params"]["name"] == "github-search_issues"
            if headers.get("x-mcp-github-authorization") == f"Bearer {accepts}":
                result = {"content": [{"type": "text", "text": json.dumps({"open": 3})}]}
            else:
                result = {"content": [{"type": "text", "text": REJECTED}], "isError": True}
            return respx.MockResponse(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})

        mock.post(f"{PROXY}/mcp/").mock(side_effect=answer)
        return seen

    @pytest.mark.asyncio
    async def test_the_invoke_carries_the_users_key_and_connection(self, service, pg_session, github, user, provider):
        await _connect(service, pg_session, user)
        with respx.mock(assert_all_called=False) as mock:
            seen = self._proxy(mock, accepts="at-1")
            call = await call_tool("console-token", "github/search_issues", {"q": "x"}, user_ctx=user)
        assert call.result == {"open": 3} and not call.is_error
        assert seen[0]["x-mcp-github-authorization"] == "Bearer at-1"
        assert "authorization" not in seen[0]
        assert self.resolved == ["watch-sub"]

    @pytest.mark.asyncio
    async def test_a_rejected_token_is_refreshed_and_re_run_once(self, service, pg_session, github, user, provider):
        await _connect(service, pg_session, user)
        await pg_session.execute(text("UPDATE user_connections SET refreshed_at = NOW() - INTERVAL '1 hour'"))
        await pg_session.commit()
        with respx.mock(assert_all_called=False) as mock:
            seen = self._proxy(mock, accepts="at-2")
            refresh = mock.post(f"{AS}/token").respond(200, json={**TOKENS, "access_token": "at-2"})
            call = await call_tool("console-token", "github/search_issues", {}, user_ctx=user)
        assert [h["x-mcp-github-authorization"] for h in seen] == ["Bearer at-1", "Bearer at-2"]
        assert refresh.call_count == 1 and call.result == {"open": 3}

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
