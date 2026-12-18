"""The tool-call log against a real PostgreSQL (the package's migrations), and its query API."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx

from tests.conftest import sign
from tests.harness import Harness, Users, config, front_door_token, mock_console, mock_tools, rpc
from tool_gateway.app import Components, create_app
from tool_gateway.tool_calls import InvalidCursor, ToolCallQuery, ToolCallRecord, decode_cursor

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)


def _row(minutes: int, **kw) -> ToolCallRecord:
    values = {"channel": "front_door", "outcome": "ok", "user_id": "user-a", "server": "crm", "tool": "list_accounts"}
    values.update(kw)
    return ToolCallRecord(at=NOW - timedelta(minutes=minutes), **values)


async def _seed(log, rows) -> None:
    for row in rows:
        await log.write(row)


async def test_a_row_is_written_with_its_typed_columns(tool_call_log):
    await tool_call_log.write(
        _row(
            0,
            client="https://chatgpt.com/oauth/client.json",
            conversation="v1/chat",
            client_request="req-1",
            script_id="abc",
            gateway="litellm",
            elapsed_ms=12,
            arg_keys=["a", "b"],
            tool_set="sales",
        )
    )
    await tool_call_log.write(_row(1, server="code", tool="execute", code_chars=40, calls_started=3, arg_keys=None))
    items, cursor = await tool_call_log.query(ToolCallQuery())
    assert cursor is None
    first, second = items
    assert isinstance(first["id"], str) and first["at"] == NOW.isoformat()
    assert {k: first[k] for k in ("gateway", "elapsed_ms", "arg_keys", "conversation", "client_request")} == {
        "gateway": "litellm",
        "elapsed_ms": 12,
        "arg_keys": ["a", "b"],
        "conversation": "v1/chat",
        "client_request": "req-1",
    }
    assert (second["code_chars"], second["calls_started"], second["arg_keys"]) == (40, 3, None)
    assert (first["tool_set"], second["tool_set"]) == ("sales", None)
    assert set(first) == {
        "id",
        "at",
        "user_id",
        "channel",
        "client",
        "conversation",
        "client_request",
        "script_id",
        "gateway",
        "server",
        "tool",
        "outcome",
        "elapsed_ms",
        "arg_keys",
        "calls_started",
        "code_chars",
        "tool_set",
    }


async def test_filters_q_and_time_window(tool_call_log):
    await _seed(
        tool_call_log,
        [
            _row(1),
            _row(2, user_id="user-b", tool="update_account", outcome="tool_error"),
            _row(3, server="github", tool="search_issues", script_id="s1", tool_set="dev-tools"),
            _row(4, server="Crm_Archive", tool="x%y"),
            _row(60 * 24, conversation="c-old"),
        ],
    )

    async def tools(**kw) -> list[str]:
        items, _ = await tool_call_log.query(ToolCallQuery(**kw))
        return [i["tool"] for i in items]

    assert await tools(filters={"user_id": "user-b"}) == ["update_account"]
    assert await tools(filters={"outcome": "tool_error"}) == ["update_account"]
    assert await tools(filters={"script_id": "s1"}) == ["search_issues"]
    assert await tools(filters={"conversation": "c-old"}) == ["list_accounts"]
    assert await tools(filters={"tool_set": "dev-tools"}) == ["search_issues"]
    assert "search_issues" not in await tools(exclude={"tool_set": ("dev-tools",)})
    # q: a case-insensitive substring of server or tool; LIKE wildcards are literal.
    assert await tools(q="crm") == ["list_accounts", "update_account", "x%y", "list_accounts"]
    assert await tools(q="issue") == ["search_issues"]
    assert await tools(q="%") == ["x%y"]
    assert await tools(since=NOW - timedelta(minutes=3), until=NOW - timedelta(minutes=1)) == [
        "update_account",
        "search_issues",
    ]


async def test_several_values_exclusion_and_substrings(tool_call_log):
    await _seed(
        tool_call_log,
        [
            _row(1, conversation="conv-7f3a"),
            _row(2, server="github", tool="search_issues", client="https://claude.ai/x", conversation="conv-8b"),
            _row(3, server="jira", tool="create", client=None, script_id="s_1"),
            _row(4, server="gmail", tool="send", client="https://chatgpt.com/y", script_id="sx1"),
        ],
    )

    async def tools(**kw) -> list[str]:
        items, _ = await tool_call_log.query(ToolCallQuery(**kw))
        return [i["tool"] for i in items]

    assert await tools(filters={"server": ("github", "jira")}) == ["search_issues", "create"]
    assert await tools(exclude={"server": ("crm", "gmail")}) == ["search_issues", "create"]
    # Excluding a client keeps the rows that have none (NULL is not "one of" the values).
    assert await tools(exclude={"client": ("https://claude.ai/x",)}) == ["list_accounts", "create", "send"]
    assert await tools(filters={"server": ("github", "jira")}, exclude={"tool": ("create",)}) == ["search_issues"]
    assert await tools(contains={"conversation": "7F3A"}) == ["list_accounts"]
    # LIKE wildcards in a substring are literal.
    assert await tools(contains={"script_id": "s_"}) == ["create"]
    # Not containing keeps the rows that have no value, like an exclusion.
    assert await tools(not_contains={"script_id": "S_"}) == ["list_accounts", "search_issues", "send"]
    assert await tools(not_contains={"conversation": "conv"}) == ["create", "send"]


async def test_the_query_api_reads_repeated_keys_and_twins(tool_call_log):
    await _seed(
        tool_call_log,
        [_row(1), _row(2, server="github", tool="search"), _row(3, server="jira", tool="create", conversation="abc")],
    )
    token = _reader_token()

    async def tools(query: str) -> list[str]:
        response = await _api(tool_call_log, token, query)
        assert response.status_code == 200, response.text
        return [i["tool"] for i in response.json()["items"]]

    assert await tools("?server=github&server=jira") == ["search", "create"]
    assert await tools("?server__not=github&server__not=jira") == ["list_accounts"]
    assert await tools("?conversation__contains=B") == ["create"]
    assert await tools("?conversation__not_contains=B") == ["list_accounts", "search"]


@pytest.mark.parametrize(
    ("params", "named"),
    [
        ({"servr": "x"}, "unknown parameter servr"),
        ({"server__contains": "x"}, "unknown parameter server__contains"),
        ([("tool", f"t{i}") for i in range(51)], "tool: at most 50 values"),
        ([("outcome__not", "secret-" + "x" * 200)], "outcome__not: at most 200 characters"),
        ({"script_id__contains": "secret-" + "x" * 200}, "script_id__contains: at most 200 characters"),
        ({"server__not_contains": "x"}, "unknown parameter server__not_contains"),
        ({"conversation__not_contains": "secret-" + "x" * 200}, "conversation__not_contains: at most 200 characters"),
    ],
)
async def test_the_query_api_refuses_unknown_params_and_overlong_filters(tool_call_log, params, named):
    response = await _api(tool_call_log, _reader_token(), params=params)
    assert response.status_code == 400
    assert response.json()["message"].startswith(named)
    assert "secret" not in response.text


async def test_keyset_pagination_newest_first_with_ties(tool_call_log):
    # Three rows share one timestamp: the id breaks the tie, nothing is skipped or repeated.
    await _seed(tool_call_log, [_row(0, tool=f"t{i}") for i in range(3)] + [_row(5, tool=f"u{i}") for i in range(4)])
    seen: list[str] = []
    cursor = None
    pages = 0
    while True:
        items, cursor = await tool_call_log.query(ToolCallQuery(limit=2, cursor=cursor))
        seen.extend(i["tool"] for i in items)
        pages += 1
        if cursor is None:
            break
    assert pages == 4
    assert seen == ["t2", "t1", "t0", "u3", "u2", "u1", "u0"]


def test_a_forged_cursor_is_refused():
    for bad in ("x", "eyJhIjoxfQ", ""):
        with pytest.raises(InvalidCursor):
            decode_cursor(bad)


async def test_retention_deletes_only_rows_older_than_the_window(tool_call_log):
    old = datetime.now(UTC) - timedelta(days=91)
    recent = datetime.now(UTC) - timedelta(days=89)
    for at in (old, old, recent):
        await tool_call_log.write(ToolCallRecord(channel="front_door", outcome="ok", at=at))
    assert await tool_call_log.purge(90, batch=1) == 2
    items, _ = await tool_call_log.query(ToolCallQuery())
    assert len(items) == 1
    assert await tool_call_log.purge(0) == 0


async def test_front_door_calls_land_in_the_log(tool_call_log):
    harness = Harness(log=tool_call_log)
    with respx.mock(assert_all_called=False) as router:
        mock_console(router, Users())
        mock_tools(router, [])
        async with harness.client() as http:
            await rpc(
                http, "tools/call", {"name": "crm_list_accounts", "arguments": {"q": "secret"}}, front_door_token()
            )
    [item], _ = await tool_call_log.query(ToolCallQuery())
    assert (item["user_id"], item["server"], item["tool"], item["arg_keys"], item["outcome"]) == (
        "user-a",
        "crm",
        "list_accounts",
        ["q"],
        "ok",
    )


# ---------------------------------------------------------------------- the query API


def _reader_token(azp: str = "agent-console", aud=("agent-console", "tool-gateway"), **extra) -> str:
    return sign({"azp": azp, "aud": list(aud), "sub": "sa", "preferred_username": f"service-account-{azp}", **extra})


async def _api(log, token: str | None, query: str = "", params: dict | None = None):
    harness = Harness(log=log)
    app = create_app(
        Components(config=config(), service=harness.service, trade=harness.trade, log=log, http=harness.http),
        retention=False,
    )
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://tool-gateway:8080") as http:
        return await http.get(f"/api/v1/tool-calls{query}", headers=headers, params=params)


@pytest.mark.parametrize(
    "token, status",
    [
        (None, 401),
        ("garbage", 401),
        (lambda: _reader_token(aud=("agent-console",)), 401),  # not addressed to the gateway
        (lambda: _reader_token(azp="orchestrator"), 403),  # not a reader
        (lambda: _reader_token(sid="session"), 403),  # a person's session, not client credentials
        (lambda: sign({"azp": "agent-console", "aud": ["tool-gateway"], "sub": "u", "preferred_username": "x"}), 403),
        (lambda: _reader_token(typ="ID"), 401),
    ],
)
async def test_the_query_api_admits_only_a_readers_client_credentials(tool_call_log, token, status):
    response = await _api(tool_call_log, token() if callable(token) else token)
    assert response.status_code == status
    assert set(response.json()) == {"code", "message"}


async def test_the_query_api_pages_through_the_log(tool_call_log):
    await _seed(tool_call_log, [_row(i, tool=f"t{i}") for i in range(3)] + [_row(10, user_id="user-b")])
    token = _reader_token()
    first = await _api(tool_call_log, token, "?user_id=user-a&limit=2")
    assert first.status_code == 200 and first.headers["cache-control"] == "no-store"
    body = first.json()
    assert [i["tool"] for i in body["items"]] == ["t0", "t1"]
    second = (await _api(tool_call_log, token, f"?user_id=user-a&limit=2&cursor={body['next_cursor']}")).json()
    assert [i["tool"] for i in second["items"]] == ["t2"] and second["next_cursor"] is None
    since = (NOW - timedelta(minutes=1)).isoformat().replace("+00:00", "Z")
    assert [i["tool"] for i in (await _api(tool_call_log, token, f"?since={since}")).json()["items"]] == ["t0", "t1"]


@pytest.mark.parametrize("query", ["?limit=0", "?limit=201", "?limit=x", "?since=yesterday", "?cursor=bogus"])
async def test_the_query_api_refuses_a_bad_query(tool_call_log, query):
    response = await _api(tool_call_log, _reader_token(), query)
    assert response.status_code == 400


async def test_facets_list_the_distinct_values_in_the_window(tool_call_log):
    await _seed(
        tool_call_log,
        [
            _row(1, client="b-client", outcome="tool_error"),
            _row(2, server="github", tool="search_issues", client="a-client"),
            _row(3, server="code", tool="execute", client="a-client"),
            _row(3, client=None),
            _row(60 * 24 * 100, server="ancient", tool="gone", client="old-client"),
        ],
    )
    facets = await tool_call_log.facets(NOW - timedelta(days=90), None)
    assert facets == {
        "servers": ["code", "crm", "github"],
        "tools": [
            {"server": "code", "tool": "execute"},
            {"server": "crm", "tool": "list_accounts"},
            {"server": "github", "tool": "search_issues"},
        ],
        "clients": ["a-client", "b-client"],
        "channels": ["front_door"],
        "outcomes": ["ok", "tool_error"],
    }
    window = await tool_call_log.facets(NOW - timedelta(minutes=2), NOW - timedelta(minutes=1))
    assert window["servers"] == ["github"]


async def test_the_facets_api_needs_a_reader_and_defaults_to_the_retention_window(tool_call_log):
    now = datetime.now(UTC)
    for at, server in ((now - timedelta(days=1), "recent"), (now - timedelta(days=91), "expired")):
        await tool_call_log.write(ToolCallRecord(channel="front_door", outcome="ok", at=at, server=server, tool="t"))
    assert (await _api(tool_call_log, None, "/facets")).status_code == 401
    assert (await _api(tool_call_log, _reader_token(azp="orchestrator"), "/facets")).status_code == 403
    assert (await _api(tool_call_log, _reader_token(), "/facets?since=nope")).status_code == 400
    assert (await _api(tool_call_log, _reader_token(), "/facets?server=x")).status_code == 400
    response = await _api(tool_call_log, _reader_token(), "/facets")
    assert response.status_code == 200 and response.json()["servers"] == ["recent"]
    since = (now - timedelta(days=100)).isoformat()
    widened = await _api(tool_call_log, _reader_token(), "/facets", params={"since": since})
    assert widened.json()["servers"] == ["expired", "recent"]
