"""Code mode of the MCP front door (ADR-0018 Amendment 9): ``/mcp/code``.

Two tools instead of the user's full listing: search, and a QuickJS script that calls the
user's tools. Every inner call goes through the front door's own call path, as the user, one
row of the tool-call log per call.
"""

from __future__ import annotations

import pytest
import respx

from tests.harness import (
    CHATGPT,
    MCP_ORIGIN,
    Harness,
    Users,
    front_door_token,
    mock_console,
    mock_tools,
    rpc,
)
from tool_gateway import code_mode
from tool_gateway.code_mode import CodeLimits
from tool_gateway.service import Caller, client_correlation

CODE = "/mcp/code"


def _structured(response: dict) -> dict:
    return response["result"]["structuredContent"]


async def _caller(harness: Harness) -> Caller:
    identity = await harness.trade.identity(front_door_token())
    return Caller(identity=identity, oauth_client_id=CHATGPT)


async def test_code_mode_lists_search_and_execute_naming_the_users_services():
    harness = Harness()
    with respx.mock(assert_all_called=False) as router:
        mock_console(router, Users())
        mock_tools(router, [])
        async with harness.client() as http:
            _, listed = await rpc(http, "tools/list", token=front_door_token(), path=CODE)
    tools = {t["name"]: t for t in listed["result"]["tools"]}
    assert sorted(tools) == ["execute", "search"]
    assert tools["search"]["description"].endswith("Services: console, crm, held.")
    assert tools["search"]["annotations"]["readOnlyHint"] is True
    assert tools["execute"]["annotations"]["readOnlyHint"] is False


async def test_code_mode_has_its_own_metadata_and_challenge():
    harness = Harness()
    async with harness.client() as http:
        metadata = await http.get("/.well-known/oauth-protected-resource/mcp/code")
        challenged = await http.post(CODE, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert metadata.status_code == 200
    assert metadata.json()["resource"] == f"{MCP_ORIGIN}/mcp/code"
    assert challenged.status_code == 401
    assert f"{MCP_ORIGIN}/.well-known/oauth-protected-resource/mcp/code" in challenged.headers["www-authenticate"]


async def test_search_ranks_the_users_tools_and_an_empty_query_lists_services():
    harness = Harness()
    with respx.mock(assert_all_called=False) as router:
        mock_console(router, Users())
        mock_tools(router, [])
        async with harness.client() as http:
            token = front_door_token()
            _, found = await rpc(
                http, "tools/call", {"name": "search", "arguments": {"query": "accounts"}}, token, path=CODE
            )
            _, services = await rpc(http, "tools/call", {"name": "search", "arguments": {}}, token, path=CODE)
    assert found["result"]["content"][0]["text"] == "3 matching tool(s) of 7."
    hits = {t["name"]: t for t in _structured(found)["tools"]}
    assert set(hits) == {"crm_list_accounts", "crm_update_account", "crm_delete_account"}
    assert hits["crm_list_accounts"]["readOnly"] is True
    assert hits["crm_delete_account"]["readOnly"] is False
    assert hits["crm_list_accounts"]["inputSchema"]["properties"]["q"]["type"] == "string"
    assert _structured(services) == {
        "services": [
            {"service": "console", "tools": 2},
            {"service": "crm", "tools": 4},
            {"service": "held", "tools": 1},
        ],
        "total": 7,
    }


def test_plural_words_also_search_their_singular():
    assert code_mode._singulars("open pull requests") == "open pull requests request"
    assert code_mode._singulars("repositories") == "repositories repository"
    assert code_mode._singulars("list boxes") == "list boxes box"
    assert code_mode._singulars("access") == "access"


async def test_one_call_is_a_one_line_script_over_the_wire():
    harness = Harness()
    calls: list[dict] = []
    with respx.mock(assert_all_called=False) as router:
        mock_console(router, Users())
        mock_tools(router, calls)
        async with harness.client() as http:
            token = front_door_token()

            async def run(code: str) -> dict:
                _, response = await rpc(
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
    crm = [r for r in harness.log.rows if r.server == "crm"]
    assert [(r.tool, r.outcome, r.client) for r in crm] == [("delete_account", "ok", CHATGPT)]


async def test_a_script_combines_parallel_calls_and_returns_only_what_it_needs():
    harness = Harness()
    calls: list[dict] = []
    script = """
const results = await Promise.all(["a", "b", "c"].map((q) => tools.call("crm_list_accounts", {q})));
console.log("fetched", results.length);
text({ok: results.filter((r) => !r.isError).length});
return results.map((r) => r.structuredContent.ok);
"""
    with respx.mock(assert_all_called=False) as router:
        mock_console(router, Users())
        mock_tools(router, calls)
        result = await harness.door.code_mode.execute(await _caller(harness), script)
    out = result.structured_content
    assert result.is_error is False, out
    assert out["output"] == [{"ok": 3}, [True, True, True]]
    assert out["calls_started"] == 3 and out["logs"] == ["fetched 3"]
    assert sorted(c["params"]["arguments"]["q"] for c in calls) == ["a", "b", "c"]
    rows = harness.log.rows
    # Each call is recorded as a call of the tool; the script once, by its length, never its code.
    assert sorted(r.tool for r in rows) == ["execute", "list_accounts", "list_accounts", "list_accounts"]
    script_row = next(r for r in rows if r.tool == "execute")
    assert (script_row.server, script_row.gateway) == ("code", None)
    assert script_row.calls_started == 3 and script_row.code_chars == len(script)
    assert "crm_list_accounts" not in repr(script_row)
    assert {r.script_id for r in rows} == {script_row.script_id}


@pytest.mark.parametrize(
    "script, fragment",
    [
        ("throw new Error('boom')", "boom"),
        ("while (true) {}", "computed for longer than"),
        ("const a = []; while (true) { a.push('x'.repeat(1e6)); }", "MiB"),
        ("return await fetch('https://example.test')", "fetch is not defined"),
    ],
)
async def test_a_failing_script_is_a_clear_error(monkeypatch, script, fragment):
    monkeypatch.setattr(code_mode, "LIMITS", CodeLimits(timeout_seconds=5.0, cpu_seconds=0.5))
    harness = Harness()
    with respx.mock(assert_all_called=False) as router:
        mock_console(router, Users())
        caller = await _caller(harness)
    result = await harness.door.code_mode.execute(caller, script)
    assert result.is_error is True
    assert fragment in result.structured_content["error"]
    assert result.structured_content["calls_started"] == 0
    assert result.content[0].text.startswith("The script failed after starting 0 tool call(s)")
    assert harness.log.rows[-1].outcome == "script_error"


async def test_calls_over_the_limit_fail_the_script_and_say_how_many_started(monkeypatch):
    monkeypatch.setattr(code_mode, "LIMITS", CodeLimits(max_calls=2))
    harness = Harness()
    script = 'for (const q of ["a", "b", "c"]) { await tools.call("crm_list_accounts", {q}); }'
    with respx.mock(assert_all_called=False) as router:
        mock_console(router, Users())
        mock_tools(router, [])
        result = await harness.door.code_mode.execute(await _caller(harness), script)
    assert result.is_error is True
    error = result.structured_content["error"]
    assert "more than 2 tool calls" in error and "2 tool call(s) had started" in error


@pytest.mark.parametrize("path", [CODE, "/mcp"])
async def test_the_clients_conversation_and_request_ids_go_on_every_record(path):
    """ChatGPT names its chat (``openai/session``) and the user's message
    (``openai/request_id``) in each call's ``_meta``; both go on the script's row and on each
    call's, so one conversation's calls can be found together."""
    harness = Harness()
    meta = {"openai/session": "v1/chat-abc", "openai/request_id": "req-1", "openai/userLocation": {"city": "X"}}
    if path == CODE:
        params = {"name": "execute", "arguments": {"code": 'return await tools.call("crm_list_accounts", {})'}}
    else:
        params = {"name": "crm_list_accounts", "arguments": {}}
    with respx.mock(assert_all_called=False) as router:
        mock_console(router, Users())
        mock_tools(router, [])
        async with harness.client() as http:
            _, called = await rpc(http, "tools/call", {**params, "_meta": meta}, front_door_token(), path=path)
    assert called["result"]["isError"] is False
    rows = harness.log.rows
    assert len(rows) == (2 if path == CODE else 1)
    for row in rows:
        assert (row.conversation, row.client_request) == ("v1/chat-abc", "req-1")
        assert "city" not in repr(row)


def test_client_correlation_takes_opaque_ids_only():
    assert client_correlation({"openai/session": " v1/x ", "openai/request_id": 7}) == ("v1/x", "7")
    assert client_correlation({"openai/session": {"nested": 1}}) == (None, None)
    assert client_correlation(None) == (None, None)
    assert client_correlation({"openai/session": "y" * 500})[0] == "y" * 200


async def test_search_says_which_gateway_did_not_answer_instead_of_no_such_tool():
    """A partial listing is not "no matching tools": the model would conclude the capability is gone."""
    import httpx

    from tests.harness import TOOLS_URL

    harness = Harness()

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    with respx.mock(assert_all_called=False) as router:
        mock_console(router, Users())
        mock_tools(router, [])
        router.post(TOOLS_URL).mock(side_effect=down)
        async with harness.client() as http:
            _, found = await rpc(
                http, "tools/call", {"name": "search", "arguments": {"query": "accounts"}}, front_door_token(), path=CODE
            )
    assert "did not answer" in found["result"]["content"][0]["text"]
    assert _structured(found)["unavailable"]


def test_the_service_catalogue_names_a_gateway_that_did_not_answer():
    search = code_mode.code_mode_tools(["crm"], ("litellm",))[0]
    assert "litellm is not answering now" in search.description
