"""Host tokens: what the token broker mints for an embedded host (ADR-0011 point 5).

A host token comes out of console-backend's own standard token exchange for a broker
client's own id. The broker asks for two audiences, the host's id and the console's, and for
the realm client scope ``nannos-embed-host``. That scope is an optional client scope of the
console's client only (the exchange's requester), so only the broker can obtain it. It is
the marker: the token is recognised by it, never by the shape of ``aud``.

A host token passes the console's audience rule, but it is accepted only on the routes the
embed SDK calls (``EMBED_HOST_ROUTES``). Elsewhere it is refused (enforce) or logged (report).
"""

from __future__ import annotations

from typing import Any

from ..config import config

#: The realm client scope that marks a host token (in the token's ``scope`` claim).
EMBED_HOST_SCOPE = "nannos-embed-host"

#: The route templates a host token is accepted on: what the embed SDK calls (conversation
#: list, rename and delete, feedback, message history, attachments) and the chat socket.
#: ``/api/v1/config`` needs no token.
SOCKET_ROUTE = "socket.io"
EMBED_HOST_ROUTES = frozenset(
    {
        "/api/v1/conversations/",
        "/api/v1/conversations/{conversation_id}",
        "/api/v1/conversations/{conversation_id}/feedback",
        "/api/v1/conversations/{conversation_id}/messages/{message_id}/feedback",
        "/api/v1/messages/{conversation_id}",
        "/api/v1/files/upload",
        SOCKET_ROUTE,
    }
)


def _scopes(scope: object) -> list[str] | None:
    """The scope values: a space-separated string (what Keycloak writes) or a list of them.
    None for any other shape."""
    if isinstance(scope, str):
        return scope.split()
    if isinstance(scope, (list, tuple)):
        return [part for item in scope if isinstance(item, str) for part in item.split()]
    return None


def is_embed_host_token(claims: dict[str, Any] | None) -> bool:
    """Whether a validated token is a host token: issued to the console's client (``azp``) and
    carrying the ``nannos-embed-host`` scope (an exact scope value). A console token whose
    ``scope`` has an unexpected shape counts as a host token: the marker only restricts, so an
    unreadable one fails closed."""
    if not claims or not config.oidc.client_id or claims.get("azp") != config.oidc.client_id:
        return False
    scope = claims.get("scope")
    if scope is None:
        return False
    values = _scopes(scope)
    return values is None or EMBED_HOST_SCOPE in values


def host_token_allowed_on(claims: dict[str, Any] | None, route: str | None) -> bool:
    """False only for a host token on a route outside ``EMBED_HOST_ROUTES`` (or no route)."""
    return not is_embed_host_token(claims) or route in EMBED_HOST_ROUTES
