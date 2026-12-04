"""Twilio Media Streams transport for voice-agent.

Adds the following endpoints to the FastAPI app:

  POST /twilio/voice          — TwiML webhook called by Twilio when a call
                                arrives (inbound) or connects (outbound).
                                Returns TwiML that opens a Media Stream.
  WS   /twilio/stream         — Twilio Media Streams WebSocket.
                                Bridges Twilio ↔ GeminiLiveAgent via asyncio Queues.
  POST /twilio/call           — Initiate an outbound call via the Twilio REST API.
                                Body: {"to": "+41791234567"}

Audio codec pipeline:
  Twilio → Gemini : µ-law 8 kHz  → PCM-16 8 kHz  → PCM-16 16 kHz
  Gemini → Twilio : PCM-16 24 kHz → PCM-16 8 kHz  → µ-law 8 kHz

Local testing (no real Twilio account needed):
  1.  Start the server:
        uv run python -m voice_agent.server
  2.  Run the simulation script:
        uv run python scripts/test_twilio_local.py --tone --output logs/response.wav

Inbound Twilio calls:
  1.  Start the server and expose it:
        uv run python -m voice_agent.server
        ngrok http 8001
  2.  In the Twilio console set your phone number's Voice webhook to:
        POST https://<ngrok-host>/twilio/voice
  3.  Call the number — the call is bridged to Gemini Live.

Outbound Twilio calls:
  1.  Set env vars: TWILIO_ACCOUNT_SID, TWILIO_API_KEY, TWILIO_API_SECRET, TWILIO_PHONE_NUMBER, PUBLIC_URL.
  2.  Start the server and expose it:
        uv run python -m voice_agent.server
        ngrok http 8001  # and set PUBLIC_URL=https://<ngrok-host>
  3.  Trigger a call:
        curl -X POST http://localhost:8002/twilio/call -H 'Content-Type: application/json' \\
             -d '{"to": "+41791234567"}'
     Or via the test script:
        uv run python scripts/test_twilio_local.py --call +41791234567
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging

# audioop is stdlib on Python ≤ 3.12; audioop-lts (in dependencies) provides
# the same `audioop` module name on Python 3.13+ where it was removed.
import audioop
from a2a.types import TaskState
from fastapi import APIRouter, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import Response

from voice_agent.a2a_agent import VoiceAgent
from voice_agent.call_bridge import (
    _CALL_ANSWERED,
    _CALL_FUTURES,
    _PENDING_CALLS,
    build_effective_prompt,
)
from voice_agent.console_client import end_inbound_call
from voice_agent.inbound import build_inbound_init_config, pop_inbound_state

logger = logging.getLogger(__name__)

twilio_router = APIRouter(prefix="/twilio", tags=["twilio"])

# Strong references to fire-and-forget tasks — prevents GC before completion.
_background_tasks: set[asyncio.Task] = set()


def _fire_and_forget(coro) -> None:
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


# ── Audio constants ───────────────────────────────────────────────────────────

_TWILIO_RATE = 8_000  # µ-law sample rate Twilio uses
_GEMINI_IN_RATE = 16_000  # PCM rate Gemini expects
_GEMINI_OUT_RATE = 24_000  # PCM rate Gemini produces
_SW = 2  # sample width: 16-bit = 2 bytes

# Global A2A voice agent instance (shared across WebSocket connections)
_voice_agent = VoiceAgent()


# ── TwiML webhook ─────────────────────────────────────────────────────────────


@twilio_router.post("/voice")
async def twilio_voice_webhook(request: Request) -> Response:
    """Return TwiML that connects the call to our Media Streams WebSocket.

    The WebSocket URL is derived from the request Host header so this works
    transparently with ngrok (https → wss) and in production.
    """
    host = request.headers.get("host", "localhost:8002")
    # Detect TLS: check X-Forwarded-Proto (set by ngrok / load balancers) first,
    # then fall back to the request scheme.
    forwarded_proto = request.headers.get("x-forwarded-proto", request.url.scheme)
    scheme = "wss" if forwarded_proto == "https" else "ws"
    stream_url = f"{scheme}://{host}/twilio/stream"
    logger.info(
        "Twilio voice webhook — stream_url=%s (x-forwarded-proto=%s)",
        stream_url,
        forwarded_proto,
    )

    twiml = f'<?xml version="1.0" encoding="UTF-8"?><Response><Connect><Stream url="{stream_url}" /></Connect></Response>'
    return Response(content=twiml, media_type="text/xml")


# ── Media Streams WebSocket ───────────────────────────────────────────────────


@twilio_router.websocket("/stream")
async def twilio_stream(websocket: WebSocket) -> None:
    """Handle Twilio Media Streams via A2A VoiceAgent.

    This WebSocket acts as a transport layer that bridges Twilio and the A2A VoiceAgent.
    All audio processing goes through the A2A layer:
    - Twilio audio → A2A agent → GeminiLiveAgent
    - GeminiLiveAgent → A2A agent → Twilio
    """
    await websocket.accept()
    logger.info("Twilio Media Stream connected")

    # State for this connection
    state: dict = {
        "stream_sid": None,
        "call_sid": None,
        "session_key": None,  # A2A session key
        "ratecv_in_state": None,  # audioop.ratecv carry: 8 kHz → 16 kHz
        "ratecv_out_state": None,  # audioop.ratecv carry: 24 kHz → 8 kHz
    }

    # Task for consuming A2A agent output
    agent_output_task = None

    # Transcript accumulated during the call (list of {role, text} dicts)
    transcript: list[dict] = []

    async def _twilio_to_agent() -> None:
        """Receive Twilio frames and feed audio to A2A agent."""
        try:
            async for text in websocket.iter_text():
                msg = json.loads(text)
                event = msg.get("event")

                if event == "connected":
                    logger.debug("Twilio: protocol handshake received")

                elif event == "start":
                    state["stream_sid"] = (
                        msg.get("streamSid") or msg["start"]["streamSid"]
                    )
                    state["call_sid"] = msg["start"].get("callSid")
                    state["session_key"] = state[
                        "call_sid"
                    ]  # Use call_sid as session key

                    # Check for custom config — outbound first, then inbound.
                    call_config = (
                        _PENDING_CALLS.pop(state["call_sid"], None)
                        if state["call_sid"]
                        else None
                    )
                    inbound_state = (
                        pop_inbound_state(state["call_sid"])
                        if (state["call_sid"] and not call_config)
                        else None
                    )

                    # Initialize A2A session with config
                    if call_config and call_config.system_prompt:
                        logger.info(
                            "Starting outbound A2A voice session (streamSid=%s, callSid=%s)",
                            state["stream_sid"],
                            state["call_sid"],
                        )
                        system_prompt = build_effective_prompt(
                            call_config.system_prompt, call_config.context_messages
                        )
                        # Carry the voice_session_id for the finally-block cleanup
                        # (complete_voice_session). The Gemini handle is persisted
                        # during the call via _active_sessions, set in a2a_agent.
                        state["voice_session_id"] = call_config.voice_session_id
                        init_query = json.dumps(
                            {
                                "system_prompt": system_prompt,
                                "voice_name": call_config.voice_name or "Kore",
                                "mcp_tools": call_config.mcp_tools or [],
                                "access_token": call_config.access_token,
                            }
                        )
                    elif inbound_state and inbound_state.ready:
                        # An inbound call: its end is reported to the console below.
                        state["inbound"] = True
                        logger.info(
                            "Starting inbound A2A voice session (streamSid=%s, callSid=%s, agent=%s)",
                            state["stream_sid"],
                            state["call_sid"],
                            inbound_state.selected_agent.name
                            if inbound_state.selected_agent
                            else "unknown",
                        )
                        init_config = build_inbound_init_config(inbound_state)
                        # Store voice_session_id in WebSocket state (for finally-block cleanup)
                        # AND keep it in init_config so _create_audio_session can use it
                        # to persist the Gemini session handle via update_session_handle.
                        state["voice_session_id"] = init_config.get("voice_session_id")
                        init_query = json.dumps(init_config)
                    else:
                        logger.info(
                            "Starting A2A voice session with default config (streamSid=%s, callSid=%s)",
                            state["stream_sid"],
                            state["call_sid"],
                        )
                        init_query = json.dumps({})  # Use defaults

                    # Signal _stream_phone_call that the callee answered.
                    answered_future = _CALL_ANSWERED.pop(state["call_sid"], None)
                    if answered_future and not answered_future.done():
                        answered_future.set_result(True)

                    # Start A2A agent streaming (non-blocking).
                    nonlocal agent_output_task
                    agent_output_task = asyncio.create_task(
                        _agent_to_twilio(state["session_key"], init_query)
                    )

                elif event == "media":
                    if not state["session_key"]:
                        continue

                    media = msg["media"]
                    if media.get("track", "inbound") != "inbound":
                        continue

                    # Decode and resample audio: µ-law 8kHz → PCM-16 16kHz
                    raw_mulaw = base64.b64decode(media["payload"])
                    pcm_8k = audioop.ulaw2lin(raw_mulaw, _SW)
                    pcm_16k, state["ratecv_in_state"] = audioop.ratecv(
                        pcm_8k,
                        _SW,
                        1,
                        _TWILIO_RATE,
                        _GEMINI_IN_RATE,
                        state["ratecv_in_state"],
                    )

                    # Feed audio to A2A agent
                    await _voice_agent.feed_audio(state["session_key"], pcm_16k)

                elif event == "inject_text":
                    # Test extension: inject text
                    text_input = msg.get("text", "").strip()
                    if text_input and state["session_key"]:
                        logger.info("inject_text: %r", text_input[:120])
                        await _voice_agent.inject_text(state["session_key"], text_input)

                elif event == "stop":
                    logger.info(
                        "Twilio: stream stopped (streamSid=%s)", state["stream_sid"]
                    )
                    break

        except WebSocketDisconnect:
            logger.info("Twilio WebSocket disconnected")
        except Exception:
            if state.get("error"):
                # We closed the stream ourselves after the session failed; reading
                # from a closed socket raising here is expected, not a second fault.
                logger.info("Twilio media stream closed after voice session failure")
            else:
                logger.exception("twilio→agent error")
        finally:
            # Grab the agent handle first, end the session, THEN read usage. _end_session
            # sends audio_stream_end and only afterwards cancels the receive loop, so
            # Gemini's final response and its usage report land during teardown — reading
            # before it silently dropped that last turn. The handle survives the
            # _active_sessions pop; the outer finally reports it (voice_session_id lives
            # there).
            if state["session_key"]:
                agent = _voice_agent.get_session_agent(state["session_key"])
                await _voice_agent._end_session(state["session_key"])
                state["usage_entries"] = _voice_agent.collect_usage_entries(
                    state["session_key"], agent=agent
                )

    async def _agent_to_twilio(session_key: str, init_query: str) -> None:
        """Consume A2A agent output and send to Twilio."""
        try:
            # The call is already connected at this point — start a Gemini Live
            # audio session directly rather than going through _stream_impl
            # (which now requires a phone number and would fail here).
            init_config = (
                json.loads(init_query) if init_query.strip().startswith("{") else {}
            )
            async for response in _voice_agent._start_audio_session(
                init_config, session_key
            ):
                if response.state == TaskState.TASK_STATE_FAILED:
                    logger.error(f"A2A agent failed: {response.content}")
                    # The voice session is gone; keeping the media stream open would
                    # leave the callee listening to silence. Closing it ends the
                    # <Connect>, and with no TwiML verb after it Twilio hangs up.
                    state["error"] = response.content
                    try:
                        await websocket.close()
                    except (WebSocketDisconnect, RuntimeError):
                        pass
                    break

                # Check for audio chunks
                if response.metadata and response.metadata.get("type") == "audio_chunk":
                    if state["stream_sid"] is None:
                        continue

                    # Get audio from metadata
                    audio_b64 = response.metadata.get("audio")
                    if not audio_b64:
                        continue

                    # Decode and resample: PCM-16 24kHz → PCM-16 8kHz → µ-law 8kHz
                    pcm_24k = base64.b64decode(audio_b64)
                    pcm_8k, state["ratecv_out_state"] = audioop.ratecv(
                        pcm_24k,
                        _SW,
                        1,
                        _GEMINI_OUT_RATE,
                        _TWILIO_RATE,
                        state["ratecv_out_state"],
                    )
                    mulaw = audioop.lin2ulaw(pcm_8k, _SW)
                    payload = base64.b64encode(mulaw).decode("ascii")

                    # Send to Twilio
                    try:
                        await websocket.send_text(
                            json.dumps(
                                {
                                    "event": "media",
                                    "streamSid": state["stream_sid"],
                                    "media": {"payload": payload},
                                }
                            )
                        )
                    except (WebSocketDisconnect, RuntimeError):
                        break

                # Handle interruptions
                elif (
                    response.metadata and response.metadata.get("type") == "interrupted"
                ):
                    if state["stream_sid"]:
                        try:
                            await websocket.send_text(
                                json.dumps(
                                    {
                                        "event": "clear",
                                        "streamSid": state["stream_sid"],
                                    }
                                )
                            )
                        except (WebSocketDisconnect, RuntimeError):
                            pass
                    # Reset resampler state
                    state["ratecv_out_state"] = None

                # Accumulate transcript
                elif (
                    response.metadata and response.metadata.get("type") == "transcript"
                ):
                    role = response.metadata.get("role", "assistant")
                    if response.content:
                        if transcript and role == transcript[-1]["role"]:
                            transcript[-1]["text"] += response.content
                        else:
                            transcript.append({"role": role, "text": response.content})
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("agent→twilio error")

    try:
        # Run Twilio input handler
        await _twilio_to_agent()
    finally:
        # Cleanup
        if agent_output_task and not agent_output_task.done():
            agent_output_task.cancel()
            try:
                await agent_output_task
            except asyncio.CancelledError:
                pass

        logger.info("Twilio stream session ended (streamSid=%s)", state["stream_sid"])
        if state.get("inbound") and state["call_sid"]:
            # No further gateway token is minted for this call (the console's maximum call
            # age covers a lost report, and a call that ended before streaming).
            await end_inbound_call(state["call_sid"])

        # Resolve A2A future if VoiceAgent._stream_phone_call is waiting for this call to end
        call_sid = state.get("call_sid") or ""
        _fut = _CALL_FUTURES.pop(call_sid, None)
        if _fut and not _fut.done():
            _fut.set_result(
                {"transcript": transcript, "call_sid": call_sid, "error": state.get("error")}
            )
            logger.info("Resolved A2A future for call_sid=%s", call_sid)

        # Report usage and mark the session complete — concurrently. They are
        # independent: the usage endpoint resolves the session by id regardless of its
        # status, so neither ordering matters. (They used to be sequential because
        # /complete also wrote the call-duration row, which has since been removed.)
        # Both are best-effort and swallow their own errors.
        voice_session_id = state.get("voice_session_id")
        if voice_session_id:
            from voice_agent.console_client import (  # noqa: PLC0415
                complete_voice_session,
                report_voice_usage,
            )

            async def _finish_session(
                session_id: str = voice_session_id,
                entries: list = state.get("usage_entries") or [],
            ) -> None:
                await asyncio.gather(
                    report_voice_usage(session_id, entries),
                    complete_voice_session(session_id),
                )

            _fire_and_forget(_finish_session())
        elif state.get("usage_entries"):
            # No session record (default-config fallback path), so there is nothing to
            # attribute this spend to. Surface it rather than dropping it silently.
            logger.warning(
                "Discarding usage for call_sid=%s — no voice session record to attribute it to",
                call_sid,
            )
