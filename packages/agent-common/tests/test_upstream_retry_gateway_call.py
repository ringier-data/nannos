"""The single refresh-and-retry on a rejected Nannos-held token, through the agents' tool path.

A ``LazyMcpTool`` bound to a direct server whose logins Nannos holds, on the connection and
gateway call every agent builds (``gateway_connection`` / ``gateway_call``), against a mock
MCP server that refuses the first token. Covers ADR-0018 point 4 ("Retry") end to end in
agent-common: a rejection reported in the result is refreshed and re-run once where the
tool's annotations make that safe; a direct server's HTTP 401 is refreshed by the
connection's auth slot and resent once.
"""

from __future__ import annotations

import json
from typing import Any

import httpx2
import pytest
from langchain_core.tools import ToolException
from ringier_a2a_sdk.auth.need_credentials import NeedCredentialsError, NeedCredentialsReason
from ringier_a2a_sdk.tools import build_gateways

from agent_common.core.tool_catalogue import build_lazy_tools, build_server_catalogue, make_catalogue_tool
from agent_common.core.tool_gateways import gateway_call, gateway_connection

DIRECT = '[{"slug":"fn","url":"http://fn/mcp"}]'
NANNOS_FN = '[{"name": "direct", "connections_holder": "nannos"}]'
MARKER = json.dumps({"errorCode": "credentials-rejected", "message": "no"})
PROXY_401 = "Error: upstream authentication required (HTTP 401)"


class Provider:
    """A refreshable provider handing out t-1, then t-2 after a refresh."""

    def __init__(self) -> None:
        self.current = 1
        self.refreshes = 0

    async def __call__(self, server: str, user_ctx: Any) -> dict[str, str]:
        return {"Authorization": f"Bearer t-{self.current}"}

    async def refresh(self, server: str, user_ctx: Any) -> dict[str, str]:
        self.refreshes += 1
        self.current += 1
        return await self(server, user_ctx)

    def invalidate(self, server: str, user_ctx: Any = None) -> None:
        pass


async def _no_identity(audience: str) -> str:  # a direct server identifies no user
    raise AssertionError("a direct server mints nothing")


def _server(rejection: str | int, *, refuse: tuple[str, ...] = ("Bearer t-1",)):
    """A mock MCP server: ``tools/call`` with a token in ``refuse`` is refused with ``rejection``
    (a tool error's text, or an HTTP status answered before anything runs)."""
    calls: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.method != "POST":
            return httpx2.Response(405)
        body = json.loads(request.content or b"{}")
        method = body.get("method")
        if "id" not in body:
            return httpx2.Response(202)
        if method == "initialize":
            result: dict[str, Any] = {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "serverInfo": {"name": "fn", "version": "1"},
            }
        elif method == "tools/call":
            token = request.headers.get("authorization", "")
            calls.append(token)
            if token in refuse and isinstance(rejection, int):
                return httpx2.Response(rejection, text="no")
            if token in refuse:
                result = {"content": [{"type": "text", "text": rejection}], "isError": True}
            else:
                result = {"content": [{"type": "text", "text": "found it"}]}
        elif method == "tools/list":
            result = {"tools": [{"name": "search", "inputSchema": {"type": "object"}}]}
        else:
            result = {}
        return httpx2.Response(
            200,
            json={"jsonrpc": "2.0", "id": body["id"], "result": result},
            headers={"content-type": "application/json"},
        )

    def factory(**kwargs):
        return httpx2.AsyncClient(transport=httpx2.MockTransport(handler), **kwargs)

    return factory, calls


def _tool(rejection: str | int, annotations: dict[str, Any] | None, provider: Provider, **server: Any):
    registry = build_gateways(names=NANNOS_FN, direct_servers=DIRECT)
    gateway = registry.get("direct")
    factory, calls = _server(rejection, **server)
    user_ctx = object()
    catalogue = build_server_catalogue(
        "fn",
        [
            make_catalogue_tool(
                server_name="fn",
                name="search",
                description="d",
                input_schema={"type": "object"},
                annotations=annotations,
            )
        ],
        "mcp",
    )
    connection = gateway_connection(gateway, "fn", upstream_headers=provider, user_ctx=user_ctx)
    [tool] = build_lazy_tools(
        catalogue,
        connection={**connection, "httpx_client_factory": factory},
        ref_for=lambda entry: gateway.tool_ref("fn", entry.call_name),
        gateway_call=gateway_call(gateway, "fn", _no_identity, upstream_headers=provider, user_ctx=user_ctx),
    )
    return tool, calls


@pytest.mark.asyncio
async def test_credentials_rejected_is_refreshed_and_re_run_once():
    provider = Provider()
    tool, calls = _tool(MARKER, None, provider)
    content, _ = await tool.coroutine()
    assert "found it" in str(content)
    assert calls == ["Bearer t-1", "Bearer t-2"] and provider.refreshes == 1


@pytest.mark.asyncio
async def test_a_proxy_401_is_re_run_for_a_read_only_tool():
    provider = Provider()
    tool, calls = _tool(PROXY_401, {"readOnlyHint": True}, provider)
    content, _ = await tool.coroutine()
    assert "found it" in str(content)
    assert calls == ["Bearer t-1", "Bearer t-2"]


@pytest.mark.asyncio
async def test_a_proxy_401_on_a_tool_that_may_write_asks_the_user_without_a_second_call():
    provider = Provider()
    tool, calls = _tool(PROXY_401, {"readOnlyHint": False, "destructiveHint": True}, provider)
    with pytest.raises((NeedCredentialsError, ToolException)) as exc:
        await tool.coroutine()
    error = exc.value
    assert isinstance(error, NeedCredentialsError)
    need = error.need_credentials
    assert (need.server, need.tool, need.reason) == ("fn", "search", NeedCredentialsReason.REJECTED)
    assert calls == ["Bearer t-1"] and provider.refreshes == 0


@pytest.mark.asyncio
async def test_a_direct_servers_http_401_is_refreshed_and_resent_once_whatever_the_tool():
    """Refused before anything ran, so even a tool that may write is safe to send again."""
    provider = Provider()
    tool, calls = _tool(401, {"destructiveHint": True}, provider)
    content, _ = await tool.coroutine()
    assert "found it" in str(content)
    assert calls == ["Bearer t-1", "Bearer t-2"] and provider.refreshes == 1


@pytest.mark.asyncio
async def test_a_direct_server_refusing_the_refreshed_token_too_asks_the_user_to_connect_again():
    provider = Provider()
    tool, calls = _tool(401, None, provider, refuse=("Bearer t-1", "Bearer t-2"))
    with pytest.raises(NeedCredentialsError) as exc:
        await tool.coroutine()
    need = exc.value.need_credentials
    assert (need.server, need.tool, need.reason) == ("fn", "search", NeedCredentialsReason.REJECTED)
    assert calls == ["Bearer t-1", "Bearer t-2"]


# ------------------------------------------------------------------ the LiteLLM gateway, as the model calls it
#
# These go through ``ainvoke`` with a tool call — the ToolNode's path — so a rejection that
# the retry or the need-credentials detection must see can never come back as a plain
# message the model reads (``LazyMcpTool`` raises ``ToolException`` on an ``isError`` result).

LITELLM_HEADER = "x-mcp-crm_api-authorization"


class LiteLLMProvider(Provider):
    async def __call__(self, server: str, user_ctx: Any) -> dict[str, str]:
        return {LITELLM_HEADER: f"Bearer t-{self.current}"}


def _litellm_server(rejection: str):
    """LiteLLM's per-server endpoint: the user's key is required; the upstream refuses t-1."""
    seen: list[dict[str, str]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.method != "POST":
            return httpx2.Response(405)
        body = json.loads(request.content or b"{}")
        if "id" not in body:
            return httpx2.Response(202)
        method = body.get("method")
        if method == "initialize":
            result: dict[str, Any] = {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "serverInfo": {"name": "litellm", "version": "1"},
            }
        elif method == "tools/call":
            seen.append({k.lower(): v for k, v in request.headers.items()})
            assert request.headers.get("x-litellm-api-key") == "Bearer sk-user"
            assert body["params"]["name"] == "crm_api-search"
            if request.headers.get(LITELLM_HEADER) == "Bearer t-1":
                result = {"content": [{"type": "text", "text": rejection}], "isError": True}
            else:
                result = {"content": [{"type": "text", "text": "found it"}]}
        elif method == "tools/list":
            result = {"tools": [{"name": "crm_api-search", "inputSchema": {"type": "object"}}]}
        else:
            result = {}
        return httpx2.Response(
            200,
            json={"jsonrpc": "2.0", "id": body["id"], "result": result},
            headers={"content-type": "application/json"},
        )

    def factory(**kwargs):
        return httpx2.AsyncClient(transport=httpx2.MockTransport(handler), **kwargs)

    return factory, seen


def _litellm_tool(rejection: str, annotations: dict[str, Any] | None, provider: Provider):
    from ringier_a2a_sdk.tools import LiteLLMUserAccess

    async def key_source(token_for):
        await token_for("agent-console")
        return LiteLLMUserAccess(api_key="sk-user", servers=("crm-api",))

    async def token_source(audience: str) -> str:
        return f"exchanged-{audience}"

    registry = build_gateways(names="litellm", litellm_url="http://proxy:4000", litellm_key_source=key_source)
    gateway = registry.get("litellm")
    factory, seen = _litellm_server(rejection)
    catalogue = build_server_catalogue(
        "crm-api",
        [
            make_catalogue_tool(
                server_name="crm-api",
                name="crm_api-search",
                description="d",
                input_schema={"type": "object"},
                annotations=annotations,
            )
        ],
        "mcp",
    )
    [tool] = build_lazy_tools(
        catalogue,
        connection={**gateway_connection(gateway, "crm-api"), "httpx_client_factory": factory},
        ref_for=lambda entry: gateway.tool_ref("crm-api", entry.call_name),
        gateway_call=gateway_call(gateway, "crm-api", token_source, upstream_headers=provider, user_ctx=object()),
    )
    return tool, seen


def _tool_call(tool) -> dict[str, Any]:
    return {"name": tool.name, "args": {}, "id": "call-1", "type": "tool_call"}


@pytest.mark.asyncio
async def test_litellm_a_proxy_401_on_a_read_only_tool_is_re_run_with_the_fresh_header():
    provider = LiteLLMProvider()
    tool, seen = _litellm_tool(PROXY_401, {"readOnlyHint": True}, provider)
    message = await tool.ainvoke(_tool_call(tool))
    assert "found it" in str(message.content) and message.status != "error"
    assert [h[LITELLM_HEADER] for h in seen] == ["Bearer t-1", "Bearer t-2"]
    assert all("authorization" not in h for h in seen)


@pytest.mark.asyncio
async def test_litellm_a_rejection_that_cannot_be_re_run_raises_need_credentials_through_ainvoke():
    provider = LiteLLMProvider()
    tool, seen = _litellm_tool(PROXY_401, None, provider)
    with pytest.raises(NeedCredentialsError) as exc:
        await tool.ainvoke(_tool_call(tool))
    need = exc.value.need_credentials
    assert (need.server, need.tool, need.reason) == ("crm-api", "search", NeedCredentialsReason.REJECTED)
    assert len(seen) == 1 and provider.refreshes == 0


@pytest.mark.asyncio
async def test_litellm_any_other_tool_error_still_raises_tool_exception_through_ainvoke():
    """Returned as a ToolMessage, the auth middleware's need-credentials detection (which
    catches ToolException) would never see a gateway's refusal."""
    provider = LiteLLMProvider()
    tool, _ = _litellm_tool('{"errorCode": "need-credentials", "authorizeUrl": "https://x/authorize"}', None, provider)
    with pytest.raises(ToolException, match="need-credentials"):
        await tool.ainvoke(_tool_call(tool))
