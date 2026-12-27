"""The console's own MCP endpoint, /mcp (routers/console_mcp.py).

What its callers (the orchestrator, agent-runner, stored sub-agent and watch references)
depend on: the tool names, input schemas that accept an explicit null and carry no $ref,
the route's own auth rule surfacing as a tool error, the forwarded headers, text results,
and the annotations each tool carries from its route.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import jsonschema
import pytest
import pytest_asyncio
from fastapi import FastAPI, HTTPException, Request
from fastmcp import Client
from pydantic import BaseModel

from console_backend.config import config
from console_backend.routers.console_mcp import TRIAGE_ONLY_TOOLS, ConsoleMcp, tool_annotations

#: The console's MCP tools. Agents, sub-agents' ``mcp_tools`` and watches' ``check_tool``
#: name them: a rename breaks every stored reference, so this list changes only on purpose.
CONSOLE_TOOL_NAMES = [
    "console_activate_skill",
    "console_catalog_deck_outline",
    "console_catalog_search",
    "console_catalog_section_slides",
    "console_create_bug_report",
    "console_create_skill",
    "console_create_sub_agent",
    "console_delete_skill_file",
    "console_grep_mcp_tools",
    "console_import_skill",
    "console_list_bug_reports",
    "console_list_catalogs",
    "console_list_delivery_channels",
    "console_list_mcp_servers",
    "console_list_models",
    "console_list_my_groups",
    "console_list_sub_agents",
    "console_remove_skill",
    "console_search_skills",
    "console_set_bug_report_external_link",
    "console_update_bug_report_status",
    "console_update_playbook",
    "console_update_skill",
    "console_update_sub_agent",
    "console_web_fetch",
    "console_web_query",
    "console_web_search",
    "console_write_skill_file",
    "scheduler_add_group_default_job",
    "scheduler_copy_job",
    "scheduler_create_job",
    "scheduler_delete_job",
    "scheduler_follow_default_schedule",
    "scheduler_get_job",
    "scheduler_list_jobs",
    "scheduler_list_shared_jobs",
    "scheduler_pause_job",
    "scheduler_remove_group_default_job",
    "scheduler_reset_job_schedules",
    "scheduler_resume_job",
    "scheduler_share_job",
    "scheduler_subscribe_job",
    "scheduler_suspend_job",
    "scheduler_unsubscribe_job",
    "scheduler_unsuspend_job",
    "scheduler_update_job",
]


def _console() -> ConsoleMcp:
    import app as app_module

    return app_module.console_mcp


def _schema(name: str) -> dict[str, Any]:
    return next(t.input_schema for t in _console().tools if t.name == name)


# --------------------------------------------------------------------------- the catalogue


def test_the_tool_names_are_unchanged():
    assert sorted(t.name for t in _console().tools) == CONSOLE_TOOL_NAMES


def test_a_tool_is_named_by_its_routes_operation_id():
    import app as app_module

    tagged = {r.operation_id for r in app_module.app.routes if "MCP" in (getattr(r, "tags", None) or [])}
    assert tagged == set(CONSOLE_TOOL_NAMES)


def test_no_input_schema_carries_a_ref():
    for tool in _console().tools:
        text = json.dumps(tool.input_schema)
        assert "$ref" not in text and "$defs" not in text, tool.name


@pytest.mark.asyncio
async def test_the_wire_listing_is_the_catalogue():
    """mcp_router reads ConsoleMcp.tools; /mcp must serve the same schemas and annotations."""
    async with Client(_console().server) as client:
        listed = {t.name: t for t in await client.list_tools()}
    served = {t.name: t for t in _console().tools}
    assert set(served) - set(listed) <= {"console_web_query", "console_web_fetch"}, "only the switched-off ones"
    for name, tool in listed.items():
        assert tool.input_schema == served[name].input_schema, name
        assert tool.description == served[name].description, name
        assert tool.output_schema is None, name
        assert tool.annotations == served[name].annotations, name


#: The console tools that only read: every GET route, and the POSTs whose body is a query.
READ_ONLY_TOOLS = {
    "console_catalog_deck_outline",
    "console_catalog_search",
    "console_catalog_section_slides",
    "console_list_bug_reports",
    "console_list_catalogs",
    "console_list_delivery_channels",
    "console_list_mcp_servers",
    "console_list_models",
    "console_list_my_groups",
    "console_list_sub_agents",
    "console_grep_mcp_tools",
    "console_search_skills",
    "console_web_fetch",
    "console_web_query",
    "console_web_search",
    "scheduler_get_job",
    "scheduler_list_jobs",
    "scheduler_list_shared_jobs",
}
#: The console tools that destroy: every DELETE route, and the skill-file deletion.
DESTRUCTIVE_TOOLS = {
    "console_delete_skill_file",
    "scheduler_delete_job",
    "scheduler_remove_group_default_job",
}


def test_every_tool_says_whether_it_reads_writes_or_destroys():
    annotations = {t.name: t.annotations for t in _console().tools}
    for name, hints in annotations.items():
        assert hints is not None, name
        if name in READ_ONLY_TOOLS:
            assert (hints.readOnlyHint, hints.destructiveHint) == (True, False), name
        elif name in DESTRUCTIVE_TOOLS:
            assert (hints.readOnlyHint, hints.destructiveHint) == (False, True), name
        else:
            assert (hints.readOnlyHint, hints.destructiveHint) == (False, False), name


@pytest.mark.parametrize(
    ("name", "method", "read_only", "destructive"),
    [
        ("anything", "GET", True, False),
        ("console_web_search", "POST", True, False),
        ("console_search_skills", "POST", True, False),
        ("console_catalog_search", "POST", True, False),
        ("anything", "DELETE", False, True),
        ("console_delete_skill_file", "POST", False, True),
        ("anything", "POST", False, False),
        ("anything", "PATCH", False, False),
        ("anything", "put", False, False),
    ],
)
def test_annotations_follow_the_route(name, method, read_only, destructive):
    hints = tool_annotations(name, method)
    assert (hints.readOnlyHint, hints.destructiveHint) == (read_only, destructive)


def test_an_optional_parameter_validates_with_null():
    # An injected top-level `type` next to the `anyOf: [X, null]` refused `task_id: null`
    # on console_create_bug_report after the user had approved the call.
    schema = _schema("console_create_bug_report")
    jsonschema.validate({"description": "x", "task_id": None}, schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"description": None}, schema)


def test_null_is_not_advertised_as_the_default():
    # A model copying `default: null` into every unused optional would clear those
    # fields on a PATCH route, on a call the user read as a rename.
    props = _schema("scheduler_update_job")["properties"]
    nullable = [p for p in props.values() if any(a.get("type") == "null" for a in p.get("anyOf", []))]
    assert nullable
    assert all("default" not in p or p["default"] is not None for p in nullable)


# ------------------------------------------------------------------------- a small console


class _Inner(BaseModel):
    a: int


class _Body(BaseModel):
    title: str
    task_id: str | None = None
    inner: _Inner | None = None


def _small_console() -> tuple[FastAPI, ConsoleMcp, dict[str, Any]]:
    seen: dict[str, Any] = {}
    app = FastAPI()

    @app.post("/things/{thing_id}", tags=["MCP"], operation_id="console_make_thing")
    async def make(thing_id: str, body: _Body, request: Request, created_after: str | None = None) -> dict:
        seen.update(query=request.url.query, body=json.loads(await request.body()), headers=dict(request.headers))
        return {"thing": thing_id, "naïve": True}

    @app.get("/list", tags=["MCP"], operation_id="console_list_things")
    async def listing() -> list[int]:
        return [1, 2]

    @app.get("/refused", tags=["MCP"], operation_id="console_refused")
    async def refused() -> dict:
        raise HTTPException(status_code=403, detail="Not for you")

    @app.get("/hidden", operation_id="not_a_tool")
    async def hidden() -> dict:
        return {}

    return app, ConsoleMcp(app), seen


def test_only_the_mcp_tagged_routes_are_tools_and_refs_are_inlined():
    _, console, _ = _small_console()
    assert sorted(t.name for t in console.tools) == ["console_list_things", "console_make_thing", "console_refused"]
    inner = _schema_of(console, "console_make_thing")["properties"]["inner"]
    assert {"type": "null"} in inner["anyOf"]
    assert next(a for a in inner["anyOf"] if a.get("type") == "object")["properties"] == {
        "a": {"type": "integer", "title": "A"}
    }


def _schema_of(console: ConsoleMcp, name: str) -> dict[str, Any]:
    return next(t.input_schema for t in console.tools if t.name == name)


@pytest.mark.asyncio
async def test_a_null_query_parameter_is_left_out_and_a_body_null_is_kept():
    _, console, seen = _small_console()
    result = await console.call(
        "console_make_thing", {"thing_id": "t1", "title": "x", "task_id": None, "created_after": None}
    )
    assert not result.is_error
    assert seen["query"] == "", "a None query parameter is not sent as an empty string"
    assert seen["body"] == {"title": "x", "task_id": None}, "a body null still clears the field"


@pytest.mark.asyncio
async def test_a_result_is_the_routes_json_as_indented_text():
    _, console, _ = _small_console()
    made = await console.call("console_make_thing", {"thing_id": "t1", "title": "x"})
    assert made.content[0].text == json.dumps({"thing": "t1", "naïve": True}, indent=2, ensure_ascii=False)
    assert made.structured_content is None
    listed = await console.call("console_list_things", {})
    assert listed.content[0].text == "[\n  1,\n  2\n]"


@pytest.mark.asyncio
async def test_a_refusal_is_a_tool_error_naming_the_status():
    _, console, _ = _small_console()
    result = await console.call("console_refused", {})
    assert result.is_error
    assert result.content[0].text == (
        'Error calling console_refused. Status code: 403. Response: {"detail":"Not for you"}'
    )
    unknown = await console.call("console_nope", {})
    assert unknown.is_error and unknown.content[0].text == "Unknown tool: console_nope"


@pytest.mark.asyncio
async def test_only_the_allow_listed_headers_reach_the_route():
    import httpx2
    from fastmcp.client.transports import StreamableHttpTransport

    from console_backend.routers.console_mcp import lifespan

    _, console, seen = _small_console()
    mcp_app = console.http_app()

    headers = {
        "Authorization": "Bearer the-users-token",
        "X-Nannos-Context": '{"conversation_id": "c1"}',
        "X-Other": "not forwarded",
        "Cookie": "session=not-forwarded",
    }
    async with lifespan(mcp_app):
        # The /mcp app itself, in process (it serves its endpoint at its own root).
        transport = StreamableHttpTransport(
            "http://console/",
            headers=headers,
            httpx_client_factory=lambda **kw: httpx2.AsyncClient(**kw, transport=httpx2.ASGITransport(app=mcp_app)),
        )
        async with Client(transport) as client:
            await client.call_tool("console_make_thing", {"thing_id": "t1", "title": "x"})
    forwarded = seen["headers"]
    assert forwarded["authorization"] == "Bearer the-users-token"
    assert forwarded["x-nannos-context"] == '{"conversation_id": "c1"}'
    assert "x-other" not in forwarded and "cookie" not in forwarded


# ------------------------------------------------------------------- /mcp on the real app


@pytest_asyncio.fixture
async def mcp_client(client, postgres_with_migrations, monkeypatch):
    """The real app (lifespan running) with its database pointed at this test's database:
    the bearer path and the listing's role lookup read the users table."""
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from console_backend.db import connection

    engine = create_async_engine(postgres_with_migrations["dsn"])
    monkeypatch.setattr(connection, "_async_session_factory", async_sessionmaker(engine, expire_on_commit=False))
    yield client
    await engine.dispose()


def _rpc(method: str, params: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}


async def _post(client, body: dict[str, Any], token: str | None = None) -> dict[str, Any]:
    headers = {"Accept": "application/json, text/event-stream"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    response = await client.post("/mcp/", json=body, headers=headers)
    assert response.status_code == 200, response.text
    payload = next(line for line in response.text.splitlines() if line.startswith("data:"))
    return json.loads(payload[len("data:") :])


def _validator(claims: dict) -> MagicMock:
    validator = MagicMock()
    validator.validate = AsyncMock(return_value=claims)
    return MagicMock(return_value=validator)


@pytest.mark.asyncio
async def test_a_call_without_a_token_is_refused_by_the_route(mcp_client):
    reply = await _post(mcp_client, _rpc("tools/call", {"name": "console_list_my_groups", "arguments": {}}))
    result = reply["result"]
    assert result["isError"] is True
    assert result["content"][0]["text"].startswith("Error calling console_list_my_groups. Status code: 401.")


@pytest.mark.asyncio
async def test_a_token_for_another_audience_is_refused_by_the_route(mcp_client, monkeypatch):
    monkeypatch.setattr(config.oidc, "bearer_audience_mode", "enforce")
    claims = {"sub": "test-user-sub", "aud": ["gatana"], "azp": "gatana", "typ": "Bearer"}
    with patch("console_backend.utils.jwt_validators.get_jwt_validator", _validator(claims)):
        reply = await _post(
            mcp_client, _rpc("tools/call", {"name": "console_list_my_groups", "arguments": {}}), token="t"
        )
    assert reply["result"]["isError"] is True
    assert "Status code: 401." in reply["result"]["content"][0]["text"]


@pytest.mark.asyncio
async def test_a_token_for_this_backend_reaches_the_route_as_its_user(mcp_client, test_user_db, monkeypatch):
    monkeypatch.setattr(config.oidc, "bearer_audience_mode", "enforce")
    claims = {"sub": test_user_db.sub, "aud": [config.oidc.client_id], "azp": "orchestrator", "typ": "Bearer"}
    with patch("console_backend.utils.jwt_validators.get_jwt_validator", _validator(claims)):
        reply = await _post(
            mcp_client, _rpc("tools/call", {"name": "console_list_my_groups", "arguments": {}}), token="t"
        )
    result = reply["result"]
    assert result.get("isError") is not True, result
    assert json.loads(result["content"][0]["text"]) == []


@pytest.mark.asyncio
async def test_the_listing_needs_no_token_and_hides_triage_tools_from_a_member(mcp_client, test_user_db, monkeypatch):
    anonymous = await _post(mcp_client, _rpc("tools/list", {}))
    names = {t["name"] for t in anonymous["result"]["tools"]}
    assert TRIAGE_ONLY_TOOLS <= names, "without a token everything is listed; the route is the gate"

    monkeypatch.setattr(config.oidc, "bearer_audience_mode", "enforce")
    claims = {"sub": test_user_db.sub, "aud": [config.oidc.client_id], "azp": "orchestrator", "typ": "Bearer"}
    with patch("console_backend.utils.jwt_validators.get_jwt_validator", _validator(claims)):
        member = await _post(mcp_client, _rpc("tools/list", {}), token="t")
    member_names = {t["name"] for t in member["result"]["tools"]}
    assert not TRIAGE_ONLY_TOOLS & member_names
    assert names - member_names == set(TRIAGE_ONLY_TOOLS)
