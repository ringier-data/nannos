"""The request being served, for checks that run below the routers (ADR-0019 resource grants).

A resource grant is a principal's, never a client's: it admits a browser session's user, a
service account, or a person calling from the CLI, and nobody acting through another client's
token (one the broker minted, a platform service's). Routers know the caller; services such as
``SubAgentService.check_user_permission`` only know a user id. They ask here whether that user's
grants may admit the current request, and note when one did, so a CLI call admitted by a grant
is audited like a CLI admin call.

Outside a request (a background job, a test calling a service directly) grants count as they
always did: there is no client to tell apart.
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from starlette.requests import Request
from starlette.types import ASGIApp, Receive, Scope, Send

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

current_request: ContextVar[Request | None] = ContextVar("console_current_request", default=None)


class CurrentRequestMiddleware:
    """Makes the HTTP request available to :func:`grants_count_for` (pure ASGI: same task)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        token = current_request.set(Request(scope, receive))
        try:
            await self.app(scope, receive, send)
        finally:
            current_request.reset(token)


async def grants_count_for(db: AsyncSession, user_id: str) -> bool:
    """Whether ``user_id``'s resource grants may admit the request being served: the caller
    is that user as a session, a service account or a CLI person (``_grant_principal``)."""
    request = current_request.get()
    if request is None:
        return True
    from .dependencies import _grant_principal

    principal: Any = await _grant_principal(request, db)
    return principal is not None and principal.id == user_id


def admitted_by_grant(user_id: str) -> None:
    """A grant admitted ``user_id`` to the request being served: a CLI person's call is then
    audited with the CLI as its channel (``BearerPrincipalMiddleware``)."""
    request = current_request.get()
    if request is None:
        return
    from .dependencies import _admitted_by_grant

    person = getattr(request.state, "cli_user", None)
    if person is not None and getattr(person, "id", None) == user_id:
        _admitted_by_grant(request, person)
