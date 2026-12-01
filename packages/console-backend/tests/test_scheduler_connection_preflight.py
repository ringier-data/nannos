"""Pre-flight for scheduled jobs on Nannos-held servers (ADR-0018 point 4).

A job whose tools are on a server whose logins Nannos holds cannot run for a user who has
not connected that server. Mirroring ADR-0011 point 6 for a missing offline token:

- what the user starts themselves (create, subscribe, copy, resume, switch on, re-point
  the tools of an enabled job) is refused with a 400 carrying the connect link;
- before each run, a subscriber who is not connected has the subscription held
  (``awaiting_connection``, naming the server) instead of a failed run;
- connecting releases the held subscriptions (re-checked: one still missing another
  server stays held, naming that one).

An expired connection is not connected; a server Nannos does not hold is never checked.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from sqlalchemy import text

from console_backend.config import config
from console_backend.models.connection import ConnectionServerCreate
from console_backend.models.scheduled_job import JobRunStatus, PauseCode, ScheduledJobUpdate
from console_backend.services.connection_preflight import ConnectionPreflight, ConnectionRequiredError
from console_backend.services.scheduler_engine import SchedulerEngine
from tests.scheduler_helpers import make_job
from tests.test_connections import AS, CONSOLE, _connect, _make_service
from tests.test_scheduler_sharing import _task_create, _watch_create
from tests.test_scheduler_sign_in_guard import _count, _shared, world  # noqa: F401 - the fixture

CHECK = "github/search_issues"
LINK = f"{CONSOLE}/api/v1/connections/github/authorize"


@pytest.fixture(autouse=True)
def nannos_held_github(monkeypatch):
    """``github`` (direct, Nannos-held) and ``srv`` (direct, gateway-held); no Gatana."""
    monkeypatch.setattr(config, "frontend_url", CONSOLE)
    monkeypatch.setattr(config.connections, "enabled", True)
    monkeypatch.setattr(config.mcp_gateway, "url", "")
    monkeypatch.setattr(
        config.mcp_gateway,
        "direct_servers",
        json.dumps([{"slug": "github", "url": "http://github.test/mcp"}, {"slug": "srv", "url": "http://srv.test/mcp"}]),
    )
    monkeypatch.setattr(config.mcp_gateway, "gateways", '[{"name": "direct", "servers": {"github": "nannos"}}]')


@pytest.fixture
def connections():
    return _make_service()


@pytest_asyncio.fixture
async def ready(world, connections, test_admin_user_db):  # noqa: F811 - pytest fixture injection
    """The sign-in guard's world with pre-flight wired and ``github`` registered."""
    db = world["db"]
    await connections.create_server(
        db,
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
    await db.commit()
    world["service"].set_connection_preflight(ConnectionPreflight())
    world["ready"].add(world["users"]["member"].id)  # signed in; only the connection is missing
    world["connect"] = lambda user: _connect(connections, db, user)
    return world


class TestWhatTheUserStartsIsRefusedWithTheConnectLink:
    @pytest.mark.asyncio
    async def test_create_is_refused_before_anything_is_written(self, ready):
        svc, db, u = ready["service"], ready["db"], ready["users"]
        with pytest.raises(ConnectionRequiredError) as exc:
            await svc.create_job(db, _watch_create(check_tool=CHECK), u["owner"])
        assert isinstance(exc.value, ValueError)  # every router answers it with a 400
        assert LINK in str(exc.value) and exc.value.servers == ["github"]
        assert await _count(db, "scheduled_job_definitions") == 0

        await ready["connect"](u["owner"])
        job = await svc.create_job(db, _watch_create(check_tool=CHECK), u["owner"])
        assert job.enabled is True

    @pytest.mark.asyncio
    async def test_an_inline_agents_tools_count_before_the_agent_is_created(self, ready):
        svc, db, u = ready["service"], ready["db"], ready["users"]
        inline = _task_create(
            sub_agent_parameters={
                "name": "inline",
                "description": "x",
                "model": "claude-sonnet-4.5",
                "system_prompt": "y",
                "mcp_tools": ["github/list_issues"],
            },
        )
        with pytest.raises(ConnectionRequiredError):
            await svc.create_job(db, inline, u["owner"])
        ready["sub_agents"].create_sub_agent.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_referenced_agents_tools_count(self, ready):
        svc, db, u = ready["service"], ready["db"], ready["users"]
        agent = MagicMock()
        agent.config_version.mcp_tools = ["github/list_issues", "console_list_jobs"]
        ready["sub_agents"].get_sub_agent_by_id = AsyncMock(return_value=agent)
        ready["sub_agents"].get_accessible_sub_agents = AsyncMock(return_value=([MagicMock(id=7)], 1))
        with pytest.raises(ConnectionRequiredError):
            await svc.create_job(db, _task_create(sub_agent_id=7), u["owner"])

    @pytest.mark.asyncio
    async def test_a_server_nannos_does_not_hold_is_not_checked(self, ready):
        job = await ready["service"].create_job(ready["db"], _watch_create(), ready["users"]["owner"])
        assert job.enabled is True  # srv/ping_tool: its gateway holds the logins

    @pytest.mark.asyncio
    async def test_subscribe_copy_and_switch_on_are_refused(self, ready):
        svc, db, u = ready["service"], ready["db"], ready["users"]
        await ready["connect"](u["owner"])
        job = await svc.create_job(db, _watch_create(check_tool=CHECK), u["owner"])
        await svc.update_permissions(
            db, job.definition_id, [{"user_group_id": ready["group"], "permissions": ["read"]}], u["owner"]
        )
        await db.commit()

        with pytest.raises(ConnectionRequiredError):
            await svc.subscribe(db, job.definition_id, u["member"])
        with pytest.raises(ConnectionRequiredError):
            await svc.copy_definition(db, job.definition_id, u["member"])
        assert await svc.repo.get_subscription_for(db, job.definition_id, u["member"].id) is None

        # The owner's connection expires: switching their paused job on is refused.
        await svc.pause_job(db, job.id, u["owner"])
        await db.execute(text("UPDATE user_connections SET state = 'expired', expired_at = NOW()"))
        await db.commit()
        with pytest.raises(ConnectionRequiredError):
            await svc.resume_job(db, job.id, u["owner"])
        with pytest.raises(ConnectionRequiredError):
            await svc.update_job(db, job.id, ScheduledJobUpdate(enabled=True), u["owner"])

    @pytest.mark.asyncio
    async def test_re_pointing_an_enabled_jobs_check_is_refused_but_other_edits_are_not(self, ready):
        svc, db, u = ready["service"], ready["db"], ready["users"]
        job = await svc.create_job(db, _watch_create(), u["owner"])
        with pytest.raises(ConnectionRequiredError):
            await svc.update_job(db, job.id, ScheduledJobUpdate(), u["owner"], check_tool=CHECK)
        edited = await svc.update_job(db, job.id, ScheduledJobUpdate(), u["owner"], name="Renamed")
        assert edited.name == "Renamed"


class TestHoldAndRelease:
    @pytest.mark.asyncio
    async def test_the_hold_names_the_server_and_a_connect_releases_it(self, ready):
        svc, db, u = ready["service"], ready["db"], ready["users"]
        await ready["connect"](u["owner"])
        job = await svc.create_job(db, _watch_create(check_tool=CHECK), u["owner"])
        await db.execute(text("DELETE FROM user_connections"))
        await svc.repo.disable_subscription(db, job.id, PauseCode.AWAITING_CONNECTION, {"server": "github"})
        await db.commit()

        held = await svc.repo.get_job(db, job.id)
        assert held.pause_code is PauseCode.AWAITING_CONNECTION and "github" in held.paused_reason
        assert await svc.missing_connections(db, held) == ["github"]

        # Released only once the connection exists: re-checked, still held without it.
        assert await svc.release_connection_holds(db, u["owner"]) == 0
        assert (await svc.repo.get_job(db, job.id)).pause_code is PauseCode.AWAITING_CONNECTION

        await ready["connect"](u["owner"])
        assert await svc.release_connection_holds(db, u["owner"]) == 1
        back = await svc.repo.get_job(db, job.id)
        assert back.enabled is True and back.pause_code is None
        assert await svc.missing_connections(db, back) == []

    @pytest.mark.asyncio
    async def test_a_run_of_a_subscriber_who_is_not_connected_holds_the_subscription(self):
        engine = MagicMock()
        engine._missing_connections = AsyncMock(return_value=["github"])
        engine._finalize = AsyncMock()
        job = make_job(job_id=5, sub_agent_id=None)

        ran = await SchedulerEngine._subscriber_connected(engine, MagicMock(), job, 11, MagicMock())

        assert ran is False
        kwargs = engine._finalize.await_args.kwargs
        assert kwargs["pause_code"] is PauseCode.AWAITING_CONNECTION
        assert kwargs["pause_detail"] == {"server": "github"}
        assert kwargs["counts_as_failure"] is False and kwargs["status"] is JobRunStatus.FAILED
        assert "/api/v1/connections/github/authorize" in kwargs["error_message"]

    @pytest.mark.asyncio
    async def test_a_connected_subscriber_runs(self):
        engine = MagicMock()
        engine._missing_connections = AsyncMock(return_value=[])
        engine._finalize = AsyncMock()
        assert await SchedulerEngine._subscriber_connected(engine, MagicMock(), make_job(), 1, MagicMock()) is True
        engine._finalize.assert_not_awaited()


class TestPreflight:
    @pytest.mark.asyncio
    async def test_keys_and_legacy_names_count_and_expired_is_not_connected(self, ready):
        db, owner = ready["db"], ready["users"]["owner"]
        preflight = ConnectionPreflight()
        tools = ["github_search_issues", "srv/ping_tool", "console_list_jobs", None]
        assert await preflight.missing(db, owner.id, tools) == ["github"]
        await ready["connect"](owner)
        assert await preflight.missing(db, owner.id, [CHECK]) == []
        await db.execute(text("UPDATE user_connections SET state = 'expired', expired_at = NOW()"))
        await db.commit()
        assert await preflight.missing(db, owner.id, [CHECK]) == ["github"]

    @pytest.mark.asyncio
    async def test_nothing_is_checked_when_connections_are_off(self, ready, monkeypatch):
        monkeypatch.setattr(config.connections, "enabled", False)
        assert await ConnectionPreflight().missing(ready["db"], ready["users"]["owner"].id, [CHECK]) == []
