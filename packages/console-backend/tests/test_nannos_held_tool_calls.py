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
from console_backend.services.mcp_tool_client import call_tool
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
    monkeypatch.setattr("console_backend.services.watch_evaluator.token_for", _no_identity)
    yield
    mcp_tool_client.set_upstream_credentials(None)


async def _no_identity(tool_name: str, access_token: str) -> str:
    return ""  # a direct server identifies no user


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
