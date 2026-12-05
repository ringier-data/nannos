"""Usage reports reach console-backend with a token meant for it."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ringier_a2a_sdk.cost_tracking.logger import CostLogger


def _http(status: int = 201) -> tuple[MagicMock, AsyncMock]:
    response = MagicMock(status_code=status, text="")
    post = AsyncMock(return_value=response)
    client = MagicMock(post=post)
    cls = MagicMock()
    cls.return_value.__aenter__ = AsyncMock(return_value=client)
    cls.return_value.__aexit__ = AsyncMock(return_value=False)
    return cls, post


@pytest.mark.asyncio
async def test_the_batch_is_sent_with_the_exchanged_token():
    exchanger = AsyncMock(return_value="console-token")
    logger = CostLogger(backend_url="http://console.test", token_exchanger=exchanger)
    cls, post = _http()
    with patch("httpx.AsyncClient", cls):
        await logger._send_batch([({"user_sub": "u"}, "agent-token")])
    exchanger.assert_awaited_once_with("agent-token")
    assert post.await_args.kwargs["headers"]["Authorization"] == "Bearer console-token"


@pytest.mark.asyncio
async def test_a_failed_exchange_drops_the_batch_without_sending():
    logger = CostLogger(backend_url="http://console.test", token_exchanger=AsyncMock(side_effect=RuntimeError("idp")))
    cls, post = _http()
    with patch("httpx.AsyncClient", cls):
        await logger._send_batch([({"user_sub": "u"}, "agent-token")])
    post.assert_not_awaited()


@pytest.mark.asyncio
async def test_without_an_exchanger_the_captured_token_is_sent():
    logger = CostLogger(backend_url="http://console.test")
    cls, post = _http()
    with patch("httpx.AsyncClient", cls):
        await logger._send_batch([({"user_sub": "u"}, "agent-token")])
    assert post.await_args.kwargs["headers"]["Authorization"] == "Bearer agent-token"
