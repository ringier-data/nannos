"""The call's MCP tools over one FastMCP client, against a real MCP server (the SDK's test stub)."""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
from unittest.mock import AsyncMock, patch

from ringier_a2a_sdk.utils.mcp_client import mcp_client

from voice_agent.agent import GeminiLiveAgent

_spec = importlib.util.spec_from_file_location(
    "mcp_stub", Path(__file__).parents[2] / "ringier-a2a-sdk" / "tests" / "mcp_stub.py"
)
mcp_stub = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mcp_stub)


async def test_tools_are_listed_declared_and_called_over_the_calls_one_client():
    events: asyncio.Queue[dict] = asyncio.Queue()
    agent = GeminiLiveAgent(mcp_gateway_url="http://stub/mcp", mcp_tool_filter=["write", "fail"])
    async with mcp_stub.modern_stub() as stub:
        connection = stub.wire.connection(headers={"Authorization": "Bearer caller"})
        with patch("voice_agent.agent._score_tool_risk", AsyncMock(return_value=0.0)):
            async with mcp_client(connection) as session:
                declarations = await agent._init_mcp_tools(session, events, client=None)
                written = await agent.tool_map["write"]({})
                await agent.tool_map["write"]({})
                failed = await agent.tool_map["fail"]({})

    assert {"fail", "write"} <= {d.name for d in declarations}
    assert "ok" in written
    assert "need-credentials" in failed or events.get_nowait()["type"] == "mcp_auth_failed"
    assert stub.wire.methods().count("server/discover") == 1, "one negotiation for the whole call"
    assert {r["authorization"] for r in stub.wire.requests} == {"Bearer caller"}
