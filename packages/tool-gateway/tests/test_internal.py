"""The agents' internal endpoint (ADR-0018 Amendment 11).

The real service app over ASGI on its in-cluster host: FastMCP's auth and transport, the service,
the tool-call log in memory. The identity provider is the mocked JWKS plus a fake OAuth client;
console-backend (``/api/v1/auth/me``, connections, ``/mcp``) and the gateways are respx.
"""

from __future__ import annotations

import respx
from ringier_a2a_sdk.auth.need_credentials import detect_need_credentials
from ringier_a2a_sdk.tools import NannosToolGateway

from tests.harness import (
    CHATGPT,
    CONSOLE,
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
