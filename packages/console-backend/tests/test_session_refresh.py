"""refresh_session_tokens: the one session refresh, shared by OrchestratorAuth and get_user_subject_token.

It writes the refreshed tokens back to the session and feeds the vault of the session's
OWNER. While an admin impersonates a user, the request's user is the impersonated one but
the session, and so the refresh token, is the admin's: feeding by the request's user put
the admin's offline token into the impersonated user's vault, and that user's scheduled jobs
and broker mints then ran as the admin.
"""

import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import text

from console_backend.middleware.orchestrator_auth import OrchestratorAuth
from console_backend.models.session import StoredSession
from console_backend.services import scheduler_token_service as token_module
from console_backend.services.scheduler_token_service import SchedulerTokenService
from console_backend.services.session_refresh import refresh_session_tokens
from console_backend.utils import user_token
from tests.test_scheduler_token_service import ISSUER, _insert_user, _Kms, _stored_at

ADMIN = "admin-1"
TARGET = "user-x"
SESSION_TOKEN = "admin-session-refresh-token"
ROTATED = "admin-rotated-refresh-token"


def _session(user_id: str = ADMIN) -> StoredSession:
    now = datetime.now(timezone.utc)
    return StoredSession(
        session_id="s1",
        user_id=user_id,
        access_token="stale-access-token",
        access_token_expires_at=now - timedelta(seconds=1),
        refresh_token=SESSION_TOKEN,
        id_token="id-token",
        expires_at=now + timedelta(days=1),
    )


def _oauth(refresh_token: str = ROTATED) -> MagicMock:
    client = MagicMock()
    client.refresh_token = AsyncMock(
        return_value={"access_token": "fresh-access-token", "refresh_token": refresh_token, "expires_in": 300}
    )
    client.exchange_token = AsyncMock(return_value="exchanged-token")
    return client


class TestRefreshSessionTokens:
    @pytest.mark.asyncio
    async def test_writes_back_and_feeds_the_session_owner(self):
        session_service = MagicMock(update_session=AsyncMock())
        token_service = MagicMock(store_session_rotation=AsyncMock())

        refreshed = await refresh_session_tokens(
            session_id="s1",
            session=_session(),
            session_service=session_service,
            oauth_client=_oauth(),
            token_service=token_service,
        )

        assert refreshed.access_token == "fresh-access-token"
        assert refreshed.refresh_token == ROTATED
        written = session_service.update_session.await_args.kwargs
        assert written["session_id"] == "s1"
        assert written["user_id"] == ADMIN
        assert written["refresh_token"] == ROTATED
        assert written["access_token"] == "fresh-access-token"
        token_service.store_session_rotation.assert_awaited_once_with(ADMIN, ROTATED)

    @pytest.mark.asyncio
    async def test_an_unrotated_token_is_not_fed(self):
        """The OIDC client hands back the token it sent when Keycloak returns none; that one
        may be older than the vaulted token."""
        token_service = MagicMock(store_session_rotation=AsyncMock())

        await refresh_session_tokens(
            session_id="s1",
            session=_session(),
            session_service=MagicMock(update_session=AsyncMock()),
            oauth_client=_oauth(SESSION_TOKEN),
            token_service=token_service,
        )

        token_service.store_session_rotation.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_failed_write_back_still_returns_the_tokens(self, caplog):
        """The session keeps a refresh token that still works: a refresh does not revoke it."""
        session_service = MagicMock(update_session=AsyncMock(side_effect=RuntimeError(ROTATED)))
        token_service = MagicMock(store_session_rotation=AsyncMock())

        with caplog.at_level(logging.WARNING):
            refreshed = await refresh_session_tokens(
                session_id="s1",
                session=_session(),
                session_service=session_service,
                oauth_client=_oauth(),
                token_service=token_service,
            )

        assert refreshed.access_token == "fresh-access-token"
        token_service.store_session_rotation.assert_awaited_once_with(ADMIN, ROTATED)
        assert ADMIN in caplog.text and "RuntimeError" in caplog.text
        assert ROTATED not in caplog.text

    @pytest.mark.asyncio
    async def test_a_missing_id_token_keeps_the_stored_one(self):
        """The OIDC client returns "" when the IdP sends no id_token; logout needs the stored one."""
        oauth = _oauth()
        oauth.refresh_token.return_value = {**oauth.refresh_token.return_value, "id_token": ""}
        session_service = MagicMock(update_session=AsyncMock())

        await refresh_session_tokens(
            session_id="s1",
            session=_session(),
            session_service=session_service,
            oauth_client=oauth,
            token_service=None,
        )

        assert session_service.update_session.await_args.kwargs["id_token"] == "id-token"

    @pytest.mark.asyncio
    async def test_a_failed_refresh_writes_nothing(self):
        oauth = _oauth()
        oauth.refresh_token.side_effect = RuntimeError("keycloak down")
        session_service = MagicMock(update_session=AsyncMock())
        token_service = MagicMock(store_session_rotation=AsyncMock())

        with pytest.raises(RuntimeError):
            await refresh_session_tokens(
                session_id="s1",
                session=_session(),
                session_service=session_service,
                oauth_client=oauth,
                token_service=token_service,
            )

        session_service.update_session.assert_not_awaited()
        token_service.store_session_rotation.assert_not_awaited()


class TestImpersonationNeverFeedsTheImpersonatedVault:
    """An admin impersonates TARGET with their own session. Both vault rows are a day old,
    so a feed passes the gate: only the admin's may take the admin's rotated token."""

    @pytest_asyncio.fixture
    async def vault(self, pg_session, monkeypatch) -> SchedulerTokenService:
        monkeypatch.setattr(token_module, "_get_kms_client", lambda config=None: _Kms())

        @asynccontextmanager
        async def the_test_session():
            yield pg_session

        # store_session_rotation opens its own session; give it the test's.
        monkeypatch.setattr(token_module, "get_async_session_factory", lambda: the_test_session)
        service = SchedulerTokenService(oidc_issuer=ISSUER, oidc_client_id="agent-console", oidc_client_secret="s")
        for user_id in (ADMIN, TARGET):
            await _insert_user(pg_session, user_id)
            await pg_session.commit()
            await service.store_offline_token(pg_session, user_id, f"{user_id}-vaulted-token")
        await pg_session.execute(text("UPDATE user_offline_tokens SET updated_at = NOW() - INTERVAL '25 hours'"))
        await pg_session.commit()
        return service

    @staticmethod
    async def _vaulted(service: SchedulerTokenService, pg_session, user_id: str) -> str:
        blob = (
            await pg_session.execute(
                text("SELECT encrypted_token FROM user_offline_tokens WHERE user_id = :u"), {"u": user_id}
            )
        ).scalar_one()
        return await service._decrypt_blob(bytes(blob))

    async def _assert_only_the_admin_was_fed(self, service, pg_session, target_stored_at) -> None:
        assert await self._vaulted(service, pg_session, TARGET) == f"{TARGET}-vaulted-token"
        assert await _stored_at(pg_session, TARGET) == target_stored_at
        assert await self._vaulted(service, pg_session, ADMIN) == ROTATED

    @pytest.mark.asyncio
    async def test_the_subject_token_path(self, vault, pg_session):
        target_stored_at = await _stored_at(pg_session, TARGET)
        admin, target = MagicMock(id=ADMIN), MagicMock(id=TARGET, email="x@example.com")
        request = MagicMock()
        request.headers = {}
        request.state.original_user = admin
        request.state.user = target
        request.state.session = _session(ADMIN)
        request.state.session_id = "s1"
        request.state.access_token = "stale-access-token"
        request.state.access_token_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        request.state.refresh_token = SESSION_TOKEN
        request.app.state.session_service = MagicMock(update_session=AsyncMock())
        request.app.state.scheduler_token_service = vault

        with patch.object(user_token, "OidcOAuth2Client", MagicMock(return_value=_oauth())):
            assert await user_token.get_user_subject_token(request, target) == "fresh-access-token"

        await self._assert_only_the_admin_was_fed(vault, pg_session, target_stored_at)
        assert request.app.state.session_service.update_session.await_args.kwargs["user_id"] == ADMIN
        # Written back, so the next request in this session does not refresh again.
        assert request.state.refresh_token == ROTATED

    @pytest.mark.asyncio
    async def test_the_orchestrator_path(self, vault, pg_session):
        target_stored_at = await _stored_at(pg_session, TARGET)
        session_service = MagicMock(get_session=AsyncMock(return_value=_session(ADMIN)), update_session=AsyncMock())
        cookie_cache = MagicMock(clear_cookie=AsyncMock())
        auth = OrchestratorAuth(
            user_token="stale-access-token",
            session_id="s1",
            session_service=session_service,
            oauth_service=_oauth(),
            cookie_cache=cookie_cache,
            custom_headers={"X-Impersonate-User-Id": TARGET},
            scheduler_token_service=vault,
        )

        await auth._get_orchestrator_token()

        await self._assert_only_the_admin_was_fed(vault, pg_session, target_stored_at)
        assert session_service.update_session.await_args.kwargs["user_id"] == ADMIN


@pytest.mark.asyncio
async def test_subject_token_without_a_stored_session_refreshes_nothing():
    """SessionMiddleware sets the session and its refresh token together; a refresh token
    without a session is no session, so there is no owner to write back to or feed."""
    request = MagicMock()
    request.headers = {}
    request.state.session = None
    request.state.access_token = "stale-access-token"
    request.state.access_token_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    request.state.refresh_token = SESSION_TOKEN
    client_cls = MagicMock(return_value=_oauth())

    with patch.object(user_token, "OidcOAuth2Client", client_cls), pytest.raises(HTTPException) as exc:
        await user_token.get_user_subject_token(request, MagicMock(id=TARGET))

    assert exc.value.status_code == 401
    client_cls.assert_not_called()


@pytest.mark.asyncio
async def test_a_stalled_kms_still_returns_the_refreshed_tokens(pg_session, monkeypatch):
    """KMS degraded: the session refresh gets its tokens after the bounded wait, and the
    feed's own sessions are all closed while it waits."""
    kms = _Kms()

    async def stall():
        await asyncio.sleep(5)

    monkeypatch.setattr(token_module, "_get_kms_client", lambda config=None: kms)
    monkeypatch.setattr(token_module, "_ROTATION_KMS_TIMEOUT_SECONDS", 0.05)
    open_sessions = []

    @asynccontextmanager
    async def the_test_session():
        open_sessions.append(1)
        try:
            yield pg_session
        finally:
            open_sessions.pop()

    monkeypatch.setattr(token_module, "get_async_session_factory", lambda: the_test_session)
    service = SchedulerTokenService(oidc_issuer=ISSUER, oidc_client_id="agent-console", oidc_client_secret="s")
    await _insert_user(pg_session, ADMIN)
    await pg_session.execute(
        text(
            "INSERT INTO user_offline_tokens (user_id, encrypted_token, updated_at) VALUES (:u, :b, NOW() - INTERVAL '25 hours')"
        ),
        {"u": ADMIN, "b": b"\x00\x01"},
    )
    await pg_session.commit()
    held_at_kms = []

    async def stall_and_note():
        held_at_kms.append(len(open_sessions))
        await stall()

    kms.on_data_key = stall_and_note

    refreshed = await refresh_session_tokens(
        session_id="s1",
        session=_session(),
        session_service=MagicMock(update_session=AsyncMock()),
        oauth_client=_oauth(),
        token_service=service,
    )

    assert refreshed.access_token == "fresh-access-token"
    assert held_at_kms == [0]
