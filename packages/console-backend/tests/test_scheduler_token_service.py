"""SchedulerTokenService: the whole-response exchange the token broker needs (its clients
cache by ``expires_in``), without changing what the scheduler's string API returns, and
the bulk "who has a vaulted token" lookup group defaults use."""

import logging
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs

import httpx
import pytest
import respx
from sqlalchemy import text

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


@pytest.mark.asyncio
async def test_users_with_consent_is_one_lookup_for_a_list(service, pg_session):
    for uid in ("ready", "not-ready"):
        await pg_session.execute(
            text(
                "INSERT INTO users (id, sub, email, first_name, last_name, is_administrator, role, status) "
                "VALUES (:id, :id, :email, 'T', 'U', false, 'member', 'active')"
            ),
            {"id": uid, "email": f"{uid}@example.com"},
        )
    await pg_session.execute(
        text("INSERT INTO user_offline_tokens (user_id, encrypted_token) VALUES ('ready', :blob)"),
        {"blob": b"\x00\x01"},
    )
    await pg_session.commit()

    assert await service.users_with_consent(pg_session, ["ready", "not-ready", "unknown"]) == {"ready"}
    assert await service.users_with_consent(pg_session, []) == set()


async def _vault(pg_session, user_id: str, *, expired: bool = False) -> None:
    await pg_session.execute(
        text(
            "INSERT INTO users (id, sub, email, first_name, last_name, is_administrator, role, status) "
            "VALUES (:id, :id, :email, 'T', 'U', false, 'member', 'active')"
        ),
        {"id": user_id, "email": f"{user_id}@example.com"},
    )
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
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def generate_data_key(self, **_):
        return {"Plaintext": b"k" * 32, "CiphertextBlob": b"wrapped-dek"}

    async def decrypt(self, **_):
        return {"Plaintext": b"k" * 32}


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
    async def test_mark_expired_takes_consent_away_and_a_new_token_gives_it_back(
        self, service, pg_session, monkeypatch
    ):
        await _vault(pg_session, "u1")

        await service.mark_expired(pg_session, "u1", await _stored_at(pg_session, "u1"))
        assert not await service.has_consent(pg_session, "u1")

        monkeypatch.setattr(token_module, "_get_kms_client", lambda: _Kms())
        await service.store_offline_token(pg_session, "u1", "fresh-refresh-token")

        assert await service.has_consent(pg_session, "u1")

    @pytest.mark.asyncio
    async def test_a_token_stored_after_the_refusal_is_not_marked(self, service, pg_session, monkeypatch):
        """The user signs in between the refused refresh and the mark: the fresh token
        must stay live, or they would have to sign in a second time."""
        await _vault(pg_session, "u1")
        refused = await _stored_at(pg_session, "u1")
        monkeypatch.setattr(token_module, "_get_kms_client", lambda: _Kms())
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


class TestRefreshStoresTheRotatedToken:
    """Keycloak 26.8 gives an offline refresh token a fixed expiry at the offline session
    idle timeout, and every refresh returns a rotated one with a new expiry. A vault that
    kept only the sign-in token would lose the user once that sign-in was older than the
    idle timeout, however often their jobs ran."""

    OLD = "vaulted-refresh-token"
    ROTATED = "rotated-refresh-token"

    @pytest.fixture
    def kms(self, monkeypatch):
        kms = _Kms()
        monkeypatch.setattr(token_module, "_get_kms_client", lambda: kms)
        return kms

    async def _vault_real(self, service, pg_session, user_id: str, *, age_hours: float) -> None:
        await pg_session.execute(
            text(
                "INSERT INTO users (id, sub, email, first_name, last_name, is_administrator, role, status) "
                "VALUES (:id, :id, :email, 'T', 'U', false, 'member', 'active')"
            ),
            {"id": user_id, "email": f"{user_id}@example.com"},
        )
        await pg_session.commit()
        await service.store_offline_token(pg_session, user_id, self.OLD)
        await pg_session.execute(
            text("UPDATE user_offline_tokens SET updated_at = NOW() - make_interval(secs => :secs) WHERE user_id = :u"),
            {"u": user_id, "secs": age_hours * 3600},
        )
        await pg_session.commit()

    async def _vaulted_token(self, service, pg_session, user_id: str) -> str:
        blob = (
            await pg_session.execute(
                text("SELECT encrypted_token FROM user_offline_tokens WHERE user_id = :u"), {"u": user_id}
            )
        ).scalar_one()
        return await service._decrypt_blob(bytes(blob))

    def _keycloak(self, router, refresh_token: str | None):
        body = {"access_token": "fresh-access-token", "expires_in": 300}
        if refresh_token is not None:
            body["refresh_token"] = refresh_token
        return router.post(TOKEN_URL).mock(return_value=httpx.Response(200, json=body))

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
    async def test_the_same_token_back_is_not_stored_again(self, service, pg_session, kms, monkeypatch):
        await self._vault_real(service, pg_session, "u1", age_hours=25)
        before = await _stored_at(pg_session, "u1")
        generate = AsyncMock(side_effect=kms.generate_data_key)
        monkeypatch.setattr(kms, "generate_data_key", generate)

        with respx.mock() as router:
            self._keycloak(router, self.OLD)
            assert await service.mint_user_access_token(pg_session, "u1") == "fresh-access-token"

        assert await _stored_at(pg_session, "u1") == before
        generate.assert_not_awaited()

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
    async def test_a_token_stored_within_the_day_is_not_rewritten(self, service, pg_session, kms, monkeypatch):
        """Every store costs a KMS data key and a row write; a frequent minter must not pay
        them on every refresh."""
        await self._vault_real(service, pg_session, "u1", age_hours=23)
        before = await _stored_at(pg_session, "u1")
        generate = AsyncMock(side_effect=kms.generate_data_key)
        monkeypatch.setattr(kms, "generate_data_key", generate)

        with respx.mock() as router:
            self._keycloak(router, self.ROTATED)
            assert await service.mint_user_access_token(pg_session, "u1") == "fresh-access-token"

        assert await _stored_at(pg_session, "u1") == before
        assert await self._vaulted_token(service, pg_session, "u1") == self.OLD
        generate.assert_not_awaited()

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

        monkeypatch.setattr(service, "_decrypt_blob", decrypt_then_sign_in)
        with respx.mock() as router:
            self._keycloak(router, self.ROTATED)
            assert await service.mint_user_access_token(pg_session, "u1") == "fresh-access-token"
        monkeypatch.setattr(service, "_decrypt_blob", decrypt)

        assert await self._vaulted_token(service, pg_session, "u1") == "signed-in-token"

    @pytest.mark.asyncio
    async def test_a_token_marked_expired_meanwhile_stays_marked(self, service, pg_session, kms):
        await self._vault_real(service, pg_session, "u1", age_hours=25)
        stored_at = await _stored_at(pg_session, "u1")
        await service.mark_expired(pg_session, "u1", stored_at)

        await service._store_rotated_token(pg_session, "u1", self.ROTATED, stored_at)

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
    async def test_invalid_grant_on_an_old_token_stores_nothing(self, service, pg_session, kms):
        await self._vault_real(service, pg_session, "u1", age_hours=25)
        before = await _stored_at(pg_session, "u1")

        with respx.mock() as router:
            router.post(TOKEN_URL).mock(return_value=httpx.Response(400, json={"error": "invalid_grant"}))
            with pytest.raises(OfflineTokenExpiredError) as exc_info:
                await service.mint_user_access_token(pg_session, "u1")

        assert exc_info.value.stored_at == before
        assert await _stored_at(pg_session, "u1") == before
        assert await self._vaulted_token(service, pg_session, "u1") == self.OLD
