"""initialize_client talks to the configured orchestrator only (H1): a token socket ignores the
client's URL and headers; a console session may name the orchestrator only."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import app as app_module
from console_backend.utils.socket_errors import SocketError

ORCH = "https://orchestrator.example.com"


@pytest.fixture
def remote_orchestrator(monkeypatch):
    from console_backend.utils import orchestrator_url as ou

    monkeypatch.setattr(ou.config.orchestrator, "base_domain", "orchestrator.example.com")
    monkeypatch.setattr(ou.config.orchestrator, "environment", "prod")


def _sio():
    sio = MagicMock()
    sio.emit = AsyncMock()
    state = sio.app_instance.state
    state.socket_session_service.get_session = AsyncMock(
        return_value=SimpleNamespace(http_session_id="http-1", embedded_sub_agent_id=None)
    )
    state.session_service.get_session = AsyncMock(return_value=SimpleNamespace(access_token=None))
    state.socket_session_service.initialize_client = AsyncMock()
    return sio


async def _initialize(sid: str, data: dict, *, token_socket: bool):
    sio = _sio()
    pool = MagicMock()
    pool.get_or_create_a2a_client = AsyncMock(return_value=object())
    pool.get_agent_card = AsyncMock(return_value=None)
    owned = {sid: "http-1"} if token_socket else {}
    handler = app_module.handle_initialize_client
    handler = getattr(handler, "__wrapped__", handler)
    with (
        patch("app.sio", sio),
        patch("app.connection_pool", pool),
        patch.dict(app_module._socket_owned_sessions, owned, clear=True),
        patch("app._embedded_agent_info", AsyncMock(return_value=None)),
    ):
        result = await handler(sid, data)
    return result, pool, sio


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "https://orchestrator.example.com.attacker.tld/",
        "https://orchestrator.example.com@attacker.tld/",
        "http://169.254.169.254/latest/meta-data/",
        None,
    ],
)
async def test_a_token_socket_always_uses_the_configured_orchestrator(remote_orchestrator, url):
    data = {"customHeaders": {"Authorization": "Bearer x", "X-Playground-SubAgentConfig-Hash": "h"}}
    if url:
        data["url"] = url
    result, pool, sio = await _initialize("sid-1", data, token_socket=True)
    assert result["status"] == "success"
    pool.get_or_create_a2a_client.assert_awaited_once_with("sid-1", ORCH)
    stored = sio.app_instance.state.socket_session_service.initialize_client.await_args.kwargs
    assert stored["agent_url"] == ORCH
    # No client header reaches the orchestrator from a token socket; only the server's own.
    assert set(stored["custom_headers"]) == {"X-A2A-Extensions"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "https://orchestrator.example.com.attacker.tld/",
        "https://orchestrator.example.com@attacker.tld/",
        "https://orchestrator.example.com:8443/",
        "http://169.254.169.254/latest/meta-data/",
    ],
)
async def test_a_console_session_may_name_the_orchestrator_only(remote_orchestrator, url):
    result, pool, _ = await _initialize("sid-2", {"url": url}, token_socket=False)
    assert result["status"] == "error" and result["error_code"] == SocketError.INIT_URL_NOT_ALLOWED
    pool.get_or_create_a2a_client.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_console_session_keeps_the_playground_header_and_nothing_else(remote_orchestrator):
    headers = {
        "X-Playground-SubAgentConfig-Hash": "abc123",
        "Authorization": "Bearer stolen",
        "Cookie": "orchestrator_session=x",
        "Host": "attacker.tld",
        "X-Forwarded-For": "1.2.3.4",
        "X-Admin-Mode": "true",
    }
    result, pool, sio = await _initialize("sid-3", {"url": ORCH + "/", "customHeaders": headers}, token_socket=False)
    assert result["status"] == "success"
    stored = sio.app_instance.state.socket_session_service.initialize_client.await_args.kwargs["custom_headers"]
    assert set(stored) == {"X-Playground-SubAgentConfig-Hash", "X-A2A-Extensions"}
    assert stored["X-Playground-SubAgentConfig-Hash"] == "abc123"


@pytest.mark.parametrize(
    "raw",
    [None, "x", [], {"x-playground-subagentconfig-hash": 5}, {"X-Playground-SubAgentConfig-Hash": "a\r\nX: y"}],
)
def test_malformed_headers_are_dropped(raw):
    assert app_module._allowed_custom_headers(raw, token_socket=False) == {}


def test_an_overlong_header_value_is_dropped():
    assert app_module._allowed_custom_headers({"X-Playground-SubAgentConfig-Hash": "a" * 257}, token_socket=False) == {}


@pytest.mark.asyncio
async def test_a_stored_session_url_is_checked_again_when_the_card_is_fetched(remote_orchestrator):
    from console_backend.utils.connection_pool import ConnectionPool

    pool = ConnectionPool.__new__(ConnectionPool)
    with pytest.raises(ValueError, match="not the configured orchestrator"):
        await pool._fetch_agent_card("https://orchestrator.example.com.attacker.tld/", MagicMock())
