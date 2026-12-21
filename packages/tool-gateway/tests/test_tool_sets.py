"""Tool sets of the MCP front door (ADR-0018 Amendment 12): ``/mcp/sets/<slug>``.

The real service app over ASGI; console-backend's tool-set route (who may use a set, and its
tools) is mocked like its other routes.
"""

from __future__ import annotations

import pytest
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
        # A trailing newline is not a slug: it would end up in the challenge header and a URL.
        for path in (
            "/mcp/sets",
            "/mcp/sets/",
            "/mcp/sets/Sales",
            "/mcp/sets/a/b",
            "/mcp/sets/a--b",
            "/mcp/sets/sales%0A",
        ):
            assert (await http.post(path, json={})).status_code == 404, path
        assert (await http.get("/.well-known/oauth-protected-resource/mcp/sets/Sales")).status_code == 404
        assert (await http.get("/.well-known/oauth-protected-resource/mcp/sets/sales%0A")).status_code == 404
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
    # Both rows name the set they came through.
    assert [r.tool_set for r in (ok, refused)] == ["sales", "sales"]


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
    assert (row.outcome, row.user_id, row.tool, row.arg_keys, row.tool_set) == (
        "refused_tool_set",
        "user-b",
        "crm_list_accounts",
        ["q"],
        "sales",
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
    # Not an empty list, which a client would keep: an error it retries.
    assert "result" not in listed and "try again" in listed["error"]["message"]
    assert called["result"]["isError"] is True and "try again" in called["result"]["content"][0]["text"]
    assert calls == [] and harness.log.rows[-1].outcome == "failed"
    # Not kept: the next request asks again.
    assert len(sets.asked) == 2


async def test_a_console_backend_without_the_route_is_not_a_missing_set():
    """An older console-backend (a rollback, the wrong deploy order) answers its own bare 404:
    that is "cannot say", not "this set is not yours"."""
    harness = Harness()
    sets = _sets()
    sets.status = 404
    token = front_door_token()
    (_, listed), (_, called) = await _run(
        harness,
        sets,
        ("tools/list", None, token, SALES),
        ("tools/call", {"name": "crm_list_accounts", "arguments": {}}, token, SALES),
    )
    assert "try again" in listed["error"]["message"]
    assert "try again" in called["result"]["content"][0]["text"]
    assert harness.log.rows[-1].outcome == "failed"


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

    tool_set = ToolSet.from_entries(
        "s", ["okrs/okrs_v1_search", "console_list_models", "scheduler_get_job", "crm_list_accounts", "held/*"]
    )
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
    # A name without a "/" is a console tool's: it never selects a gateway tool, whatever
    # that tool's "<server>_<tool>" name is.
    assert not tool_set.selects(tool("crm", "list_accounts"))
    # A whole server: every tool it serves, whatever it is called.
    assert tool_set.selects(tool("held", "search_issues")) and tool_set.selects(tool("held", "added.later"))
    assert tool_set.servers == {"okrs", "held"}


def test_the_console_is_never_taken_whole():
    from ringier_a2a_sdk.tools import ToolRef

    from tests.harness import CONSOLE_MCP
    from tool_gateway.gateways import ConsoleGateway

    console = ConsoleGateway(url=CONSOLE_MCP, audience="agent-console")
    tool_set = ToolSet.from_entries("s", ["console/*"])
    listed = ListedTool(
        name="console_list_models", ref=ToolRef(server="console", tool="console_list_models"), gateway=console, raw={}
    )
    assert not tool_set.selects(listed) and tool_set.whole_servers == frozenset()


async def test_a_whole_server_serves_every_tool_of_it_and_its_connect_stand_in():
    token = front_door_token()
    sets = Sets({"crm-all": (["crm/*", "held/*"], {"sub-a"})})
    (_, listed), (_, called) = await _run(
        Harness(),
        sets,
        ("tools/list", None, token, "/mcp/sets/crm-all"),
        ("tools/call", {"name": "crm_delete_account", "arguments": {}}, token, "/mcp/sets/crm-all"),
        connections=Connections(connected=False),
    )
    assert _names(listed) == [
        "connect_held",
        "crm_delete_account",
        "crm_getReport",
        "crm_list_accounts",
        "crm_update_account",
    ]
    assert called["result"]["isError"] is False


async def test_a_tool_outside_the_set_is_unknown_even_when_a_gateway_did_not_list():
    """The user has the tool on /mcp and the set does not name it: unknown on this URL for
    good, not the retryable failure a missed listing gives a tool that could not be checked."""
    import httpx

    from tests.harness import TOOLS_URL

    harness = Harness()

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    token = front_door_token()
    with respx.mock(assert_all_called=False) as router:
        mock_console(router, Users(), None, _sets())
        mock_tools(router, [])
        router.post(TOOLS_URL).mock(side_effect=down)
        async with harness.client() as http:
            # Listed (the console answered), but not in the set.
            _, outside = await rpc(
                http, "tools/call", {"name": "console_scheduler_delete_job", "arguments": {}}, token, path=SALES
            )
            # In the set, but its gateway did not answer the listing: that one may come back.
            _, unchecked = await rpc(
                http, "tools/call", {"name": "crm_list_accounts", "arguments": {}}, token, path=SALES
            )
            # A name of crm (down), which the set names tools of: it cannot be told apart from
            # one of the set's own before the listing, so it may come back too.
            _, unlisted = await rpc(
                http, "tools/call", {"name": "crm_delete_account", "arguments": {}}, token, path=SALES
            )
            # No name any server of the set could have: unknown for good, without a listing.
            _, nonsense = await rpc(http, "tools/call", {"name": "whatever", "arguments": {}}, token, path=SALES)
    assert outside["error"]["code"] == -32602
    assert unchecked["result"]["isError"] is True and "Try again" in unchecked["result"]["content"][0]["text"]
    assert unlisted["result"]["isError"] is True and "Try again" in unlisted["result"]["content"][0]["text"]
    assert nonsense["error"]["code"] == -32602
    assert [r.outcome for r in harness.log.rows] == ["refused_unknown", "failed", "failed", "refused_unknown"]


async def test_a_name_the_set_cannot_have_is_refused_without_listing_any_gateway():
    """No listing can make such a name the set's, so the caller's tools are not listed on every
    gateway (seconds on a large catalogue) only to refuse the call afterwards."""
    harness = Harness()
    token = front_door_token()
    with respx.mock(assert_all_called=False) as router:
        mock_console(router, Users(), None, _sets())
        mock_tools(router, [])
        async with harness.client() as http:
            _, refused = await rpc(
                http, "tools/call", {"name": "gmail_search_threads", "arguments": {"query": "x"}}, token, path=SALES
            )
        asked = [str(call.request.url) for call in router.calls]
    assert refused["error"]["code"] == -32602
    assert [(r.outcome, r.tool_set, r.arg_keys) for r in harness.log.rows] == [("refused_unknown", "sales", ["query"])]
    # The set was read; no tool listing was asked of any gateway or of the console's /mcp.
    assert any("/api/v1/tool-sets/sales/entries" in url for url in asked)
    assert not [url for url in asked if url.rstrip("/").endswith("/mcp") or "mcp-servers" in url]


async def test_an_identity_refusal_on_a_set_url_records_the_set():
    """A user who lost access after getting the URL: the refusal is the set's too."""
    harness = Harness()
    nobody = front_door_token(sub="nobody")
    (_, called), (_, scripted) = await _run(
        harness,
        _sets(),
        ("tools/call", {"name": "crm_list_accounts", "arguments": {"q": "x"}}, nobody, SALES),
        ("tools/call", {"name": "execute", "arguments": {"code": "return 1"}}, nobody, SALES_CODE),
    )
    assert called["result"]["isError"] is True and scripted["result"]["isError"] is True
    assert [(r.outcome, r.tool_set) for r in harness.log.rows] == [
        ("refused_identity", "sales"),
        ("refused_identity", "sales"),
    ]


async def test_a_failed_read_nobody_waits_for_any_more_is_not_logged_as_unretrieved():
    import asyncio
    import gc

    from tool_gateway.single_flight import SingleFlight

    flight = SingleFlight()
    unhandled: list[dict] = []
    loop = asyncio.get_running_loop()
    loop.set_exception_handler(lambda _loop, context: unhandled.append(context))

    async def failing() -> None:
        await asyncio.sleep(0.05)
        raise RuntimeError("console-backend is down")

    waiter = asyncio.ensure_future(flight.run("k", failing))
    await asyncio.sleep(0.01)
    waiter.cancel()  # the client went away before the read failed
    await asyncio.sleep(0.1)
    del waiter  # its cancellation's traceback still refers to the load
    gc.collect()
    await asyncio.sleep(0)
    assert unhandled == []


async def test_requests_arriving_together_read_a_set_once():
    import asyncio

    sets = _sets()
    harness = Harness()
    token = front_door_token()
    with respx.mock(assert_all_called=False) as router:
        mock_console(router, Users(), None, sets)
        mock_tools(router, [])
        async with harness.client() as http:
            await asyncio.gather(*(rpc(http, "tools/list", None, token, path=SALES) for _ in range(5)))
    assert sets.asked == [("sub-a", "sales")]


async def test_misses_are_kept_too_and_the_cache_is_bounded(monkeypatch):
    import tool_gateway.tool_sets as tool_sets

    monkeypatch.setattr(tool_sets, "CACHE_MAX_ENTRIES", 3)
    sets = _sets()
    harness = Harness()
    token = front_door_token()
    slugs = [f"nope-{i}" for i in range(6)]
    with respx.mock(assert_all_called=False) as router:
        mock_console(router, Users(), None, sets)
        mock_tools(router, [])
        async with harness.client() as http:
            for slug in [*slugs, slugs[-1]]:
                await rpc(http, "tools/list", None, token, path=f"/mcp/sets/{slug}")
    # Six different slugs were asked once each (the repeat was answered from the kept miss),
    # and no more than the cap is held.
    assert len(sets.asked) == 6
    assert len(harness.tool_sets._cache._entries) <= 3


async def test_requests_waiting_on_a_failing_read_share_its_failure():
    """console-backend hangs or fails: the requests that arrived together get the one
    failure together, instead of each making its own read in turn."""
    import asyncio

    import httpx

    sets = _sets()
    started = asyncio.Event()
    release = asyncio.Event()
    reads = 0

    async def slow_failure(request: httpx.Request) -> httpx.Response:
        nonlocal reads
        reads += 1
        started.set()
        await release.wait()
        return httpx.Response(503, json={"detail": "no"})

    harness = Harness()
    token = front_door_token()
    with respx.mock(assert_all_called=False) as router:
        # Before the console's own routes: respx answers with the first route that matches.
        router.get(url__regex=r".*/api/v1/tool-sets/sales/entries").mock(side_effect=slow_failure)
        mock_console(router, Users(), None, sets)
        mock_tools(router, [])
        async with harness.client() as http:
            pending = [asyncio.create_task(rpc(http, "tools/list", None, token, path=SALES)) for _ in range(4)]
            await asyncio.wait_for(started.wait(), timeout=5)
            await asyncio.sleep(0.05)  # the others are waiting on the same read by now
            release.set()
            answers = await asyncio.gather(*pending)
    assert reads == 1
    assert all("try again" in envelope["error"]["message"] for _, envelope in answers)


# ----------------------------------------------------------------- code mode on a set

SALES_CODE = "/mcp/sets/sales/code"


def _structured(envelope: dict) -> dict:
    return envelope["result"]["structuredContent"]


async def test_a_sets_code_mode_has_its_own_metadata_and_challenge():
    harness = Harness()
    async with harness.client() as http:
        base = (await http.get("/.well-known/oauth-protected-resource/mcp")).json()
        metadata = await http.get("/.well-known/oauth-protected-resource/mcp/sets/sales/code")
        challenged, _ = await rpc(http, "initialize", path=SALES_CODE)
        direct, _ = await rpc(http, "initialize", path=SALES)
        for path in (
            "/mcp/sets/Sales/code",
            "/mcp/sets/sales/code/",
            "/mcp/sets/sales/other",
            "/mcp/sets/sales%0A/code",
        ):
            assert (await http.post(path, json={})).status_code == 404, path
    assert metadata.json() == {**base, "resource": f"{MCP_ORIGIN}/mcp/sets/sales/code"}
    assert challenged.status_code == 401
    wanted = f'resource_metadata="{MCP_ORIGIN}/.well-known/oauth-protected-resource/mcp/sets/sales/code"'
    assert wanted in challenged.headers["www-authenticate"]
    # The set's direct endpoint still names its own, without the suffix.
    assert f'/mcp/sets/sales"' in direct.headers["www-authenticate"]


async def test_code_mode_on_a_set_searches_and_calls_the_sets_tools_only():
    harness = Harness()
    calls: list[dict] = []
    token = front_door_token()

    def execute(code: str):
        return ("tools/call", {"name": "execute", "arguments": {"code": code}}, token, SALES_CODE)

    (_, listed), (_, services), (_, found), (_, inside), (_, outside) = await _run(
        harness,
        _sets(),
        ("tools/list", None, token, SALES_CODE),
        ("tools/call", {"name": "search", "arguments": {}}, token, SALES_CODE),
        ("tools/call", {"name": "search", "arguments": {"query": "accounts"}}, token, SALES_CODE),
        execute('return await tools.call("crm_list_accounts", {q: "x"})'),
        # The user has this tool on /mcp and /mcp/code; the set does not name it.
        execute('return await tools.call("crm_delete_account", {id: "7"})'),
        calls=calls,
    )
    assert _names(listed) == ["search", "execute"]
    # Only the set's tools exist here: 3 of the user's 7, and one "accounts" tool of crm's three.
    assert _structured(services) == {
        "services": [
            {"service": "console", "tools": 1},
            {"service": "crm", "tools": 1},
            {"service": "held", "tools": 1},
        ],
        "total": 3,
    }
    assert [t["name"] for t in _structured(found)["tools"]] == ["crm_list_accounts"]
    [answer] = _structured(inside)["output"]
    assert answer["structuredContent"] == {"ok": True}
    [refused] = _structured(outside)["output"]
    assert refused["isError"] is True and "Unknown tool" in refused["content"][0]["text"]
    # One upstream call: the tool outside the set was never forwarded.
    assert [c["params"]["name"] for c in calls] == ["list_accounts"]
    outcomes = [(r.server, r.tool, r.outcome) for r in harness.log.rows if r.server == "crm"]
    assert outcomes == [("crm", "list_accounts", "ok")]
    assert "refused_unknown" in [r.outcome for r in harness.log.rows]
    # Every row, the scripts' own included, names the set they ran on.
    assert {r.tool_set for r in harness.log.rows} == {"sales"}


async def test_code_mode_on_a_set_that_is_not_the_users_serves_nothing():
    harness = Harness()
    calls: list[dict] = []
    other = front_door_token(sub="sub-b")
    (_, listed), (_, searched), (_, executed) = await _run(
        harness,
        _sets(),
        ("tools/list", None, other, SALES_CODE),
        ("tools/call", {"name": "search", "arguments": {}}, other, SALES_CODE),
        (
            "tools/call",
            {"name": "execute", "arguments": {"code": 'return await tools.call("crm_list_accounts", {})'}},
            other,
            SALES_CODE,
        ),
        calls=calls,
    )
    assert _names(listed) == []
    for answer in (searched, executed):
        assert answer["result"]["isError"] is True
        assert "not assigned to you" in answer["result"]["content"][0]["text"]
    assert calls == []
    assert [(r.outcome, r.tool_set) for r in harness.log.rows] == [
        ("refused_tool_set", "sales"),
        ("refused_tool_set", "sales"),
    ]


async def test_the_full_code_mode_endpoint_is_unchanged_by_sets():
    harness = Harness()
    token = front_door_token()
    ((_, services),) = await _run(
        harness, _sets(), ("tools/call", {"name": "search", "arguments": {}}, token, "/mcp/code")
    )
    assert _structured(services)["total"] == 7
    assert all(r.tool_set is None for r in harness.log.rows)


def test_a_set_knows_the_names_its_tools_can_have():
    tool_set = ToolSet.from_entries("s", ["okrs/okrs.v1.search", "console_list_models", "scheduler_get_job", "held/*"])
    for name in (
        "okrs_okrs_v1_search",
        # Any name of a server the set names something of: selects decides on the listing.
        "okrs_okrs_v1_update",
        "console_list_models",
        "console_scheduler_get_job",
        "held_anything_at_all",
        "connect_held",
        "connect_okrs",
    ):
        assert tool_set.may_name(name), name
    for name in ("console_list_catalogs", "crm_list_accounts", "connect_crm", "held", "gmail_search_threads", ""):
        assert not tool_set.may_name(name), name


@pytest.mark.parametrize("entry", ["crm/1lookup", "crm/_1lookup"])
async def test_the_name_a_set_lists_is_the_name_it_lets_you_call(entry, monkeypatch):
    """Whatever spelling the set stores (``crm/1lookup`` or its exposed form ``crm/_1lookup``,
    one key), the name ``tools/list`` returns is callable on the set's URL."""
    from tests import harness as harness_module

    monkeypatch.setattr(
        harness_module, "CRM_TOOLS", [{"name": "1lookup", "description": "Look up", "inputSchema": {"type": "object"}}]
    )
    harness = Harness()
    calls: list[dict] = []
    token = front_door_token()
    sets = Sets({"lookups": ([entry], {"sub-a"})})
    path = "/mcp/sets/lookups"
    with respx.mock(assert_all_called=False) as router:
        mock_console(router, Users(), None, sets)
        mock_tools(router, calls)
        async with harness.client() as http:
            _, listed = await rpc(http, "tools/list", None, token, path=path)
            [name] = _names(listed)
            _, called = await rpc(http, "tools/call", {"name": name, "arguments": {}}, token, path=path)
    assert called["result"]["isError"] is False
    assert [c["params"]["name"] for c in calls] == ["1lookup"]
