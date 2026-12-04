"""On REST a host token without a resolved binding is refused before any user row is written (M1)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from console_backend import dependencies
from console_backend.config import config


def _request(service) -> MagicMock:
    request = MagicMock()
    request.app.state = SimpleNamespace(embed_binding_service=service)
    return request


def _host_claims(**extra) -> dict:
    return {"azp": config.oidc.client_id, "aud": ["cockpit-embed", config.oidc.client_id], "scope": "nannos-embed-host"}


@pytest.mark.asyncio
async def test_a_host_token_without_a_binding_is_refused():
    service = MagicMock(sub_agent_id_for_token_claims=AsyncMock(return_value=None))
    with pytest.raises(HTTPException) as exc:
        await dependencies._require_bound_host(_request(service), MagicMock(), _host_claims())
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_a_failed_binding_lookup_refuses_as_unavailable():
    """Fails closed, but reads as a transient failure, not a misconfiguration."""
    service = MagicMock(sub_agent_id_for_token_claims=AsyncMock(side_effect=RuntimeError("db down")))
    with pytest.raises(HTTPException) as exc:
        await dependencies._require_bound_host(_request(service), MagicMock(), _host_claims())
    assert exc.value.status_code == 503


@pytest.mark.asyncio
async def test_a_host_token_without_the_binding_service_is_refused():
    with pytest.raises(HTTPException):
        await dependencies._require_bound_host(_request(None), MagicMock(), _host_claims())


@pytest.mark.asyncio
async def test_a_bound_host_token_passes_and_keeps_its_binding_for_the_route():
    service = MagicMock(sub_agent_id_for_token_claims=AsyncMock(return_value=21))
    request = _request(service)
    request.state = SimpleNamespace()
    await dependencies._require_bound_host(request, MagicMock(), _host_claims())
    assert request.state.embed_bound_sub_agent_id == 21


@pytest.mark.asyncio
async def test_other_tokens_are_not_looked_up():
    lookup = AsyncMock(return_value=None)
    service = MagicMock(sub_agent_id_for_token_claims=lookup)
    for claims in (
        {"azp": config.oidc.client_id, "aud": config.oidc.client_id},
        {"azp": "slack-client", "scope": "nannos-embed-host"},
    ):
        await dependencies._require_bound_host(_request(service), MagicMock(), claims)
    lookup.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_bearer_dependency_refuses_an_unbound_host_token_before_onboarding(monkeypatch):
    claims = {**_host_claims(), "sub": "new-user", "email": "n@example.test"}
    monkeypatch.setattr(dependencies, "validate_console_bearer", AsyncMock(return_value=claims))
    monkeypatch.setattr(dependencies, "bearer_route", lambda request: "/api/v1/conversations/")
    user_service = MagicMock(get_user_by_sub=AsyncMock(return_value=None), upsert_user=AsyncMock())
    monkeypatch.setattr(dependencies, "get_user_service", lambda request: user_service)
    request = _request(MagicMock(sub_agent_id_for_token_claims=AsyncMock(return_value=None)))
    request.state = SimpleNamespace()
    request.headers = {"Authorization": "Bearer t"}
    with pytest.raises(HTTPException) as exc:
        await dependencies.require_auth_or_bearer_token(request, MagicMock())
    assert exc.value.status_code == 403
    user_service.upsert_user.assert_not_awaited()
