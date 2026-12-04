"""The voice agent reads a sub-agent from the console with a token meant for the console."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import SecretStr
from ringier_a2a_sdk.models import UserConfig

from voice_agent.a2a_agent import VoiceAgent


@pytest.mark.asyncio
async def test_the_sub_agent_is_fetched_with_the_token_exchanged_for_the_console():
    voice = VoiceAgent()
    voice._oauth2_client = MagicMock()
    voice._oauth2_client.exchange_token = AsyncMock(return_value="console-token")

    response = MagicMock()
    response.json.return_value = {"name": "Assistant", "config_version": {"system_prompt": "Hi"}}
    response.raise_for_status = MagicMock()
    client = MagicMock()
    client.get = AsyncMock(return_value=response)
    cls = MagicMock()
    cls.return_value.__aenter__ = AsyncMock(return_value=client)
    cls.return_value.__aexit__ = AsyncMock(return_value=False)

    user = UserConfig(user_sub="u-1", access_token=SecretStr("voice-token"), name="A", email="a@example.test")
    with patch("httpx.AsyncClient", cls):
        cfg = await voice._fetch_sub_agent_config(7, user)

    voice._oauth2_client.exchange_token.assert_awaited_once_with(
        subject_token="voice-token", target_client_id="agent-console"
    )
    assert client.get.await_args.kwargs["headers"] == {"Authorization": "Bearer console-token"}
    assert cfg["name"] == "Assistant"
