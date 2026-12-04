"""Router for voice-agent service principal endpoints.

Consumed exclusively by the voice-agent service via Keycloak client-credentials.
All endpoints require a Bearer token with azp == VOICE_AGENT_CLIENT_ID.

Endpoints:
  GET  /api/v1/voice/users/by-phone/{phone_number}      — resolve caller to user
  GET  /api/v1/voice/users/{user_id}/sub-agents          — list ≤5 activated sub-agents for menu
  POST /api/v1/voice/calls                               — register an accepted inbound call
  POST /api/v1/voice/calls/{call_sid}/end                — mark an inbound call ended
  GET  /api/v1/voice/users/{user_id}/mcp-token?call_sid= — gateway token, only for a live call
  POST /api/v1/voice/sessions                            — create inbound call session record
  GET  /api/v1/voice/sessions/latest                     — get latest resumable session
  PATCH /api/v1/voice/sessions/{session_id}/handle       — store Gemini resumption handle
  PATCH /api/v1/voice/sessions/{session_id}/complete     — mark session completed
  PATCH /api/v1/voice/sessions/{session_id}/fail         — mark session failed
  POST /api/v1/voice/sessions/{session_id}/usage         — record token usage for the call

Cost tracking: the voice agent bypasses the Model Gateway (it speaks Gemini Live
directly), so the gateway's CustomLogger never sees its spend. Instead the agent POSTs
observed token counts to .../usage, attributed to the sub-agent the call impersonated,
resolved here from the voice session record.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response, status
from pydantic import BaseModel, Field

from ..config import config
from ..db.session import DbSession
from ..dependencies import get_token_claims_from_request, own_client_credentials_client
from ..models.sub_agent import SubAgentListItem, SubAgentListResponse
from ..models.audit import AuditAction, AuditEntityType
from ..models.user import User, UserRole
from ..models.voice_session import (
    VoiceSessionCreate,
    VoiceSessionHandleUpdate,
    VoiceSessionResponse,
    VoiceUsageReport,
)
from ..services.scheduler_token_service import SchedulerTokenService
from ..services.sub_agent_service import SubAgentService
from ..services.usage_service import UsageService
from ..services.voice_call_service import CallOwnedByAnotherUser, VoiceCallService
from ..services.user_service import UserService
from ..services.voice_session_service import VoiceSessionService  # for type hint in _get_voice_session_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/voice", tags=["voice-agent"])


def _get_user_service(request: Request) -> UserService:
    return request.app.state.user_service


def _get_sub_agent_service(request: Request) -> SubAgentService:
    return request.app.state.sub_agent_service


def _get_scheduler_token_service(request: Request) -> SchedulerTokenService:
    return request.app.state.scheduler_token_service


def _get_voice_session_service(request: Request) -> VoiceSessionService:
    return request.app.state.voice_session_service


def _get_usage_service(request: Request) -> UsageService:
    return request.app.state.usage_service


def _get_voice_call_service(request: Request) -> VoiceCallService:
    return request.app.state.voice_call_service


async def require_voice_agent_service(request: Request) -> User:
    """Accept only the voice-agent service principal (azp == VOICE_AGENT_CLIENT_ID).

    Returns a synthetic User for audit purposes — not persisted to the DB.
    """
    # One validation: the claims carry both the caller (azp) and the subject.
    claims = await get_token_claims_from_request(request)
    # Only the voice agent's OWN client-credentials token: a user's token it exchanged (azp is
    # the voice agent for those too) must never become this principal.
    client_id = own_client_credentials_client(claims) if claims else None
    voice_client_id = config.voice_agent.client_id

    if not voice_client_id:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Voice-agent client_id not configured on backend",
        )

    if client_id and client_id == voice_client_id:
        sub = (claims.get("sub") if claims else None) or f"service:{client_id}"
        return User(
            id=f"service:{client_id}",
            sub=sub,
            email=f"{client_id}@service.internal",
            first_name="Voice",
            last_name="Agent",
            is_administrator=False,
            role=UserRole.MEMBER,
        )

    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Forbidden: voice-agent service principal required",
    )


# ── User lookup ───────────────────────────────────────────────────────────────


@router.get("/users/by-phone/{phone_number}", response_model=dict)
async def get_user_by_phone(
    phone_number: str,
    request: Request,
    db: DbSession,
    _: User = Depends(require_voice_agent_service),
) -> dict:
    """Resolve an E.164 phone number to a user record.

    Returns 404 if no user is registered with that number.
    """
    user_service = _get_user_service(request)
    user = await user_service.get_user_by_phone_number(db, phone_number)
    if user is None:
        raise HTTPException(status_code=404, detail="No user registered for that phone number")
    return {
        "id": user.id,
        "sub": user.sub,
        "email": user.email,
        "first_name": user.first_name,
        "last_name": user.last_name,
        "status": user.status,
    }


# ── Sub-agent menu list ───────────────────────────────────────────────────────


@router.get("/users/{user_id}/sub-agents", response_model=SubAgentListResponse)
async def list_sub_agents_for_menu(
    user_id: str,
    request: Request,
    db: DbSession,
    limit: int = Query(default=5, ge=1, le=5),
    _: User = Depends(require_voice_agent_service),
) -> SubAgentListResponse:
    """List up to 5 activated/approved sub-agents for the inbound call DTMF menu.

    Ordered by most-recently-used first (via voice_sessions history), then
    alphabetically for sub-agents never used on a call.
    """
    sub_agent_service = _get_sub_agent_service(request)

    try:
        sub_agents = await sub_agent_service.get_accessible_sub_agents_for_voice_call(
            db,
            user_id,
        )
    except Exception as e:
        logger.error(f"Failed to list sub-agents for user {user_id}: {e}")
        raise HTTPException(status_code=500, detail="Failed to list sub-agents")

    # Order by most-recently-used in voice calls, then alphabetically.
    recent_ids = await _get_voice_session_service(request).get_most_recent_sub_agent_ids(db, user_id, limit=limit)
    recent_order = {sid: i for i, sid in enumerate(recent_ids)}

    def _sort_key(sa):
        idx = recent_order.get(sa.id)
        if idx is not None:
            return (0, idx, sa.name or "")
        return (1, 0, sa.name or "")

    sorted_agents = sorted(sub_agents, key=_sort_key)[:limit]
    items = [SubAgentListItem.from_sub_agent(sa) for sa in sorted_agents]
    return SubAgentListResponse(items=items, total=len(items))


# ── MCP gateway token ─────────────────────────────────────────────────────────


# ── Inbound calls ─────────────────────────────────────────────────────────────

#: A Twilio CallSid is "CA" + 32 hex characters; the pattern only bounds the shape.
_CALL_SID = r"^[A-Za-z0-9]{8,64}$"


class InboundCallRegistration(BaseModel):
    """An inbound call the voice-agent accepted, for the user it identified."""

    call_sid: str = Field(pattern=_CALL_SID)
    user_id: str = Field(min_length=1, max_length=128)


@router.post("/calls", status_code=status.HTTP_204_NO_CONTENT)
async def register_inbound_call(
    body: InboundCallRegistration,
    request: Request,
    db: DbSession,
    _: User = Depends(require_voice_agent_service),
) -> Response:
    """Register an accepted inbound call, so a gateway token can be minted while it is live.

    Idempotent for the same user; a CallSid already registered for another user is a 409.
    """
    try:
        await _get_voice_call_service(request).register(db, body.call_sid, body.user_id)
    except CallOwnedByAnotherUser:
        raise HTTPException(status_code=409, detail="Call already registered")
    logger.info("Inbound call registered: call_sid=%s user=%s", body.call_sid, body.user_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/calls/{call_sid}/end", status_code=status.HTTP_204_NO_CONTENT)
async def end_inbound_call(
    request: Request,
    db: DbSession,
    call_sid: str = Path(pattern=_CALL_SID),
    _: User = Depends(require_voice_agent_service),
) -> Response:
    """Mark an inbound call ended: no further gateway token is minted for it."""
    await _get_voice_call_service(request).end(db, call_sid)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/users/{user_id}/mcp-token", response_model=dict)
async def get_user_mcp_token(
    user_id: str,
    request: Request,
    db: DbSession,
    call_sid: str = Query(pattern=_CALL_SID),
    service: User = Depends(require_voice_agent_service),
) -> dict:
    """Mint a gateway token for the user of a live inbound call, from their stored offline token.

    An inbound call has no user JWT to exchange: the voice-agent resolves the caller to a
    user_id (by phone number) and registers the call (``POST /calls``). The token is minted
    only while that call is registered for this user, active and younger than
    ``VOICE_INBOUND_CALL_MAX_SECONDS``; otherwise 403, without saying which check failed.

    Returns 404 when the user has no stored offline token (no consent yet).
    """
    live = await _get_voice_call_service(request).is_live(
        db, call_sid, user_id, max_seconds=config.voice_agent.inbound_call_max_seconds
    )
    if not live:
        logger.warning("Gateway token refused: no live inbound call %s for user %s", call_sid, user_id)
        raise HTTPException(status_code=403, detail="No live call for this user")
    token_service = _get_scheduler_token_service(request)
    if not await token_service.has_consent(db, user_id):
        raise HTTPException(status_code=404, detail="No offline token stored for user")
    try:
        gatana_token = await token_service.get_exchanged_token(
            db, user_id, audience=config.mcp_gateway.client_id
        )
    except Exception as exc:
        logger.error("Failed to mint MCP gateway token for user %s: %s", user_id, type(exc).__name__)
        raise HTTPException(status_code=502, detail="Failed to obtain MCP gateway token")
    try:
        await request.app.state.audit_service.log_action(
            db,
            service,
            AuditEntityType.VOICE_SESSION,
            call_sid,
            AuditAction.ISSUE_TOKEN,
            {"after": {"user_id": user_id, "call_sid": call_sid, "audience": config.mcp_gateway.client_id}},
        )
        await db.commit()
    except Exception:  # noqa: BLE001 - the audit row must not block a live call
        logger.warning("Audit of the gateway token for call %s failed", call_sid, exc_info=True)
        await db.rollback()
    return {"access_token": gatana_token}


# ── Voice session CRUD ────────────────────────────────────────────────────────


@router.post("/sessions", response_model=VoiceSessionResponse, status_code=201)
async def create_voice_session(
    body: VoiceSessionCreate,
    request: Request,
    db: DbSession,
    actor: User = Depends(require_voice_agent_service),
) -> VoiceSessionResponse:
    """Create a voice session record at the start of an inbound call."""
    try:
        session = await _get_voice_session_service(request).create_session(
            db,
            actor,
            user_id=body.user_id,
            phone_number=body.phone_number,
            sub_agent_id=body.sub_agent_id,
            call_sid=body.call_sid,
            use_session_memory=body.use_session_memory,
        )
    except Exception as exc:
        logger.error("Unexpected error creating voice session for user %s: %s", body.user_id, exc, exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to create voice session")
    if session is None:
        logger.error(
            "Voice session insert returned None for user=%s sub_agent=%s call_sid=%s — "
            "check that migration 073_create_voice_sessions.sql has been applied",
            body.user_id, body.sub_agent_id, body.call_sid,
        )
        raise HTTPException(status_code=500, detail="Failed to create voice session")
    logger.info(
        "Voice session created: id=%s user=%s sub_agent=%s call_sid=%s",
        session.id, session.user_id, session.sub_agent_id, session.call_sid,
    )
    return VoiceSessionResponse(data=session)


@router.get("/sessions/latest", response_model=VoiceSessionResponse | None)
async def get_latest_resumable_session(
    request: Request,
    db: DbSession,
    user_id: str = Query(...),
    sub_agent_id: int | None = Query(default=None),
    _: User = Depends(require_voice_agent_service),
) -> VoiceSessionResponse | None:
    """Return the most recent completed session with a Gemini resumption handle, or null.

    When sub_agent_id is omitted, searches across all of the user's agents.
    """
    session = await _get_voice_session_service(request).get_latest_resumable_session(db, user_id, sub_agent_id)
    if session is None:
        return None
    return VoiceSessionResponse(data=session)


@router.patch("/sessions/{session_id}/handle")
async def update_session_handle(
    session_id: str,
    body: VoiceSessionHandleUpdate,
    request: Request,
    db: DbSession,
    actor: User = Depends(require_voice_agent_service),
) -> dict:
    """Store a Gemini session resumption handle after the call ends."""
    ok = await _get_voice_session_service(request).update_handle(db, actor, session_id, body.gemini_session_handle)
    if not ok:
        logger.warning("update_session_handle: session %s not found or update failed, ignoring", session_id)
    return {"ok": True}


@router.patch("/sessions/{session_id}/complete")
async def complete_voice_session(
    session_id: str,
    request: Request,
    db: DbSession,
    actor: User = Depends(require_voice_agent_service),
) -> dict:
    """Mark a voice session as completed."""
    ok = await _get_voice_session_service(request).complete_session(db, actor, session_id)
    if not ok:
        raise HTTPException(status_code=500, detail="Failed to complete session")
    return {"ok": True}


@router.patch("/sessions/{session_id}/fail")
async def fail_voice_session(
    session_id: str,
    request: Request,
    db: DbSession,
    actor: User = Depends(require_voice_agent_service),
) -> dict:
    """Mark a voice session as failed."""
    ok = await _get_voice_session_service(request).fail_session(db, actor, session_id)
    if not ok:
        raise HTTPException(status_code=500, detail="Failed to fail session")
    return {"ok": True}


# ── Usage reporting ───────────────────────────────────────────────────────────


@router.post("/sessions/{session_id}/usage", status_code=201)
async def report_voice_session_usage(
    session_id: str,
    body: VoiceUsageReport,
    request: Request,
    db: DbSession,
    _: User = Depends(require_voice_agent_service),
) -> dict:
    """Record token usage measured during a voice call.

    The voice agent talks to Gemini Live directly (not through the Model Gateway), so
    its spend never reaches the gateway's CustomLogger. It reports the token counts it
    observed here instead, keyed only on the session id.

    Attribution is resolved server-side from the voice session record — the caller
    supplies no user or sub-agent — so token costs land on the sub-agent the call
    impersonated and the agent cannot mis-attribute spend.
    """
    session = await _get_voice_session_service(request).get_session(db, session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="Voice session not found")

    usage_service = _get_usage_service(request)
    logged_ids: list[int] = []
    try:
        for entry in body.entries:
            logged_ids.append(
                await usage_service.log_usage(
                    db=db,
                    user_id=session.user_id,
                    provider=entry.provider,
                    model_name=entry.model_name,
                    billing_unit_breakdown=entry.billing_unit_breakdown,
                    invoked_at=session.started_at,
                    sub_agent_id=session.sub_agent_id,
                    voice_session_id=session.id,
                )
            )
        await db.commit()
    except Exception as exc:
        logger.exception("Failed to log voice usage for session %s", session_id)
        await db.rollback()
        raise HTTPException(status_code=500, detail="Failed to log voice usage") from exc

    logger.info(
        "Logged voice usage: session=%s user=%s sub_agent=%s entries=%d",
        session.id, session.user_id, session.sub_agent_id, len(logged_ids),
    )
    return {"count": len(logged_ids), "ids": logged_ids, "status": "logged"}
