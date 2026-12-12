"""A group's Gatana server access: a refused read is an error with its reason, never "no servers"."""

from __future__ import annotations

import logging
import sys
import types
from http import HTTPStatus
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from console_backend.routers import admin_mcp_gateway_server_access_router as router
from console_backend.services.gatana_server_overview import RESTRICTED_HINT
from console_backend.services.mcp_gateway_server_access_service import (
    GatanaReadRefused,
    McpGatewayServerAccessService,
)


@pytest.fixture(autouse=True)
def no_gatana_token(monkeypatch):
    async def token(request, user):
        return "gatana-token"

    monkeypatch.setattr(router, "get_gatana_token", token)


async def _list(service):
    return await router.list_mcp_gateway_servers(7, MagicMock(), MagicMock(id="a"), service)


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [401, 403])
async def test_a_refusal_is_a_502_naming_the_restrictive_profile(code):
    service = MagicMock(list_server_access=AsyncMock(side_effect=GatanaReadRefused(code)))
    with pytest.raises(HTTPException) as exc:
        await _list(service)
    assert exc.value.status_code == 502
    assert exc.value.detail == (
        f"Gatana refused the read of this group's server access (HTTP {code}). {RESTRICTED_HINT}"
    )


@pytest.mark.asyncio
async def test_another_status_is_a_502_without_the_hint():
    service = MagicMock(list_server_access=AsyncMock(side_effect=GatanaReadRefused(500)))
    with pytest.raises(HTTPException) as exc:
        await _list(service)
    assert exc.value.status_code == 502
    assert exc.value.detail == "Gatana answered HTTP 500 for this group's server access."


def _fake_gatana(monkeypatch, status: int, parsed):
    """Stand-in for gatana_client's generated call (an optional dependency)."""
    call = types.ModuleType("get_teams_team_id_servers")
    call.asyncio_detailed = AsyncMock(return_value=MagicMock(status_code=HTTPStatus(status), parsed=parsed))
    teams = types.ModuleType("gatana_client.api.teams")
    teams.get_teams_team_id_servers = call
    for name, module in {
        "gatana_client": types.ModuleType("gatana_client"),
        "gatana_client.api": types.ModuleType("gatana_client.api"),
        "gatana_client.api.teams": teams,
    }.items():
        monkeypatch.setitem(sys.modules, name, module)


def _service(monkeypatch) -> McpGatewayServerAccessService:
    service = McpGatewayServerAccessService()
    monkeypatch.setattr(service, "resolve_gateway_team_id", AsyncMock(return_value="team-eng"))
    monkeypatch.setattr(service, "_make_client", lambda token: object())
    return service


@pytest.mark.asyncio
async def test_the_service_raises_on_a_refusal_and_logs_ids_and_status_only(monkeypatch, caplog):
    _fake_gatana(monkeypatch, 403, None)
    with caplog.at_level(logging.WARNING), pytest.raises(GatanaReadRefused) as exc:
        await _service(monkeypatch).list_server_access("gatana-token", 7)
    assert exc.value.status_code == 403
    assert "group 7 (team team-eng) failed: HTTP 403" in caplog.text
    assert "gatana-token" not in caplog.text


@pytest.mark.asyncio
async def test_the_service_reads_the_permissions_on_200(monkeypatch):
    item = MagicMock(server_slug="jira", permission=MagicMock(role="member"))
    _fake_gatana(monkeypatch, 200, MagicMock(permissions=[item]))
    permissions = await _service(monkeypatch).list_server_access("gatana-token", 7)
    assert [(p.server_slug, p.role) for p in permissions] == [("jira", "member")]
