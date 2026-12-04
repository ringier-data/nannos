"""Calling this backend's own routes in process, as a user it has already authenticated.

The MCP front door runs console tools (the routes fastapi_mcp exposes) for an outside
chat client. The client's token is for the front door alone and must not reach the
console's bearer validation; the front door has already resolved the user from it. So the
route is called over an in-process ASGI transport whose scope carries that user under
:data:`IN_PROCESS_USER`, which the session middleware takes as the request's user. No
HTTP request can set an ASGI scope key, so this is not a way in from outside.
"""

from __future__ import annotations

from typing import Any

#: The ASGI scope key carrying the already-authenticated user of an in-process call.
IN_PROCESS_USER = "nannos.in_process_user"


def as_user(app: Any, user: Any) -> Any:
    """``app`` with every request running as ``user`` (see the module docstring)."""

    async def asgi(scope: dict, receive: Any, send: Any) -> None:
        if scope.get("type") == "http":
            scope = {**scope, IN_PROCESS_USER: user}
        await app(scope, receive, send)

    return asgi
