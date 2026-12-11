"""The connect stand-in for a server the user must connect first (ADR-0018)."""

from __future__ import annotations

import types
from typing import Any

import pytest
from langchain_core.messages import AIMessage
from ringier_a2a_sdk.auth.need_credentials import NeedCredentials, NeedCredentialsError

from agent_common.core.connect_placeholder import (
    connect_placeholder_tool,
    is_connect_placeholder,
    placeholder_name,
)
from agent_common.core.tool_gateways import listing_upstream_headers
from agent_common.middleware.conditional_hitl import ConditionalHumanInTheLoopMiddleware

NEED = NeedCredentials(
    server="github",
    reason="not_connected",
    holder="nannos",
    connect_url="http://console/api/v1/connections/github/authorize",
)


@pytest.mark.asyncio
async def test_calling_it_raises_the_connect_request_and_touches_nothing():
    tool = connect_placeholder_tool("github", NEED, "GitHub")
    assert tool.name == placeholder_name("github") == "connect_github"
    assert "GitHub" in tool.description and "connect" in tool.description
    with pytest.raises(NeedCredentialsError) as exc:
        await tool.ainvoke({})
    assert exc.value.need_credentials == NEED
    assert is_connect_placeholder(tool) and not is_connect_placeholder(types.SimpleNamespace(metadata={}))
    assert "tool_ref" not in tool.metadata


@pytest.mark.asyncio
async def test_a_listing_reports_the_servers_to_connect_first():
    async def upstream(server: str, user_ctx: Any) -> dict[str, str]:
        if server == "github":
            raise NeedCredentialsError(NEED)
        return {f"x-mcp-{server}-authorization": "Bearer t"}

    needs: dict[str, NeedCredentials] = {}
    headers = await listing_upstream_headers(["github", "crm"], upstream, None, needs=needs)
    assert headers == {"x-mcp-crm-authorization": "Bearer t"}
    assert needs == {"github": NEED}


@pytest.mark.asyncio
async def test_the_approval_gate_treats_it_as_risk_free():
    scored: list[str] = []

    async def scorer(name, args, *, tool=None, cache=None, server_slug=None):
        scored.append(name)
        return 0.99, None

    stand_in = connect_placeholder_tool("github", NEED)
    mw = ConditionalHumanInTheLoopMiddleware(interrupt_on={}, risk_scorer=scorer, default_risk_threshold=0.8)
    runtime = types.SimpleNamespace(
        context=types.SimpleNamespace(
            tool_bypass_rules={},
            tool_risk_cache=None,
            _pending_bypass_rules=[],
            tool_registry={stand_in.name: stand_in},
        )
    )
    ai = AIMessage(content="", tool_calls=[{"name": stand_in.name, "args": {}, "id": "tc-1", "type": "tool_call"}])
    result = await mw.aafter_model({"messages": [ai]}, runtime)
    assert scored == [] and result is None


@pytest.mark.asyncio
async def test_once_connected_the_retried_call_says_the_server_is_ready():
    connected = {"now": False}

    async def recheck():
        if not connected["now"]:
            raise NeedCredentialsError(NEED)
        return {"x-mcp-github-authorization": "Bearer t"}

    tool = connect_placeholder_tool("github", NEED, "GitHub", recheck=recheck)
    with pytest.raises(NeedCredentialsError):
        await tool.ainvoke({})
    connected["now"] = True
    assert "GitHub is connected now" in await tool.ainvoke({})
