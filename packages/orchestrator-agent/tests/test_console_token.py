"""The orchestrator calls console-backend with the user's token exchanged for its audience."""

import base64
import json
import time
from unittest.mock import AsyncMock

import httpx
import pytest

from agent_common.core.console_token import ConsoleTokens
from app.core.registry import RegistryConfig, RegistryService


def _jwt(sub: str, aud: str) -> str:
    def part(obj: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    return f"{part({'alg': 'none'})}.{part({'sub': sub, 'aud': aud, 'exp': int(time.time()) + 300})}.sig"


@pytest.mark.asyncio
async def test_one_exchange_serves_a_users_calls_until_it_nears_expiry():
    console = _jwt("u", "agent-console")
    exchange = AsyncMock(return_value=console)
    tokens = ConsoleTokens(exchange, "agent-console")
    assert await tokens.get("user-token") == console
    assert await tokens.get("user-token") == console
    exchange.assert_awaited_once()
    assert exchange.await_args.kwargs["target_client_id"] == "agent-console"


@pytest.mark.asyncio
async def test_without_an_oauth_client_the_token_goes_as_it_came():
    assert await ConsoleTokens(None, "agent-console").get("user-token") == "user-token"


@pytest.mark.asyncio
async def test_the_entitlement_stamp_is_fetched_with_the_exchanged_token():
    console = _jwt("u", "agent-console")
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["Authorization"])
        return httpx.Response(200, json={"entitlement_version": "e1", "settings_version": "s1"})

    registry = RegistryService(RegistryConfig(console_backend_url="http://console.test"))
    registry._client = httpx.AsyncClient(base_url="http://console.test", transport=httpx.MockTransport(handler))
    registry.set_console_tokens(ConsoleTokens(AsyncMock(return_value=console), "agent-console"))
    await registry.get_user_stamps("orchestrator-audience-token")
    assert seen == [f"Bearer {console}"]


@pytest.mark.asyncio
async def test_a_timed_out_caller_leaves_the_exchange_running_for_the_next():
    """The stamps fetch gives up at its budget; get_user then joins the same exchange."""
    import asyncio

    console = _jwt("u", "agent-console")
    started = asyncio.Event()

    async def slow_exchange(**_kwargs):
        started.set()
        await asyncio.sleep(0.2)
        return console

    exchange = AsyncMock(side_effect=slow_exchange)
    tokens = ConsoleTokens(exchange, "agent-console")
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.05):
            await tokens.get("user-token")
    assert await tokens.get("user-token") == console
    exchange.assert_awaited_once()
