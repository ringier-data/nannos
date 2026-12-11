"""A tool call the gateway refuses for want of the caller's credentials (ADR-0018).

The voice agent reads the Nannos ``NeedCredentials`` contract, so the Gatana payload,
the LiteLLM proxy's upstream-auth error and the function runtime's markers all end in
the same ``mcp_auth_failed`` event — the SMS path's input — with the same keys as before.
"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from voice_agent.agent import GeminiLiveAgent

GATANA = json.dumps(
    {
        "errorCode": "need-credentials",
        "authorizeUrl": "https://gw.example/oauth/begin",
        "message": "This tool requires secondary authorization.",
    }
)


def _text(value: str) -> SimpleNamespace:
    return SimpleNamespace(type="text", text=value)


async def _call(
    result: SimpleNamespace, tool_name: str = "github_get_me", mcp_tools: list[str] | None = None
) -> tuple[str, list[dict]]:
    """Register one MCP tool on a fresh agent, call it, return (reply, events)."""
    session = MagicMock()
    session.list_tools_mcp = AsyncMock(
        return_value=SimpleNamespace(tools=[SimpleNamespace(name=tool_name, description="d", input_schema={})])
    )
    session.call_tool_mcp = AsyncMock(return_value=result)
    agent = GeminiLiveAgent(tool_map={}, mcp_tool_filter=mcp_tools)
    events: asyncio.Queue[dict] = asyncio.Queue()
    with patch("voice_agent.agent._score_tool_risk", AsyncMock(return_value=0.0)):
        await agent._init_mcp_tools(session, events, MagicMock())
    reply = await agent.tool_map[tool_name]({})
    drained = []
    while not events.empty():
        drained.append(events.get_nowait())
    return reply, drained


@pytest.mark.asyncio
async def test_gatana_refusal_sends_the_authorize_link():
    reply, events = await _call(SimpleNamespace(is_error=True, content=[_text(GATANA)]))
    assert reply.startswith("TOOL_AUTH_REQUIRED")
    assert events == [
        {
            "type": "mcp_auth_failed",
            "message": "This tool requires secondary authorization.",
            "authorize_url": "https://gw.example/oauth/begin",
        }
    ]


@pytest.mark.asyncio
async def test_litellm_refusal_is_recognised_without_a_link():
    # Without mcp_tools naming servers the voice agent cannot tell the server behind a
    # tool name, so no link is built.
    result = SimpleNamespace(is_error=True, content=[_text("Error: upstream authentication required (HTTP 401)")])
    reply, events = await _call(result, "github-get_me")
    assert reply.startswith("TOOL_AUTH_REQUIRED")
    assert events[0]["type"] == "mcp_auth_failed"
    assert events[0]["authorize_url"] == ""


@pytest.mark.asyncio
async def test_function_runtime_marker_is_recognised():
    result = SimpleNamespace(is_error=True, content=[_text(json.dumps({"errorCode": "credentials-rejected"}))])
    reply, events = await _call(result)
    assert reply.startswith("TOOL_AUTH_REQUIRED")
    assert "Reconnect" in events[0]["message"]


@pytest.mark.asyncio
async def test_ordinary_tool_error_is_not_an_auth_failure():
    result = SimpleNamespace(is_error=True, content=[_text("Error: need-credentials is mentioned in prose only")])
    reply, events = await _call(result)
    assert reply.startswith("Tool error:")
    assert events == []


@pytest.mark.asyncio
async def test_litellm_refusal_gets_a_link_when_mcp_tools_name_the_server(monkeypatch):
    monkeypatch.setenv("CONSOLE_FRONTEND_URL", "https://console.example")
    monkeypatch.delenv("NEED_CREDENTIALS_CONNECT_URL_TEMPLATE", raising=False)
    monkeypatch.delenv("TOOL_GATEWAYS", raising=False)
    result = SimpleNamespace(is_error=True, content=[_text("Error: upstream authentication required (HTTP 401)")])
    reply, events = await _call(result, "alloy-riad_getHealth", mcp_tools=["alloy-riad/getHealth"])
    assert reply.startswith("TOOL_AUTH_REQUIRED")
    assert events[0]["authorize_url"] == "https://console.example/api/v1/connections/alloy-riad/authorize"


def test_call_need_credentials_names_the_upstream_tool(monkeypatch):
    from voice_agent.agent import call_need_credentials

    monkeypatch.delenv("TOOL_GATEWAYS", raising=False)
    marker = [_text(json.dumps({"errorCode": "credentials-missing"}))]
    nc = call_need_credentials(marker, "alloy-riad_getHealth", {"alloy-riad", "alloy"})
    assert (nc.server, nc.tool) == ("alloy-riad", "getHealth")
    # A Gatana payload is never completed with the server.
    assert call_need_credentials([_text(GATANA)], "github_get_me", {"github"}).server == ""
