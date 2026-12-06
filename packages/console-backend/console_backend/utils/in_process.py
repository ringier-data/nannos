"""Calling this backend's own routes in process, as a user it has already authenticated.

The MCP front door runs console tools (the routes the console's ``/mcp`` serves) for an
outside chat client. The client's token is for the front door alone and must not reach the
console's bearer validation; the front door has already resolved the user from it. So the
route is called over an in-process ASGI transport whose scope carries that user under
:data:`IN_PROCESS_USER`, which the session middleware takes as the request's user. No
HTTP request can set an ASGI scope key, so this is not a way in from outside.

The user travels from the caller to the transport in a context variable (:func:`running_as`):
the console's tools share one HTTP client, and the call runs in the caller's task, so the
variable is what tells one call's user from another's.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from contextvars import ContextVar
from typing import Any

#: The ASGI scope key carrying the already-authenticated user of an in-process call.
IN_PROCESS_USER = "nannos.in_process_user"

_current_user: ContextVar[Any] = ContextVar("nannos_in_process_user", default=None)


@contextlib.contextmanager
def running_as(user: Any) -> Iterator[None]:
    """In-process calls made inside this block run as ``user`` (see the module docstring)."""
    token = _current_user.set(user)
    try:
        yield
    finally:
        _current_user.reset(token)


def in_process_user() -> Any:
    """The user an in-process call runs as, or None outside :func:`running_as`."""
    return _current_user.get()


def as_caller(app: Any) -> Any:
    """``app`` with each request running as the :func:`running_as` user, when there is one."""

    async def asgi(scope: dict, receive: Any, send: Any) -> None:
        user = _current_user.get()
        if user is not None and scope.get("type") == "http":
            scope = {**scope, IN_PROCESS_USER: user}
        await app(scope, receive, send)

    return asgi
