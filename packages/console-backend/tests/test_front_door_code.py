"""Code mode of the MCP front door (ADR-0018 Amendment 9): ``/mcp/code``.

Five tools instead of the user's full listing: search, one call (read-only or not), and a
QuickJS script that combines calls. Every inner call goes through the front door's own call
path, as the user, audited per call.
"""

from __future__ import annotations

import contextlib
import json

import pytest
import pytest_asyncio
import respx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from console_backend.services import front_door_code
from console_backend.services.front_door_code import CodeLimits, CodeModeService
from console_backend.services.front_door_service import FrontDoorCaller
from tests.test_front_door import (
    CHATGPT,
    MCP_ORIGIN,
    FrontDoorHarness,
    _add_user,
    _audit_rows,
    _mock_tools,
    _rpc,
    _service,
    _token,
    front_door_config,  # noqa: F401  (autouse there: the front door's config, switched on)
)

CODE = "/mcp/code"


@pytest_asyncio.fixture
async def user(pg_session):
    return await _add_user(pg_session, "code")


@pytest_asyncio.fixture
async def sessions(postgres_with_migrations):
    """A session factory on the test database: a script's calls run in parallel, each on a
    session of its own."""
    engine = create_async_engine(postgres_with_migrations["dsn"])
    factory = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    @contextlib.asynccontextmanager
    async def session():
        async with factory() as s:
            await s.execute(text(f"SET search_path TO {postgres_with_migrations['schema']}"))
            yield s

    yield session
    await engine.dispose()


def _structured(response: dict) -> dict:
    return response["result"]["structuredContent"]


@pytest.mark.asyncio
async def test_code_mode_lists_five_tools_naming_the_users_services(pg_session, user):
    harness = FrontDoorHarness(_service(), pg_session)
    with respx.mock(assert_all_called=False) as router:
        _mock_tools(router, [])
        async with harness.client() as http:
            _, listed = await _rpc(http, "tools/list", token=_token(sub=user.sub), path=CODE)
    tools = {t["name"]: t for t in listed["result"]["tools"]}
    assert sorted(tools) == ["call", "call_read", "execute", "execute_read", "search"]
    assert "crm (4), held (1)" in tools["search"]["description"]
    assert tools["search"]["annotations"]["readOnlyHint"] is True
    assert tools["execute_read"]["annotations"]["readOnlyHint"] is True
    assert tools["call"]["annotations"] == {"readOnlyHint": False, "destructiveHint": True}
    assert tools["execute"]["annotations"] == {"readOnlyHint": False, "destructiveHint": True}


@pytest.mark.asyncio
async def test_code_mode_has_its_own_metadata_and_challenge(pg_session):
    harness = FrontDoorHarness(_service(), pg_session)
    async with harness.client() as http:
        metadata = await http.get("/.well-known/oauth-protected-resource/mcp/code")
        challenged = await http.post(CODE, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert metadata.status_code == 200
    assert metadata.json()["resource"] == f"{MCP_ORIGIN}/mcp/code"
    assert challenged.status_code == 401
    assert f"{MCP_ORIGIN}/.well-known/oauth-protected-resource/mcp/code" in challenged.headers["www-authenticate"]


@pytest.mark.asyncio
async def test_search_ranks_the_users_tools_and_an_empty_query_lists_services(pg_session, user):
    harness = FrontDoorHarness(_service(), pg_session)
    with respx.mock(assert_all_called=False) as router:
        _mock_tools(router, [])
        async with harness.client() as http:
            token = _token(sub=user.sub)
            _, found = await _rpc(
                http, "tools/call", {"name": "search", "arguments": {"query": "account"}}, token, path=CODE
            )
            _, services = await _rpc(http, "tools/call", {"name": "search", "arguments": {}}, token, path=CODE)
    hits = {t["name"]: t for t in _structured(found)["tools"]}
    assert {"crm_list_accounts", "crm_update_account", "crm_delete_account"} <= set(hits)
    assert hits["crm_list_accounts"]["readOnly"] is True
    assert hits["crm_delete_account"]["readOnly"] is False
    assert hits["crm_list_accounts"]["inputSchema"]["properties"]["q"]["type"] == "string"
    assert _structured(services) == {
        "services": [{"service": "crm", "tools": 4}, {"service": "held", "tools": 1}],
        "total": 5,
    }


@pytest.mark.asyncio
async def test_call_read_refuses_a_tool_that_may_write_and_call_runs_it(pg_session, user):
    harness = FrontDoorHarness(_service(), pg_session)
    calls: list[dict] = []
    with respx.mock(assert_all_called=False) as router:
        _mock_tools(router, calls)
        async with harness.client() as http:
            token = _token(sub=user.sub)
            _, refused = await _rpc(
                http, "tools/call", {"name": "call_read", "arguments": {"name": "crm_delete_account"}}, token, path=CODE
            )
            _, done = await _rpc(
                http,
                "tools/call",
                {"name": "call", "arguments": {"name": "crm_delete_account", "arguments": {"id": "7"}}},
                token,
                path=CODE,
            )
            _, unknown = await _rpc(
                http, "tools/call", {"name": "call", "arguments": {"name": "crm_nothing"}}, token, path=CODE
            )
    assert refused["result"]["isError"] is True and "may change data" in refused["result"]["content"][0]["text"]
    assert done["result"]["isError"] is False and done["result"]["structuredContent"] == {"ok": True}
    assert unknown["result"]["isError"] is True and "search" in unknown["result"]["content"][0]["text"]
    assert [c["params"] for c in calls] == [{"name": "delete_account", "arguments": {"id": "7"}}]
    [row] = await _audit_rows(pg_session)
    assert (row["changes"]["tool"], row["changes"]["outcome"], row["entity_id"]) == ("delete_account", "ok", CHATGPT)


@pytest.mark.asyncio
async def test_a_script_combines_parallel_calls_and_returns_only_what_it_needs(pg_session, user, sessions):
    service = _service()
    code_mode = CodeModeService(service, sessions)
    caller = FrontDoorCaller(user=user, oauth_client_id=CHATGPT)
    calls: list[dict] = []
    script = """
const results = await Promise.all(["a", "b", "c"].map((q) => tools.call("crm_list_accounts", {q})));
console.log("fetched", results.length);
text({ok: results.filter((r) => !r.isError).length});
return results.map((r) => r.structuredContent.ok);
"""
    with respx.mock(assert_all_called=False) as router:
        _mock_tools(router, calls)
        result = await code_mode.execute(pg_session, caller, script, read_only=True)
    out = result.structured_content
    assert result.is_error is False, out
    assert out["output"] == [{"ok": 3}, [True, True, True]]
    assert out["calls_started"] == 3 and out["logs"] == ["fetched 3"]
    assert sorted(c["params"]["arguments"]["q"] for c in calls) == ["a", "b", "c"]
    rows = await _audit_rows(pg_session)
    # Each call is recorded as a call of the tool; the script once, by its length, never its code.
    assert sorted(r["changes"]["tool"] for r in rows) == [
        "execute_read",
        "list_accounts",
        "list_accounts",
        "list_accounts",
    ]
    script_row = next(r for r in rows if r["changes"]["tool"] == "execute_read")
    assert script_row["changes"]["calls_started"] == 3 and script_row["changes"]["code_chars"] == len(script)
    assert "crm_list_accounts" not in json.dumps(script_row["changes"])


@pytest.mark.asyncio
async def test_a_read_only_script_cannot_call_a_tool_that_may_write(pg_session, user, sessions):
    code_mode = CodeModeService(_service(), sessions)
    caller = FrontDoorCaller(user=user, oauth_client_id=CHATGPT)
    calls: list[dict] = []
    with respx.mock(assert_all_called=False) as router:
        _mock_tools(router, calls)
        result = await code_mode.execute(
            pg_session, caller, 'return await tools.call("crm_delete_account", {id: "1"});', read_only=True
        )
    [answer] = result.structured_content["output"]
    assert answer["isError"] is True and "may change data" in answer["content"][0]["text"]
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "script, fragment",
    [
        ("throw new Error('boom')", "boom"),
        ("while (true) {}", "longer than"),
        ("const a = []; while (true) { a.push('x'.repeat(1e6)); }", "MiB"),
        ("return await fetch('https://example.test')", "fetch is not defined"),
    ],
)
async def test_a_failing_script_is_a_clear_error(pg_session, user, sessions, monkeypatch, script, fragment):
    monkeypatch.setattr(front_door_code, "LIMITS", CodeLimits(timeout_seconds=1.0))
    code_mode = CodeModeService(_service(), sessions)
    result = await code_mode.execute(
        pg_session, FrontDoorCaller(user=user, oauth_client_id=CHATGPT), script, read_only=False
    )
    assert result.is_error is True
    assert fragment in result.structured_content["error"]
    assert result.structured_content["calls_started"] == 0


@pytest.mark.asyncio
async def test_calls_over_the_limit_fail_the_script_and_say_how_many_started(pg_session, user, sessions, monkeypatch):
    monkeypatch.setattr(front_door_code, "LIMITS", CodeLimits(max_calls=2))
    code_mode = CodeModeService(_service(), sessions)
    script = 'for (const q of ["a", "b", "c"]) { await tools.call("crm_list_accounts", {q}); }'
    with respx.mock(assert_all_called=False) as router:
        _mock_tools(router, [])
        result = await code_mode.execute(
            pg_session, FrontDoorCaller(user=user, oauth_client_id=CHATGPT), script, read_only=True
        )
    assert result.is_error is True
    error = result.structured_content["error"]
    assert "more than 2 tool calls" in error and "2 tool call(s) had started" in error
