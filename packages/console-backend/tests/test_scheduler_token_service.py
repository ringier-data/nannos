"""SchedulerTokenService: the whole-response exchange the token broker needs (its clients
cache by ``expires_in``), without changing what the scheduler's string API returns, and
the bulk "who has a vaulted token" lookup group defaults use."""

import asyncio
import logging
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs

import httpx
import pytest
import respx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from console_backend.services import scheduler_token_service as token_module
from console_backend.services.scheduler_token_service import (
    NoOfflineTokenError,
    OfflineTokenExpiredError,
    SchedulerTokenService,
)

ISSUER = "https://login.test/realms/nannos"
TOKEN_URL = ISSUER + "/protocol/openid-connect/token"


@pytest.fixture
def service() -> SchedulerTokenService:
    return SchedulerTokenService(oidc_issuer=ISSUER, oidc_client_id="agent-console", oidc_client_secret="secret")


@pytest.mark.asyncio
async def test_exchange_returns_the_whole_response_and_the_string_api_is_unchanged(service):
    body = {"access_token": "aud-token", "expires_in": 300, "token_type": "Bearer"}
    with respx.mock(assert_all_called=True) as router:
        route = router.post(TOKEN_URL).mock(return_value=httpx.Response(200, json=body))

        assert await service.exchange_token_response("subject", audience="orchestrator") == body
        assert await service.exchange_token("subject", audience="orchestrator") == "aud-token"

    form = parse_qs(route.calls[0].request.content.decode())
    assert form["grant_type"] == ["urn:ietf:params:oauth:grant-type:token-exchange"]
    assert form["subject_token"] == ["subject"]
    assert form["audience"] == ["orchestrator"]
    assert form["client_id"] == ["agent-console"]


@pytest.mark.asyncio
async def test_several_audiences_go_as_repeated_audience_parameters(service):
    """Standard token exchange takes ``audience`` more than once; the token carries each."""
    body = {"access_token": "two-aud-token", "expires_in": 300, "token_type": "Bearer"}
    with respx.mock(assert_all_called=True) as router:
        route = router.post(TOKEN_URL).mock(return_value=httpx.Response(200, json=body))
        assert await service.exchange_token_response("subject", audience=["cockpit-embed", "agent-console"]) == body

    form = parse_qs(route.calls[0].request.content.decode())
    assert form["audience"] == ["cockpit-embed", "agent-console"]
    assert form["subject_token"] == ["subject"]
    assert "scope" not in form  # only when asked for


@pytest.mark.asyncio
async def test_a_requested_scope_goes_with_the_exchange(service):
    body = {"access_token": "host-token", "expires_in": 300, "token_type": "Bearer"}
    with respx.mock(assert_all_called=True) as router:
        route = router.post(TOKEN_URL).mock(return_value=httpx.Response(200, json=body))
        await service.exchange_token_response(
            "subject", audience=["cockpit-embed", "agent-console"], scope="nannos-embed-host"
        )

    form = parse_qs(route.calls[0].request.content.decode())
    assert form["scope"] == ["nannos-embed-host"]
    assert form["audience"] == ["cockpit-embed", "agent-console"]


@pytest.mark.asyncio
async def test_exchange_errors_still_raise(service):
    with respx.mock() as router:
        router.post(TOKEN_URL).mock(return_value=httpx.Response(403, json={"error": "access_denied"}))
        with pytest.raises(httpx.HTTPStatusError):
            await service.exchange_token_response("subject", audience="cockpit-embed")


@pytest.mark.asyncio
async def test_get_exchanged_token_response_refreshes_the_vaulted_token_then_exchanges(service, monkeypatch):
    refresh = AsyncMock(return_value="fresh-access-token")
    exchange = AsyncMock(return_value={"access_token": "aud-token", "expires_in": 60})
    monkeypatch.setattr(service, "_refresh_access_token", refresh)
    monkeypatch.setattr(service, "exchange_token_response", exchange)
    db = MagicMock()

    assert await service.get_exchanged_token_response(db, "u1", "orchestrator") == {
        "access_token": "aud-token",
        "expires_in": 60,
    }
    assert await service.get_exchanged_token(db, "u1", "orchestrator") == "aud-token"
    refresh.assert_awaited_with(db, "u1")
    exchange.assert_awaited_with("fresh-access-token", audience="orchestrator", scope=None)


async def _insert_user(pg_session, user_id: str) -> None:
    await pg_session.execute(
        text(
            "INSERT INTO users (id, sub, email, first_name, last_name, is_administrator, role, status) "
            "VALUES (:id, :id, :email, 'T', 'U', false, 'member', 'active')"
        ),
        {"id": user_id, "email": f"{user_id}@example.com"},
    )


@pytest.mark.asyncio
async def test_users_with_consent_is_one_lookup_for_a_list(service, pg_session):
    for uid in ("ready", "not-ready"):
        await _insert_user(pg_session, uid)
    await pg_session.execute(
        text("INSERT INTO user_offline_tokens (user_id, encrypted_token) VALUES ('ready', :blob)"),
        {"blob": b"\x00\x01"},
    )
    await pg_session.commit()

    assert await service.users_with_consent(pg_session, ["ready", "not-ready", "unknown"]) == {"ready"}
    assert await service.users_with_consent(pg_session, []) == set()


async def _vault(pg_session, user_id: str, *, expired: bool = False) -> None:
    await _insert_user(pg_session, user_id)
    await pg_session.execute(
        text(
            "INSERT INTO user_offline_tokens (user_id, encrypted_token, expired_at) "
            "VALUES (:id, :blob, CASE WHEN :expired THEN NOW() END)"
        ),
        {"id": user_id, "blob": b"\x00\x01", "expired": expired},
    )
    await pg_session.commit()


async def _stored_at(pg_session, user_id: str):
    return (
        await pg_session.execute(text("SELECT updated_at FROM user_offline_tokens WHERE user_id = :u"), {"u": user_id})
    ).scalar_one()


class _Kms:
    """A KMS client whose data key is fixed, so the real AES-GCM envelope round-trips.

    *on_data_key* runs on every GenerateDataKey: a test hooks it to observe what is held open
    at that moment, or to stall.
    """

    def __init__(self) -> None:
        self.data_keys = 0
        self.on_data_key = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def generate_data_key(self, **_):
        self.data_keys += 1
        if self.on_data_key is not None:
            await self.on_data_key()
        return {"Plaintext": b"k" * 32, "CiphertextBlob": b"wrapped-dek"}

    async def decrypt(self, **_):
        return {"Plaintext": b"k" * 32}


@pytest.fixture
def kms(monkeypatch) -> _Kms:
    kms = _Kms()
    monkeypatch.setattr(token_module, "_get_kms_client", lambda config=None: kms)
    return kms


class _SessionLedger:
    """Stands in for the session factory: hands out fresh sessions on the test's database and
    counts how many are open, so a test can see none is held across a KMS call. *on_open*, if
    set, runs once while the first session is open."""

    def __init__(self, pg_session) -> None:
        self.engine = pg_session.bind
        self.open = 0
        self.on_open = None

    def __call__(self):
        @asynccontextmanager
        async def session():
            self.open += 1
            try:
                async with AsyncSession(self.engine, expire_on_commit=False) as own:
                    if self.on_open is not None:
                        hook, self.on_open = self.on_open, None
                        await hook()
                    yield own
            finally:
                self.open -= 1

        return session()


@pytest.fixture
def own_sessions(pg_session, monkeypatch) -> _SessionLedger:
    ledger = _SessionLedger(pg_session)
    monkeypatch.setattr(token_module, "get_async_session_factory", lambda: ledger)
    return ledger


class TestADeadTokenCountsAsAbsent:
    """A token Keycloak refused used to stay in the vault reading as "has consent", so the
    console called its owner ready while every run under it failed."""

    @pytest.mark.asyncio
    async def test_an_expired_token_is_no_consent(self, service, pg_session):
        await _vault(pg_session, "live")
        await _vault(pg_session, "dead", expired=True)

        assert await service.users_with_consent(pg_session, ["live", "dead"]) == {"live"}
        assert await service.has_consent(pg_session, "live")
        assert not await service.has_consent(pg_session, "dead")

    @pytest.mark.asyncio
    async def test_mark_expired_takes_consent_away_and_a_new_token_gives_it_back(self, service, pg_session, kms):
        await _vault(pg_session, "u1")

        await service.mark_expired(pg_session, "u1", await _stored_at(pg_session, "u1"))
        assert not await service.has_consent(pg_session, "u1")

        await service.store_offline_token(pg_session, "u1", "fresh-refresh-token")

        assert await service.has_consent(pg_session, "u1")

    @pytest.mark.asyncio
    async def test_a_token_stored_after_the_refusal_is_not_marked(self, service, pg_session, kms):
        """The user signs in between the refused refresh and the mark: the fresh token
        must stay live, or they would have to sign in a second time."""
        await _vault(pg_session, "u1")
        refused = await _stored_at(pg_session, "u1")
        await service.store_offline_token(pg_session, "u1", "fresh-refresh-token")

        await service.mark_expired(pg_session, "u1", refused)

        assert await service.has_consent(pg_session, "u1")


class TestRefreshTellsADeadTokenFromAnOutage:
    @pytest.fixture
    def vaulted(self, service, pg_session, monkeypatch):
        monkeypatch.setattr(service, "_decrypt_blob", AsyncMock(return_value="refresh-token"))
        return _vault(pg_session, "u1")

    @pytest.mark.asyncio
    async def test_invalid_grant_is_an_expired_token(self, service, pg_session, vaulted):
        await vaulted
        with respx.mock() as router:
            router.post(TOKEN_URL).mock(
                return_value=httpx.Response(
                    400, json={"error": "invalid_grant", "error_description": "Offline session not active"}
                )
            )
            with pytest.raises(OfflineTokenExpiredError) as exc_info:
                await service.get_access_token(pg_session, "u1")
        # Names the refused token, so mark_expired cannot hit a fresher one.
        assert exc_info.value.stored_at == await _stored_at(pg_session, "u1")

    @pytest.mark.asyncio
    async def test_any_other_keycloak_error_says_nothing_about_the_token(self, service, pg_session, vaulted):
        await vaulted
        with respx.mock() as router:
            router.post(TOKEN_URL).mock(return_value=httpx.Response(503, text="unavailable"))
            with pytest.raises(httpx.HTTPStatusError):
                await service.get_access_token(pg_session, "u1")

    @pytest.mark.asyncio
    async def test_a_token_already_marked_is_not_refreshed_again(self, service, pg_session, vaulted):
        await vaulted
        await service.mark_expired(pg_session, "u1", await _stored_at(pg_session, "u1"))
        with respx.mock(assert_all_called=False) as router:
            route = router.post(TOKEN_URL).mock(return_value=httpx.Response(200, json={"access_token": "x"}))
            with pytest.raises(OfflineTokenExpiredError):
                await service.get_access_token(pg_session, "u1")
        assert not route.called

    @pytest.mark.asyncio
    async def test_no_token_at_all_is_still_the_plain_error(self, service, pg_session):
        with pytest.raises(NoOfflineTokenError) as exc_info:
            await service.get_access_token(pg_session, "nobody")
        assert not isinstance(exc_info.value, OfflineTokenExpiredError)


class _RealVault:
    """A vaulted token encrypted for real (behind the fake KMS) and aged as a test needs."""

    OLD = "vaulted-refresh-token"
    ROTATED = "rotated-refresh-token"

    async def _vault_real(self, service, pg_session, user_id: str, *, age_hours: float) -> None:
        await _insert_user(pg_session, user_id)
        await pg_session.commit()
        await service.store_offline_token(pg_session, user_id, self.OLD)
        await pg_session.execute(
            text("UPDATE user_offline_tokens SET updated_at = NOW() - make_interval(secs => :secs) WHERE user_id = :u"),
            {"u": user_id, "secs": age_hours * 3600},
        )
        await pg_session.commit()

    async def _set_status(self, pg_session, user_id: str, status: str, *, deleted: bool = False) -> None:
        await pg_session.execute(
            text(
                "UPDATE users SET status = CAST(:status AS user_status), "
                "deleted_at = CASE WHEN :deleted THEN NOW() END WHERE id = :u"
            ),
            {"u": user_id, "status": status, "deleted": deleted},
        )
        await pg_session.commit()

    async def _vaulted_token(self, service, pg_session, user_id: str) -> str:
        blob = (
            await pg_session.execute(
                text("SELECT encrypted_token FROM user_offline_tokens WHERE user_id = :u"), {"u": user_id}
            )
        ).scalar_one()
        return await service._decrypt_blob(bytes(blob))

    def _keycloak(self, router, refresh_token: str | None, refresh_expires_in: int | None = None):
        body = {"access_token": "fresh-access-token", "expires_in": 300}
        if refresh_token is not None:
            body["refresh_token"] = refresh_token
        if refresh_expires_in is not None:
            body["refresh_expires_in"] = refresh_expires_in
        return router.post(TOKEN_URL).mock(return_value=httpx.Response(200, json=body))


class TestRefreshStoresTheRotatedToken(_RealVault):
    """Keycloak 26.8 gives an offline refresh token a fixed expiry at the offline session
    idle timeout, and every refresh returns a rotated one with a new expiry. A vault that
    kept only the sign-in token would lose the user once that sign-in was older than the
    idle timeout, however often their jobs ran."""

    @pytest.mark.asyncio
    async def test_a_rotated_token_replaces_a_day_old_one(self, service, pg_session, kms):
        await self._vault_real(service, pg_session, "u1", age_hours=25)
        before = await _stored_at(pg_session, "u1")

        with respx.mock() as router:
            route = self._keycloak(router, self.ROTATED)
            assert await service.mint_user_access_token(pg_session, "u1") == "fresh-access-token"

        assert parse_qs(route.calls[0].request.content.decode())["refresh_token"] == [self.OLD]
        assert await self._vaulted_token(service, pg_session, "u1") == self.ROTATED
        assert await _stored_at(pg_session, "u1") > before
        assert await service.has_consent(pg_session, "u1")

    @pytest.mark.asyncio
    async def test_the_same_token_back_is_not_stored_again(self, service, pg_session, kms):
        await self._vault_real(service, pg_session, "u1", age_hours=25)
        before = await _stored_at(pg_session, "u1")
        kms.data_keys = 0

        with respx.mock() as router:
            self._keycloak(router, self.OLD)
            assert await service.mint_user_access_token(pg_session, "u1") == "fresh-access-token"

        assert await _stored_at(pg_session, "u1") == before
        assert kms.data_keys == 0

    @pytest.mark.asyncio
    async def test_no_refresh_token_in_the_reply_leaves_the_vault_alone(self, service, pg_session, kms):
        await self._vault_real(service, pg_session, "u1", age_hours=25)
        before = await _stored_at(pg_session, "u1")

        with respx.mock() as router:
            self._keycloak(router, None)
            assert await service.mint_user_access_token(pg_session, "u1") == "fresh-access-token"

        assert await _stored_at(pg_session, "u1") == before
        assert await self._vaulted_token(service, pg_session, "u1") == self.OLD

    @pytest.mark.asyncio
    async def test_a_token_stored_within_the_gate_is_not_rewritten(self, service, pg_session, kms):
        """Every store costs a KMS data key and a row write; a frequent minter must not pay
        them on every refresh."""
        await self._vault_real(service, pg_session, "u1", age_hours=19)
        before = await _stored_at(pg_session, "u1")
        kms.data_keys = 0

        with respx.mock() as router:
            self._keycloak(router, self.ROTATED)
            assert await service.mint_user_access_token(pg_session, "u1") == "fresh-access-token"

        assert await _stored_at(pg_session, "u1") == before
        assert await self._vaulted_token(service, pg_session, "u1") == self.OLD
        assert kms.data_keys == 0

    @pytest.mark.asyncio
    async def test_a_sign_in_during_the_refresh_is_not_overwritten(self, service, pg_session, kms, monkeypatch):
        """The user signs in while the refresh is in flight: their new token belongs to a
        newer session than the rotation, so it must stay."""
        await self._vault_real(service, pg_session, "u1", age_hours=25)
        decrypt = service._decrypt_blob

        async def decrypt_then_sign_in(blob: bytes) -> str:
            token = await decrypt(blob)
            await service.store_offline_token(pg_session, "u1", "signed-in-token")
            return token

        with monkeypatch.context() as patched, respx.mock() as router:
            patched.setattr(service, "_decrypt_blob", decrypt_then_sign_in)
            self._keycloak(router, self.ROTATED)
            assert await service.mint_user_access_token(pg_session, "u1") == "fresh-access-token"

        assert await self._vaulted_token(service, pg_session, "u1") == "signed-in-token"

    @pytest.mark.asyncio
    async def test_a_token_marked_expired_meanwhile_stays_marked(self, service, pg_session, kms):
        await self._vault_real(service, pg_session, "u1", age_hours=25)
        stored_at = await _stored_at(pg_session, "u1")
        await service.mark_expired(pg_session, "u1", stored_at)

        await service._store_rotated_token("u1", self.ROTATED, stored_at, db=pg_session)

        assert not await service.has_consent(pg_session, "u1")
        assert await self._vaulted_token(service, pg_session, "u1") == self.OLD

    @pytest.mark.asyncio
    async def test_a_failed_store_still_returns_the_access_token(self, service, pg_session, kms, monkeypatch, caplog):
        await self._vault_real(service, pg_session, "u1", age_hours=25)
        before = await _stored_at(pg_session, "u1")
        monkeypatch.setattr(kms, "generate_data_key", AsyncMock(side_effect=RuntimeError(self.ROTATED)))

        with caplog.at_level(logging.WARNING, logger=token_module.__name__), respx.mock() as router:
            self._keycloak(router, self.ROTATED)
            assert await service.mint_user_access_token(pg_session, "u1") == "fresh-access-token"

        assert await _stored_at(pg_session, "u1") == before
        assert await self._vaulted_token(service, pg_session, "u1") == self.OLD
        assert "u1" in caplog.text and "RuntimeError" in caplog.text
        # The exception's message is not logged: it may carry what was being stored.
        assert self.ROTATED not in caplog.text and self.OLD not in caplog.text

    @pytest.mark.asyncio
    async def test_a_short_token_lifetime_brings_the_store_forward(self, service, pg_session, kms):
        """A realm with a short idle timeout would let the vaulted token expire before a
        once-a-day store; a third of the rotated token's lifetime bounds the wait."""
        await self._vault_real(service, pg_session, "u1", age_hours=2)

        with respx.mock() as router:
            self._keycloak(router, self.ROTATED, refresh_expires_in=3 * 3600)
            await service.mint_user_access_token(pg_session, "u1")

        assert await self._vaulted_token(service, pg_session, "u1") == self.ROTATED

    @pytest.mark.asyncio
    async def test_a_token_that_does_not_expire_keeps_the_20_hour_gate(self, service, pg_session, kms):
        """``refresh_expires_in`` 0 is Keycloak's "no expiry" (a 26.7 offline token)."""
        await self._vault_real(service, pg_session, "u1", age_hours=2)

        with respx.mock() as router:
            self._keycloak(router, self.ROTATED, refresh_expires_in=0)
            await service.mint_user_access_token(pg_session, "u1")

        assert await self._vaulted_token(service, pg_session, "u1") == self.OLD

    @pytest.mark.asyncio
    async def test_no_connection_is_held_across_the_kms_call(self, service, pg_session, kms):
        await self._vault_real(service, pg_session, "u1", age_hours=25)
        held = []

        async def note_transaction():
            held.append(pg_session.in_transaction())

        kms.on_data_key = note_transaction

        with respx.mock() as router:
            self._keycloak(router, self.ROTATED)
            await service.mint_user_access_token(pg_session, "u1")

        assert held == [False]
        assert await self._vaulted_token(service, pg_session, "u1") == self.ROTATED

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status,deleted", [("suspended", False), ("deleted", False), ("active", True)])
    async def test_an_inactive_users_vault_is_not_renewed(self, service, pg_session, kms, status, deleted):
        await self._vault_real(service, pg_session, "u1", age_hours=25)
        await self._set_status(pg_session, "u1", status, deleted=deleted)
        before = await _stored_at(pg_session, "u1")
        kms.data_keys = 0

        with respx.mock() as router:
            self._keycloak(router, self.ROTATED)
            assert await service.mint_user_access_token(pg_session, "u1") == "fresh-access-token"

        assert await _stored_at(pg_session, "u1") == before
        assert await self._vaulted_token(service, pg_session, "u1") == self.OLD
        # Checked before KMS, so an inactive user does not cost a data key on every mint.
        assert kms.data_keys == 0

    @pytest.mark.asyncio
    async def test_a_daily_job_stores_on_every_run(self, service, pg_session, kms):
        """Daily runs land about 24 h apart give or take jitter: one just under 24 h after the
        last store must still store, or daily jobs would store only every other day."""
        await self._vault_real(service, pg_session, "u1", age_hours=23 + 59 / 60)

        with respx.mock() as router:
            self._keycloak(router, self.ROTATED, refresh_expires_in=30 * 24 * 3600)
            await service.mint_user_access_token(pg_session, "u1")

        assert await self._vaulted_token(service, pg_session, "u1") == self.ROTATED

    @pytest.mark.asyncio
    @pytest.mark.parametrize("age_hours,stored", [(11.5, False), (12.5, True)])
    async def test_a_36_hour_lifetime_gates_at_12_hours(self, service, pg_session, kms, age_hours, stored):
        await self._vault_real(service, pg_session, "u1", age_hours=age_hours)

        with respx.mock() as router:
            self._keycloak(router, self.ROTATED, refresh_expires_in=36 * 3600)
            await service.mint_user_access_token(pg_session, "u1")

        assert await self._vaulted_token(service, pg_session, "u1") == (self.ROTATED if stored else self.OLD)


class TestTheSessionRefreshFeedsTheVault(_RealVault):
    """The console session holds the same offline token as the vault and refreshes it while
    the user works; a user active every day but without a run in an idle-timeout window (a
    monthly job) must not lose the vaulted token."""

    @pytest.mark.asyncio
    async def test_a_session_rotation_replaces_a_day_old_vaulted_token(self, service, pg_session, kms):
        await self._vault_real(service, pg_session, "u1", age_hours=25)

        await service.store_session_rotation("u1", self.ROTATED, db=pg_session)

        assert await self._vaulted_token(service, pg_session, "u1") == self.ROTATED

    @pytest.mark.asyncio
    async def test_within_the_gate_nothing_is_written(self, service, pg_session, kms):
        await self._vault_real(service, pg_session, "u1", age_hours=19)
        before = await _stored_at(pg_session, "u1")
        kms.data_keys = 0

        await service.store_session_rotation("u1", self.ROTATED, db=pg_session)

        assert await _stored_at(pg_session, "u1") == before
        assert kms.data_keys == 0

    @pytest.mark.asyncio
    async def test_a_short_lifetime_brings_it_forward_here_too(self, service, pg_session, kms):
        await self._vault_real(service, pg_session, "u1", age_hours=2)

        await service.store_session_rotation("u1", self.ROTATED, refresh_expires_in=3 * 3600, db=pg_session)

        assert await self._vaulted_token(service, pg_session, "u1") == self.ROTATED

    @pytest.mark.asyncio
    async def test_it_never_creates_a_vaulted_token(self, service, pg_session, kms):
        """Only a sign-in vaults a token: it also releases the user's held subscriptions."""
        await _insert_user(pg_session, "u1")
        await pg_session.commit()

        await service.store_session_rotation("u1", self.ROTATED, db=pg_session)

        assert not await service.has_consent(pg_session, "u1")
        count = await pg_session.execute(text("SELECT COUNT(*) FROM user_offline_tokens WHERE user_id = 'u1'"))
        assert count.scalar_one() == 0

    @pytest.mark.asyncio
    async def test_an_expired_vaulted_token_stays_expired(self, service, pg_session, kms):
        await self._vault_real(service, pg_session, "u1", age_hours=25)
        await service.mark_expired(pg_session, "u1", await _stored_at(pg_session, "u1"))

        await service.store_session_rotation("u1", self.ROTATED, db=pg_session)

        assert not await service.has_consent(pg_session, "u1")
        assert await self._vaulted_token(service, pg_session, "u1") == self.OLD

    @pytest.mark.asyncio
    async def test_it_never_raises(self, service, monkeypatch, caplog):
        """A session refresh must not fail on the vault: here the database is unreachable."""

        def no_database():
            raise RuntimeError(self.ROTATED)

        monkeypatch.setattr(token_module, "get_async_session_factory", no_database)
        with caplog.at_level(logging.WARNING, logger=token_module.__name__):
            await service.store_session_rotation("u1", self.ROTATED)

        assert "u1" in caplog.text and "RuntimeError" in caplog.text
        assert self.ROTATED not in caplog.text

    @pytest.mark.asyncio
    async def test_its_own_sessions_are_closed_before_the_kms_call(self, service, pg_session, kms, own_sessions):
        await self._vault_real(service, pg_session, "u1", age_hours=25)
        open_at_kms = []

        async def note_open_sessions():
            open_at_kms.append(own_sessions.open)

        kms.on_data_key = note_open_sessions

        await service.store_session_rotation("u1", self.ROTATED)

        assert open_at_kms == [0]
        assert await self._vaulted_token(service, pg_session, "u1") == self.ROTATED

    @pytest.mark.asyncio
    async def test_a_kms_timeout_is_a_logged_best_effort_failure(
        self, service, pg_session, kms, own_sessions, monkeypatch, caplog
    ):
        await self._vault_real(service, pg_session, "u1", age_hours=25)
        before = await _stored_at(pg_session, "u1")
        monkeypatch.setattr(token_module, "_ROTATION_KMS_TIMEOUT_SECONDS", 0.05)

        async def stall():
            await asyncio.sleep(5)

        kms.on_data_key = stall

        with caplog.at_level(logging.WARNING, logger=token_module.__name__):
            await service.store_session_rotation("u1", self.ROTATED)

        assert own_sessions.open == 0
        assert await _stored_at(pg_session, "u1") == before
        assert "u1" in caplog.text and "TimeoutError" in caplog.text
        assert self.ROTATED not in caplog.text

    @pytest.mark.asyncio
    async def test_overlapping_feeds_for_one_user_make_one_kms_call(self, service, pg_session, kms, own_sessions):
        """Feeds that overlap the winner's KMS call skip it. A feed arriving after the winner
        committed may still pay one extra data key; the delay here keeps every feed overlapping."""
        await self._vault_real(service, pg_session, "u1", age_hours=25)
        kms.data_keys = 0

        async def slow_kms():
            await asyncio.sleep(0.2)  # long enough for every feed to reach the store meanwhile

        kms.on_data_key = slow_kms

        await asyncio.gather(*(service.store_session_rotation("u1", f"{self.ROTATED}-{i}") for i in range(5)))

        assert kms.data_keys == 1
        assert (await self._vaulted_token(service, pg_session, "u1")).startswith(self.ROTATED)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status,deleted", [("suspended", False), ("deleted", False), ("active", True)])
    async def test_an_inactive_users_vault_is_not_fed(self, service, pg_session, kms, status, deleted):
        await self._vault_real(service, pg_session, "u1", age_hours=25)
        await self._set_status(pg_session, "u1", status, deleted=deleted)
        before = await _stored_at(pg_session, "u1")
        kms.data_keys = 0

        await service.store_session_rotation("u1", self.ROTATED, db=pg_session)

        assert await _stored_at(pg_session, "u1") == before
        assert kms.data_keys == 0

    @pytest.mark.asyncio
    async def test_a_feed_that_is_not_due_does_not_block_a_due_vault_store(
        self, service, pg_session, kms, own_sessions
    ):
        """A short realm idle makes the vault path due (a third of the token's lifetime) while the feed,
        which has no lifetime and uses 20 h, is not: the feed's read must not hold the
        per-user store guard the vault path then needs."""
        await self._vault_real(service, pg_session, "u1", age_hours=2)

        async def mint_while_the_feed_reads():
            with respx.mock() as router:
                self._keycloak(router, "vault-rotated-token", refresh_expires_in=3 * 3600)
                await service.mint_user_access_token(pg_session, "u1")

        own_sessions.on_open = mint_while_the_feed_reads

        await service.store_session_rotation("u1", self.ROTATED)

        assert await self._vaulted_token(service, pg_session, "u1") == "vault-rotated-token"
