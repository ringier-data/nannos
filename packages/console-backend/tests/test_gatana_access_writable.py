"""Gatana access writes are refused unless this environment owns the Gatana sync.

dev, staging and prod share ONE Gatana organization: granting or revoking a group's access
to a Gatana server from any console changes it for every environment. Only the environment
with ``GATANA_ACCESS_WRITABLE=true`` may write; reads stay open.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from console_backend.config import config
from console_backend.models.mcp_gateway_server_access import McpGatewayGrantServerAccessRequest
from console_backend.routers import admin_mcp_gateway_server_access_router as router


@pytest.fixture
def service():
    service = MagicMock()
    service.grant_server_access = AsyncMock()
    service.revoke_server_access = AsyncMock()
    service.resolve_gateway_team_id = AsyncMock(return_value="team-1")
    return service


@pytest.fixture(autouse=True)
def no_gatana(monkeypatch):
    async def token(request, user):
        return "gatana-token"

    async def touch(db, group_id, reason):
        return None

    monkeypatch.setattr(router, "get_gatana_token", token)
    monkeypatch.setattr(router, "_touch_group_members", touch)


async def _grant(service):
    await router.grant_mcp_gateway_server_access(
        7, "jira", McpGatewayGrantServerAccessRequest(role="member"), MagicMock(), MagicMock(), MagicMock(id="a"), service
    )


async def _revoke(service):
    await router.revoke_mcp_gateway_server_access(7, "jira", MagicMock(), MagicMock(), MagicMock(id="a"), service)


@pytest.mark.asyncio
@pytest.mark.parametrize("write", [_grant, _revoke])
async def test_writes_are_refused_by_default(service, monkeypatch, write):
    monkeypatch.setattr(config.mcp_gateway, "gatana_access_writable", False)
    with pytest.raises(HTTPException) as exc:
        await write(service)
    assert exc.value.status_code == 403 and "GATANA_ACCESS_WRITABLE" in exc.value.detail
    service.grant_server_access.assert_not_awaited()
    service.revoke_server_access.assert_not_awaited()


@pytest.mark.asyncio
async def test_writes_go_through_where_the_setting_is_on(service, monkeypatch):
    monkeypatch.setattr(config.mcp_gateway, "gatana_access_writable", True)
    await _grant(service)
    await _revoke(service)
    service.grant_server_access.assert_awaited_once_with("gatana-token", 7, "jira", "member")
    service.revoke_server_access.assert_awaited_once_with("gatana-token", 7, "jira")


@pytest.mark.asyncio
@pytest.mark.parametrize("writable", [True, False])
async def test_the_status_tells_the_page_whether_it_may_write(service, monkeypatch, writable):
    monkeypatch.setattr(config.mcp_gateway, "gatana_access_writable", writable)
    status = await router.get_mcp_gateway_status(7, MagicMock(), MagicMock(), service)
    assert status.managed and status.writable is writable


def test_the_setting_is_off_unless_set(monkeypatch):
    from console_backend.config import MCPGatewayConfig

    monkeypatch.delenv("GATANA_ACCESS_WRITABLE", raising=False)
    assert MCPGatewayConfig().gatana_access_writable is False
    monkeypatch.setenv("GATANA_ACCESS_WRITABLE", "true")
    assert MCPGatewayConfig().gatana_access_writable is True
