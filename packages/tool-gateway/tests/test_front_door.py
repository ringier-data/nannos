"""The MCP front door for outside chat clients (ADR-0018 point 9, Amendments 8 and 10).

Runs the real service app (its hosts, FastMCP's auth and transport, the service) over ASGI.
The identity provider is a mocked JWKS plus a fake OAuth client; console-backend's trade,
connections and ``/mcp`` and the gateways' MCP servers are mocked with respx.
"""

from __future__ import annotations

import json
import time

import httpx
import pytest
import respx
from ringier_a2a_sdk.tools import GatewayRegistry, ToolRef

from tests.conftest import ISSUER
from tests.harness import (
    CHATGPT,
    CONSOLE,
    CONSOLE_MCP,
    CRM_TOOLS,
    HELD_URL,
    MCP_ORIGIN,
    METADATA,
    MODERN,
    RESOURCE,
    TOOLS_URL,
    Connections,
    FakeOAuth,
    Harness,
    IdentityGateway,
    Users,
    config,
    front_door_token,
    mock_console,
    mock_tools,
    rpc,
    rpc_reply,
)
from tool_gateway.identity import FrontDoorTokenVerifier
from tool_gateway.service import NEED_CREDENTIALS_META_KEY, front_door_tool_name

ALL_TOOLS = [
    "console_list_models",
    "console_scheduler_delete_job",
    "crm_delete_account",
    "crm_getReport",
    "crm_list_accounts",
    "crm_update_account",
    "held_search_issues",
]


def _exchanged(header: str) -> dict:
    import jwt

    return jwt.decode(header.removeprefix("Bearer "), options={"verify_signature": False})


# ----------------------------------------------------------------- discovery and auth


async def test_protected_resource_metadata_is_served_at_the_rfc_locations_only():
    harness = Harness(cfg=config(scopes=("nannos-front-door", "offline_access")))
    async with harness.client() as http:
        for path in ("/.well-known/oauth-protected-resource/mcp", "/.well-known/oauth-protected-resource"):
            response = await http.get(path, headers={"Origin": "https://claude.ai"})
            assert response.status_code == 200, path
            body = response.json()
            assert body["resource"] == RESOURCE
            assert body["authorization_servers"] == [ISSUER]
            # offline_access is the identity provider's business: never announced.
            assert body["scopes_supported"] == ["nannos-front-door"]
            assert body["bearer_methods_supported"] == ["header"]
            assert body["resource_name"] == "Nannos"
            assert response.headers["access-control-allow-origin"] == "*"
        for path in ("/mcp/.well-known/oauth-protected-resource", "/mcp/front-door", "/mcp/", "/api/v1/tool-calls"):
            assert (await http.get(path)).status_code == 404, path
        assert (await http.post("/mcp/", json={})).status_code == 404
        # /health answers on the public host too.
        assert (await http.get("/health")).json() == {"status": "ok"}


async def test_the_metadata_names_the_issuer_tokens_are_validated_against():
    harness = Harness()
    async with harness.client() as http:
        announced = (await http.get("/.well-known/oauth-protected-resource/mcp")).json()["authorization_servers"]
    verifier = harness.door.auth.token_verifier
    assert isinstance(verifier, FrontDoorTokenVerifier)
    assert announced == [verifier._issuer] == [ISSUER]


async def test_another_host_serves_health_and_the_internal_api_but_never_the_front_door():
    harness = Harness()
    async with harness.client(base_url="http://tool-gateway:8080") as http:
        assert (await http.get("/health")).status_code == 200
        # The internal API exists here (and refuses an anonymous caller).
        assert (await http.get("/api/v1/tool-calls")).status_code == 401
        for path in ("/mcp", "/mcp/code", "/.well-known/oauth-protected-resource/mcp"):
            assert (await http.post(path, json={})).status_code == 404, path
            assert (await http.get(path)).status_code == 404, path


async def test_unauthenticated_request_is_challenged_with_the_metadata_url_and_no_body():
    harness = Harness()
    async with harness.client() as http:
        response, _ = await rpc(http, "initialize")
    assert response.status_code == 401
    assert response.content == b""
    challenge = response.headers["www-authenticate"]
    assert f'resource_metadata="{METADATA}"' in challenge
    assert 'scope="nannos-front-door"' in challenge
    assert "error=" not in challenge


async def test_get_on_the_endpoint_is_405_allowing_post():
    harness = Harness()
    async with harness.client() as http:
        response = await http.get(
            "/mcp", headers={"Accept": "text/event-stream", "Authorization": f"Bearer {front_door_token()}"}
        )
    assert response.status_code == 405
    assert "POST" in [m.strip() for m in response.headers["allow"].split(",")]


@pytest.mark.parametrize(
    "token",
    [
        pytest.param(lambda: front_door_token(aud="agent-console"), id="console-audience"),
        pytest.param(lambda: front_door_token(aud="gatana"), id="other-audience"),
        pytest.param(
            lambda: front_door_token(aud=[RESOURCE, "https://mcp.other.example.test/mcp"]),
            id="front-door-plus-another-audience",
        ),
        pytest.param(lambda: front_door_token(exp=int(time.time()) - 120), id="expired"),
        pytest.param(lambda: front_door_token(iss="https://evil.example.test/realms/x"), id="other-issuer"),
        pytest.param(lambda: front_door_token(typ="ID"), id="id-token"),
        pytest.param(lambda: front_door_token(azp=None), id="no-client"),
        pytest.param(lambda: "not-a-jwt", id="garbage"),
    ],
)
async def test_a_token_not_minted_for_the_front_door_is_refused(token):
    harness = Harness()
    async with harness.client() as http:
        response, _ = await rpc(http, "tools/list", token=token())
    assert response.status_code == 401
    challenge = response.headers["www-authenticate"]
    assert 'error="invalid_token"' in challenge
    assert f'resource_metadata="{METADATA}"' in challenge


async def test_a_service_account_token_is_forbidden_not_invalid():
    harness = Harness()
    async with harness.client() as http:
        response, _ = await rpc(http, "tools/list", token=front_door_token(preferred_username="service-account-x"))
    assert response.status_code == 403
    challenge = response.headers["www-authenticate"]
    assert 'error="insufficient_scope"' in challenge
    assert f'resource_metadata="{METADATA}"' in challenge


async def test_a_foreign_origin_is_forbidden_and_no_origin_or_its_own_passes():
    harness = Harness()
    users = Users()
    with respx.mock(assert_all_called=False) as router:
        mock_console(router, users)
        mock_tools(router, [])
        async with harness.client() as http:
            foreign, _ = await rpc(
                http, "tools/list", token=front_door_token(), headers={"Origin": "https://evil.test"}
            )
            own, _ = await rpc(http, "tools/list", token=front_door_token(), headers={"Origin": MCP_ORIGIN})
            none, _ = await rpc(http, "tools/list", token=front_door_token())
    assert foreign.status_code == 403
    assert own.status_code == 200 and none.status_code == 200


async def test_unknown_or_suspended_user_lists_nothing_and_a_call_says_why():
    harness = Harness()
    users = Users()
    users.known["sub-s"] = ("user-s", "suspended")
    with respx.mock(assert_all_called=False) as router:
        mock_console(router, users)
        mock_tools(router, [])
        async with harness.client() as http:
            _, unknown = await rpc(http, "tools/list", token=front_door_token(sub="nobody"))
            _, suspended = await rpc(http, "tools/list", token=front_door_token(sub="sub-s"))
            _, unknown_call = await rpc(
                http, "tools/call", {"name": "crm_x", "arguments": {"a": 1}}, token=front_door_token(sub="nobody")
            )
            _, suspended_call = await rpc(
                http, "tools/call", {"name": "crm_x", "arguments": {}}, token=front_door_token(sub="sub-s")
            )
    assert unknown["result"]["tools"] == [] and suspended["result"]["tools"] == []
    assert unknown_call["result"]["isError"] is True
    assert "Sign in to the Nannos console once" in unknown_call["result"]["content"][0]["text"]
    assert suspended_call["result"]["isError"] is True
    assert "suspended" in suspended_call["result"]["content"][0]["text"]
    refused = [r for r in harness.log.rows if r.outcome == "refused_identity"]
    assert [(r.user_id, r.client, r.tool, r.arg_keys) for r in refused] == [
        (None, CHATGPT, "crm_x", ["a"]),
        (None, CHATGPT, "crm_x", []),
    ]


async def test_console_backend_unreachable_for_the_trade_is_an_empty_listing_and_a_tool_error():
    harness = Harness()
    with respx.mock(assert_all_called=False) as router:
        router.post(f"{CONSOLE}/api/v1/tool-gateway/front-door/token").mock(side_effect=httpx.ConnectError("down"))
        async with harness.client() as http:
            _, listed = await rpc(http, "tools/list", token=front_door_token())
            _, called = await rpc(http, "tools/call", {"name": "crm_x", "arguments": {}}, token=front_door_token())
    assert listed["result"]["tools"] == []
    assert "could not reach its console" in called["result"]["content"][0]["text"]


# ------------------------------------------------------------------------ tools/list


async def test_listing_is_all_the_users_tools_with_their_servers_annotations():
    harness = Harness()
    users = Users()
    console_calls: list[dict] = []
    with respx.mock(assert_all_called=False) as router:
        mock_console(router, users)
        mock_tools(router, [])
        router.post(CONSOLE_MCP).mock(side_effect=_capture_console_listing(console_calls))
        async with harness.client() as http:
            _, listed = await rpc(http, "tools/list", token=front_door_token())
    tools = {t["name"]: t for t in listed["result"]["tools"]}
    assert [t["name"] for t in listed["result"]["tools"]] == ALL_TOOLS
    # Gateway tools carry their server's own annotations; none declared, none sent.
    assert tools["crm_list_accounts"]["annotations"] == {"readOnlyHint": True}
    assert tools["crm_update_account"]["annotations"] == {"readOnlyHint": True, "destructiveHint": False}
    assert "annotations" not in tools["crm_delete_account"]
    # Console tools carry console-backend's, as its /mcp declares them.
    assert tools["console_scheduler_delete_job"]["annotations"] == {"readOnlyHint": False, "destructiveHint": True}
    assert tools["console_list_models"]["annotations"]["readOnlyHint"] is True
    # The console's /mcp was listed with the user's agent-console token, never the client's.
    [authorization] = console_calls
    assert _exchanged(authorization)["aud"] == "agent-console"
    assert _exchanged(authorization)["sub"] == "sub-a"
    # The token was traded once, as the gateway itself.
    assert users.trades == ["sub-a"]
    assert harness.oauth.client_credentials == ["agent-console"]


def _capture_console_listing(seen: list[str]):
    from tests.harness import CONSOLE_TOOLS

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["authorization"])
        return rpc_reply({"tools": CONSOLE_TOOLS})

    return answer


async def test_a_modern_listing_carries_private_caching_hints():
    harness = Harness()
    with respx.mock(assert_all_called=False) as router:
        mock_console(router, Users())
        mock_tools(router, [])
        async with harness.client() as http:
            response, listed = await rpc(http, "tools/list", token=front_door_token(), protocol=MODERN)
    assert response.status_code == 200, response.text
    result = listed["result"]
    assert result["ttlMs"] == harness.config.listing_ttl_seconds * 1000
    assert result["cacheScope"] == "private"


async def test_a_modern_call_does_not_list_the_users_tools_again():
    harness = Harness()
    listings = 0
    original = harness.service.list_tools

    async def counting(caller):
        nonlocal listings
        listings += 1
        return await original(caller)

    harness.service.list_tools = counting  # type: ignore[method-assign]
    calls: list[dict] = []
    with respx.mock(assert_all_called=False) as router:
        mock_console(router, Users())
        mock_tools(router, calls)
        async with harness.client() as http:
            await rpc(http, "tools/list", token=front_door_token(), protocol=MODERN)
            listings = 0
            response, called = await rpc(
                http,
                "tools/call",
                {"name": "crm_list_accounts", "arguments": {"q": "x"}},
                token=front_door_token(),
                protocol=MODERN,
            )
    assert response.status_code == 200, response.text
    assert called["result"]["isError"] is False
    assert listings == 1 and len(calls) == 1


async def test_a_gateway_whose_audience_is_refused_is_left_out_and_the_others_served(caplog):
    """The identity provider may not let ``tool-gateway`` exchange into Gatana's audience: the
    Gatana gateway's tools are missing, the console's and the other gateways' are served, and
    the refusal is logged once, without a token."""

    def two_gateways() -> GatewayRegistry:
        gatana = IdentityGateway([{"slug": "crm", "url": TOOLS_URL}], audience="gatana")
        gatana.name = "gatana"
        gatana.forwards_upstream_credentials = False
        other = IdentityGateway([{"slug": "held", "url": HELD_URL}], audience="litellm-aud")
        other.name = "litellm"
        return GatewayRegistry([gatana, other])

    harness = Harness(oauth=FakeOAuth(refused={"gatana"}), registry_factory=two_gateways)
    with respx.mock(assert_all_called=False) as router:
        mock_console(router, Users())
        mock_tools(router, [])
        async with harness.client() as http:
            _, first = await rpc(http, "tools/list", token=front_door_token())
            harness.service._listings.clear()
            _, second = await rpc(http, "tools/list", token=front_door_token())
    for listed in (first, second):
        assert [t["name"] for t in listed["result"]["tools"]] == [
            "console_list_models",
            "console_scheduler_delete_job",
            "held_search_issues",
        ]
    warnings = [r for r in caplog.records if "refused to exchange" in r.getMessage()]
    assert len(warnings) == 1 and "gatana" in warnings[0].getMessage()
    # Remembered: the second listing did not ask the identity provider again.
    assert [e for e in harness.oauth.exchanges if e[1] == "gatana"] == [("sub-a", "gatana")]


# ------------------------------------------------------------------------ tools/call


async def test_a_call_is_forwarded_as_the_user_and_recorded_without_values():
    harness = Harness()
    calls: list[dict] = []
    with respx.mock(assert_all_called=False) as router:
        mock_console(router, Users())
        mock_tools(router, calls)
        async with harness.client() as http:
            _, called = await rpc(
                http,
                "tools/call",
                {"name": "crm_list_accounts", "arguments": {"q": "secret-customer"}},
                token=front_door_token(),
            )
    assert called["result"]["isError"] is False
    assert called["result"]["structuredContent"] == {"ok": True}
    [call] = calls
    assert call["params"] == {"name": "list_accounts", "arguments": {"q": "secret-customer"}}
    assert _exchanged(call["headers"]["x-gateway-user"]) == {
        "sub": "sub-a",
        "aud": "gatana",
        "exp": _exchanged(call["headers"]["x-gateway-user"])["exp"],
        "tag": "gatana",
    }
    # The outside client's own token never leaves the front door.
    assert "authorization" not in call["headers"]
    [row] = harness.log.rows
    assert (row.user_id, row.client, row.channel, row.gateway) == ("user-a", CHATGPT, "front_door", "test")
    assert (row.server, row.tool, row.arg_keys, row.outcome) == ("crm", "list_accounts", ["q"], "ok")
    assert row.elapsed_ms is not None
    assert "secret-customer" not in repr(row)


async def test_a_console_tool_is_called_on_console_backend_as_the_user():
    harness = Harness()
    calls: list[dict] = []
    with respx.mock(assert_all_called=False) as router:
        mock_console(router, Users())
        mock_tools(router, calls)
        async with harness.client() as http:
            _, called = await rpc(
                http,
                "tools/call",
                {"name": "console_scheduler_delete_job", "arguments": {"job_id": "7"}},
                front_door_token(),
            )
            _, hidden = await rpc(
                http, "tools/call", {"name": "console_grep_mcp_tools", "arguments": {}}, front_door_token()
            )
    assert called["result"]["isError"] is False
    [call] = calls
    assert call["url"] == CONSOLE_MCP
    assert call["params"] == {"name": "scheduler_delete_job", "arguments": {"job_id": "7"}}
    assert _exchanged(call["headers"]["authorization"])["aud"] == "agent-console"
    # The gateway listers are never served.
    assert hidden["error"]["code"] == -32602
    assert [(r.gateway, r.server, r.tool, r.outcome) for r in harness.log.rows] == [
        ("console", "console", "scheduler_delete_job", "ok"),
        (None, None, "console_grep_mcp_tools", "refused_unknown"),
    ]


async def test_a_refused_console_tool_names_its_status_but_never_echoes_the_response():
    harness = Harness()
    with respx.mock(assert_all_called=False) as router:
        mock_console(router, Users())
        mock_tools(router, [])
        listing = router.routes[-1].side_effect

        def answer(request: httpx.Request) -> httpx.Response:
            if json.loads(request.content)["method"] == "tools/list":
                return listing(request)
            text = 'Error calling scheduler_delete_job. Status code: 403. Response: {"detail": "secret-detail"}'
            return rpc_reply({"isError": True, "content": [{"type": "text", "text": text}]})

        router.post(CONSOLE_MCP).mock(side_effect=answer)
        async with harness.client() as http:
            _, called = await rpc(
                http, "tools/call", {"name": "console_scheduler_delete_job", "arguments": {}}, front_door_token()
            )
    text = called["result"]["content"][0]["text"]
    assert called["result"]["isError"] is True and "status 403" in text and "secret-detail" not in text


async def test_a_tool_missing_from_a_partial_listing_is_a_retryable_failure_not_unknown():
    """The gateway that serves the tool did not answer the listing: the call fails with a
    tool error saying to try again, not the protocol error clients treat as permanent."""
    harness = Harness()

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    with respx.mock(assert_all_called=False) as router:
        mock_console(router, Users())
        mock_tools(router, [])
        router.post(TOOLS_URL).mock(side_effect=down)
        async with harness.client() as http:
            response, reply = await rpc(
                http, "tools/call", {"name": "crm_list_accounts", "arguments": {}}, token=front_door_token()
            )
    assert response.status_code == 200
    assert reply["result"]["isError"] is True
    assert "Try again" in reply["result"]["content"][0]["text"]
    assert [r.outcome for r in harness.log.rows] == ["failed"]


async def test_an_unknown_tool_is_a_protocol_error():
    harness = Harness()
    calls: list[dict] = []
    with respx.mock(assert_all_called=False) as router:
        mock_console(router, Users())
        mock_tools(router, calls)
        async with harness.client() as http:
            response, unknown = await rpc(
                http, "tools/call", {"name": "crm_drop_everything", "arguments": {}}, token=front_door_token()
            )
    assert response.status_code == 200
    assert unknown["error"]["code"] == -32602 and "result" not in unknown
    assert calls == []
    assert [r.outcome for r in harness.log.rows] == ["refused_unknown"]


async def test_a_nannos_held_server_gets_the_users_connection():
    harness = Harness()
    connections = Connections()
    calls: list[dict] = []
    with respx.mock(assert_all_called=False) as router:
        mock_console(router, Users(), connections)
        mock_tools(router, calls)
        async with harness.client() as http:
            _, called = await rpc(
                http, "tools/call", {"name": "held_search_issues", "arguments": {"q": "x"}}, front_door_token()
            )
    assert called["result"]["isError"] is False
    assert ("held", None, False) in connections.asked
    held = [c for c in calls if c["url"] == HELD_URL]
    assert held[0]["headers"]["authorization"] == "Bearer upstream-token"


def _held_server(router: respx.MockRouter, rejection: str, calls: list[str]) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content)["method"] == "tools/list":
            from tests.harness import HELD_TOOLS

            return rpc_reply({"tools": HELD_TOOLS})
        token = request.headers.get("authorization", "")
        calls.append(token)
        if token == "Bearer upstream-token":
            return rpc_reply({"isError": True, "content": [{"type": "text", "text": rejection}]})
        return rpc_reply({"content": [{"type": "text", "text": "found"}]})

    router.post(HELD_URL).mock(side_effect=answer)


async def test_a_rejected_nannos_held_token_is_refreshed_and_the_call_re_run_once():
    harness = Harness()
    connections = Connections()
    calls: list[str] = []
    marker = json.dumps({"errorCode": "credentials-rejected", "message": "token revoked"})
    with respx.mock(assert_all_called=False) as router:
        mock_console(router, Users(), connections)
        mock_tools(router, [])
        _held_server(router, marker, calls)
        async with harness.client() as http:
            _, called = await rpc(
                http, "tools/call", {"name": "held_search_issues", "arguments": {}}, front_door_token()
            )
    assert called["result"]["isError"] is False and called["result"]["content"][0]["text"] == "found"
    assert calls == ["Bearer upstream-token", "Bearer fresh-token"]
    assert [forced for server, _, forced in connections.asked if server == "held"][-1] is True
    assert harness.log.rows[-1].outcome == "ok"


async def test_a_proxy_401_on_a_tool_that_may_write_asks_to_reconnect_without_a_second_call():
    harness = Harness()
    calls: list[str] = []
    with respx.mock(assert_all_called=False) as router:
        mock_console(router, Users(), Connections())
        mock_tools(router, [])
        _held_server(router, "Error: upstream authentication required (HTTP 401)", calls)
        async with harness.client() as http:
            _, called = await rpc(
                http, "tools/call", {"name": "held_search_issues", "arguments": {}}, front_door_token()
            )
    result = called["result"]
    assert result["isError"] is True
    assert result["_meta"][NEED_CREDENTIALS_META_KEY]["reason"] == "rejected"
    assert "structuredContent" not in result
    assert calls == ["Bearer upstream-token"]
    assert harness.log.rows[-1].outcome == "need_credentials"


async def test_a_server_to_connect_first_is_one_stand_in_pointing_at_the_connections_page():
    harness = Harness()
    calls: list[dict] = []
    with respx.mock(assert_all_called=False) as router:
        mock_console(router, Users(), Connections(connected=False))
        mock_tools(router, calls)
        async with harness.client() as http:
            _, listed = await rpc(http, "tools/list", token=front_door_token())
            _, called = await rpc(http, "tools/call", {"name": "connect_held", "arguments": {}}, front_door_token())
    names = [t["name"] for t in listed["result"]["tools"]]
    assert "connect_held" in names and "held_search_issues" not in names
    stand_in = next(t for t in listed["result"]["tools"] if t["name"] == "connect_held")
    assert stand_in["annotations"]["readOnlyHint"] is True
    result = called["result"]
    assert result["isError"] is True and calls == []
    assert f"{CONSOLE}/app/connections" in result["content"][0]["text"]
    assert result["_meta"][NEED_CREDENTIALS_META_KEY]["reason"] == "not_connected"
    assert harness.log.rows[-1].outcome == "need_credentials"


async def test_a_gateway_need_credentials_answer_is_translated():
    harness = Harness()
    gatana_answer = {
        "isError": True,
        "content": [
            {
                "type": "text",
                "text": json.dumps({"errorCode": "need-credentials", "authorizeUrl": "https://gw.example.test/a/crm"}),
            }
        ],
    }
    with respx.mock(assert_all_called=False) as router:
        mock_console(router, Users())
        mock_tools(router, [])
        router.post(TOOLS_URL).mock(
            side_effect=lambda request: (
                rpc_reply({"tools": CRM_TOOLS})
                if json.loads(request.content)["method"] == "tools/list"
                else rpc_reply(gatana_answer)
            )
        )
        async with harness.client() as http:
            _, called = await rpc(
                http, "tools/call", {"name": "crm_list_accounts", "arguments": {}}, front_door_token()
            )
    result = called["result"]
    assert result["isError"] is True
    assert "https://gw.example.test/a/crm" in result["content"][0]["text"]
    assert result["_meta"][NEED_CREDENTIALS_META_KEY]["holder"] == "gateway"


async def test_a_gateway_that_does_not_answer_is_a_failed_call():
    harness = Harness()
    with respx.mock(assert_all_called=False) as router:
        mock_console(router, Users())
        mock_tools(router, [])
        router.post(TOOLS_URL).mock(
            side_effect=lambda request: (
                rpc_reply({"tools": CRM_TOOLS})
                if json.loads(request.content)["method"] == "tools/list"
                else httpx.Response(502)
            )
        )
        async with harness.client() as http:
            _, called = await rpc(http, "tools/call", {"name": "crm_getReport", "arguments": {}}, front_door_token())
    assert called["result"]["isError"] is True
    assert "HTTP 502" in called["result"]["content"][0]["text"]
    assert harness.log.rows[-1].outcome == "failed"


async def test_a_failing_log_never_fails_the_call():
    from tool_gateway.config import PostgresConfig
    from tool_gateway.tool_calls import ToolCallLog, make_engine

    broken = ToolCallLog(make_engine(PostgresConfig(host="127.0.0.1", port=1, password="x")))
    harness = Harness(log=broken)
    with respx.mock(assert_all_called=False) as router:
        mock_console(router, Users())
        mock_tools(router, [])
        async with harness.client() as http:
            _, called = await rpc(http, "tools/call", {"name": "crm_getReport", "arguments": {}}, front_door_token())
    await broken.engine.dispose()
    assert called["result"]["isError"] is False


# ------------------------------------------------------------------- takeover by name

NANNOS_CRM_URL = "https://litellm.example.test/mcp/crm"


def _takeover_registry(granted: bool):
    def factory() -> GatewayRegistry:
        other = IdentityGateway([{"slug": "crm", "url": TOOLS_URL}])
        other.name = "gatana"
        other.forwards_upstream_credentials = False
        nannos = IdentityGateway([{"slug": "crm", "url": NANNOS_CRM_URL}] if granted else [], audience="agent-console")
        nannos.name = "litellm"
        nannos.nannos_administered = True
        return GatewayRegistry([other, nannos])

    return factory


@pytest.mark.parametrize("granted, url", [(True, NANNOS_CRM_URL), (False, TOOLS_URL)])
async def test_a_name_both_gateways_serve_is_listed_and_called_on_the_users_copy(granted, url):
    harness = Harness(registry_factory=_takeover_registry(granted))
    calls: list[dict] = []
    with respx.mock(assert_all_called=False) as router:
        mock_tools(router, calls)
        router.post(NANNOS_CRM_URL).mock(side_effect=router.routes[0].side_effect)
        mock_console(router, Users())
        async with harness.client() as http:
            _, listed = await rpc(http, "tools/list", token=front_door_token())
            _, called = await rpc(
                http, "tools/call", {"name": "crm_list_accounts", "arguments": {}}, front_door_token()
            )
    names = [t["name"] for t in listed["result"]["tools"] if t["name"].startswith("crm_")]
    assert names == sorted(f"crm_{t['name']}" for t in CRM_TOOLS)
    assert called["result"]["isError"] is False
    assert [c["url"] for c in calls] == [url]
    assert harness.log.rows[-1].gateway == ("litellm" if granted else "gatana")


# ----------------------------------------------------------------------------- units


def test_tool_names_are_server_prefixed_and_exposed():
    assert front_door_tool_name(ToolRef("crm", "list_accounts")) == "crm_list_accounts"
    assert front_door_tool_name(ToolRef("okrs-v1", "okrs.v1.search")) == "okrs-v1_okrs_v1_search"


def test_console_tool_names_are_not_doubled():
    from tool_gateway.gateways import console_tool_name

    assert console_tool_name("console_list_models") == "console_list_models"
    assert console_tool_name("scheduler_list_jobs") == "console_scheduler_list_jobs"


async def test_concurrent_listings_of_one_user_list_the_gateways_once():
    """Two requests at once (a client searching twice) share one listing."""
    import asyncio

    harness = Harness()
    with respx.mock(assert_all_called=False) as router:
        mock_console(router, Users())
        mock_tools(router, [])
        async with harness.client() as http:
            token = front_door_token()
            await asyncio.gather(*(rpc(http, "tools/list", token=token) for _ in range(3)))
            listings = sum(
                1 for call in router.calls if call.request.url == TOOLS_URL and b'"tools/list"' in call.request.content
            )
    assert listings == 1


async def test_a_listing_that_missed_a_gateway_is_kept_only_briefly(monkeypatch):
    """A gateway that timed out is tried again on the next request after the short partial TTL."""
    from tool_gateway import service as service_module

    monkeypatch.setattr(service_module, "PARTIAL_LISTING_TTL_S", 0.0)
    harness = Harness()
    attempts = {"n": 0}

    def flaky(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content)["method"] == "tools/list":
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise httpx.ReadTimeout("slow", request=request)
            return rpc_reply({"tools": [{"name": "list_accounts", "inputSchema": {"type": "object"}}]})
        return rpc_reply({"content": []})

    with respx.mock(assert_all_called=False) as router:
        mock_console(router, Users())
        mock_tools(router, [])
        router.post(TOOLS_URL).mock(side_effect=flaky)
        async with harness.client() as http:
            _, first = await rpc(http, "tools/list", token=front_door_token())
            _, second = await rpc(http, "tools/list", token=front_door_token())
    first_names = {t["name"] for t in first["result"]["tools"]}
    second_names = {t["name"] for t in second["result"]["tools"]}
    assert "crm_list_accounts" not in first_names
    assert "crm_list_accounts" in second_names
