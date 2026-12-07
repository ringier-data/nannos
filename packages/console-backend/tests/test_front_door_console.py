"""The console's own MCP tools on the front door (ADR-0018 point 9, Amendment 8).

Every console tool the user could call, except the gateway listers, with annotations from
what its route does. Calls run in process as the user the front door resolved, never with
the client's token.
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
from tests.test_front_door import CHATGPT, _add_user, _audit_rows, _mock_tools, _service


@pytest_asyncio.fixture
async def user(pg_session) -> User:
    return await _add_user(pg_session, "fd-console")


class _Job(BaseModel):
    name: str


class _Search(BaseModel):
    query: str


def _console_app() -> tuple[FastAPI, ConsoleMcp]:
    """A small console: one read, one write, one delete, one read-through-POST, the gateway lister."""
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

    @app.delete("/things/{name}", tags=["MCP"], operation_id="scheduler_delete_job")
    async def delete(name: str, user: User = Depends(require_auth)) -> dict:
        return {"deleted": name}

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


def test_annotations_say_what_the_route_does(user):
    app, server = _console_app()
    tools = ConsoleTools(lambda: server)

    def hints(name: str) -> tuple[bool | None, bool | None]:
        annotations = tools.annotations(name)
        return annotations.read_only_hint, annotations.destructive_hint

    assert hints("console_whoami") == (True, False)
    assert hints("console_web_search") == (True, False), "a search reads through a POST"
    assert hints("scheduler_create_job") == (False, False)
    assert hints("scheduler_delete_job") == (False, True)
    assert tools.annotations("console_delete_skill_file").destructive_hint is True, "a delete through a POST"
    served = {t.name for t in tools.tools(user)}
    assert {"console_whoami", "scheduler_create_job", "scheduler_delete_job", "console_web_search"} <= served
    assert "console_grep_mcp_tools" not in served, "the gateway lister is never served"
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

    def annotations(self, name: str) -> mcp_types.ToolAnnotations:
        read = name == "console_list_models"
        return mcp_types.ToolAnnotations(read_only_hint=read, destructive_hint=name == "scheduler_delete_job")

    async def call(self, user: User, name: str, arguments: dict[str, Any]) -> mcp_types.CallToolResult:
        self.calls.append((user.id, name, arguments))
        return mcp_types.CallToolResult(content=[mcp_types.TextContent(type="text", text="ok")])


async def _caller(user) -> tuple[Any, FrontDoorCaller, FakeConsole]:
    service = _service()
    console = FakeConsole()
    service._console_tools = console
    return service, FrontDoorCaller(user=user, oauth_client_id=CHATGPT), console


async def _listed(service, pg_session, caller) -> dict[str, mcp_types.ToolAnnotations]:
    with respx.mock(assert_all_called=False) as router:
        _mock_tools(router, [])
        return {t.name: t.as_mcp().annotations for t in await service.list_tools(pg_session, caller) if t.console}


@pytest.mark.asyncio
async def test_every_console_tool_is_served_with_the_routes_annotations(pg_session, user):
    service, caller, _ = await _caller(user)
    listed = await _listed(service, pg_session, caller)
    assert sorted(listed) == ["console_list_models", "console_scheduler_delete_job", "console_scheduler_pause_job"]
    hints = {name: (a.read_only_hint, a.destructive_hint) for name, a in listed.items()}
    assert hints == {
        "console_list_models": (True, False),
        "console_scheduler_delete_job": (False, True),
        "console_scheduler_pause_job": (False, False),
    }


@pytest.mark.asyncio
async def test_a_call_runs_as_the_user_and_is_audited_by_argument_names(pg_session, user):
    service, caller, console = await _caller(user)
    result = await service.call_tool(pg_session, caller, "console_list_models", {"secret_filter": "s3cret"})
    assert not result.is_error
    assert console.calls == [(user.id, "console_list_models", {"secret_filter": "s3cret"})]
    [row] = await _audit_rows(pg_session)
    assert row["changes"]["outcome"] == "ok" and row["changes"]["server"] == "console"
    assert row["changes"]["arg_keys"] == ["secret_filter"] and "s3cret" not in str(row["changes"])


@pytest.mark.asyncio
async def test_a_console_tool_not_served_is_refused(pg_session, user):
    service, caller, console = await _caller(user)
    with pytest.raises(FrontDoorUnknownTool):
        await service.call_tool(pg_session, caller, "console_grep_mcp_tools", {})
    assert console.calls == []
    [row] = await _audit_rows(pg_session)
    assert row["changes"]["outcome"] == "refused_unknown"
