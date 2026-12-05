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
    assert not await repo.claim_mint(pg_session, SID, "user-b", window_seconds=60)
    assert await repo.claim_mint(pg_session, SID, "user-a", window_seconds=60)
    assert not await repo.claim_mint(pg_session, SID, "user-a", window_seconds=60)
    await repo.record_mint(pg_session, ACTOR, SID, "user-a", audience="gw", outcome="issued")
    actions = [c.kwargs["action"] for c in audit.await_args_list]
    assert actions == [AuditAction.CREATE, AuditAction.ISSUE_TOKEN]
    assert audit.await_args_list[1].kwargs["changes"]["after"] == {
        "call_sid": SID,
        "user_id": "user-a",
        "audience": "gw",
        "outcome": "issued",
    }


@pytest.mark.asyncio
async def test_registering_again_is_idempotent_but_another_user_is_refused(pg_session):
    repo, _ = _repo()
    await repo.register(pg_session, ACTOR, SID, "user-a")
    await repo.register(pg_session, ACTOR, SID, "user-a")
    with pytest.raises(CallOwnedByAnotherUser):
        await repo.register(pg_session, ACTOR, SID, "user-b")
    assert await repo.claim_mint(pg_session, SID, "user-a", window_seconds=60)


@pytest.mark.asyncio
async def test_an_unknown_call_or_one_outside_the_window_mints_nothing(pg_session):
    repo, _ = _repo()
    assert not await repo.claim_mint(pg_session, "CAunknown00000000", "user-a", window_seconds=60)
    await repo.register(pg_session, ACTOR, SID, "user-a")
    await pg_session.execute(
        text("UPDATE voice_inbound_calls SET created_at = NOW() - INTERVAL '10 minutes' WHERE call_sid = :sid"),
        {"sid": SID},
    )
    await pg_session.commit()
    assert not await repo.claim_mint(pg_session, SID, "user-a", window_seconds=120)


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
            claim_mint=AsyncMock(return_value=claim), register=AsyncMock(), record_mint=AsyncMock()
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


def _outcome(req) -> str:
    return req.app.state.voice_inbound_call_repository.record_mint.await_args.kwargs["outcome"]


@pytest.mark.asyncio
async def test_a_mintable_call_gets_its_token_and_the_issue_is_audited_after_the_exchange():
    req = _request()
    body = await router.get_user_mcp_token("user-a", req, _db(), call_sid=SID, service=ACTOR)
    assert body == {"access_token": "gw-token"}
    assert _outcome(req) == "issued"


@pytest.mark.asyncio
async def test_an_unregistered_call_is_a_403_whatever_the_consent():
    req = _request(claim=False, consent=False)
    with pytest.raises(HTTPException) as exc:
        await router.get_user_mcp_token("user-a", req, _db(), call_sid=SID, service=ACTOR)
    assert exc.value.status_code == 403
    req.app.state.scheduler_token_service.has_consent.assert_not_awaited()


@pytest.mark.asyncio
async def test_no_consent_is_a_404_recorded_as_not_issued():
    req = _request(consent=False)
    with pytest.raises(HTTPException) as exc:
        await router.get_user_mcp_token("user-a", req, _db(), call_sid=SID, service=ACTOR)
    assert exc.value.status_code == 404
    assert _outcome(req) == "no_consent"


@pytest.mark.asyncio
async def test_a_dead_offline_token_is_marked_expired_and_answers_404():
    stored = datetime(2026, 12, 1, tzinfo=timezone.utc)
    req = _request(exchange=AsyncMock(side_effect=OfflineTokenExpiredError("invalid_grant", stored)))
    with pytest.raises(HTTPException) as exc:
        await router.get_user_mcp_token("user-a", req, _db(), call_sid=SID, service=ACTOR)
    assert exc.value.status_code == 404
    req.app.state.scheduler_token_service.mark_expired.assert_awaited_once()
    assert _outcome(req) == "offline_token_expired"


@pytest.mark.asyncio
async def test_a_failed_exchange_is_a_502_recorded_as_failed_not_issued():
    req = _request(exchange=AsyncMock(side_effect=RuntimeError("keycloak down")))
    with pytest.raises(HTTPException) as exc:
        await router.get_user_mcp_token("user-a", req, _db(), call_sid=SID, service=ACTOR)
    assert exc.value.status_code == 502
    assert _outcome(req) == "exchange_failed"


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


# ── The service gate on the routes (Bearer audience rule, #386) ───────────────


def _voice_cc(aud: str) -> dict:
    """The voice-agent's own client-credentials token (no user session, its service account)."""
    return {"sub": "sa-voice", "azp": "voice-agent", "aud": [aud], "preferred_username": "service-account-voice-agent"}


@pytest.mark.parametrize(
    ("claims", "admitted"),
    [
        (_voice_cc("agent-console"), True),
        # What the voice-agent sends must be addressed to the console ...
        (_voice_cc("voice-agent"), False),
        # ... and be its own: a caller's token it exchanged carries its azp but a user session.
        (
            {"sub": "user-a", "azp": "voice-agent", "aud": ["agent-console"], "sid": "s", "preferred_username": "a"},
            False,
        ),
        # Another service's client-credentials token for the console.
        (
            {
                "sub": "sa-o",
                "azp": "orchestrator",
                "aud": ["agent-console"],
                "preferred_username": "service-account-orchestrator",
            },
            False,
        ),
    ],
    ids=["voice-client-credentials", "not-for-the-console", "exchanged-user-token", "another-service"],
)
@pytest.mark.asyncio
async def test_only_the_voice_agents_own_console_token_registers_and_mints(monkeypatch, claims, admitted):
    """POST /calls and GET /mcp-token go through the real Bearer validation (typ, audience) and
    the voice-agent gate; only the token console_client sends (its client-credentials token
    addressed to the console) reaches the handlers."""
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from console_backend.db.session import get_db_session
    from console_backend.utils import jwt_validators

    monkeypatch.setattr(router.config.oidc, "client_id", "agent-console")
    monkeypatch.setattr(router.config.oidc, "bearer_audience_mode", "enforce")
    monkeypatch.setattr(router.config.voice_agent, "client_id", "voice-agent")
    monkeypatch.setattr(router.config.voice_agent, "inbound_twilio_check", False)
    validator = SimpleNamespace(validate=AsyncMock(return_value=claims))
    monkeypatch.setattr(jwt_validators, "get_jwt_validator", lambda **_: validator)

    app = FastAPI()
    app.include_router(router.router)
    app.state.__dict__.update(vars(_request().app.state))

    async def _no_db():
        yield _db()

    app.dependency_overrides[get_db_session] = _no_db
    headers = {"Authorization": "Bearer t"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        body = {"call_sid": SID, "user_id": "user-a"}
        registered = await client.post("/api/v1/voice/calls", json=body, headers=headers)
        minted = await client.get("/api/v1/voice/users/user-a/mcp-token", params={"call_sid": SID}, headers=headers)

    calls = app.state.voice_inbound_call_repository
    if admitted:
        assert (registered.status_code, minted.status_code) == (204, 200)
        assert minted.json() == {"access_token": "gw-token"}
    else:
        assert (registered.status_code, minted.status_code) == (403, 403)
        calls.register.assert_not_awaited()
        calls.claim_mint.assert_not_awaited()


# ── The Twilio host and key pair ──────────────────────────────────────────────


def test_the_twilio_host_follows_the_region_that_processes_the_calls(monkeypatch):
    from console_backend.services import twilio_call_check as tcc

    monkeypatch.delenv("TWILIO_REGION", raising=False)
    monkeypatch.delenv("TWILIO_EDGE", raising=False)
    assert tcc._api_host() == "api.twilio.com"
    monkeypatch.setenv("TWILIO_REGION", "ie1")
    monkeypatch.setenv("TWILIO_EDGE", "dublin")
    assert tcc._api_host() == "api.dublin.ie1.twilio.com"


def test_the_key_pair_is_chosen_as_a_unit(monkeypatch):
    from console_backend.services import twilio_call_check as tcc

    monkeypatch.setenv("TWILIO_ACCOUNT_SID", "AC1")
    monkeypatch.setenv("TWILIO_API_KEY", "SKvoice")
    monkeypatch.delenv("TWILIO_API_SECRET", raising=False)
    monkeypatch.setenv("TWILIO_VERIFY_API_KEY", "SKverify")
    monkeypatch.setenv("TWILIO_VERIFY_API_SECRET", "verify-secret")
    assert tcc._credentials() == ("AC1", "SKverify", "verify-secret")
    monkeypatch.setenv("TWILIO_API_SECRET", "voice-secret")
    assert tcc._credentials() == ("AC1", "SKvoice", "voice-secret")
