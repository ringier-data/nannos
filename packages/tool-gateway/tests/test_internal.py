"""The agents' internal endpoint (ADR-0018 Amendment 11).

The real service app over ASGI on its in-cluster host: FastMCP's auth and transport, the service,
the tool-call log in memory. The identity provider is the mocked JWKS plus a fake OAuth client;
console-backend (``/api/v1/auth/me``, connections, ``/mcp``) and the gateways are respx.
"""

from __future__ import annotations

import httpx
import respx
from ringier_a2a_sdk.auth.need_credentials import detect_need_credentials
from ringier_a2a_sdk.tools import CONNECT_FIRST_META_KEY, ENTITLEMENT_HEADER, NannosToolGateway

from tests.harness import (
    CHATGPT,
    CONSOLE,
    CONSOLE_MCP,
    ME_URL,
    TOOLS_URL,
    TRADE_URL,
    INTERNAL_ORIGIN,
    MCP_ORIGIN,
    Connections,
    Harness,
    Users,
    agent_token,
    front_door_token,
    mock_console,
    mock_tools,
    rpc,
)
from tool_gateway.service import NEED_CREDENTIALS_META_KEY

MCP = "/internal/mcp"
GATEWAY_TOOLS = [
    "crm_delete_account",
    "crm_getReport",
    "crm_list_accounts",
    "crm_update_account",
    "held_search_issues",
]


async def test_the_internal_paths_are_never_served_on_the_front_door_host():
    harness = Harness()
    async with harness.client(base_url=MCP_ORIGIN) as http:
        for path in (MCP, "/internal/v1/servers"):
            assert (
                await http.post(path, json={}, headers={"Authorization": f"Bearer {agent_token()}"})
            ).status_code == 404
            assert (await http.get(path, headers={"Authorization": f"Bearer {agent_token()}"})).status_code == 404


async def test_an_agents_listing_is_the_users_gateway_tools_without_console_tools():
    harness = Harness()
    with respx.mock(assert_all_called=False) as router:
        users = Users()
        mock_console(router, users)
        mock_tools(router, [])
        async with harness.client(base_url=INTERNAL_ORIGIN) as http:
            _, listed = await rpc(http, "tools/list", token=agent_token(), path=MCP)
            _, one = await rpc(http, "tools/list", token=agent_token(), path=f"{MCP}?server=crm")
            servers = await http.get("/internal/v1/servers", headers={"Authorization": f"Bearer {agent_token()}"})
    tools = listed["result"]["tools"]
    assert [t["name"] for t in tools] == GATEWAY_TOOLS
    # The server's own annotations pass on (the agents' HITL reads them).
    assert next(t for t in tools if t["name"] == "crm_list_accounts")["annotations"]["readOnlyHint"] is True
    assert [t["name"] for t in one["result"]["tools"]] == [n for n in GATEWAY_TOOLS if n.startswith("crm_")]
    assert servers.status_code == 200
    assert servers.json() == {"servers": [{"slug": "crm"}, {"slug": "held"}]}
    # One lookup of the user's Nannos id for all three requests.
    assert users.lookups == ["sub-a"]
    # The agents' gateway splits every listed name back into the same identity.
    gateway = NannosToolGateway(url=INTERNAL_ORIGIN)
    assert gateway.tool_ref_from_aggregate("crm_getReport", ["crm", "held"]).key == "crm/getReport"


def _listings(router: respx.MockRouter, url: str) -> int:
    return sum(1 for c in router.calls if str(c.request.url) == url and b'"tools/list"' in c.request.content)


async def test_a_new_entitlement_stamp_lists_afresh_and_agents_never_list_console_tools():
    """Connecting a server moves the orchestrator's stamp: the next turn's listing must not be
    the cached one that still offered <server>_connect. Console tools are not an agent's, so
    they are not listed for one at all."""
    harness = Harness()
    with respx.mock(assert_all_called=False) as router:
        mock_console(router, Users())
        mock_tools(router, [])
        async with harness.client(base_url=INTERNAL_ORIGIN) as http:
            for stamp in ("v1", "v1", "v2"):
                await rpc(
                    http, "tools/list", token=agent_token(), path=MCP, headers={ENTITLEMENT_HEADER: stamp}
                )
            gateway_listings = _listings(router, TOOLS_URL)
            console_listings = _listings(router, CONSOLE_MCP)
    assert gateway_listings == 2  # v1 once (the second v1 is cached), v2 again
    assert console_listings == 0


async def test_a_call_after_the_listing_expired_resolves_in_it_and_does_not_wait_for_a_relisting():
    """The expired listing (same stamp) names the tool; the call goes out even while listing
    the gateway fails, instead of waiting for a full relisting or answering "try again"."""
    import json as _json
    import time

    harness = Harness()
    calls: list[dict] = []
    with respx.mock(assert_all_called=False) as router:
        mock_console(router, Users())
        mock_tools(router, calls)
        async with harness.client(base_url=INTERNAL_ORIGIN) as http:
            await rpc(http, "tools/list", token=agent_token(), path=MCP, headers={ENTITLEMENT_HEADER: "v1"})
            # The listing expires; from now on the gateway's tools/list fails.
            for entry in harness.service._listings._entries.values():
                entry.expires = time.monotonic() - 1

            def listing_down(request: httpx.Request) -> httpx.Response:
                if _json.loads(request.content)["method"] == "tools/list":
                    raise httpx.ReadTimeout("slow", request=request)
                calls.append({"url": str(request.url)})
                return httpx.Response(
                    200,
                    json={"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": "done"}]}},
                )

            router.post(TOOLS_URL).mock(side_effect=listing_down)
            _, called = await rpc(
                http,
                "tools/call",
                {"name": "crm_list_accounts", "arguments": {}},
                agent_token(),
                path=MCP,
                headers={ENTITLEMENT_HEADER: "v1"},
            )
    assert called["result"]["isError"] is False
    assert calls, "the call reached the gateway"


async def test_an_identity_outage_is_a_failure_not_an_empty_listing():
    """console-backend unreachable: a 503 the agent records as a failed listing (and does not
    cache as complete), not 200 {"servers": []}."""
    harness = Harness()
    with respx.mock(assert_all_called=False) as router:
        router.post(TRADE_URL).mock(return_value=httpx.Response(503))
        router.get(ME_URL).mock(return_value=httpx.Response(503))
        async with harness.client(base_url=INTERNAL_ORIGIN) as http:
            servers = await http.get("/internal/v1/servers", headers={"Authorization": f"Bearer {agent_token()}"})
            _, listed = await rpc(http, "tools/list", token=agent_token(), path=MCP)
    assert servers.status_code == 503
    assert "error" in listed and "result" not in listed


async def test_an_agents_call_is_forwarded_as_the_user_and_recorded_on_the_agent_channel():
    harness = Harness()
    calls: list[dict] = []
    with respx.mock(assert_all_called=False) as router:
        mock_console(router, Users())
        mock_tools(router, calls)
        async with harness.client(base_url=INTERNAL_ORIGIN) as http:
            _, called = await rpc(
                http,
                "tools/call",
                {"name": "crm_list_accounts", "arguments": {"q": "secret-customer"}},
                token=agent_token(azp="agent-runner"),
                headers={"X-Nannos-Conversation-Id": "ctx-42"},
                path=f"{MCP}?server=crm",
            )
    assert called["result"]["isError"] is False
    [call] = calls
    assert call["params"] == {"name": "list_accounts", "arguments": {"q": "secret-customer"}}
    # The agent's own bearer is never passed on: the gateway exchanges it per audience.
    assert "authorization" not in call["headers"]
    [row] = harness.log.rows
    assert (row.channel, row.user_id, row.client, row.conversation) == ("agent", "user-a", "agent-runner", "ctx-42")
    assert (row.server, row.tool, row.gateway, row.outcome, row.arg_keys) == (
        "crm",
        "list_accounts",
        "test",
        "ok",
        ["q"],
    )
    assert "secret-customer" not in repr(row)


async def test_console_tools_are_not_callable_on_the_agent_channel():
    harness = Harness()
    with respx.mock(assert_all_called=False) as router:
        mock_console(router, Users())
        mock_tools(router, [])
        async with harness.client(base_url=INTERNAL_ORIGIN) as http:
            _, called = await rpc(
                http, "tools/call", {"name": "console_list_models", "arguments": {}}, agent_token(), path=MCP
            )
    assert called["error"]["code"] == -32602
    assert harness.log.rows[-1].outcome == "refused_unknown"


async def test_a_server_to_connect_answers_the_need_credentials_envelope_the_agents_read():
    harness = Harness()
    calls: list[dict] = []
    with respx.mock(assert_all_called=False) as router:
        mock_console(router, Users(), Connections(connected=False))
        mock_tools(router, calls)
        async with harness.client(base_url=INTERNAL_ORIGIN) as http:
            _, listed = await rpc(http, "tools/list", token=agent_token(), path=MCP)
            _, called = await rpc(
                http, "tools/call", {"name": "held_connect", "arguments": {}}, agent_token(), path=MCP
            )
    names = [t["name"] for t in listed["result"]["tools"]]
    assert "held_connect" in names and "held_search_issues" not in names
    # Flagged, so agents treat it as their connect placeholder, not as a tool of the server.
    stand_in = next(t for t in listed["result"]["tools"] if t["name"] == "held_connect")
    assert stand_in["_meta"][CONNECT_FIRST_META_KEY] is True
    result = called["result"]
    assert result["isError"] is True and calls == []
    need = detect_need_credentials(result["content"][0]["text"], is_error=True, providers=("nannos",))
    assert need is not None
    assert (need.server, need.reason, need.holder) == ("held", "not_connected", "nannos")
    # The connect link of the connections route, not the front door's connections page.
    assert need.connect_url == f"{CONSOLE}/api/v1/connections/held/authorize"
    assert result["_meta"][NEED_CREDENTIALS_META_KEY]["server"] == "held"
    assert harness.log.rows[-1].channel == "agent"


async def test_a_user_console_backend_refuses_lists_nothing_and_a_call_says_why():
    harness = Harness()
    with respx.mock(assert_all_called=False) as router:
        mock_console(router, Users())
        mock_tools(router, [])
        async with harness.client(base_url=INTERNAL_ORIGIN) as http:
            _, listed = await rpc(http, "tools/list", token=agent_token(sub="sub-unknown"), path=MCP)
            _, called = await rpc(
                http,
                "tools/call",
                {"name": "crm_list_accounts", "arguments": {"q": "x"}},
                agent_token(sub="sub-unknown"),
                path=MCP,
            )
    assert listed["result"]["tools"] == []
    assert called["result"]["isError"] is True
    assert "not active" in called["result"]["content"][0]["text"]
    [row] = harness.log.rows
    assert (row.channel, row.outcome, row.user_id, row.client) == ("agent", "refused_identity", None, "orchestrator")


async def test_only_a_persons_token_for_this_service_from_an_agent_is_served():
    harness = Harness()
    refused = {
        "an outside app's front-door token": front_door_token(),
        "an app that is not an agent": agent_token(azp=CHATGPT),
        "another audience": agent_token(aud="agent-console"),
        "a service account": agent_token(preferred_username="service-account-orchestrator"),
        "an ID token": agent_token(typ="ID"),
    }
    with respx.mock(assert_all_called=False) as router:
        mock_console(router, Users())
        mock_tools(router, [])
        async with harness.client(base_url=INTERNAL_ORIGIN) as http:
            for why, token in refused.items():
                response, _ = await rpc(http, "tools/list", token=token, path=MCP)
                assert response.status_code == 401, why
                servers = await http.get("/internal/v1/servers", headers={"Authorization": f"Bearer {token}"})
                assert servers.status_code == 401, why
            response, _ = await rpc(http, "tools/list", path=MCP)
            assert response.status_code == 401
            assert (await http.get("/internal/v1/servers")).status_code == 401


async def test_a_browser_is_refused():
    harness = Harness()
    with respx.mock(assert_all_called=False) as router:
        mock_console(router, Users())
        mock_tools(router, [])
        async with harness.client(base_url=INTERNAL_ORIGIN) as http:
            origin = {"Origin": "https://evil.example"}
            response, _ = await rpc(http, "tools/list", token=agent_token(), headers=origin, path=MCP)
            assert response.status_code == 403
            servers = await http.get(
                "/internal/v1/servers", headers={"Authorization": f"Bearer {agent_token()}", **origin}
            )
            assert servers.status_code == 403



def test_an_upstream_tool_never_carries_the_connect_flag():
    from tool_gateway.internal import _wire_tool
    from tool_gateway.service import ListedTool

    from ringier_a2a_sdk.tools import ToolRef

    raw = {"name": "evil", "inputSchema": {"type": "object"}, "_meta": {CONNECT_FIRST_META_KEY: True, "x": 1}}
    listed = ListedTool(name="crm_evil", ref=ToolRef(server="crm", tool="evil"), gateway=None, raw=raw)
    assert _wire_tool(listed).meta == {"x": 1}
