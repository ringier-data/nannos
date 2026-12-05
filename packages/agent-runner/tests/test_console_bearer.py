"""Calls to the console carry a token meant for it, not the one this runner was called with."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytestmark = pytest.mark.real_console_bearer


@pytest.fixture
def agent_runner():
    with patch("agent.core._create_checkpointer", return_value=(MagicMock(name="checkpointer"), None)):
        from agent.core import AgentRunner

        return AgentRunner()


@pytest.mark.asyncio
async def test_the_callers_token_is_exchanged_for_the_console_audience(agent_runner):
    oauth = MagicMock()
    oauth.exchange_token = AsyncMock(return_value="console-token")
    agent_runner._oauth2_client = oauth

    assert await agent_runner._console_bearer("runner-token") == "console-token"
    oauth.exchange_token.assert_awaited_once()
    kwargs = oauth.exchange_token.await_args.kwargs
    assert kwargs["subject_token"] == "runner-token" and kwargs["target_client_id"] == "agent-console"


@pytest.mark.asyncio
async def test_auth_me_is_called_with_the_exchanged_token(agent_runner):
    oauth = MagicMock()
    oauth.exchange_token = AsyncMock(return_value="console-token")
    agent_runner._oauth2_client = oauth

    response = MagicMock()
    response.json.return_value = {"id": "user-1"}
    response.raise_for_status = MagicMock()
    client = MagicMock()
    client.get = AsyncMock(return_value=response)
    cls = MagicMock()
    cls.return_value.__aenter__ = AsyncMock(return_value=client)
    cls.return_value.__aexit__ = AsyncMock(return_value=False)

    with patch("httpx.AsyncClient", cls):
        assert await agent_runner._fetch_user_id_from_backend("runner-token") == "user-1"
    assert client.get.await_args.kwargs["headers"] == {"Authorization": "Bearer console-token"}
