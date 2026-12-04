"""A gateway token for an inbound call is minted only while that call is live.

An inbound call has no user token: the voice-agent identifies the caller by caller ID and
asks for a token minted from the user's stored offline token. The voice-agent's own
credentials must not be enough to mint one for any user at any time, so the mint is tied
to a call it registered, still active and younger than the maximum call age.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import text

import console_backend.routers.voice_agent_router as router
from console_backend.models.audit import AuditAction, AuditEntityType
from console_backend.services.voice_call_service import CallOwnedByAnotherUser, VoiceCallService

SID = "CA0123456789abcdef0123456789abcdef"


# ── VoiceCallService against the database ─────────────────────────────────────


@pytest.mark.asyncio
async def test_a_registered_call_is_live_for_its_user_only(pg_session):
    svc = VoiceCallService()
    await svc.register(pg_session, SID, "user-a")
    assert await svc.is_live(pg_session, SID, "user-a", max_seconds=60)
    assert not await svc.is_live(pg_session, SID, "user-b", max_seconds=60)
    assert not await svc.is_live(pg_session, "CAunknown00000000", "user-a", max_seconds=60)


@pytest.mark.asyncio
async def test_registering_again_is_idempotent_but_another_user_is_refused(pg_session):
    svc = VoiceCallService()
    await svc.register(pg_session, SID, "user-a")
    await svc.register(pg_session, SID, "user-a")
    with pytest.raises(CallOwnedByAnotherUser):
        await svc.register(pg_session, SID, "user-b")
    assert await svc.is_live(pg_session, SID, "user-a", max_seconds=60)


@pytest.mark.asyncio
async def test_an_ended_call_is_no_longer_live(pg_session):
    svc = VoiceCallService()
    await svc.register(pg_session, SID, "user-a")
    await svc.end(pg_session, SID)
    assert not await svc.is_live(pg_session, SID, "user-a", max_seconds=60)
    await svc.end(pg_session, SID)  # idempotent
    await svc.end(pg_session, "CAunknown00000000")  # unknown is ignored


@pytest.mark.asyncio
async def test_a_call_older_than_the_maximum_age_is_no_longer_live(pg_session):
    svc = VoiceCallService()
    await svc.register(pg_session, SID, "user-a")
    await pg_session.execute(
        text("UPDATE voice_inbound_calls SET created_at = NOW() - INTERVAL '3 hours' WHERE call_sid = :sid"),
        {"sid": SID},
    )
    await pg_session.commit()
    assert not await svc.is_live(pg_session, SID, "user-a", max_seconds=7200)


# ── The routes ────────────────────────────────────────────────────────────────


def _db():
    return SimpleNamespace(commit=AsyncMock(), rollback=AsyncMock())


def _request(*, live: bool, consent: bool = True):
    state = SimpleNamespace(
        voice_call_service=SimpleNamespace(
            is_live=AsyncMock(return_value=live), register=AsyncMock(), end=AsyncMock()
        ),
        scheduler_token_service=SimpleNamespace(
            has_consent=AsyncMock(return_value=consent),
            get_exchanged_token=AsyncMock(return_value="gw-token"),
        ),
        audit_service=SimpleNamespace(log_action=AsyncMock()),
    )
    return SimpleNamespace(app=SimpleNamespace(state=state))


_SERVICE = SimpleNamespace(sub="service:voice-agent")


@pytest.mark.asyncio
async def test_no_token_is_minted_without_a_live_call():
    req = _request(live=False)
    with pytest.raises(HTTPException) as exc:
        await router.get_user_mcp_token("user-a", req, _db(), call_sid=SID, service=_SERVICE)
    assert exc.value.status_code == 403
    req.app.state.scheduler_token_service.get_exchanged_token.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_live_call_gets_a_token_and_the_mint_is_audited_without_the_token():
    req = _request(live=True)
    body = await router.get_user_mcp_token("user-a", req, _db(), call_sid=SID, service=_SERVICE)
    assert body == {"access_token": "gw-token"}
    args = req.app.state.audit_service.log_action.await_args.args
    assert args[2] == AuditEntityType.VOICE_SESSION and args[3] == SID and args[4] == AuditAction.ISSUE_TOKEN
    assert "gw-token" not in repr(args)
    assert args[5]["after"]["user_id"] == "user-a" and args[5]["after"]["call_sid"] == SID


@pytest.mark.asyncio
async def test_a_live_call_without_consent_is_still_a_404():
    req = _request(live=True, consent=False)
    with pytest.raises(HTTPException) as exc:
        await router.get_user_mcp_token("user-a", req, _db(), call_sid=SID, service=_SERVICE)
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_registering_a_call_owned_by_another_user_is_a_409():
    req = _request(live=True)
    req.app.state.voice_call_service.register = AsyncMock(side_effect=CallOwnedByAnotherUser(SID))
    body = router.InboundCallRegistration(call_sid=SID, user_id="user-b")
    with pytest.raises(HTTPException) as exc:
        await router.register_inbound_call(body, req, _db(), _SERVICE)
    assert exc.value.status_code == 409


def test_the_call_sid_shape_is_bounded():
    with pytest.raises(ValueError):
        router.InboundCallRegistration(call_sid="CA/../x", user_id="user-a")
