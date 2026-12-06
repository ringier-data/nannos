"""The console's own MCP tools on the front door (ADR-0018 point 9).

Selectable in a profile under ``console``: ``console/*`` gives the read-only ones; a tool
that writes is offered only when the profile names it, and only under the risk ceiling.
Calls run in process as the user the front door resolved, never with the client's token.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import mcp.types as mcp_types
import pytest
import pytest_asyncio
import respx
from fastapi import Depends, FastAPI
from pydantic import BaseModel

from console_backend.dependencies import require_auth
from console_backend.middleware.session_middleware import SessionMiddleware as CustomSessionMiddleware
from console_backend.models.user import User
from console_backend.routers.console_mcp import ConsoleMcp
from console_backend.services.front_door_console import ConsoleTools, front_door_console_name
from console_backend.services.front_door_service import FrontDoorCaller, FrontDoorUnknownTool
from tests.test_front_door import CHATGPT, _add_user, _assign, _audit_rows, _mock_tools, _service


@pytest_asyncio.fixture
async def user(pg_session) -> User:
    return await _add_user(pg_session, "fd-console")


class _Job(BaseModel):
    name: str


class _Search(BaseModel):
    query: str


def _console_app() -> tuple[FastAPI, ConsoleMcp]:
    """A small console: one read, one write, one read-through-POST, the gateway lister."""
    app = FastAPI()
    app.add_middleware(CustomSessionMiddleware)
    app.state.session_service = SimpleNamespace()
    app.state.user_service = SimpleNamespace()

    @app.get("/me", tags=["MCP"], operation_id="console_whoami")
    async def whoami(user: User = Depends(require_auth)) -> dict:
        return {"user": user.id}

    @app.post("/things", tags=["MCP"], operation_id="scheduler_create_job")
    async def create(body: _Job, user: User = Depends(require_auth)) -> dict:
        return {"created_by": user.id, "keys": sorted(body.model_dump())}

    @app.post("/search", tags=["MCP"], operation_id="console_web_search")
    async def search(body: _Search, user: User = Depends(require_auth)) -> dict:
        return {"q": body.query}

    @app.get("/grep", tags=["MCP"], operation_id="console_grep_mcp_tools")
    async def grep(user: User = Depends(require_auth)) -> dict:
        return {}

    return app, ConsoleMcp(app)


@pytest.mark.asyncio
async def test_a_console_tool_runs_in_process_as_the_user(user):
    app, server = _console_app()
    tools = ConsoleTools(lambda: server)
    result = await tools.call(user, "console_whoami", {})
    assert not result.is_error and f'"user": "{user.id}"' in result.content[0].text
    write = await tools.call(user, "scheduler_create_job", {"name": "x"})
    assert f'"created_by": "{user.id}"' in write.content[0].text


@pytest.mark.asyncio
async def test_without_the_in_process_user_the_route_refuses(user):
    """The route's own checks apply: no user, no call (the scope key is the only way in)."""
    import httpx

    app, _ = _console_app()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://apiserver") as client:
        assert (await client.get("/me")).status_code == 401


def test_only_reads_are_covered_by_the_server_selector():
    app, server = _console_app()
    tools = ConsoleTools(lambda: server)
    assert tools.read_only("console_whoami") and tools.read_only("console_web_search")
    assert not tools.read_only("scheduler_create_job")
    assert not tools.read_only("console_grep_mcp_tools"), "the gateway lister is never in console/*"
    assert front_door_console_name("console_whoami") == "console_whoami"
    assert front_door_console_name("scheduler_create_job") == "console_scheduler_create_job"


class FakeConsole:
    """The console tool source, recording who calls what."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict]] = []

    def tools(self, user: User) -> list[mcp_types.Tool]:
        return [
            mcp_types.Tool(name="console_list_models", description="List models", inputSchema={"type": "object"}),
            mcp_types.Tool(
                name="scheduler_delete_job", description="Delete a scheduled job", inputSchema={"type": "object"}
            ),
            mcp_types.Tool(name="scheduler_pause_job", description="Pause a job", inputSchema={"type": "object"}),
        ]

    def read_only(self, name: str) -> bool:
        return name == "console_list_models"

    async def call(self, user: User, name: str, arguments: dict[str, Any]) -> mcp_types.CallToolResult:
        self.calls.append((user.id, name, arguments))
        return mcp_types.CallToolResult(content=[mcp_types.TextContent(type="text", text="ok")])


async def _caller(
    pg_session, admin, user, tools: list[str], ceiling: float = 0.4, name: str = "chatgpt"
) -> tuple[Any, FrontDoorCaller, FakeConsole]:
    service = _service()
    console = FakeConsole()
    service._console_tools = console
    client_id = CHATGPT if name == "chatgpt" else f"https://{name}.example/client.json"
    await _assign(service, pg_session, admin, tools=tools, ceiling=ceiling, value=client_id, name=name)
    caller = FrontDoorCaller(
        user=user, oauth_client_id=client_id, client=await service.resolve_client(pg_session, client_id)
    )
    return service, caller, console


async def _names(service, pg_session, caller) -> list[str]:
    with respx.mock(assert_all_called=False) as router:
        _mock_tools(router, [])
        return sorted(t.name for t in await service.list_tools(pg_session, caller) if t.console)


@pytest.mark.asyncio
async def test_console_tools_are_off_unless_the_profile_selects_them(pg_session, user, test_admin_user_db):
    service, caller, _ = await _caller(pg_session, test_admin_user_db, user, ["crm/*"])
    assert await _names(service, pg_session, caller) == []


@pytest.mark.asyncio
async def test_the_server_selector_gives_the_read_only_ones(pg_session, user, test_admin_user_db):
    service, caller, _ = await _caller(pg_session, test_admin_user_db, user, ["console/*"], ceiling=0.4)
    assert await _names(service, pg_session, caller) == ["console_list_models"]


@pytest.mark.asyncio
async def test_a_write_is_offered_only_when_named_and_under_the_ceiling(pg_session, user, test_admin_user_db):
    service, caller, _ = await _caller(
        pg_session,
        test_admin_user_db,
        user,
        ["console/*", "console/scheduler_pause_job", "console/scheduler_delete_job"],
        ceiling=0.8,
    )
    # Named and under 0.8: the pause (an unscored write, 0.7); the delete (0.95) never is.
    assert await _names(service, pg_session, caller) == ["console_list_models", "console_scheduler_pause_job"]
    # Annotations from what the console route does (ConsoleMcp.method()), not from any hint.
    with respx.mock(assert_all_called=False) as router:
        _mock_tools(router, [])
        listed = {t.name: t.as_mcp().annotations for t in await service.list_tools(pg_session, caller)}
    assert (listed["console_list_models"].read_only_hint, listed["console_list_models"].destructive_hint) == (
        True,
        False,
    )
    assert listed["console_scheduler_pause_job"].read_only_hint is False
    service2, caller2, _ = await _caller(
        pg_session, test_admin_user_db, user, ["console/scheduler_pause_job"], ceiling=0.4, name="other"
    )
    assert await _names(service2, pg_session, caller2) == [], "over the 0.4 ceiling"


@pytest.mark.asyncio
async def test_a_call_runs_as_the_user_and_is_audited_by_argument_names(pg_session, user, test_admin_user_db):
    service, caller, console = await _caller(pg_session, test_admin_user_db, user, ["console/*"], ceiling=0.8)
    result = await service.call_tool(pg_session, caller, "console_list_models", {"secret_filter": "s3cret"})
    assert not result.is_error
    assert console.calls == [(user.id, "console_list_models", {"secret_filter": "s3cret"})]
    [row] = await _audit_rows(pg_session)
    assert row["changes"]["outcome"] == "ok" and row["changes"]["server"] == "console"
    assert row["changes"]["arg_keys"] == ["secret_filter"] and "s3cret" not in str(row["changes"])


@pytest.mark.asyncio
async def test_an_excluded_console_tool_is_refused(pg_session, user, test_admin_user_db):
    service, caller, console = await _caller(pg_session, test_admin_user_db, user, ["console/*"], ceiling=0.8)
    with pytest.raises(FrontDoorUnknownTool):
        await service.call_tool(pg_session, caller, "console_scheduler_delete_job", {})
    assert console.calls == []
    [row] = await _audit_rows(pg_session)
    assert row["changes"]["outcome"] == "refused_unknown"
