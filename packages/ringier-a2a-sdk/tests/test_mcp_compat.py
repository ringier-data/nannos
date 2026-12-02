"""Lenient parsing of non-object MCP structured output (``ringier_a2a_sdk.utils.mcp_compat``).

Every test talks to a real ``mcp.ClientSession`` over in-memory streams; the fake server
below answers raw JSON-RPC, so it can send what a real server sends — including the
spec-violating array ``structuredContent`` the SDK's own server models refuse to build.

The ``test_upstream_*`` tests are contract pins: they fail loudly when the SDK changes in
a way the shim depends on (or stops needing it).
"""

from __future__ import annotations

import json
import logging
import subprocess
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import anyio
import pydantic
import pytest
from langchain_core.messages import ToolMessage
from langchain_mcp_adapters.tools import convert_mcp_tool_to_langchain_tool
from mcp import ClientSession
from mcp.shared.message import SessionMessage
from mcp.types import (
    LATEST_PROTOCOL_VERSION,
    CallToolResult,
    JSONRPCMessage,
    JSONRPCRequest,
    JSONRPCResponse,
    ListToolsResult,
)

from ringier_a2a_sdk.utils import mcp_compat
from ringier_a2a_sdk.utils.mcp_compat import ensure_mcp_compat, is_mcp_compat_installed

NOTIFICATIONS = [{"id": "1", "reason": "mention"}, {"id": "2", "reason": "review_requested"}]
ARRAY_SCHEMA = {"type": ["null", "array"], "items": {"type": "object"}}
OBJECT_SCHEMA = {
    "type": "object",
    "properties": {"count": {"type": "integer"}},
    "required": ["count"],
}

TOOLS = [
    {"name": "list_notifications", "inputSchema": {"type": "object"}, "outputSchema": ARRAY_SCHEMA},
    {"name": "list_bare", "inputSchema": {"type": "object"}, "outputSchema": ARRAY_SCHEMA},
    {"name": "count_items", "inputSchema": {"type": "object"}, "outputSchema": OBJECT_SCHEMA},
    {"name": "count_items_wrong", "inputSchema": {"type": "object"}, "outputSchema": OBJECT_SCHEMA},
    {"name": "plain", "inputSchema": {"type": "object"}},
]

RESULTS: dict[str, dict[str, Any]] = {
    # The live shape: an array schema, array structured content, the same array as text.
    "list_notifications": {
        "content": [{"type": "text", "text": json.dumps(NOTIFICATIONS)}],
        "structuredContent": NOTIFICATIONS,
    },
    # Array structured content and no text at all.
    "list_bare": {"content": [], "structuredContent": NOTIFICATIONS},
    "count_items": {
        "content": [{"type": "text", "text": '{"count": 3}'}],
        "structuredContent": {"count": 3},
    },
    "count_items_wrong": {
        "content": [{"type": "text", "text": '{"count": "three"}'}],
        "structuredContent": {"count": "three"},
    },
    "plain": {"content": [{"type": "text", "text": "hello"}]},
}


async def _serve(read: Any, write: Any) -> None:
    """Answer raw JSON-RPC the way a remote server would, bypassing the SDK's server models."""
    async for message in read:
        root = message.message.root
        if not isinstance(root, JSONRPCRequest):
            continue  # notifications/initialized
        if root.method == "initialize":
            result: dict[str, Any] = {
                "protocolVersion": LATEST_PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fake", "version": "0"},
            }
        elif root.method == "tools/list":
            result = {"tools": TOOLS}
        elif root.method == "tools/call":
            result = RESULTS[(root.params or {})["name"]]
        else:  # pragma: no cover
            raise AssertionError(f"unexpected method {root.method}")
        response = JSONRPCResponse(jsonrpc="2.0", id=root.id, result=result)
        await write.send(SessionMessage(JSONRPCMessage(response)))


@asynccontextmanager
async def fake_session() -> AsyncIterator[ClientSession]:
    to_server_send, to_server_recv = anyio.create_memory_object_stream[SessionMessage](16)
    to_client_send, to_client_recv = anyio.create_memory_object_stream[SessionMessage | Exception](16)
    async with anyio.create_task_group() as tg:
        tg.start_soon(_serve, to_server_recv, to_client_send)
        async with ClientSession(to_client_recv, to_server_send) as session:
            await session.initialize()
            yield session
        tg.cancel_scope.cancel()


@pytest.fixture(autouse=True)
def _installed():
    assert ensure_mcp_compat() is True
    mcp_compat._logged_tools.clear()
    mcp_compat._logged_content_types.clear()


def _upstream(model: type) -> Any:
    """The SDK's own ``model_validate`` underneath our hook."""
    return model.__dict__["model_validate"].__func__.__wrapped__


def _without_hook(monkeypatch: pytest.MonkeyPatch, model: type) -> None:
    monkeypatch.setattr(model, "model_validate", classmethod(_upstream(model)))


# --------------------------------------------------------------------------- the fix


@pytest.mark.asyncio
async def test_array_structured_content_with_array_schema_succeeds_with_text_content():
    async with fake_session() as session:
        await session.list_tools()
        result = await session.call_tool("list_notifications", {})

    assert result.isError is False
    assert result.structuredContent is None
    assert json.loads(result.content[0].text) == NOTIFICATIONS


@pytest.mark.asyncio
async def test_call_without_prior_list_refreshes_the_schema_cache_and_still_succeeds():
    """A fresh session (the adapters open one per call) lists tools inside call_tool."""
    async with fake_session() as session:
        result = await session.call_tool("list_notifications", {})

    assert result.structuredContent is None
    assert json.loads(result.content[0].text) == NOTIFICATIONS


@pytest.mark.asyncio
async def test_dropped_array_without_text_content_is_kept_as_text():
    async with fake_session() as session:
        result = await session.call_tool("list_bare", {})

    assert len(result.content) == 1
    assert json.loads(result.content[0].text) == NOTIFICATIONS


@pytest.mark.asyncio
async def test_object_structured_content_is_still_validated_and_kept():
    async with fake_session() as session:
        result = await session.call_tool("count_items", {})

    assert result.structuredContent == {"count": 3}


@pytest.mark.asyncio
async def test_object_structured_content_violating_an_object_schema_still_raises():
    async with fake_session() as session:
        with pytest.raises(RuntimeError, match="Invalid structured content returned by tool count_items_wrong"):
            await session.call_tool("count_items_wrong", {})


@pytest.mark.asyncio
async def test_non_object_output_schema_is_cleared_and_object_schemas_kept():
    async with fake_session() as session:
        listed = await session.list_tools()

    schemas = {tool.name: tool.outputSchema for tool in listed.tools}
    assert schemas["list_notifications"] is None
    assert schemas["count_items"] == OBJECT_SCHEMA
    assert schemas["plain"] is None


@pytest.mark.asyncio
async def test_ignored_schema_is_logged_once_per_tool_without_payload(caplog: pytest.LogCaptureFixture):
    caplog.set_level(logging.INFO, logger=mcp_compat.__name__)
    async with fake_session() as session:
        await session.list_tools()
        await session.list_tools()
        await session.call_tool("list_notifications", {})
        await session.call_tool("list_notifications", {})

    schema_lines = [r.getMessage() for r in caplog.records if "outputSchema" in r.getMessage()]
    assert sorted(schema_lines) == sorted(
        [
            (
                "MCP tool 'list_notifications': outputSchema is not a plain \"type\": \"object\" schema (type=['null', 'array']); "
                "ignoring it for result validation"
            ),
            (
                "MCP tool 'list_bare': outputSchema is not a plain \"type\": \"object\" schema (type=['null', 'array']); "
                "ignoring it for result validation"
            ),
        ]
    )
    content_lines = [r.getMessage() for r in caplog.records if "structuredContent" in r.getMessage()]
    assert len(content_lines) == 1
    for record in caplog.records:
        assert "review_requested" not in record.getMessage()
        assert "mention" not in record.getMessage()


def test_install_is_idempotent():
    hook = CallToolResult.__dict__["model_validate"]
    assert ensure_mcp_compat() is True
    assert ensure_mcp_compat() is True
    assert CallToolResult.__dict__["model_validate"] is hook
    assert is_mcp_compat_installed()


def test_importing_the_sdk_installs_the_hooks():
    """In a fresh interpreter, so this module's own install cannot mask a missing one.

    The package import is the single install point every service goes through.
    """
    check = (
        "import ringier_a2a_sdk\n"
        "from ringier_a2a_sdk.utils.mcp_compat import is_mcp_compat_installed\n"
        "raise SystemExit(0 if is_mcp_compat_installed() else 1)\n"
    )
    done = subprocess.run([sys.executable, "-c", check], check=False, capture_output=True, timeout=120)
    assert done.returncode == 0, done.stderr.decode()[-2000:]


def test_hook_does_not_mutate_its_input():
    raw = {"content": [], "structuredContent": [1, 2]}
    CallToolResult.model_validate(raw)
    assert raw == {"content": [], "structuredContent": [1, 2]}

    listed = {"tools": [{"name": "t", "inputSchema": {"type": "object"}, "outputSchema": {"type": "array"}}]}
    ListToolsResult.model_validate(listed)
    assert listed["tools"][0]["outputSchema"] == {"type": "array"}


# ---------------------------------------------------------------- langchain-mcp-adapters


async def _invoke_through_adapter(session: ClientSession, tool_name: str) -> ToolMessage:
    listed = await session.list_tools()
    mcp_tool = next(t for t in listed.tools if t.name == tool_name)
    tool = convert_mcp_tool_to_langchain_tool(session, mcp_tool)
    message = await tool.ainvoke({"type": "tool_call", "id": "call-1", "name": tool.name, "args": {}})
    assert isinstance(message, ToolMessage)
    return message


@pytest.mark.asyncio
async def test_adapter_tool_message_for_the_array_tool_carries_the_text():
    async with fake_session() as session:
        message = await _invoke_through_adapter(session, "list_notifications")

    assert message.status == "success"
    texts = [block["text"] for block in message.content if isinstance(block, dict) and block.get("type") == "text"]
    assert [json.loads(t) for t in texts] == [NOTIFICATIONS]
    assert message.artifact is None


@pytest.mark.asyncio
async def test_adapter_tool_message_for_normal_tools_is_unchanged():
    """Same content as without the shim: text blocks from ``content``; object structured
    content still travels in the artifact."""
    async with fake_session() as session:
        counted = await _invoke_through_adapter(session, "count_items")
        plain = await _invoke_through_adapter(session, "plain")

    assert [b["text"] for b in counted.content if isinstance(b, dict)] == ['{"count": 3}']
    assert counted.artifact == {"structured_content": {"count": 3}}
    assert [b["text"] for b in plain.content if isinstance(b, dict)] == ["hello"]
    assert plain.artifact is None


# ------------------------------------------------------------------ upstream contract pins


def test_upstream_still_rejects_array_structured_content():
    """Failure point 1. If this starts passing validation, the SDK accepts non-object
    structured content itself and ``lenient_call_tool_result`` can go."""
    with pytest.raises(pydantic.ValidationError):
        _upstream(CallToolResult)(CallToolResult, {"content": [], "structuredContent": NOTIFICATIONS})


@pytest.mark.asyncio
async def test_upstream_parses_call_results_through_model_validate(monkeypatch: pytest.MonkeyPatch):
    """Pins that ``send_request`` parses via ``CallToolResult.model_validate``: without our
    hook the array reply fails to parse. If this stops raising, either the SDK became
    lenient or it parses another way and the hook is no longer reached."""
    _without_hook(monkeypatch, CallToolResult)
    async with fake_session() as session:
        with pytest.raises(pydantic.ValidationError):
            await session.call_tool("list_notifications", {})


@pytest.mark.asyncio
async def test_upstream_validates_against_the_schema_cached_from_list_tools(monkeypatch: pytest.MonkeyPatch):
    """Failure point 2. Pins that ``call_tool`` validates against the output schema it
    cached from the parsed ``ListToolsResult``: with only the result hook in place, the
    array schema makes the call raise. If this stops raising, the SDK changed how it
    caches or applies output schemas — re-check ``lenient_list_tools_result``."""
    _without_hook(monkeypatch, ListToolsResult)
    async with fake_session() as session:
        with pytest.raises(RuntimeError, match="has an output schema but did not return structured content"):
            await session.call_tool("list_notifications", {})
