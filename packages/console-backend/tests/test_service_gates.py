"""Service gates accept only the service's own client-credentials token; admin mode is not
driven by Bearer tokens unless their client is allowed (security hardening)."""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from ringier_a2a_sdk.auth import JWTValidationError

from console_backend import dependencies
from console_backend.config import config
from console_backend.models.user import User, UserRole, UserStatus
from console_backend.routers.voice_agent_router import require_voice_agent_service
from console_backend.utils.jwt_validators import validate_console_bearer


def _request(claims: dict | None) -> MagicMock:
    request = MagicMock()
    request.headers = {"Authorization": "Bearer t"}
    request.state = SimpleNamespace(user=None, original_user=None)
    request.scope = {}
    request.__claims = claims
    return request


def _client_credentials(client: str) -> dict:
    return {
        "sub": f"sa-{client}",
        "azp": client,
        "aud": [config.oidc.client_id],
        "preferred_username": f"service-account-{client}",
    }


def _exchanged(client: str, aud: str) -> dict:
    """A user's token the service exchanged: azp is the service, there is a user session."""
    return {"sub": "user-1", "azp": client, "aud": [aud], "sid": "sess", "preferred_username": "person"}


@pytest.fixture
def services(monkeypatch):
    monkeypatch.setattr(config.orchestrator, "client_id", "orchestrator")
    monkeypatch.setattr(config.voice_agent, "client_id", "voice-agent")


async def _orchestrator_gate(claims):
    request = _request(claims)
    with (
        patch.object(dependencies, "get_token_claims_from_request", AsyncMock(return_value=claims)),
        patch.object(
            dependencies,
            "require_auth_or_bearer_token",
            AsyncMock(return_value=SimpleNamespace(is_administrator=False, status=UserStatus.ACTIVE, id="u")),
        ),
        patch.object(dependencies, "_ensure_active", lambda user: user),
    ):
        return await dependencies.require_admin_or_orchestrator(request, MagicMock())


@pytest.mark.asyncio
async def test_the_orchestrators_client_credentials_token_is_the_orchestrator(services):
    user = await _orchestrator_gate(_client_credentials("orchestrator"))
    assert user.id == "service:orchestrator" and user.is_administrator


@pytest.mark.asyncio
@pytest.mark.parametrize("aud", ["gatana", "agent-console"])
async def test_a_users_token_the_orchestrator_exchanged_is_not_the_orchestrator(services, aud):
    with pytest.raises(HTTPException) as exc:
        await _orchestrator_gate(_exchanged("orchestrator", config.oidc.client_id if aud == "agent-console" else aud))
    assert exc.value.status_code == 403


async def _voice_gate(claims):
    with patch(
        "console_backend.routers.voice_agent_router.get_token_claims_from_request", AsyncMock(return_value=claims)
    ):
        return await require_voice_agent_service(_request(claims))


@pytest.mark.asyncio
async def test_the_voice_agents_client_credentials_token_is_the_voice_agent(services):
    principal = await _voice_gate(_client_credentials("voice-agent"))
    assert principal.id == "service:voice-agent"


@pytest.mark.asyncio
@pytest.mark.parametrize("aud", ["gatana", "agent-console"])
async def test_a_users_token_the_voice_agent_exchanged_is_not_the_voice_agent(services, aud):
    with pytest.raises(HTTPException) as exc:
        await _voice_gate(_exchanged("voice-agent", config.oidc.client_id if aud == "agent-console" else aud))
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_an_exchanged_gateway_token_is_refused_by_validation_before_any_gate(monkeypatch):
    """azp=orchestrator, aud=gatana: not the console's audience and not the gateway's own token."""
    monkeypatch.setattr(config.oidc, "bearer_extra_audiences", ["gatana"])
    validator = MagicMock(validate=AsyncMock(return_value=_exchanged("orchestrator", "gatana")))
    with (
        patch("console_backend.utils.jwt_validators.get_jwt_validator", MagicMock(return_value=validator)),
        pytest.raises(JWTValidationError),
    ):
        await validate_console_bearer("t", route="/api/mcp/tools/risk-scores", mcp_operation="console_list_sub_agents")


def _admin() -> User:
    now = datetime.now(timezone.utc)
    return User(
        id="a", sub="a", email="", first_name="A", last_name="B", is_administrator=True,
        role=UserRole.ADMIN, status=UserStatus.ACTIVE, created_at=now, updated_at=now,
    )


def _admin_mode_request(bearer_azp: str | None) -> MagicMock:
    request = MagicMock()
    request.headers = {"X-Admin-Mode": "true"}
    request.state = SimpleNamespace(original_user=None)
    if bearer_azp is not None:
        request.state.bearer_azp = bearer_azp
    return request


@pytest.mark.parametrize("azp", ["nannos-cli", "nannos-embedded", "orchestrator", "agent-console"])
def test_a_bearer_token_does_not_turn_on_admin_mode(azp):
    assert dependencies.is_admin_mode(_admin_mode_request(azp), _admin()) is False


def test_a_session_login_keeps_admin_mode():
    assert dependencies.is_admin_mode(_admin_mode_request(None), _admin()) is True


@pytest.mark.asyncio
async def test_an_empty_client_id_accepts_no_empty_audience(monkeypatch):
    monkeypatch.setattr(config.oidc, "client_id", "")
    validator = MagicMock(validate=AsyncMock(return_value={"sub": "u", "aud": [""]}))
    with (
        patch("console_backend.utils.jwt_validators.get_jwt_validator", MagicMock(return_value=validator)),
        pytest.raises(JWTValidationError),
    ):
        await validate_console_bearer("t")


def test_the_route_template_and_mcp_tag_come_from_the_matched_route():
    request = MagicMock()
    request.scope = {
        "route": SimpleNamespace(
            path="/api/v1/sub-agents/{sub_agent_id}", tags=["sub-agents", "MCP"], operation_id="console_update_sub_agent"
        )
    }
    assert dependencies.bearer_route(request) == ("/api/v1/sub-agents/{sub_agent_id}", "console_update_sub_agent")
    request.scope = {"route": SimpleNamespace(path="/api/v1/x", tags=["x"], operation_id="x")}
    assert dependencies.bearer_route(request) == ("/api/v1/x", None)
    request.scope = {}
    assert dependencies.bearer_route(request) == (None, None)
