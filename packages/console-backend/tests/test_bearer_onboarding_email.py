"""A Bearer sign-in adopts an existing row by e-mail only for SCIM first-login reconciliation
(security hardening): a verified e-mail and a row that still has its placeholder subject."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy import text

from console_backend.dependencies import require_auth_or_bearer_token
from console_backend.services.user_service import EmailOwnedByAnotherUser
from tests.test_scim_placeholder_sub import _create_oidc_user, _create_scim_user


async def _sub_of(db, user_id: str) -> str:
    return (await db.execute(text("SELECT sub FROM users WHERE id = :id"), {"id": user_id})).scalar_one()


async def _onboard(user_service, db, sub: str, email: str, verified: bool | None):
    return await user_service.upsert_user(
        db, sub=sub, email=email, first_name="A", last_name="B", email_verified=verified
    )


@pytest.mark.asyncio
async def test_a_first_bearer_sign_in_creates_the_user(pg_session, user_service):
    user = await _onboard(user_service, pg_session, "sub-new", "new@example.test", verified=False)
    assert user.sub == "sub-new" and user.email == "new@example.test"


@pytest.mark.asyncio
async def test_a_verified_sign_in_adopts_its_scim_placeholder_row(pg_session, user_service):
    await _create_scim_user(pg_session, "scim-1", "Person@Example.test")
    user = await _onboard(user_service, pg_session, "idp-sub-1", "person@example.test", verified=True)
    assert user.id == "scim-1"
    assert await _sub_of(pg_session, "scim-1") == "idp-sub-1"


@pytest.mark.asyncio
async def test_an_unverified_e_mail_never_takes_a_placeholder_row(pg_session, user_service):
    await _create_scim_user(pg_session, "scim-2", "person2@example.test")
    with pytest.raises(EmailOwnedByAnotherUser):
        await _onboard(user_service, pg_session, "attacker-sub", "person2@example.test", verified=False)
    assert (await _sub_of(pg_session, "scim-2")).startswith("scim-pending:")


@pytest.mark.asyncio
@pytest.mark.parametrize("verified", [True, False])
async def test_a_row_with_a_real_subject_is_never_taken_over(pg_session, user_service, verified):
    await _create_oidc_user(pg_session, "admin-1", "real-sub", "admin@example.test")
    with pytest.raises(EmailOwnedByAnotherUser):
        await _onboard(user_service, pg_session, "other-sub", "admin@example.test", verified=verified)
    assert await _sub_of(pg_session, "admin-1") == "real-sub"


@pytest.mark.asyncio
async def test_the_same_subject_signs_in_as_before(pg_session, user_service):
    await _create_oidc_user(pg_session, "u-1", "sub-1", "one@example.test")
    user = await _onboard(user_service, pg_session, "sub-1", "renamed@example.test", verified=False)
    assert user.id == "u-1" and user.email == "renamed@example.test"


@pytest.mark.asyncio
async def test_the_browser_login_keeps_its_previous_behaviour(pg_session, user_service):
    """email_verified not given (browser login, SCIM): unchanged by this rule."""
    await _create_scim_user(pg_session, "scim-3", "three@example.test")
    user = await _onboard(user_service, pg_session, "idp-sub-3", "three@example.test", verified=None)
    assert user.id == "scim-3"


@pytest.mark.asyncio
async def test_a_client_credentials_token_keeps_the_previous_matching(pg_session):
    """A service account's token (no user session, service-account-<client>) is passed on
    without email_verified, so the person-only rule does not apply to it."""
    request = MagicMock()
    request.state = SimpleNamespace(user=None)
    request.headers = {"Authorization": "Bearer t"}
    request.scope = {}
    claims = {"sub": "sa", "azp": "ci", "preferred_username": "service-account-ci", "aud": "agent-console"}
    service = MagicMock()
    service.get_user_by_sub = AsyncMock(return_value=None)
    service.upsert_user = AsyncMock(return_value=SimpleNamespace(id="sa-row"))
    request.app.state.user_service = service
    with patch("console_backend.dependencies.validate_console_bearer", AsyncMock(return_value=claims)):
        await require_auth_or_bearer_token(request, pg_session)
    assert service.upsert_user.await_args.kwargs["email_verified"] is None


@pytest.mark.asyncio
async def test_the_bearer_path_answers_403_on_a_claimed_e_mail(pg_session):
    request = MagicMock()
    request.state = SimpleNamespace(user=None)
    request.headers = {"Authorization": "Bearer t"}
    request.scope = {}
    claims = {"sub": "attacker", "email": "admin@example.test", "email_verified": False, "aud": "agent-console"}
    service = MagicMock()
    service.get_user_by_sub = AsyncMock(return_value=None)
    service.upsert_user = AsyncMock(side_effect=EmailOwnedByAnotherUser("x"))
    request.app.state.user_service = service
    with (
        patch("console_backend.dependencies.validate_console_bearer", AsyncMock(return_value=claims)),
        pytest.raises(HTTPException) as exc,
    ):
        await require_auth_or_bearer_token(request, pg_session)
    assert exc.value.status_code == 403
    assert service.upsert_user.await_args.kwargs["email_verified"] is False


@pytest.mark.asyncio
async def test_a_soft_deleted_namesake_does_not_block_a_new_bearer_user(pg_session, user_service):
    await _create_oidc_user(pg_session, "gone-1", "old-sub", "reused@example.test")
    await pg_session.execute(text("UPDATE users SET deleted_at = NOW() WHERE id = 'gone-1'"))
    await pg_session.commit()
    user = await _onboard(user_service, pg_session, "new-sub", "reused@example.test", verified=True)
    assert user.id != "gone-1"
    assert await _sub_of(pg_session, "gone-1") == "old-sub"


@pytest.mark.asyncio
async def test_a_person_named_like_a_service_account_is_still_a_person(pg_session):
    """The exemption needs a real client-credentials token, not just the username prefix."""
    request = MagicMock()
    request.state = SimpleNamespace(user=None)
    request.headers = {"Authorization": "Bearer t"}
    request.scope = {}
    claims = {"sub": "p", "azp": "nannos-cli", "sid": "s", "preferred_username": "service-account-ci", "aud": "agent-console"}
    service = MagicMock()
    service.get_user_by_sub = AsyncMock(return_value=None)
    service.upsert_user = AsyncMock(return_value=SimpleNamespace(id="p-row"))
    request.app.state.user_service = service
    with patch("console_backend.dependencies.validate_console_bearer", AsyncMock(return_value=claims)):
        await require_auth_or_bearer_token(request, pg_session)
    assert service.upsert_user.await_args.kwargs["email_verified"] is False
