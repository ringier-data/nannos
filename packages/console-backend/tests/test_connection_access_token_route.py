"""The access-token route's answer for a server Nannos holds no logins for (holder-as-data)."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from console_backend.config import config
from console_backend.routers import connection_router
from console_backend.services.connection_service import (
    UNKNOWN_SERVER,
    ConnectionRefusal,
)


def _request(refusal: ConnectionRefusal) -> MagicMock:
    request = MagicMock()
    request.app.state.connection_service = SimpleNamespace(access_token=AsyncMock(side_effect=refusal))
    return request


@pytest.mark.asyncio
async def test_unknown_server_is_a_404_with_a_machine_readable_code(monkeypatch):
    monkeypatch.setattr(config.connections, "enabled", True)
    refusal = ConnectionRefusal(404, "No Nannos-held connections for this server", code=UNKNOWN_SERVER)
    caller = connection_router.ConnectionCaller(user=MagicMock(), client_id="orchestrator")
    response = await connection_router.access_token("hello", _request(refusal), MagicMock(), None, caller)
    assert response.status_code == 404
    assert json.loads(response.body) == {
        "detail": "No Nannos-held connections for this server",
        "code": UNKNOWN_SERVER,
    }


@pytest.mark.asyncio
async def test_other_refusals_stay_plain_http_errors(monkeypatch):
    monkeypatch.setattr(config.connections, "enabled", True)
    caller = connection_router.ConnectionCaller(user=MagicMock(), client_id="orchestrator")
    with pytest.raises(HTTPException) as exc:
        await connection_router.access_token(
            "hello",
            _request(ConnectionRefusal(502, "token endpoint failed")),
            MagicMock(),
            None,
            caller,
        )
    assert exc.value.status_code == 502
