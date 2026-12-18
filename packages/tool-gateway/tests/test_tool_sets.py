"""Tool sets of the MCP front door (ADR-0018 Amendment 12): ``/mcp/sets/<slug>``.

The real service app over ASGI; console-backend's tool-set route (who may use a set, and its
tools) is mocked like its other routes.
"""

from __future__ import annotations

import respx

from tests.harness import (
    CHATGPT,
    CONSOLE,
    MCP_ORIGIN,
    Connections,
    Harness,
    Sets,
    Users,
    config,
    front_door_token,
    mock_console,
    mock_tools,
    rpc,
)
from tool_gateway.service import ListedTool
from tool_gateway.tool_sets import ToolSet

SALES = "/mcp/sets/sales"
#: A gateway tool, a console tool, a tool written in its exposed form, and one nobody has.
SALES_TOOLS = ["crm/list_accounts", "console_list_models", "held/search_issues", "crm/not_a_tool"]


def _sets(**extra) -> Sets:
    return Sets({"sales": (SALES_TOOLS, {"sub-a"}), **extra})


async def _run(harness: Harness, sets: Sets, *requests, connections: Connections | None = None, calls=None):
    answers = []
    with respx.mock(assert_all_called=False) as router:
        mock_console(router, Users(), connections, sets)
        mock_tools(router, calls if calls is not None else [])
        async with harness.client() as http:
            for method, params, token, path in requests:
                answers.append(await rpc(http, method, params, token, path=path))
    return answers


def _names(envelope: dict) -> list[str]:
    return [t["name"] for t in envelope["result"]["tools"]]


async def test_each_set_has_its_own_metadata_and_challenge():
    harness = Harness()
    async with harness.client() as http:
        base = (await http.get("/.well-known/oauth-protected-resource/mcp")).json()
        response = await http.get(
            "/.well-known/oauth-protected-resource/mcp/sets/sales", headers={"Origin": "https://chatgpt.com"}
        )
        challenged, _ = await rpc(http, "initialize", path=SALES)
        other, _ = await rpc(http, "initialize", path="/mcp/sets/other-set")
        preflight = await http.options("/.well-known/oauth-protected-resource/mcp/sets/sales")
        for path in ("/mcp/sets", "/mcp/sets/", "/mcp/sets/Sales", "/mcp/sets/a/b", "/mcp/sets/a--b"):
            assert (await http.post(path, json={})).status_code == 404, path
        assert (await http.get("/.well-known/oauth-protected-resource/mcp/sets/Sales")).status_code == 404
    metadata = response.json()
    # The front door's own metadata, with the set's URL as the resource.
    assert metadata == {**base, "resource": f"{MCP_ORIGIN}/mcp/sets/sales"}
    assert response.headers["access-control-allow-origin"] == "*"
    assert preflight.status_code == 204
    assert challenged.status_code == 401 and challenged.content == b""
    challenge = challenged.headers["www-authenticate"]
    assert f'resource_metadata="{MCP_ORIGIN}/.well-known/oauth-protected-resource/mcp/sets/sales"' in challenge
    assert "/mcp/sets/other-set" in other.headers["www-authenticate"]


async def test_a_set_is_never_served_on_another_host():
    harness = Harness()
    async with harness.client(base_url="http://tool-gateway:8080") as http:
        assert (await http.post(SALES, json={})).status_code == 404
        assert (await http.get("/.well-known/oauth-protected-resource/mcp/sets/sales")).status_code == 404


async def test_a_set_lists_only_its_tools_that_the_user_has():
    harness = Harness()
    sets = _sets()
    token = front_door_token()
    (_, listed), (_, everything) = await _run(
        harness, sets, ("tools/list", None, token, SALES), ("tools/list", None, token, "/mcp")
    )
    assert _names(listed) == ["console_list_models", "crm_list_accounts", "held_search_issues"]
    assert len(_names(everything)) == 7, "the set narrows; /mcp still lists everything"
    by_name = {t["name"]: t for t in listed["result"]["tools"]}
    assert by_name["crm_list_accounts"]["annotations"] == {"readOnlyHint": True}
    # Read at console-backend with the user's own token.
    assert sets.asked == [("sub-a", "sales")]


async def test_a_call_outside_the_set_is_unknown_and_one_inside_runs_as_the_user():
    harness = Harness()
    calls: list[dict] = []
    token = front_door_token()
    (_, inside), (_, outside) = await _run(
        harness,
        _sets(),
        ("tools/call", {"name": "crm_list_accounts", "arguments": {"q": "x"}}, token, SALES),
        # The user has this tool on /mcp; the set does not name it.
        ("tools/call", {"name": "crm_delete_account", "arguments": {}}, token, SALES),
        calls=calls,
    )
    assert inside["result"]["isError"] is False
    assert [c["params"]["name"] for c in calls] == ["list_accounts"]
    assert outside["error"]["code"] == -32602 and "Unknown tool" in outside["error"]["message"]
    ok, refused = harness.log.rows
    assert (ok.outcome, ok.user_id, ok.client, ok.server) == ("ok", "user-a", CHATGPT, "crm")
    assert refused.outcome == "refused_unknown"


async def test_a_set_that_is_not_the_users_lists_nothing_and_says_why_on_a_call():
    harness = Harness()
    calls: list[dict] = []
    other = front_door_token(sub="sub-b")
    (_, not_assigned), (_, missing), (_, called) = await _run(
        harness,
        _sets(),
        ("tools/list", None, other, SALES),
        ("tools/list", None, front_door_token(), "/mcp/sets/missing"),
        ("tools/call", {"name": "crm_list_accounts", "arguments": {"q": "x"}}, other, SALES),
        calls=calls,
    )
    assert _names(not_assigned) == [] and _names(missing) == []
    result = called["result"]
    assert result["isError"] is True and "not assigned to you" in result["content"][0]["text"]
    assert calls == []
    [row] = harness.log.rows
    assert (row.outcome, row.user_id, row.tool, row.arg_keys) == (
        "refused_tool_set",
        "user-b",
        "crm_list_accounts",
        ["q"],
    )


async def test_console_backend_not_answering_for_a_set_is_an_empty_listing_and_a_retryable_error():
    harness = Harness()
    sets = _sets()
    sets.status = 503
    calls: list[dict] = []
    token = front_door_token()
    (_, listed), (_, called) = await _run(
        harness,
        sets,
        ("tools/list", None, token, SALES),
        ("tools/call", {"name": "crm_list_accounts", "arguments": {}}, token, SALES),
        calls=calls,
    )
    assert _names(listed) == []
    assert called["result"]["isError"] is True and "try again" in called["result"]["content"][0]["text"]
    assert calls == [] and harness.log.rows[-1].outcome == "failed"
    # Not kept: the next request asks again.
    assert len(sets.asked) == 2


async def test_a_set_is_read_once_per_user_within_its_ttl_and_every_time_without_one():
    sets = _sets()
    token = front_door_token()
    await _run(Harness(), sets, ("tools/list", None, token, SALES), ("tools/list", None, token, SALES))
    assert len(sets.asked) == 1
    await _run(
        Harness(cfg=config(tool_set_ttl_seconds=0)),
        sets,
        ("tools/list", None, token, SALES),
        ("tools/list", None, token, SALES),
    )
    assert len(sets.asked) == 3


async def test_a_server_to_connect_first_keeps_its_stand_in_only_in_a_set_that_names_it():
    harness = Harness()
    token = front_door_token()
    sets = _sets(crm=(["crm/list_accounts"], {"sub-a"}))
    (_, sales), (_, crm), (_, called) = await _run(
        harness,
        sets,
        ("tools/list", None, token, SALES),
        ("tools/list", None, token, "/mcp/sets/crm"),
        ("tools/call", {"name": "connect_held", "arguments": {}}, token, SALES),
        connections=Connections(connected=False),
    )
    assert _names(sales) == ["connect_held", "console_list_models", "crm_list_accounts"]
    assert _names(crm) == ["crm_list_accounts"]
    assert called["result"]["isError"] is True
    assert f"{CONSOLE}/app/connections" in called["result"]["content"][0]["text"]


async def test_an_unservable_person_lists_nothing_on_a_set_too():
    harness = Harness()
    (_, listed), (_, called) = await _run(
        harness,
        _sets(),
        ("tools/list", None, front_door_token(sub="sub-unknown"), SALES),
        ("tools/call", {"name": "crm_list_accounts", "arguments": {}}, front_door_token(sub="sub-unknown"), SALES),
    )
    assert _names(listed) == []
    assert called["result"]["isError"] is True and "Sign in" in called["result"]["content"][0]["text"]


def test_entries_match_keys_in_exposed_form_and_console_tools_by_name():
    from ringier_a2a_sdk.tools import ToolRef

    from tests.harness import CONSOLE_MCP, IdentityGateway
    from tool_gateway.gateways import ConsoleGateway

    tool_set = ToolSet.from_entries("s", "S", ["okrs/okrs_v1_search", "console_list_models", "scheduler_get_job"])
    gateway = IdentityGateway([])
    console = ConsoleGateway(url=CONSOLE_MCP, audience="agent-console")

    def tool(server: str, name: str, *, gw=gateway, listed_as: str | None = None) -> ListedTool:
        return ListedTool(
            name=listed_as or f"{server}_{name}", ref=ToolRef(server=server, tool=name), gateway=gw, raw={}
        )

    # A key written from the exposed name selects the upstream tool with dots.
    assert tool_set.selects(tool("okrs", "okrs.v1.search"))
    assert not tool_set.selects(tool("okrs", "okrs.v1.update"))
    assert not tool_set.selects(tool("other", "okrs.v1.search"))
    assert tool_set.selects(tool("console", "console_list_models", gw=console, listed_as="console_list_models"))
    assert tool_set.selects(tool("console", "scheduler_get_job", gw=console, listed_as="console_scheduler_get_job"))
    # A bare name never selects a gateway tool that happens to share it.
    assert not tool_set.selects(tool("crm", "console_list_models", listed_as="console_list_models"))
