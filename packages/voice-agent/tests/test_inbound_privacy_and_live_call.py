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
async def test_registration_and_mint_present_the_voice_agents_own_client_credentials_token(monkeypatch):
    """The console's voice gate admits only the voice-agent's own client-credentials token
    (no caller token exists on an inbound call), so both calls send that, never an exchange."""
    from voice_agent import console_client

    oauth = MagicMock()
    oauth.get_token = AsyncMock(return_value="svc-token")
    oauth.exchange_token = AsyncMock()
    http = MagicMock()
    ok = MagicMock(status_code=204)
    minted = MagicMock(status_code=200)
    minted.json.return_value = {"access_token": "gw"}
    http.post = AsyncMock(return_value=ok)
    http.get = AsyncMock(return_value=minted)
    monkeypatch.setattr(console_client, "_oauth_client", oauth)
    monkeypatch.setattr(console_client, "_http_client", http)

    assert await console_client.register_inbound_call(SID, "user-1") is True
    assert await console_client.get_user_mcp_token("user-1", SID) == "gw"

    oauth.get_token.assert_awaited_with(console_client._CLIENT_ID)
    oauth.exchange_token.assert_not_awaited()
    for call in (http.post.await_args, http.get.await_args):
        assert call.kwargs["headers"] == {"Authorization": "Bearer svc-token"}
    assert http.post.await_args.args[0].endswith("/api/v1/voice/calls")
    assert http.get.await_args.kwargs["params"] == {"call_sid": SID}


@pytest.mark.asyncio
async def test_a_tool_less_agent_registers_nothing(monkeypatch):
    register = AsyncMock(return_value=True)
    monkeypatch.setattr(inbound, "register_inbound_call", register)
    monkeypatch.setattr(inbound, "create_voice_session", AsyncMock(return_value=None))
    request = MagicMock()
    request.headers = {}
    await inbound._finalize_and_stream(request, _state([]))
    register.assert_not_awaited()



def test_a_twilio_error_is_logged_by_type_and_code_never_its_message():
    from voice_agent.a2a_agent import _twilio_err

    exc = RuntimeError(f"HTTP 400 error: Unable to create record: Account not authorized to call {PHONE}")
    exc.code = 21215
    assert _twilio_err(exc) == "RuntimeError code=21215"
    assert PHONE not in _twilio_err(exc)


def test_transcripts_are_not_written_to_a_file_by_default():
    import logging as _logging

    from voice_agent import agent  # noqa: F401  (imported for its logging setup)

    handlers = _logging.getLogger("voice_agent.events").handlers
    assert not any(isinstance(h, _logging.FileHandler) for h in handlers)
