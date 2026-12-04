"""A Bearer token is accepted only when it is meant for this backend (its audience)."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from ringier_a2a_sdk.auth import JWTValidationError

from console_backend.config import config
from console_backend.utils.jwt_validators import validate_console_bearer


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
