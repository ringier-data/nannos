"""Code mode of the MCP front door (ADR-0018 Amendment 9): ``/mcp/code``.

Two tools instead of the user's full listing: search, and a QuickJS script that calls the
user's tools. Every inner call goes through the front door's own call path, as the user,
audited per call.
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


def _caller(user) -> FrontDoorCaller:
    return FrontDoorCaller(user=user, oauth_client_id=CHATGPT)


@pytest.mark.asyncio
async def test_code_mode_lists_search_and_execute_naming_the_users_services(pg_session, user):
    harness = FrontDoorHarness(_service(), pg_session)
    with respx.mock(assert_all_called=False) as router:
        _mock_tools(router, [])
        async with harness.client() as http:
            _, listed = await _rpc(http, "tools/list", token=_token(sub=user.sub), path=CODE)
    tools = {t["name"]: t for t in listed["result"]["tools"]}
    assert sorted(tools) == ["execute", "search"]
    # Names only, alphabetical: the definitions stay the same while the services do.
    assert tools["search"]["description"].endswith("Services: crm, held.")
    assert tools["search"]["annotations"]["readOnlyHint"] is True
    assert tools["execute"]["annotations"]["readOnlyHint"] is False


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
                http, "tools/call", {"name": "search", "arguments": {"query": "accounts"}}, token, path=CODE
            )
            _, services = await _rpc(http, "tools/call", {"name": "search", "arguments": {}}, token, path=CODE)
    # The data once, in structuredContent; the text is a one-line summary.
    assert found["result"]["content"][0]["text"] == "3 matching tool(s) of 5."
    # "accounts" also finds the tools named after the singular.
    hits = {t["name"]: t for t in _structured(found)["tools"]}
    assert set(hits) == {"crm_list_accounts", "crm_update_account", "crm_delete_account"}
    assert hits["crm_list_accounts"]["readOnly"] is True
    assert hits["crm_delete_account"]["readOnly"] is False
    assert hits["crm_list_accounts"]["inputSchema"]["properties"]["q"]["type"] == "string"
    assert _structured(services) == {
        "services": [{"service": "crm", "tools": 4}, {"service": "held", "tools": 1}],
        "total": 5,
    }


def test_plural_words_also_search_their_singular():
    assert front_door_code._singulars("open pull requests") == "open pull requests request"
    assert front_door_code._singulars("repositories") == "repositories repository"
    assert front_door_code._singulars("list boxes") == "list boxes box"
    assert front_door_code._singulars("access") == "access"


@pytest.mark.asyncio
async def test_one_call_is_a_one_line_script_over_the_wire(pg_session, user):
    harness = FrontDoorHarness(_service(), pg_session)
    calls: list[dict] = []
    with respx.mock(assert_all_called=False) as router:
        _mock_tools(router, calls)
        async with harness.client() as http:
            token = _token(sub=user.sub)

            async def run(code: str) -> dict:
                _, response = await _rpc(
                    http, "tools/call", {"name": "execute", "arguments": {"code": code}}, token, path=CODE
                )
                return response

            done = await run('return await tools.call("crm_delete_account", {id: "7"})')
            unknown = await run('return await tools.call("crm_nothing", {})')
    assert done["result"]["isError"] is False
    assert done["result"]["content"][0]["text"] == "The script finished; 1 tool call(s)."
    [answer] = _structured(done)["output"]
    assert answer["structuredContent"] == {"ok": True}
    [missing] = _structured(unknown)["output"]
    assert missing["isError"] is True and "search" in missing["content"][0]["text"]
    assert [c["params"] for c in calls] == [{"name": "delete_account", "arguments": {"id": "7"}}]
    rows = await _audit_rows(pg_session)
    crm = [r for r in rows if r["changes"].get("server") == "crm"]
    assert [(r["changes"]["tool"], r["changes"]["outcome"], r["entity_id"]) for r in crm] == [
        ("delete_account", "ok", CHATGPT)
    ]


@pytest.mark.asyncio
async def test_a_script_combines_parallel_calls_and_returns_only_what_it_needs(pg_session, user, sessions):
    code_mode = CodeModeService(_service(), sessions)
    calls: list[dict] = []
    script = """
const results = await Promise.all(["a", "b", "c"].map((q) => tools.call("crm_list_accounts", {q})));
console.log("fetched", results.length);
text({ok: results.filter((r) => !r.isError).length});
return results.map((r) => r.structuredContent.ok);
"""
    with respx.mock(assert_all_called=False) as router:
        _mock_tools(router, calls)
        result = await code_mode.execute(pg_session, _caller(user), script)
    out = result.structured_content
    assert result.is_error is False, out
    assert out["output"] == [{"ok": 3}, [True, True, True]]
    assert out["calls_started"] == 3 and out["logs"] == ["fetched 3"]
    assert sorted(c["params"]["arguments"]["q"] for c in calls) == ["a", "b", "c"]
    rows = await _audit_rows(pg_session)
    # Each call is recorded as a call of the tool; the script once, by its length, never its code.
    assert sorted(r["changes"]["tool"] for r in rows) == ["execute", "list_accounts", "list_accounts", "list_accounts"]
    script_row = next(r for r in rows if r["changes"]["tool"] == "execute")
    assert script_row["changes"]["calls_started"] == 3 and script_row["changes"]["code_chars"] == len(script)
    assert "crm_list_accounts" not in json.dumps(script_row["changes"])
    # The script and each of its calls share one script id.
    assert {r["changes"]["script_id"] for r in rows} == {script_row["changes"]["script_id"]}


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
    result = await code_mode.execute(pg_session, _caller(user), script)
    assert result.is_error is True
    assert fragment in result.structured_content["error"]
    assert result.structured_content["calls_started"] == 0
    assert result.content[0].text.startswith("The script failed after starting 0 tool call(s)")


@pytest.mark.asyncio
async def test_calls_over_the_limit_fail_the_script_and_say_how_many_started(pg_session, user, sessions, monkeypatch):
    monkeypatch.setattr(front_door_code, "LIMITS", CodeLimits(max_calls=2))
    code_mode = CodeModeService(_service(), sessions)
    script = 'for (const q of ["a", "b", "c"]) { await tools.call("crm_list_accounts", {q}); }'
    with respx.mock(assert_all_called=False) as router:
        _mock_tools(router, [])
        result = await code_mode.execute(pg_session, _caller(user), script)
    assert result.is_error is True
    error = result.structured_content["error"]
    assert "more than 2 tool calls" in error and "2 tool call(s) had started" in error


@pytest.mark.asyncio
@pytest.mark.parametrize("path", [CODE, "/mcp"])
async def test_the_clients_conversation_and_request_ids_go_on_every_record(pg_session, user, path):
    """ChatGPT names its chat (``openai/session``) and the user's message
    (``openai/request_id``) in each call's ``_meta``; both go on the script's record and on
    each call's, so one conversation's calls can be found together."""
    harness = FrontDoorHarness(_service(), pg_session)
    meta = {"openai/session": "v1/chat-abc", "openai/request_id": "req-1", "openai/userLocation": {"city": "X"}}
    if path == CODE:
        params = {"name": "execute", "arguments": {"code": 'return await tools.call("crm_list_accounts", {})'}}
    else:
        params = {"name": "crm_list_accounts", "arguments": {}}
    with respx.mock(assert_all_called=False) as router:
        _mock_tools(router, [])
        async with harness.client() as http:
            _, called = await _rpc(http, "tools/call", {**params, "_meta": meta}, _token(sub=user.sub), path=path)
    assert called["result"]["isError"] is False
    rows = await _audit_rows(pg_session)
    assert len(rows) == (2 if path == CODE else 1)
    for row in rows:
        assert (row["changes"]["conversation"], row["changes"]["client_request"]) == ("v1/chat-abc", "req-1")
        # Only the ids: nothing else the client sent (its user's location, here) is kept.
        assert "city" not in json.dumps(row["changes"])


def test_client_correlation_takes_opaque_ids_only():
    from console_backend.services.front_door_service import client_correlation

    assert client_correlation({"openai/session": " v1/x ", "openai/request_id": 7}) == ("v1/x", "7")
    assert client_correlation({"openai/session": {"nested": 1}}) == (None, None)
    assert client_correlation(None) == (None, None)
    assert client_correlation({"openai/session": "y" * 500})[0] == "y" * 200
