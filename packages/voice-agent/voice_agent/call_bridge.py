"""Shared call-initiation and Future bridge for voice-agent.

This module exists solely to break the circular import between a2a_agent.py
(which needs _CALL_FUTURES and make_outbound_call) and twilio_transport.py
(which imports VoiceAgent from a2a_agent.py).

Contents:
  _CALL_FUTURES        — dict[call_sid, asyncio.Future] resolved when a Twilio
                         Media Stream session ends.  Populated by VoiceAgent
                         before awaiting, resolved by twilio_stream's finally block.
  make_outbound_call() — thin wrapper around the Twilio REST API.
"""

from __future__ import annotations

import asyncio
import logging
import os

from pydantic import BaseModel

from voice_agent.redact import mask_phone

logger = logging.getLogger(__name__)


class OutboundCallRequest(BaseModel):
    """Config for an outbound Twilio call, including agent personality
    and access_token. Access token needs to be forwarded for authentication.

    Stored in ``_PENDING_CALLS[call_sid]`` after the call is initiated so the
    Twilio Media Stream WebSocket handler can pick it up when the call connects.

    All personality fields (system_prompt, voice_name, mcp_tools) are resolved
    from the sub-agent config by ``VoiceAgent._fetch_sub_agent_config()``.
    """

    to: str  # E.164 phone number, e.g. "+41791234567"
    system_prompt: str | None = None
    voice_name: str | None = None
    mcp_tools: list[str] = []
    access_token: str | None = None  # User Bearer token forwarded to MCP gateway
    context_messages: list[str] = []
    # Backend voice_session record ID, so the Twilio handler can mark the
    # session complete when the call ends (the Gemini resume handle is saved
    # during the call via _active_sessions). None when no record was created.
    voice_session_id: str | None = None


# Global registry: call_sid → OutboundCallRequest.
# Populated by VoiceAgent._stream_phone_call() after make_outbound_call() returns,
# consumed (and removed) by the Twilio Media Stream WebSocket on the "start" event.
_PENDING_CALLS: dict[str, OutboundCallRequest] = {}

# Maps call_sid → asyncio.Future that resolves when the Twilio stream ends.
# Set by VoiceAgent._stream_phone_call() before awaiting, resolved by
# twilio_stream's finally block in twilio_transport.py.
_CALL_FUTURES: dict[str, asyncio.Future] = {}

# Maps call_sid → asyncio.Future that resolves when the callee answers
# (i.e. when Twilio sends the "start" Media Stream event).
# Used to split the timeout into a ringing phase and a call-duration phase.
_CALL_ANSWERED: dict[str, asyncio.Future] = {}


def build_effective_prompt(base_prompt: str, context_messages: list[str]) -> str:
    """Merge context_messages into base_prompt as system context."""
    base_prompt += (
        " IMPORTANT: Keep responses short and conversational."
        " Do NOT use markdown, lists, or special characters."
        " Ignore any phone number in the prompt, and start by introducing yourself and the meaning of your call."
    )

    if not context_messages:
        return base_prompt
    context_str = "\n".join(context_messages)
    logger.info("Merged %d context messages into system prompt", len(context_messages))
    return f"{base_prompt}\n\nContext:\n{context_str}"


def make_outbound_call(to_number: str, public_url: str) -> str:
    """Use the Twilio Programmable Voice REST API to dial ``to_number``.

    When the callee answers, Twilio fetches TwiML from POST /twilio/voice on
    this server, which responds with a <Connect><Stream> instruction that
    bridges the call to GeminiLiveAgent.

    Required env vars:
        TWILIO_ACCOUNT_SID  — Twilio account SID (ACxxxxxxxx…)
        TWILIO_AUTH_TOKEN   — Twilio auth token
        TWILIO_PHONE_NUMBER — Twilio "from" number in E.164 format

    Optional env vars:
        TWILIO_REGION       — e.g. ``'ie1'`` for Ireland
        TWILIO_EDGE         — e.g. ``'dublin'`` for Ireland
    """
    from twilio.rest import Client  # noqa: PLC0415 — lazy import

    account_sid = os.environ["TWILIO_ACCOUNT_SID"]
    api_secret = os.environ["TWILIO_API_SECRET"]
    api_key = os.environ["TWILIO_API_KEY"]
    from_number = os.environ["TWILIO_PHONE_NUMBER"]
    twiml_url = f"{public_url.rstrip('/')}/twilio/voice"

    # Region/edge are optional — only pass when explicitly configured
    region = os.getenv("TWILIO_REGION") or None
    edge = os.getenv("TWILIO_EDGE") or None

    kwargs: dict = {}
    if region:
        kwargs["region"] = region
    if edge:
        kwargs["edge"] = edge

    client = Client(api_key, api_secret, account_sid, **kwargs)
    call = client.calls.create(to=to_number, from_=from_number, url=twiml_url)
    if not call.sid:
        logger.error("Failed to initiate call to=%s", mask_phone(to_number))
        raise Exception("Failed to initiate call: Twilio returned no call SID")
    logger.info("Outbound call initiated to=%s call_sid=%s", mask_phone(to_number), call.sid)
    return call.sid


def send_sms(to_number: str, body: str) -> str:
    """Send an SMS via the Twilio Programmable Messaging API.

    Returns the Twilio message SID.
    """
    from twilio.rest import Client  # noqa: PLC0415 — lazy import

    account_sid = os.environ["TWILIO_ACCOUNT_SID"]
    api_secret = os.environ["TWILIO_VERIFY_API_SECRET"]
    api_key = os.environ["TWILIO_VERIFY_API_KEY"]
    from_number = os.environ["TWILIO_PHONE_NUMBER"]
    # SMS is only available in us -> do not set region/edge

    client = Client(api_key, api_secret, account_sid, region="us1", edge="ashburn")
    message = client.messages.create(to=to_number, from_=from_number, body=body)
    if not message.sid:
        logger.error("Failed to send SMS to=%s", mask_phone(to_number))
        raise Exception("Failed to send SMS: Twilio returned no message SID")
    logger.info("SMS sent to=%s message_sid=%s", mask_phone(to_number), message.sid)
    return message.sid
