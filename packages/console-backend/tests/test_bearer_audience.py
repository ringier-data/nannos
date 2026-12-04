"""A Bearer token is accepted only when it is meant for this backend (its audience)."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from ringier_a2a_sdk.auth import JWTValidationError

from console_backend.config import config
from console_backend.utils import jwt_validators
from console_backend.utils.embed_host import EMBED_HOST_ROUTES, SOCKET_ROUTE
from console_backend.utils.jwt_validators import EmbedHostRouteError, bearer_audience_mode, validate_console_bearer


def _validator(claims: dict) -> MagicMock:
    validator = MagicMock()
    validator.validate = AsyncMock(return_value=claims)
    return MagicMock(return_value=validator)


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", ["string", "list", "among_others"])
async def test_a_token_for_this_backend_is_accepted(shape):
    own = config.oidc.client_id
    aud = {"string": own, "list": [own, "account"], "among_others": ["orchestrator", own]}[shape]
    with patch("console_backend.utils.jwt_validators.get_jwt_validator", _validator({"sub": "u", "aud": aud})):
        assert (await validate_console_bearer("t"))["sub"] == "u"


@pytest.mark.asyncio
@pytest.mark.parametrize("aud", [["gatana"], "orchestrator", [], None])
async def test_a_token_for_another_audience_is_refused(aud):
    with (
        patch(
            "console_backend.utils.jwt_validators.get_jwt_validator", _validator({"sub": "u", "aud": aud, "azp": "x"})
        ),
        pytest.raises(JWTValidationError, match="not accepted here"),
    ):
        await validate_console_bearer("t")


@pytest.mark.asyncio
@pytest.mark.parametrize("typ", ["ID", "Refresh", "Logout"])
async def test_a_token_that_is_not_an_access_token_is_refused_in_any_mode(monkeypatch, typ):
    for mode in ("enforce", "report"):
        monkeypatch.setattr(config.oidc, "bearer_audience_mode", mode)
        id_token = {"sub": "u", "aud": config.oidc.client_id, "typ": typ}
        with (
            patch("console_backend.utils.jwt_validators.get_jwt_validator", _validator(id_token)),
            pytest.raises(JWTValidationError, match="Not an access token"),
        ):
            await validate_console_bearer("t")


@pytest.mark.asyncio
@pytest.mark.parametrize("typ", ["Bearer", "at+jwt", None])
async def test_an_access_token_type_or_none_is_accepted(typ):
    claims = {"sub": "u", "aud": config.oidc.client_id} | ({"typ": typ} if typ else {})
    with patch("console_backend.utils.jwt_validators.get_jwt_validator", _validator(claims)):
        assert (await validate_console_bearer("t"))["sub"] == "u"


@pytest.mark.asyncio
async def test_report_mode_logs_the_route_template_once_without_token_sub_or_email(monkeypatch, caplog):
    monkeypatch.setattr(config.oidc, "bearer_audience_mode", "report")
    monkeypatch.setattr(jwt_validators, "_last_logged", {})
    monkeypatch.setattr(jwt_validators, "_last_report_reminder", float("-inf"))
    claims = {"sub": "subject-1", "aud": ["gatana"], "azp": "gatana", "email": "person@example.test"}
    with patch("console_backend.utils.jwt_validators.get_jwt_validator", _validator(claims)):
        for _ in range(3):
            assert await validate_console_bearer("secret-token", route="/api/v1/voice/users/by-phone/{phone}")
    lines = [r.getMessage() for r in caplog.records if "another audience" in r.getMessage()]
    assert len(lines) == 1  # once per (client, audiences, route) per window
    assert "client=gatana" in lines[0] and "/api/v1/voice/users/by-phone/{phone}" in lines[0]
    logged = " ".join(r.getMessage() for r in caplog.records)
    assert "secret-token" not in logged and "person@example.test" not in logged and "subject-1" not in logged
    assert any("REPORT mode" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize(
    ("raw", "mode"), [(" Report ", "report"), ("REPORT", "report"), ("enforce", "enforce"), ("typo", "enforce")]
)
def test_the_mode_tolerates_case_and_spaces_and_defaults_to_enforce(monkeypatch, raw, mode):
    monkeypatch.setattr(config.oidc, "bearer_audience_mode", raw)
    assert bearer_audience_mode() == mode


@pytest.mark.asyncio
@pytest.mark.parametrize("azp", ["orchestrator", "voice-agent", "gatana"])
async def test_a_token_for_the_gateway_is_refused_everywhere(azp):
    """No extra audiences: a token for another client's audience never acts here."""
    exchanged = {"sub": "u", "azp": azp, "aud": ["gatana"]}
    with (
        patch("console_backend.utils.jwt_validators.get_jwt_validator", _validator(exchanged)),
        pytest.raises(JWTValidationError),
    ):
        await validate_console_bearer("t", route="/api/v1/sub-agents")


def _host_token(**extra) -> dict:
    """What the broker mints for a host: two audiences and the marker scope."""
    return {
        "sub": "u",
        "azp": config.oidc.client_id,
        "aud": ["cockpit-embed", config.oidc.client_id],
        "scope": "nannos-embed-host profile email",
        **extra,
    }


EMBED_ROUTES = sorted(r for r in EMBED_HOST_ROUTES if r != SOCKET_ROUTE)


@pytest.mark.asyncio
@pytest.mark.parametrize("route", EMBED_ROUTES)
async def test_a_host_token_is_accepted_on_every_embed_route(monkeypatch, route):
    monkeypatch.setattr(config.oidc, "bearer_audience_mode", "enforce")
    with patch("console_backend.utils.jwt_validators.get_jwt_validator", _validator(_host_token())):
        assert (await validate_console_bearer("t", route=route))["sub"] == "u"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "route",
    ["/api/v1/sub-agents", "/api/v1/scheduler/jobs", "/api/v1/auth/me/settings/tool-bypass", "/mcp", None],
)
async def test_a_host_token_is_refused_outside_the_embed_routes_in_enforce(monkeypatch, route):
    monkeypatch.setattr(config.oidc, "bearer_audience_mode", "enforce")
    with (
        patch("console_backend.utils.jwt_validators.get_jwt_validator", _validator(_host_token())),
        pytest.raises(EmbedHostRouteError),
    ):
        await validate_console_bearer("t", route=route)


@pytest.mark.asyncio
async def test_a_host_token_off_route_is_logged_by_template_and_accepted_in_report(monkeypatch, caplog):
    monkeypatch.setattr(config.oidc, "bearer_audience_mode", "report")
    monkeypatch.setattr(jwt_validators, "_last_logged", {})
    claims = _host_token(email="person@example.test")
    with patch("console_backend.utils.jwt_validators.get_jwt_validator", _validator(claims)):
        for _ in range(2):
            assert await validate_console_bearer("secret-token", route="/api/v1/scheduler/jobs")
    lines = [r.getMessage() for r in caplog.records if "outside the embed routes" in r.getMessage()]
    assert len(lines) == 1 and "/api/v1/scheduler/jobs" in lines[0]
    logged = " ".join(r.getMessage() for r in caplog.records)
    assert "secret-token" not in logged and "person@example.test" not in logged


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "claims",
    [
        # A console session token: many audiences, no marker.
        {"azp": "__console__", "aud": ["gatana", "__console__", "orchestrator", "agent-runner", "cockpit-embed"]},
        # The same two audiences as a host token, but without the marker.
        {"azp": "__console__", "aud": ["cockpit-embed", "__console__"], "scope": "profile email"},
        # The marker on a token another client obtained is not a host token.
        {"azp": "slack-client", "aud": "__console__", "scope": "nannos-embed-host"},
    ],
)
async def test_tokens_without_the_marker_are_not_route_limited(monkeypatch, claims):
    monkeypatch.setattr(config.oidc, "bearer_audience_mode", "enforce")
    own = config.oidc.client_id
    claims = {
        "sub": "u",
        **{
            k: (
                own
                if v == "__console__"
                else [own if a == "__console__" else a for a in v]
                if isinstance(v, list)
                else v
            )
            for k, v in claims.items()
        },
    }
    with patch("console_backend.utils.jwt_validators.get_jwt_validator", _validator(claims)):
        assert (await validate_console_bearer("t", route="/api/v1/scheduler/jobs"))["sub"] == "u"


def test_every_embed_route_is_a_real_route():
    import app as app_module
    from fastapi.routing import APIRoute

    paths = {r.path for r in app_module.app.routes if isinstance(r, APIRoute)}
    assert set(EMBED_ROUTES) <= paths


@pytest.mark.asyncio
async def test_a_single_audience_host_token_is_refused_in_enforce(monkeypatch):
    """A token minted before the dual-audience mint names only the host: no special path."""
    monkeypatch.setattr(config.oidc, "bearer_audience_mode", "enforce")
    cached = {"sub": "u", "azp": config.oidc.client_id, "aud": ["cockpit-embed"]}
    with (
        patch("console_backend.utils.jwt_validators.get_jwt_validator", _validator(cached)),
        pytest.raises(JWTValidationError, match="not accepted here"),
    ):
        await validate_console_bearer("t", route="/api/v1/files/upload")


@pytest.mark.asyncio
async def test_a_single_audience_host_token_is_logged_and_accepted_in_report(monkeypatch, caplog):
    monkeypatch.setattr(config.oidc, "bearer_audience_mode", "report")
    monkeypatch.setattr(jwt_validators, "_last_logged", {})
    cached = {"sub": "u", "azp": config.oidc.client_id, "aud": ["cockpit-embed"]}
    with patch("console_backend.utils.jwt_validators.get_jwt_validator", _validator(cached)):
        assert (await validate_console_bearer("t", route="/api/v1/files/upload"))["sub"] == "u"
    lines = [r.getMessage() for r in caplog.records if "another audience" in r.getMessage()]
    assert len(lines) == 1 and "aud=['cockpit-embed']" in lines[0] and "/api/v1/files/upload" in lines[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("azp", ["slack-client", "google-chat-client", "agent-runner"])
async def test_a_chat_clients_token_for_the_console_is_accepted(monkeypatch, azp):
    """The chat clients exchange for the console's own audience (agent-console)."""
    monkeypatch.setattr(config.oidc, "bearer_audience_mode", "enforce")
    exchanged = {"sub": "u", "azp": azp, "aud": config.oidc.client_id}
    with patch("console_backend.utils.jwt_validators.get_jwt_validator", _validator(exchanged)):
        assert (await validate_console_bearer("t", route="/api/v1/conversations"))["sub"] == "u"
