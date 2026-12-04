"""Inbound calls: no personal data in logs, and the gateway token is tied to the live call.

The caller is identified by caller ID, so the logs must not carry their phone number or
e-mail (ids only), and the user-scoped gateway token is requested only for a call the
voice-agent registered with the console.
"""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from voice_agent import inbound
from voice_agent.console_client import SubAgentInfo, UserInfo
from voice_agent.redact import exc_kind, mask_phone

PHONE = "+41791234567"
EMAIL = "caller@example.com"
SID = "CA0123456789abcdef0123456789abcdef"
USER = UserInfo(id="user-1", sub="sub-1", email=EMAIL, first_name="A", last_name="B", status="active")


def test_mask_phone_keeps_only_the_last_two_digits():
    assert mask_phone(PHONE) == "…67"
    assert mask_phone("") == "…"
    assert mask_phone("12") == "…"


def test_exc_kind_never_carries_the_message():
    response = MagicMock(status_code=404)
    exc = RuntimeError(f"Client error for url https://x/api/v1/voice/users/by-phone/{PHONE}")
    exc.response = response
    assert exc_kind(exc) == "RuntimeError 404"
    assert PHONE not in exc_kind(exc)


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(inbound, "_VALIDATE_SIG", False)
    app = FastAPI()
    app.include_router(inbound.inbound_router)
    return TestClient(app)


def _no_pii(caplog) -> None:
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert EMAIL not in text
    assert PHONE not in text and PHONE.lstrip("+") not in text


def test_a_verified_inbound_call_logs_ids_not_personal_data(client, monkeypatch, caplog):
    monkeypatch.setattr(inbound, "lookup_user_by_phone", AsyncMock(return_value=USER))
    monkeypatch.setattr(
        inbound, "list_sub_agents_for_menu", AsyncMock(return_value=[SubAgentInfo(id=1, name="Sales")])
    )
    monkeypatch.setattr(inbound, "get_latest_resumable_session", AsyncMock(return_value=None))
    caplog.set_level(logging.DEBUG, logger="voice_agent")
    resp = client.post("/twilio/incoming", data={"CallSid": SID, "From": PHONE, "To": "+41440000000"})
    assert resp.status_code == 200
    _no_pii(caplog)
    assert any("user-1" in r.getMessage() for r in caplog.records)
    inbound._INBOUND_PENDING.pop(SID, None)


def test_an_unregistered_number_is_logged_masked(client, monkeypatch, caplog):
    monkeypatch.setattr(inbound, "lookup_user_by_phone", AsyncMock(return_value=None))
    caplog.set_level(logging.DEBUG, logger="voice_agent")
    client.post("/twilio/incoming", data={"CallSid": SID, "From": PHONE, "To": "+41440000000"})
    _no_pii(caplog)
    assert any("…67" in r.getMessage() for r in caplog.records)


def test_a_failed_lookup_logs_the_error_kind_not_the_url(client, monkeypatch, caplog):
    err = RuntimeError(f"Server error for url https://x/api/v1/voice/users/by-phone/{PHONE}")
    monkeypatch.setattr(inbound, "lookup_user_by_phone", AsyncMock(side_effect=err))
    caplog.set_level(logging.DEBUG, logger="voice_agent")
    client.post("/twilio/incoming", data={"CallSid": SID, "From": PHONE, "To": "+41440000000"})
    _no_pii(caplog)


def _state(mcp_tools: list[str]) -> inbound.InboundCallState:
    state = inbound.InboundCallState(call_sid=SID, user=USER, from_number=PHONE, sub_agents=[])
    state.selected_agent = SubAgentInfo(id=1, name="Sales", mcp_tools=mcp_tools)
    return state


@pytest.mark.asyncio
async def test_the_token_is_requested_only_for_a_registered_call(monkeypatch):
    register = AsyncMock(return_value=True)
    token = AsyncMock(return_value="gw")
    monkeypatch.setattr(inbound, "register_inbound_call", register)
    monkeypatch.setattr(inbound, "get_user_mcp_token", token)
    monkeypatch.setattr(inbound, "create_voice_session", AsyncMock(return_value=None))
    request = MagicMock()
    request.headers = {}
    state = _state(["salesforce/whoami"])
    await inbound._finalize_and_stream(request, state)
    register.assert_awaited_once_with(SID, "user-1")
    token.assert_awaited_once_with("user-1", SID)
    assert state.mcp_headers == {"Authorization": "Bearer gw"}


@pytest.mark.asyncio
async def test_a_failed_registration_leaves_the_call_tool_less(monkeypatch):
    token = AsyncMock(return_value="gw")
    monkeypatch.setattr(inbound, "register_inbound_call", AsyncMock(return_value=False))
    monkeypatch.setattr(inbound, "get_user_mcp_token", token)
    monkeypatch.setattr(inbound, "create_voice_session", AsyncMock(return_value=None))
    request = MagicMock()
    request.headers = {}
    state = _state(["salesforce/whoami"])
    await inbound._finalize_and_stream(request, state)
    token.assert_not_awaited()
    assert state.mcp_headers is None


@pytest.mark.asyncio
async def test_a_tool_less_agent_registers_nothing(monkeypatch):
    register = AsyncMock(return_value=True)
    monkeypatch.setattr(inbound, "register_inbound_call", register)
    monkeypatch.setattr(inbound, "create_voice_session", AsyncMock(return_value=None))
    request = MagicMock()
    request.headers = {}
    await inbound._finalize_and_stream(request, _state([]))
    register.assert_not_awaited()


def test_the_end_of_an_inbound_media_stream_ends_the_call_at_the_console():
    """Once the media stream closes, no further gateway token is minted for the call."""
    import json
    from unittest.mock import patch

    from voice_agent import twilio_transport

    async def _quiet_session(_init_config, _session_key):
        if False:  # pragma: no cover - an async generator that yields nothing
            yield None

    state = _state(["salesforce/whoami"])
    state.ready = True
    inbound._INBOUND_PENDING[SID] = state
    end = AsyncMock()
    app = FastAPI()
    app.include_router(twilio_transport.twilio_router)
    with (
        patch.object(twilio_transport, "end_inbound_call", end),
        patch.object(twilio_transport._voice_agent, "_start_audio_session", _quiet_session),
        patch.object(twilio_transport._voice_agent, "_end_session", AsyncMock()),
        patch.object(twilio_transport._voice_agent, "collect_usage_entries", return_value=[]),
        TestClient(app) as client,
    ):
        with client.websocket_connect("/twilio/stream") as ws:
            ws.send_text(json.dumps({"event": "start", "start": {"streamSid": "MZ1", "callSid": SID}}))
            ws.send_text(json.dumps({"event": "stop"}))
    end.assert_awaited_once_with(SID)
