"""Agents reaching their tools through the tool-gateway service (ADR-0018 Amendment 11):
the switch, the exchange scope for its audience, and the conversation id each call carries."""

from __future__ import annotations

import base64
import json
import time
from typing import Any

import pytest
from langchain_core.runnables import RunnableLambda
from ringier_a2a_sdk.tools import GatanaGateway, NannosToolGateway

from agent_common.core.nannos_connections import (
    install_from_env,
    uses_nannos_connections,
)
from agent_common.core.token_provider import UserTokenProvider
from agent_common.core.tool_gateways import (
    correlation_headers,
    default_gateways,
    gateway_call,
)

MIXED = '[{"name": "litellm", "connections_holder": "nannos"}, "gatana"]'


@pytest.fixture
def switched_on(monkeypatch):
    monkeypatch.setenv("AGENT_TOOLS_VIA_TOOL_GATEWAY", "true")
    monkeypatch.setenv("TOOL_GATEWAY_URL", "http://tool-gateway:8080")
    monkeypatch.setenv("TOOL_GATEWAYS", MIXED)
    monkeypatch.setenv("MCP_GATEWAY_URL", "https://gw/mcp")
    monkeypatch.delenv("TOOL_GATEWAY_AUDIENCE", raising=False)
    monkeypatch.delenv("TOOL_GATEWAY_SCOPE", raising=False)


def test_off_by_default(monkeypatch):
    monkeypatch.delenv("AGENT_TOOLS_VIA_TOOL_GATEWAY", raising=False)
    monkeypatch.setenv("TOOL_GATEWAYS", MIXED)
    monkeypatch.setenv("MCP_GATEWAY_URL", "https://gw/mcp")
    monkeypatch.setenv("LITELLM_MCP_URL", "http://litellm")
    monkeypatch.setenv("CONSOLE_BACKEND_URL", "http://console")
    assert [g.name for g in default_gateways()] == ["litellm", "gatana"]
    assert uses_nannos_connections()


def test_on_the_service_is_the_only_gateway_and_no_upstream_provider_is_installed(switched_on, monkeypatch):
    from agent_common.core import tool_gateways

    monkeypatch.setattr(tool_gateways, "_default_upstream_headers", None)
    registry = default_gateways(gatana_url="https://other/mcp", gatana_audience="gatana")
    assert [type(g) for g in registry] == [NannosToolGateway]
    assert not uses_nannos_connections()
    assert install_from_env(console_backend_url="http://console") is None


def _jwt(exp: float, **claims: Any) -> str:
    def seg(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()

    return f"{seg({'alg': 'none'})}.{seg({'exp': exp, **claims})}.sig"


@pytest.mark.asyncio
async def test_the_exchange_for_the_service_asks_for_its_scope_and_no_other_does(switched_on):
    asked: dict[str, list[str]] = {}

    async def exchange(*, subject_token, target_client_id, requested_scopes):
        asked[target_client_id] = list(requested_scopes)
        return _jwt(time.time() + 600, aud=target_client_id)

    provider = UserTokenProvider(_jwt(time.time() + 3600), exchange)
    await provider.get("tool-gateway")
    await provider.get("agent-console")
    assert asked["tool-gateway"] == ["openid", "profile", "offline_access", "nannos-tool-gateway"]
    assert asked["agent-console"] == ["openid", "profile", "offline_access"]


@pytest.mark.asyncio
async def test_a_call_through_the_service_names_the_runs_conversation():
    gateway = NannosToolGateway(url="http://tool-gateway:8080")
    sent: list[dict[str, str]] = []

    async def send(extra):
        sent.append(dict(extra))
        return "ok"

    call = gateway_call(gateway, "crm", None)

    async def in_run(_: Any) -> Any:
        return await call(send, listed_name="crm_list_accounts")

    await RunnableLambda(in_run).ainvoke(None, config={"metadata": {"conversation_id": "ctx-1"}})
    await RunnableLambda(in_run).ainvoke(None, config={"configurable": {"thread_id": "thread-2"}})
    await call(send, listed_name="crm_list_accounts")  # outside a run: no id
    assert sent == [{"X-Nannos-Conversation-Id": "ctx-1"}, {"X-Nannos-Conversation-Id": "thread-2"}, {}]

    # A scheduled sub-agent run: its metadata may lack conversation_id (agent-runner's store
    # metadata) and its thread is a checkpoint id; the run's attribution names the conversation.
    from ringier_a2a_sdk.cost_tracking.attribution import current_conversation_id

    sent.clear()
    reset = current_conversation_id.set("ctx-9")
    try:
        await RunnableLambda(in_run).ainvoke(None, config={"configurable": {"thread_id": "ctx-9::dynamic-g"}})
    finally:
        current_conversation_id.reset(reset)
    assert sent == [{"X-Nannos-Conversation-Id": "ctx-9"}]


@pytest.mark.asyncio
async def test_other_gateways_are_told_nothing():
    gatana = GatanaGateway(url="https://gw/mcp")

    async def in_run(_: Any) -> Any:
        return correlation_headers(gatana)

    assert await RunnableLambda(in_run).ainvoke(None, config={"metadata": {"conversation_id": "ctx-1"}}) == {}
