"""The single refresh-and-retry on a rejected Nannos-held token, through the agents' tool path.

A ``LazyMcpTool`` bound to a direct server whose logins Nannos holds, with the gateway
interceptor every agent builds (``gateway_interceptor``), against a mock MCP server that
refuses the first token. Covers ADR-0018 point 4 ("Retry") end to end in agent-common:
the interceptor reads the tool's annotations from the call, refreshes through the
provider, and re-runs once only where that is safe.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from langchain_core.tools import ToolException
from ringier_a2a_sdk.auth.need_credentials import NeedCredentialsError, NeedCredentialsReason
from ringier_a2a_sdk.tools import build_gateways

from agent_common.core.tool_catalogue import build_lazy_tools, build_server_catalogue, make_catalogue_tool
from agent_common.core.tool_gateways import gateway_interceptor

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


def _server(rejection: str):
    """A mock MCP server: ``tools/call`` with ``Bearer t-1`` is refused with ``rejection``."""
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        method = body.get("method")
        if "id" not in body:
            return httpx.Response(202)
        if method == "initialize":
            result: dict[str, Any] = {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "serverInfo": {"name": "fn", "version": "1"},
            }
        elif method == "tools/call":
            token = request.headers.get("authorization", "")
            calls.append(token)
            if token == "Bearer t-1":
                result = {"content": [{"type": "text", "text": rejection}], "isError": True}
            else:
                result = {"content": [{"type": "text", "text": "found it"}]}
        elif method == "tools/list":
            result = {"tools": [{"name": "search", "inputSchema": {"type": "object"}}]}
        else:
            result = {}
        return httpx.Response(
            200,
            json={"jsonrpc": "2.0", "id": body["id"], "result": result},
            headers={"content-type": "application/json"},
        )

    def factory(headers=None, timeout=None, auth=None):
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), headers=headers, timeout=timeout, auth=auth)

    return factory, calls


def _tool(rejection: str, annotations: dict[str, Any] | None, provider: Provider):
    registry = build_gateways(names=NANNOS_FN, direct_servers=DIRECT)
    gateway = registry.get("direct")
    factory, calls = _server(rejection)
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
    [tool] = build_lazy_tools(
        catalogue,
        connection={"transport": "streamable_http", "url": "http://fn/mcp", "httpx_client_factory": factory},
        tool_interceptors=[
            gateway_interceptor(gateway, "fn", _no_identity, upstream_headers=provider, user_ctx=object())
        ],
        ref_for=lambda entry: gateway.tool_ref("fn", entry.call_name),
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
