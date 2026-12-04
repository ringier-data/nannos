"""An inbound call's gateway token: one audited mint per registered call.

An inbound call has no user token: the voice-agent identifies the caller by caller ID and
asks for a token minted from the user's stored offline token. Each call the voice-agent
registers allows exactly one mint, shortly after its registration, and both steps are
audited. With the Twilio check on, a registration must name a live inbound call from the
user's phone number.
"""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import text

import console_backend.routers.voice_agent_router as router
from console_backend.models.audit import AuditAction
from console_backend.repositories.voice_inbound_call_repository import (
    CallOwnedByAnotherUser,
    VoiceInboundCallRepository,
)
from console_backend.services.scheduler_token_service import OfflineTokenExpiredError
from console_backend.services.twilio_call_check import TwilioCall

SID = "CA0123456789abcdef0123456789abcdef"
ACTOR = SimpleNamespace(sub="service:voice-agent")


def _repo() -> tuple[VoiceInboundCallRepository, AsyncMock]:
    repo = VoiceInboundCallRepository()
    audit = SimpleNamespace(log_action=AsyncMock())
    repo.set_audit_service(audit)
    return repo, audit.log_action


# ── The repository against the database ───────────────────────────────────────


@pytest.mark.asyncio
async def test_a_registered_call_mints_once_for_its_user_and_both_steps_are_audited(pg_session):
    repo, audit = _repo()
    await repo.register(pg_session, ACTOR, SID, "user-a")
    assert not await repo.claim_mint(pg_session, ACTOR, SID, "user-b", window_seconds=60, audience="gw")
    assert await repo.claim_mint(pg_session, ACTOR, SID, "user-a", window_seconds=60, audience="gw")
    assert not await repo.claim_mint(pg_session, ACTOR, SID, "user-a", window_seconds=60, audience="gw")
    actions = [c.kwargs["action"] for c in audit.await_args_list]
    assert actions == [AuditAction.CREATE, AuditAction.ISSUE_TOKEN]
    assert audit.await_args_list[1].kwargs["changes"]["after"] == {"call_sid": SID, "user_id": "user-a", "audience": "gw"}


@pytest.mark.asyncio
async def test_registering_again_is_idempotent_but_another_user_is_refused(pg_session):
    repo, _ = _repo()
    await repo.register(pg_session, ACTOR, SID, "user-a")
    await repo.register(pg_session, ACTOR, SID, "user-a")
    with pytest.raises(CallOwnedByAnotherUser):
        await repo.register(pg_session, ACTOR, SID, "user-b")
    assert await repo.claim_mint(pg_session, ACTOR, SID, "user-a", window_seconds=60, audience="gw")


@pytest.mark.asyncio
async def test_an_unknown_call_or_one_outside_the_window_mints_nothing(pg_session):
    repo, _ = _repo()
    assert not await repo.claim_mint(pg_session, ACTOR, "CAunknown00000000", "user-a", window_seconds=60, audience="gw")
    await repo.register(pg_session, ACTOR, SID, "user-a")
    await pg_session.execute(
        text("UPDATE voice_inbound_calls SET created_at = NOW() - INTERVAL '10 minutes' WHERE call_sid = :sid"),
        {"sid": SID},
    )
    await pg_session.commit()
    assert not await repo.claim_mint(pg_session, ACTOR, SID, "user-a", window_seconds=120, audience="gw")


@pytest.mark.asyncio
async def test_old_registrations_are_pruned_on_the_next_registration(pg_session):
    repo, _ = _repo()
    await repo.register(pg_session, ACTOR, SID, "user-a")
    await pg_session.execute(
        text("UPDATE voice_inbound_calls SET created_at = NOW() - INTERVAL '2 days' WHERE call_sid = :sid"),
        {"sid": SID},
    )
    await pg_session.commit()
    await repo.register(pg_session, ACTOR, "CAother0000000000000", "user-b")
    left = (await pg_session.execute(text("SELECT call_sid FROM voice_inbound_calls"))).scalars().all()
    assert left == ["CAother0000000000000"]


# ── The routes ────────────────────────────────────────────────────────────────


def _db():
    return SimpleNamespace(commit=AsyncMock(), rollback=AsyncMock())


def _request(*, claim: bool = True, consent: bool = True, exchange=None, caller_id: str | None = "user-a"):
    tokens = SimpleNamespace(
        has_consent=AsyncMock(return_value=consent),
        get_exchanged_token=exchange or AsyncMock(return_value="gw-token"),
        mark_expired=AsyncMock(),
    )
    state = SimpleNamespace(
        voice_inbound_call_repository=SimpleNamespace(
            claim_mint=AsyncMock(return_value=claim), register=AsyncMock()
        ),
        scheduler_token_service=tokens,
        user_service=SimpleNamespace(
            get_user_by_phone_number=AsyncMock(
                return_value=SimpleNamespace(id=caller_id) if caller_id else None
            )
        ),
    )
    return SimpleNamespace(app=SimpleNamespace(state=state))


@pytest.mark.asyncio
async def test_no_token_without_a_mintable_call():
    req = _request(claim=False)
    with pytest.raises(HTTPException) as exc:
        await router.get_user_mcp_token("user-a", req, _db(), call_sid=SID, service=ACTOR)
    assert exc.value.status_code == 403
    req.app.state.scheduler_token_service.get_exchanged_token.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_mintable_call_gets_its_token():
    req = _request()
    body = await router.get_user_mcp_token("user-a", req, _db(), call_sid=SID, service=ACTOR)
    assert body == {"access_token": "gw-token"}


@pytest.mark.asyncio
async def test_no_consent_is_a_404_and_uses_no_mint():
    req = _request(consent=False)
    with pytest.raises(HTTPException) as exc:
        await router.get_user_mcp_token("user-a", req, _db(), call_sid=SID, service=ACTOR)
    assert exc.value.status_code == 404
    req.app.state.voice_inbound_call_repository.claim_mint.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_dead_offline_token_is_marked_expired_and_answers_404():
    stored = datetime(2026, 12, 1, tzinfo=timezone.utc)
    req = _request(exchange=AsyncMock(side_effect=OfflineTokenExpiredError("invalid_grant", stored)))
    with pytest.raises(HTTPException) as exc:
        await router.get_user_mcp_token("user-a", req, _db(), call_sid=SID, service=ACTOR)
    assert exc.value.status_code == 404
    req.app.state.scheduler_token_service.mark_expired.assert_awaited_once()


@pytest.mark.asyncio
async def test_registering_a_call_owned_by_another_user_is_a_409():
    req = _request()
    req.app.state.voice_inbound_call_repository.register = AsyncMock(side_effect=CallOwnedByAnotherUser(SID))
    body = router.InboundCallRegistration(call_sid=SID, user_id="user-b")
    with pytest.raises(HTTPException) as exc:
        await router.register_inbound_call(body, req, _db(), ACTOR)
    assert exc.value.status_code == 409


def _with_twilio(monkeypatch, call: TwilioCall | None):
    monkeypatch.setattr(router.config.voice_agent, "inbound_twilio_check", True)
    monkeypatch.setattr(router.twilio_call_check, "fetch_call", AsyncMock(return_value=call))


@pytest.mark.asyncio
async def test_with_the_twilio_check_a_live_inbound_call_from_the_users_number_registers(monkeypatch):
    _with_twilio(monkeypatch, TwilioCall(status="in-progress", direction="inbound", from_number="+41790000001"))
    req = _request(caller_id="user-a")
    await router.register_inbound_call(router.InboundCallRegistration(call_sid=SID, user_id="user-a"), req, _db(), ACTOR)
    req.app.state.voice_inbound_call_repository.register.assert_awaited_once()


@pytest.mark.parametrize(
    ("call", "caller_id"),
    [
        (None, "user-a"),  # unknown SID / Twilio unreachable
        (TwilioCall(status="completed", direction="inbound", from_number="+41790000001"), "user-a"),
        (TwilioCall(status="in-progress", direction="outbound-api", from_number="+41790000001"), "user-a"),
        (TwilioCall(status="in-progress", direction="inbound", from_number="+41790000009"), "user-b"),
    ],
    ids=["not-found", "ended", "outbound", "another-users-number"],
)
@pytest.mark.asyncio
async def test_with_the_twilio_check_anything_else_is_refused(monkeypatch, call, caller_id):
    _with_twilio(monkeypatch, call)
    req = _request(caller_id=caller_id)
    with pytest.raises(HTTPException) as exc:
        await router.register_inbound_call(
            router.InboundCallRegistration(call_sid=SID, user_id="user-a"), req, _db(), ACTOR
        )
    assert exc.value.status_code == 403
    req.app.state.voice_inbound_call_repository.register.assert_not_awaited()


def test_the_call_sid_shape_is_bounded():
    with pytest.raises(ValueError):
        router.InboundCallRegistration(call_sid="CA/../x", user_id="user-a")
