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
@pytest.mark.parametrize("setting", ["gatana", "gatana:gatana"])
async def test_an_extra_pair_admits_the_gateways_own_tokens_on_mcp_routes_only(monkeypatch, setting):
    """A bare entry means azp=aud, so the deployed value keeps working."""
    monkeypatch.setattr(config.oidc, "bearer_extra_audiences", [setting])
    gateway = {"sub": "u", "azp": "gatana", "aud": ["gatana"]}
    with patch("console_backend.utils.jwt_validators.get_jwt_validator", _validator(gateway)):
        assert (await validate_console_bearer("t", route="/api/v1/x", mcp_operation="console_list_sub_agents"))["sub"] == "u"
        with pytest.raises(JWTValidationError):
            await validate_console_bearer("t", route="/api/v1/x", mcp_operation=None)


@pytest.mark.asyncio
@pytest.mark.parametrize("azp", ["orchestrator", "voice-agent"])
async def test_a_token_another_service_exchanged_for_the_gateway_is_refused_even_on_mcp_routes(monkeypatch, azp):
    """Issued to the orchestrator or the voice agent and sent TO the gateway: not the gateway's."""
    monkeypatch.setattr(config.oidc, "bearer_extra_audiences", ["gatana"])
    exchanged = {"sub": "u", "azp": azp, "aud": ["gatana"], "sid": "s"}
    with (
        patch("console_backend.utils.jwt_validators.get_jwt_validator", _validator(exchanged)),
        pytest.raises(JWTValidationError),
    ):
        await validate_console_bearer("t", route="/api/v1/x", mcp_operation="console_list_sub_agents")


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


@pytest.mark.asyncio
async def test_acceptance_through_an_allowance_is_logged_for_narrowing(monkeypatch, caplog):
    import logging

    caplog.set_level(logging.INFO)
    monkeypatch.setattr(config.oidc, "bearer_extra_audiences", ["gatana"])
    monkeypatch.setattr(jwt_validators, "_last_logged", {})
    with patch("console_backend.utils.jwt_validators.get_jwt_validator", _validator({"sub": "u", "azp": "gatana", "aud": ["gatana"]})):
        await validate_console_bearer("t", route="/api/v1/sub-agents", mcp_operation="console_list_sub_agents")
    assert any("accepted via an extra audience" in r.getMessage() and "/api/v1/sub-agents" in r.getMessage() for r in caplog.records)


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



@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["scheduler_create_job", "console_create_sub_agent", "console_update_skill", "console_grep_mcp_tools"])
async def test_an_extra_pair_cannot_reach_writes_or_gateway_tools_by_default(monkeypatch, operation):
    monkeypatch.setattr(config.oidc, "bearer_extra_audiences", ["gatana"])
    gateway = {"sub": "u", "azp": "gatana", "aud": ["gatana"]}
    with (
        patch("console_backend.utils.jwt_validators.get_jwt_validator", _validator(gateway)),
        pytest.raises(JWTValidationError),
    ):
        await validate_console_bearer("t", route="/api/v1/x", mcp_operation=operation)


@pytest.mark.asyncio
async def test_the_operation_list_is_configurable_and_star_allows_all(monkeypatch):
    monkeypatch.setattr(config.oidc, "bearer_extra_audiences", ["gatana"])
    gateway = {"sub": "u", "azp": "gatana", "aud": ["gatana"]}
    with patch("console_backend.utils.jwt_validators.get_jwt_validator", _validator(gateway)):
        monkeypatch.setattr(config.oidc, "bearer_extra_audience_operations", ["scheduler_create_job"])
        assert await validate_console_bearer("t", mcp_operation="scheduler_create_job")
        with pytest.raises(JWTValidationError):
            await validate_console_bearer("t", mcp_operation="console_list_sub_agents")
        monkeypatch.setattr(config.oidc, "bearer_extra_audience_operations", ["*"])
        assert await validate_console_bearer("t", mcp_operation="console_create_sub_agent")
        with pytest.raises(JWTValidationError):
            await validate_console_bearer("t", mcp_operation=None)  # not an MCP route


def test_every_default_operation_is_a_read_only_mcp_route():
    """The default list names real MCP-tagged routes, none of which writes."""
    import app as app_module
    from fastapi.routing import APIRoute

    from console_backend.config import DEFAULT_EXTRA_AUDIENCE_OPERATIONS

    mcp = {
        (r.operation_id or r.name): r.methods
        for r in app_module.app.routes
        if isinstance(r, APIRoute) and "MCP" in (r.tags or [])
    }
    for operation in DEFAULT_EXTRA_AUDIENCE_OPERATIONS:
        assert operation in mcp, operation
        # console_search_skills is a POST search (a read with a body); every other one is a GET.
        assert mcp[operation] == {"GET"} or operation == "console_search_skills", operation


@pytest.mark.parametrize("raw", ["", "  "])
def test_a_blank_operation_list_means_the_read_only_default(monkeypatch, raw):
    from console_backend.config import DEFAULT_EXTRA_AUDIENCE_OPERATIONS, OidcConfig

    monkeypatch.setenv("OIDC_BEARER_EXTRA_AUDIENCE_OPERATIONS", raw)
    assert OidcConfig().bearer_extra_audience_operations == list(DEFAULT_EXTRA_AUDIENCE_OPERATIONS)


@pytest.mark.asyncio
async def test_report_mode_names_the_operation_a_pair_may_not_call(monkeypatch, caplog):
    monkeypatch.setattr(config.oidc, "bearer_audience_mode", "report")
    monkeypatch.setattr(config.oidc, "bearer_extra_audiences", ["gatana"])
    monkeypatch.setattr(jwt_validators, "_last_logged", {})
    with patch("console_backend.utils.jwt_validators.get_jwt_validator", _validator({"sub": "u", "azp": "gatana", "aud": ["gatana"]})):
        await validate_console_bearer("t", route="/api/v1/scheduler/jobs", mcp_operation="scheduler_create_job")
    assert any(
        "outside its allowed operations" in r.getMessage() and "operation=scheduler_create_job" in r.getMessage()
        for r in caplog.records
    )


@pytest.mark.asyncio
async def test_the_tool_list_for_a_gateways_own_token_shows_only_allowed_operations(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import PropertyMock

    import app as app_module

    monkeypatch.setattr(config.oidc, "bearer_extra_audiences", ["gatana"])
    request = SimpleNamespace(headers={"authorization": "Bearer t"})
    context = SimpleNamespace(request=request)
    with (
        patch.object(type(app_module.mcp.server), "request_context", new_callable=PropertyMock, return_value=context),
        patch("console_backend.utils.jwt_validators.get_jwt_validator", _validator({"sub": "u", "azp": "gatana", "aud": ["gatana"]})),
    ):
        tools = await app_module._handle_list_tools()
    names = {t.name for t in tools}
    assert names and names <= set(config.oidc.bearer_extra_audience_operations)
    assert "scheduler_create_job" not in names
