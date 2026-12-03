"""SocketNotificationManager: a tab closing while a notification is being sent."""

from unittest.mock import AsyncMock

import pytest
from console_backend.services.socket_notification_manager import SocketNotificationManager


def _manager_whose_first_emit_closes_a_tab(user_id: str, sids: list[str]) -> tuple[SocketNotificationManager, list[str]]:
    sio = AsyncMock()
    manager = SocketNotificationManager(sio)
    for sid in sids:
        manager.register_connection(user_id, sid)
    reached: list[str] = []

    async def emit(event, data, room):
        # Each emit yields to the event loop; a disconnect handled meanwhile unregisters a tab.
        if not reached:
            manager.unregister_connection(user_id, next(s for s in sids if s != room))
        reached.append(room)

    sio.emit.side_effect = emit
    return manager, reached


@pytest.mark.asyncio
async def test_a_tab_closing_during_send_notification_does_not_end_the_loop():
    manager, reached = _manager_whose_first_emit_closes_a_tab("u", ["a", "b", "c"])

    assert await manager.send_notification("u", {"job_id": 1}) is True
    assert len(reached) == 3, "every tab open when the send began is tried"


@pytest.mark.asyncio
async def test_a_tab_closing_during_emit_to_user_does_not_end_the_loop():
    manager, reached = _manager_whose_first_emit_closes_a_tab("u", ["a", "b", "c"])

    assert await manager.emit_to_user("u", "catalog_sync_progress", {}) is True
    assert len(reached) == 3
