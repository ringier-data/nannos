"""A Bearer token is accepted only when it is meant for this backend (its audience)."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from ringier_a2a_sdk.auth import JWTValidationError

from console_backend.config import config
from console_backend.utils import jwt_validators
from console_backend.utils.jwt_validators import bearer_audience_mode, validate_console_bearer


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
        patch("console_backend.utils.jwt_validators.get_jwt_validator", _validator({"sub": "u", "aud": aud, "azp": "x"})),
        pytest.raises(JWTValidationError, match="not accepted here"),
    ):
        await validate_console_bearer("t")


@pytest.mark.asyncio
async def test_a_configured_extra_audience_is_accepted(monkeypatch):
    monkeypatch.setattr(config.oidc, "bearer_extra_audiences", ["gatana"])
    with patch("console_backend.utils.jwt_validators.get_jwt_validator", _validator({"sub": "u", "aud": ["gatana"]})):
        assert (await validate_console_bearer("t"))["sub"] == "u"


@pytest.mark.asyncio
async def test_an_empty_client_id_accepts_no_empty_audience(monkeypatch):
    monkeypatch.setattr(config.oidc, "client_id", "")
    with (
        patch("console_backend.utils.jwt_validators.get_jwt_validator", _validator({"sub": "u", "aud": [""]})),
        pytest.raises(JWTValidationError),
    ):
        await validate_console_bearer("t")


@pytest.mark.asyncio
async def test_report_mode_accepts_and_names_the_caller_without_the_token(monkeypatch, caplog):
    monkeypatch.setattr(config.oidc, "bearer_audience_mode", "report")
    claims = {"sub": "u", "aud": ["gatana"], "azp": "gatana", "email": "person@example.test"}
    with patch("console_backend.utils.jwt_validators.get_jwt_validator", _validator(claims)):
        assert (await validate_console_bearer("secret-token", path="/api/v1/x"))["sub"] == "u"
    logged = " ".join(r.getMessage() for r in caplog.records)
    assert "client=gatana" in logged and "/api/v1/x" in logged
    assert "secret-token" not in logged and "person@example.test" not in logged


@pytest.mark.asyncio
async def test_a_token_minted_for_a_registered_client_is_accepted(monkeypatch):
    """The broker mints with the console as azp and the host client as aud (embedding)."""
    registered = AsyncMock(side_effect=lambda client_id: client_id == "cockpit-embed")
    monkeypatch.setattr(jwt_validators, "_registered_minted_audience", registered)
    minted = {"sub": "u", "azp": config.oidc.client_id, "aud": ["cockpit-embed"]}
    with patch("console_backend.utils.jwt_validators.get_jwt_validator", _validator(minted)):
        assert (await validate_console_bearer("t"))["sub"] == "u"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "claims",
    [
        # Minted by the console, but for a client that is not a registered broker client.
        {"sub": "u", "azp": "__console__", "aud": ["gatana"]},
        # A registered client's audience on a token another client obtained.
        {"sub": "u", "azp": "orchestrator", "aud": ["cockpit-embed"]},
    ],
)
async def test_only_console_minted_tokens_for_registered_clients_pass_that_way(monkeypatch, claims):
    registered = AsyncMock(side_effect=lambda client_id: client_id == "cockpit-embed")
    monkeypatch.setattr(jwt_validators, "_registered_minted_audience", registered)
    claims = {**claims, "azp": config.oidc.client_id if claims["azp"] == "__console__" else claims["azp"]}
    with (
        patch("console_backend.utils.jwt_validators.get_jwt_validator", _validator(claims)),
        pytest.raises(JWTValidationError),
    ):
        await validate_console_bearer("t")


@pytest.mark.parametrize(("raw", "mode"), [(" Report ", "report"), ("REPORT", "report"), ("enforce", "enforce"), ("typo", "enforce")])
def test_the_mode_tolerates_case_and_spaces_and_defaults_to_enforce(monkeypatch, raw, mode):
    monkeypatch.setattr(config.oidc, "bearer_audience_mode", raw)
    assert bearer_audience_mode() == mode


@pytest.mark.asyncio
async def test_a_failed_broker_lookup_refuses_instead_of_erroring(monkeypatch):
    monkeypatch.setattr(jwt_validators, "_registered_minted_audience", AsyncMock(side_effect=RuntimeError("db down")))
    minted = {"sub": "u", "azp": config.oidc.client_id, "aud": ["cockpit-embed"]}
    with (
        patch("console_backend.utils.jwt_validators.get_jwt_validator", _validator(minted)),
        pytest.raises(JWTValidationError),
    ):
        await validate_console_bearer("t")
