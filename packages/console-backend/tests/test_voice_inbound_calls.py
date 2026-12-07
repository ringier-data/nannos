"""An inbound call's gateway token: one audited mint per registered call.

An inbound call has no user token: the voice-agent identifies the caller by caller ID and
asks for a token minted from the user's stored offline token. Each call the voice-agent
registers allows exactly one mint, shortly after its registration. The registration and the
claim of the mint are audited with the writes themselves; the mint's outcome is audited once
known, on every path. With the Twilio check on, a registration must name a live inbound call
from the user's phone number.
"""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import text

import console_backend.routers.voice_agent_router as router
import console_backend.services.voice_inbound_call_service as svc
from console_backend.models.audit import AuditAction
from console_backend.repositories.voice_inbound_call_repository import (
    CallOwnedByAnotherUser,
    VoiceInboundCallRepository,
)
from console_backend.services.scheduler_token_service import OfflineTokenExpiredError
from console_backend.services.twilio_call_check import TwilioCall
from console_backend.services.voice_inbound_call_service import (
    CallNotVerified,
    MintFailed,
    NoMintableCall,
    NoUsableOfflineToken,
    VoiceInboundCallService,
)

SID = "CA0123456789abcdef0123456789abcdef"
ACTOR = SimpleNamespace(sub="service:voice-agent")


def _repo() -> tuple[VoiceInboundCallRepository, AsyncMock]:
    repo = VoiceInboundCallRepository()
    audit = SimpleNamespace(log_action=AsyncMock())
    repo.set_audit_service(audit)
    return repo, audit.log_action


def _actions(audit: AsyncMock) -> list:
    return [c.kwargs["action"] for c in audit.await_args_list]


# ── The repository against the database ───────────────────────────────────────


@pytest.mark.asyncio
async def test_a_registered_call_mints_once_for_its_user_and_the_claim_is_audited_with_it(pg_session):
    repo, audit = _repo()
    await repo.register(pg_session, ACTOR, SID, "user-a")
    assert not await repo.claim_mint(pg_session, ACTOR, SID, "user-b", window_seconds=60)
    assert await repo.claim_mint(pg_session, ACTOR, SID, "user-a", window_seconds=60)
    assert not await repo.claim_mint(pg_session, ACTOR, SID, "user-a", window_seconds=60)
    assert _actions(audit) == [AuditAction.CREATE, AuditAction.UPDATE]
    claim = audit.await_args_list[1].kwargs["changes"]
    assert claim["before"] == {"minted_at": None}
    assert claim["after"]["user_id"] == "user-a" and claim["after"]["minted_at"]


@pytest.mark.asyncio
async def test_the_repository_leaves_the_transaction_to_its_caller(pg_session):
    """No write here commits: an audited write and its audit entry stand or fall together."""
    repo, _ = _repo()
    await pg_session.commit()  # the fixture's search_path, which a rollback would undo
    await repo.register(pg_session, ACTOR, SID, "user-a")
    await pg_session.rollback()
    assert not await repo.claim_mint(pg_session, ACTOR, SID, "user-a", window_seconds=60)


@pytest.mark.asyncio
async def test_registering_again_is_idempotent_but_another_user_is_refused(pg_session):
    repo, _ = _repo()
    await repo.register(pg_session, ACTOR, SID, "user-a")
    await repo.register(pg_session, ACTOR, SID, "user-a")
    with pytest.raises(CallOwnedByAnotherUser):
        await repo.register(pg_session, ACTOR, SID, "user-b")
    assert await repo.claim_mint(pg_session, ACTOR, SID, "user-a", window_seconds=60)


@pytest.mark.asyncio
async def test_an_unknown_call_or_one_outside_the_window_mints_nothing(pg_session):
    repo, _ = _repo()
    assert not await repo.claim_mint(pg_session, ACTOR, "CAunknown00000000", "user-a", window_seconds=60)
    await repo.register(pg_session, ACTOR, SID, "user-a")
    await pg_session.execute(
        text("UPDATE voice_inbound_calls SET created_at = NOW() - INTERVAL '10 minutes' WHERE call_sid = :sid"),
        {"sid": SID},
    )
    assert not await repo.claim_mint(pg_session, ACTOR, SID, "user-a", window_seconds=120)


@pytest.mark.asyncio
async def test_old_registrations_are_pruned_on_the_next_registration(pg_session):
    repo, _ = _repo()
    await repo.register(pg_session, ACTOR, SID, "user-a")
    await pg_session.execute(
        text("UPDATE voice_inbound_calls SET created_at = NOW() - INTERVAL '2 days' WHERE call_sid = :sid"),
        {"sid": SID},
    )
    await repo.register(pg_session, ACTOR, "CAother0000000000000", "user-b")
    left = (await pg_session.execute(text("SELECT call_sid FROM voice_inbound_calls"))).scalars().all()
    assert left == ["CAother0000000000000"]


# ── The service ───────────────────────────────────────────────────────────────


def _db():
    return SimpleNamespace(commit=AsyncMock(), rollback=AsyncMock())


def _tokens(*, consent=True, exchange=None):
    if not isinstance(consent, AsyncMock):
        consent = AsyncMock(return_value=consent)
    return SimpleNamespace(
        has_consent=consent,
        get_exchanged_token=exchange or AsyncMock(return_value="gw-token"),
        mark_expired=AsyncMock(),
    )


def _service(*, repo=None, tokens=None, audit=None, caller_id: str | None = "user-a") -> VoiceInboundCallService:
    service = VoiceInboundCallService()
    service.set_repository(repo or SimpleNamespace(claim_mint=AsyncMock(return_value=True), register=AsyncMock()))
    service.set_token_service(tokens or _tokens())
    service.set_audit_service(SimpleNamespace(log_action=audit or AsyncMock()))
    service.set_user_service(
        SimpleNamespace(
            get_user_by_phone_number=AsyncMock(return_value=SimpleNamespace(id=caller_id) if caller_id else None)
        )
    )
    return service


def _outcomes(service: VoiceInboundCallService) -> list[str]:
    return [
        c.kwargs["changes"]["after"]["outcome"]
        for c in service.audit_service.log_action.await_args_list
        if c.kwargs["action"] == AuditAction.ISSUE_TOKEN
    ]


@pytest.mark.asyncio
async def test_a_mintable_call_gets_its_token_and_the_issue_is_audited_after_the_exchange():
    service, db = _service(), _db()
    assert await service.mint_gateway_token(db, ACTOR, SID, "user-a") == "gw-token"
    assert _outcomes(service) == ["issued"]
    assert db.commit.await_count == 2  # the claim, then the outcome
    db.rollback.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_unmintable_call_is_refused_before_any_consent_check():
    tokens = _tokens(consent=False)
    service = _service(repo=SimpleNamespace(claim_mint=AsyncMock(return_value=False)), tokens=tokens)
    with pytest.raises(NoMintableCall):
        await service.mint_gateway_token(_db(), ACTOR, SID, "user-a")
    tokens.has_consent.assert_not_awaited()
    tokens.get_exchanged_token.assert_not_awaited()
    assert _outcomes(service) == []


@pytest.mark.parametrize(
    ("tokens", "error", "outcome"),
    [
        (lambda: _tokens(consent=False), NoUsableOfflineToken, "no_consent"),
        (
            lambda: _tokens(
                exchange=AsyncMock(
                    side_effect=OfflineTokenExpiredError("invalid_grant", datetime(2026, 12, 1, tzinfo=timezone.utc))
                )
            ),
            NoUsableOfflineToken,
            "offline_token_expired",
        ),
        (lambda: _tokens(exchange=AsyncMock(side_effect=RuntimeError("keycloak down"))), MintFailed, "exchange_failed"),
        # Anything unforeseen still leaves an outcome on the trail.
        (lambda: _tokens(consent=AsyncMock(side_effect=ConnectionError("db gone"))), ConnectionError, "error"),
    ],
    ids=["no-consent", "offline-token-expired", "exchange-failed", "unforeseen"],
)
@pytest.mark.asyncio
async def test_a_claimed_mint_that_gives_no_token_is_audited_with_why(tokens, error, outcome):
    service, db = _service(tokens=tokens()), _db()
    with pytest.raises(error):
        await service.mint_gateway_token(db, ACTOR, SID, "user-a")
    assert _outcomes(service) == [outcome]
    db.rollback.assert_awaited()  # a failed exchange may leave the session mid-failure


@pytest.mark.asyncio
async def test_a_dead_offline_token_is_marked_expired():
    stored = datetime(2026, 12, 1, tzinfo=timezone.utc)
    tokens = _tokens(exchange=AsyncMock(side_effect=OfflineTokenExpiredError("invalid_grant", stored)))
    with pytest.raises(NoUsableOfflineToken):
        await _service(tokens=tokens).mint_gateway_token(_db(), ACTOR, SID, "user-a")
    tokens.mark_expired.assert_awaited_once()
    assert tokens.mark_expired.await_args.args[1:] == ("user-a", stored)


@pytest.mark.asyncio
async def test_no_token_leaves_without_its_issued_entry():
    service = _service(audit=AsyncMock(side_effect=RuntimeError("audit down")))
    with pytest.raises(RuntimeError, match="audit down"):
        await service.mint_gateway_token(_db(), ACTOR, SID, "user-a")


@pytest.mark.asyncio
async def test_a_failure_entry_that_cannot_be_written_does_not_hide_the_failure():
    service = _service(tokens=_tokens(consent=False), audit=AsyncMock(side_effect=RuntimeError("audit down")))
    with pytest.raises(NoUsableOfflineToken):
        await service.mint_gateway_token(_db(), ACTOR, SID, "user-a")


@pytest.mark.asyncio
async def test_a_claim_survives_the_failed_exchange_that_follows_it(pg_session):
    """The claim and its audit entry are committed before the exchange: the rollback the
    failure path does cannot give the call its mint back."""
    repo, audit = _repo()
    service = _service(repo=repo, tokens=_tokens(exchange=AsyncMock(side_effect=RuntimeError("keycloak down"))))
    service.set_audit_service(SimpleNamespace(log_action=audit))
    await service.register_call(pg_session, ACTOR, SID, "user-a")
    with pytest.raises(MintFailed):
        await service.mint_gateway_token(pg_session, ACTOR, SID, "user-a")
    minted_at = (
        await pg_session.execute(text("SELECT minted_at FROM voice_inbound_calls WHERE call_sid = :sid"), {"sid": SID})
    ).scalar_one()
    assert minted_at is not None
    assert _actions(audit) == [AuditAction.CREATE, AuditAction.UPDATE, AuditAction.ISSUE_TOKEN]
    with pytest.raises(NoMintableCall):
        await service.mint_gateway_token(pg_session, ACTOR, SID, "user-a")


@pytest.mark.asyncio
async def test_registering_a_call_owned_by_another_user_rolls_back_and_refuses():
    db = _db()
    service = _service(repo=SimpleNamespace(register=AsyncMock(side_effect=CallOwnedByAnotherUser(SID))))
    with pytest.raises(CallOwnedByAnotherUser):
        await service.register_call(db, ACTOR, SID, "user-b")
    db.rollback.assert_awaited_once()
    db.commit.assert_not_awaited()


def _with_twilio(monkeypatch, call: TwilioCall | None):
    monkeypatch.setattr(svc.config.voice_agent, "inbound_twilio_check", True)
    monkeypatch.setattr(svc.twilio_call_check, "fetch_call", AsyncMock(return_value=call))


@pytest.mark.asyncio
async def test_with_the_twilio_check_a_live_inbound_call_from_the_users_number_registers(monkeypatch):
    _with_twilio(monkeypatch, TwilioCall(status="in-progress", direction="inbound", from_number="+41790000001"))
    service = _service(caller_id="user-a")
    await service.register_call(_db(), ACTOR, SID, "user-a")
    service.repo.register.assert_awaited_once()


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
    service = _service(caller_id=caller_id)
    with pytest.raises(CallNotVerified):
        await service.register_call(_db(), ACTOR, SID, "user-a")
    service.repo.register.assert_not_awaited()


# ── The routes ────────────────────────────────────────────────────────────────


def _request(service=None):
    calls = service or SimpleNamespace(register_call=AsyncMock(), mint_gateway_token=AsyncMock(return_value="gw-token"))
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(voice_inbound_call_service=calls)))


@pytest.mark.parametrize(
    ("error", "status_code"),
    [
        (NoMintableCall(SID), 403),
        (NoUsableOfflineToken("no_consent"), 404),
        (NoUsableOfflineToken("offline_token_expired"), 404),
        (MintFailed(), 502),
    ],
    ids=["no-mintable-call", "no-consent", "expired", "exchange-failed"],
)
@pytest.mark.asyncio
async def test_the_mint_route_answers_each_refusal(error, status_code):
    req = _request()
    req.app.state.voice_inbound_call_service.mint_gateway_token = AsyncMock(side_effect=error)
    with pytest.raises(HTTPException) as exc:
        await router.get_user_mcp_token("user-a", req, _db(), call_sid=SID, service=ACTOR)
    assert exc.value.status_code == status_code


@pytest.mark.asyncio
async def test_the_mint_route_returns_the_token():
    body = await router.get_user_mcp_token("user-a", _request(), _db(), call_sid=SID, service=ACTOR)
    assert body == {"access_token": "gw-token"}


@pytest.mark.parametrize(
    ("error", "status_code"),
    [(CallNotVerified(SID), 403), (CallOwnedByAnotherUser(SID), 409)],
    ids=["not-verified", "owned-by-another-user"],
)
@pytest.mark.asyncio
async def test_the_registration_route_answers_each_refusal(error, status_code):
    req = _request()
    req.app.state.voice_inbound_call_service.register_call = AsyncMock(side_effect=error)
    body = router.InboundCallRegistration(call_sid=SID, user_id="user-a")
    with pytest.raises(HTTPException) as exc:
        await router.register_inbound_call(body, req, _db(), ACTOR)
    assert exc.value.status_code == status_code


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

    calls = app.state.voice_inbound_call_service
    if admitted:
        assert (registered.status_code, minted.status_code) == (204, 200)
        assert minted.json() == {"access_token": "gw-token"}
    else:
        assert (registered.status_code, minted.status_code) == (403, 403)
        calls.register_call.assert_not_awaited()
        calls.mint_gateway_token.assert_not_awaited()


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
