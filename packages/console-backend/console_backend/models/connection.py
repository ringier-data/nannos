"""Nannos-held connections (ADR-0018 point 4): each user's upstream OAuth connection to a
tool server, kept by console-backend.

Two kinds of data:

* **Connection servers** (admin data): which servers have their connections held here, and
  how their authorization server is reached: MCP OAuth discovery with dynamic client
  registration, or an OAuth client an admin registered with the upstream.
* **User connections**: one per (user, server). The refresh token never leaves
  console-backend; Nannos services ask for a short-lived access token.

``NeedCredentials`` (the 409 body of the access-token route) is Contract 2 itself,
``ringier_a2a_sdk.auth.need_credentials``: the agents read it back with the same model.
"""

from __future__ import annotations

import re
import secrets
from datetime import datetime
from enum import StrEnum
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, field_validator

#: A server slug: what tool identity (``<server>/<tool>``) and the routes name a server by.
#: Mirrors the database CHECK on ``connection_servers.server``.
SERVER_SLUG_PATTERN = r"^[a-z0-9][a-z0-9_-]{0,62}$"
_SERVER_SLUG_RE = re.compile(SERVER_SLUG_PATTERN)

AuthMode = Literal["mcp_oauth", "preregistered"]
TokenEndpointAuthMethod = Literal["none", "client_secret_post", "client_secret_basic"]
#: Who holds a connection (Contract 2/3 ``holder``).
Holder = Literal["gateway", "nannos"]


def is_server_slug(value: str) -> bool:
    return bool(_SERVER_SLUG_RE.match(value or ""))


#: The immutable id a server's OAuth redirect URI is keyed on (migration 125):
#: ``<console>/api/v1/connections/callback/<callback_id>``. Opaque and random, never the
#: name, so a rename would not invalidate the URLs registered at providers. Mirrors the
#: database CHECK on ``connection_servers.callback_id``.
CALLBACK_ID_PATTERN = r"^cs_[0-9a-f]{32}$"
_CALLBACK_ID_RE = re.compile(CALLBACK_ID_PATTERN)


def new_callback_id() -> str:
    """A fresh callback id (128 random bits), the shape the database generates."""
    return f"cs_{secrets.token_hex(16)}"


def is_callback_id(value: str) -> bool:
    return bool(_CALLBACK_ID_RE.match(value or ""))


def _check_url(value: str | None) -> str | None:
    """Absolute http(s) with a host and no credentials. Whether plain http is allowed is an
    environment question the admin router answers. Errors name the problem, never the
    value: these models' errors go back through the API and into logs."""
    if value is None:
        return None
    candidate = value.strip()
    parts = urlsplit(candidate)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("must be an absolute http(s) URL")
    if "@" in parts.netloc:
        raise ValueError("must not carry credentials")
    if parts.fragment:
        raise ValueError("must not carry a fragment")
    return candidate


def check_client_secret(value: str | None) -> None:
    """The client secret's shape, reported without the value."""
    if value is not None and not (1 <= len(value) <= 4096):
        raise ValueError("client_secret must be 1 to 4096 characters")


#: The client authentications that need a client secret.
SECRET_AUTH_METHODS = ("client_secret_post", "client_secret_basic")


def default_auth_method(has_secret: bool, supported: list[str] | None = None) -> str:
    """The token-endpoint authentication for a client: from the provider's
    ``token_endpoint_auth_methods_supported`` when it says (a secret-based one for a client
    with a secret, ``none`` only for a public client), else RFC 8414's default,
    ``client_secret_basic``, for a client with a secret."""
    if not has_secret:
        return "none"
    for method in ("client_secret_post", "client_secret_basic"):
        if supported and method in supported:
            return method
    return "client_secret_basic"


def check_auth_method(method: str | None, has_secret: bool) -> None:
    """A method that contradicts the secret. Names the field, never a value."""
    if method == "none" and has_secret:
        raise ValueError(
            "token_endpoint_auth_method: none is for a public client without a secret; "
            "choose client_secret_post or client_secret_basic, or remove the client secret"
        )
    if method in SECRET_AUTH_METHODS and not has_secret:
        raise ValueError(f"token_endpoint_auth_method: {method} needs a client secret")


def _clean_scopes(values: list[str] | None) -> list[str] | None:
    if values is None:
        return None
    seen: list[str] = []
    for raw in values:
        scope = raw.strip()
        if not scope or any(ch.isspace() for ch in scope):
            raise ValueError("each scope must be one non-empty token without spaces")
        if scope not in seen:
            seen.append(scope)
    return seen


# --------------------------------------------------------------------- servers (admin)


class _ServerFields(BaseModel):
    display_name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    resource_url: str | None = Field(default=None, max_length=2048)
    client_id: str | None = Field(default=None, min_length=1, max_length=512)
    #: Write-only. Stored KMS-encrypted; never returned, never audited. Deliberately
    #: without field constraints: a request-validation error echoes the offending input
    #: back, so the secret is checked by ``check_client_secret`` instead.
    client_secret: str | None = None
    authorize_url: str | None = Field(default=None, max_length=2048)
    token_url: str | None = Field(default=None, max_length=2048)
    revocation_url: str | None = Field(default=None, max_length=2048)
    token_endpoint_auth_method: TokenEndpointAuthMethod | None = None
    scopes: list[str] | None = Field(default=None, max_length=100)
    enabled: bool | None = None

    _urls = field_validator("resource_url", "authorize_url", "token_url", "revocation_url")(_check_url)
    _scopes = field_validator("scopes")(_clean_scopes)


class ConnectionServerCreate(_ServerFields):
    """Admin request body: hold the connections of one server in Nannos."""

    server: str = Field(min_length=1, max_length=63, pattern=SERVER_SLUG_PATTERN)
    display_name: str = Field(min_length=1, max_length=200)
    auth_mode: AuthMode
    callback_id: str | None = Field(
        default=None,
        pattern=CALLBACK_ID_PATTERN,
        description=(
            "The id reserved for this server's redirect URI (POST /api/v1/admin/mcp-servers/redirect-uri), "
            "when an OAuth app was registered at the provider with it before the server existed. "
            "Omitted: a new one is generated. Never changes afterwards."
        ),
    )

    def check_mode_requirements(self) -> None:
        """What the mode needs. Not a model validator on purpose: a model-level validation
        error echoes the whole body, client secret included. Raises ValueError naming
        fields only."""
        check_client_secret(self.client_secret)
        if self.auth_mode == "mcp_oauth" and not self.resource_url:
            raise ValueError("resource_url is required for auth_mode mcp_oauth")
        if self.auth_mode == "preregistered":
            missing = [f for f in ("client_id", "authorize_url", "token_url") if not getattr(self, f)]
            if missing:
                raise ValueError(f"required for auth_mode preregistered: {', '.join(missing)}")
            check_auth_method(self.token_endpoint_auth_method, bool(self.client_secret))


class ConnectionServerUpdate(_ServerFields):
    """Admin request body for a partial update. The slug and the mode are fixed: every
    user's connection is keyed by the slug, and a mode change is a new server. An explicit
    null clears ``description``, ``revocation_url`` or ``client_secret``; an omitted field
    keeps its value."""

    auth_mode: AuthMode | None = Field(
        default=None,
        description=(
            "A different mode switches the server's OAuth client. Users' connections are kept when "
            "the authorization server and the client stay the same; otherwise the change needs "
            "confirm_reconnect, and every connected user must connect again."
        ),
    )
    #: Confirms that a mode change which invalidates users' connections may revoke them.
    confirm_reconnect: bool = False


class ConnectionServer(BaseModel):
    """A Nannos-held server as the admin API returns it. The client secret never is."""

    id: int
    server: str
    #: The immutable id of the server's redirect URI.
    callback_id: str
    #: The redirect URI every upstream registration must allow:
    #: ``<console>/api/v1/connections/callback/<callback_id>``.
    redirect_uri: str
    display_name: str
    description: str | None = None
    auth_mode: AuthMode
    resource_url: str | None = None
    client_id: str | None = None
    has_client_secret: bool = False
    authorize_url: str | None = None
    token_url: str | None = None
    revocation_url: str | None = None
    token_endpoint_auth_method: TokenEndpointAuthMethod
    scopes: list[str] = Field(default_factory=list)
    enabled: bool
    #: For mcp_oauth: when discovery and dynamic registration last succeeded; None until
    #: the first user connects, or after a reset.
    registered_at: datetime | None = None
    #: How many users hold a connection (any state) to this server.
    connection_count: int = 0
    #: Of those, how many are usable, and how many expired (the user must connect again).
    connected_count: int = 0
    expired_count: int = 0
    created_by: str
    created_at: datetime
    updated_at: datetime


class ConnectionServerListResponse(BaseModel):
    #: Each with the redirect URI its upstream registration must allow.
    servers: list[ConnectionServer]


# ------------------------------------------------------------------- user connections


class ConnectionState(StrEnum):
    CONNECTED = "connected"
    NOT_CONNECTED = "not_connected"
    EXPIRED = "expired"


class UserConnection(BaseModel):
    """One server in the signed-in user's connections list (Contract 3)."""

    server: str
    display_name: str
    description: str | None = None
    state: ConnectionState
    holder: Holder = "nannos"
    connected_at: datetime | None = None
    #: When the connection is known to lapse: the refresh token's expiry when the
    #: authorization server states it, else the access token's when there is no refresh
    #: token. None when nothing is known (the usual case).
    expires_hint: datetime | None = None
    #: Whether one of the user's groups grants the server. A server no group grants is
    #: listed only while the user still holds a connection to it (so they can remove it).
    available: bool = True


class DisconnectResult(BaseModel):
    server: str
    #: True when the authorization server confirmed the revocation, False when it failed
    #: (the connection is deleted here regardless), None when it offers no revocation.
    revoked: bool | None


class AccessTokenRequest(BaseModel):
    """Body of the service-to-service access-token call. All optional."""

    #: The upstream tool the token is for; echoed in a NeedCredentials answer.
    tool: str | None = Field(default=None, max_length=256)
    #: Ask for a token minted now: the tool server rejected the one it was given. Ignored
    #: when the cached token was minted in the last few seconds (a concurrent caller
    #: already refreshed it).
    force_refresh: bool = False
    #: The token returned stays valid at least this long, or a fresh one is minted.
    min_ttl_seconds: int = Field(default=60, ge=0, le=600)


class AccessTokenResponse(BaseModel):
    access_token: str
    token_type: Literal["Bearer"] = "Bearer"
    #: None when the authorization server did not say (the token is then used until a
    #: tool server rejects it).
    expires_at: datetime | None = None
    expires_in: int | None = None
    scopes: list[str] = Field(default_factory=list)
