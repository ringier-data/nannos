"""Admin models for MCP servers registered through a tool gateway (ADR-0018).

One request registers a server end to end: at the gateway that serves it, optionally its
Nannos-held per-user login (a connection server), and the groups that may use it.

Secrets — a shared key's header values, an OAuth client secret — are write-only: they go
to the gateway or the vault, are never returned, never logged and never echoed by a
validation error (no field constraints on them; checked in code, naming the field only).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator
from pydantic.json_schema import SkipJsonSchema

from .connection import CALLBACK_ID_PATTERN, AuthMode, TokenEndpointAuthMethod, _check_url, _clean_scopes

#: A server's name as Nannos knows it (tool keys are ``<name>/<tool>``). No ``_``: LiteLLM
#: refuses ``-`` in its names, so ``-`` is folded to ``_`` there and unfolded on the way
#: back, which only round-trips when the Nannos name has no ``_`` of its own.
MCP_SERVER_NAME_PATTERN = r"^[a-z0-9][a-z0-9-]{0,62}$"

McpServerAuth = Literal["none", "shared_key", "user_login"]
McpTransport = Literal["http", "sse"]
#: ``console``: registered here (editable); ``config``: from the gateway's configuration
#: file (read-only here; it wins over a same-named registration at LiteLLM).
McpServerSource = Literal["console", "config"]


class GatewayMcpServerLogin(BaseModel):
    """Each user's own login, held by Nannos: the server's connection server."""

    auth_mode: AuthMode
    resource_url: str | None = Field(default=None, max_length=2048)
    client_id: str | None = Field(default=None, min_length=1, max_length=512)
    #: Write-only. See the module docstring.
    client_secret: str | None = None
    authorize_url: str | None = Field(default=None, max_length=2048)
    token_url: str | None = Field(default=None, max_length=2048)
    revocation_url: str | None = Field(default=None, max_length=2048)
    token_endpoint_auth_method: TokenEndpointAuthMethod | None = None
    scopes: list[str] | None = Field(default=None, max_length=100)
    #: The redirect URI's id, reserved before the login exists
    #: (``POST /api/v1/admin/mcp-servers/redirect-uri``), so an OAuth app registered at the
    #: provider with that URI matches. Read only when the login is created; ignored after.
    callback_id: str | None = Field(default=None, pattern=CALLBACK_ID_PATTERN)

    _urls = field_validator("resource_url", "authorize_url", "token_url", "revocation_url")(_check_url)
    _scopes = field_validator("scopes")(_clean_scopes)


class GatewayMcpServerRedirectUri(BaseModel):
    """A redirect URI reserved for a login that does not exist yet: show ``redirect_uri`` to
    copy into the provider's OAuth app, and send ``callback_id`` with the login."""

    callback_id: str
    redirect_uri: str


class GatewayMcpServerGrant(BaseModel):
    """A group that may use the server: every tool (``tools`` null) or the listed ones."""

    group_id: int
    tools: list[str] | None = None

    @field_validator("tools")
    @classmethod
    def _check_tools(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        cleaned = list(dict.fromkeys(t.strip() for t in value if t and t.strip()))
        if not cleaned:
            raise ValueError("tools must name at least one tool, or be null for every tool")
        return cleaned


class _GatewayMcpServerFields(BaseModel):
    display_name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    url: str | None = Field(default=None, max_length=2048)
    transport: McpTransport | None = None
    auth: McpServerAuth | None = None
    #: Write-only header name -> value, sent by the gateway on every call (``shared_key``).
    #: Typed loosely on purpose: a request-validation error would echo a value back; the
    #: service checks it instead, naming the header only. See the module docstring.
    shared_headers: dict[str, Any] | None = None
    login: GatewayMcpServerLogin | None = None

    _url = field_validator("url")(_check_url)


class GatewayMcpServerCreate(_GatewayMcpServerFields):
    """Register a server at a gateway, with its login and grants."""

    name: str = Field(min_length=1, max_length=63, pattern=MCP_SERVER_NAME_PATTERN)
    gateway: str = Field(default="litellm", min_length=1, max_length=40)
    display_name: str = Field(min_length=1, max_length=200)
    url: str = Field(min_length=1, max_length=2048)
    transport: McpTransport = "http"
    auth: McpServerAuth = "none"
    #: Who may use it from the start. Later changes go through the per-grant routes
    #: (``/admin/groups/{group_id}/tool-grants/{server}``), never through an update.
    grants: list[GatewayMcpServerGrant] = Field(default_factory=list)


class GatewayMcpServerUpdate(_GatewayMcpServerFields):
    """A partial update. The name and the gateway are fixed (tool keys and users'
    connections are keyed by the name). ``shared_headers`` omitted keeps the stored ones;
    ``login`` given replaces the login settings (``client_secret`` omitted keeps the stored
    secret). Access is not part of an update: a details or login edit never rewrites who
    may use the server. Grants change one at a time through the per-grant routes."""

    #: Refused when given (the service names the field, never echoes its value); not in the
    #: schema. A stale client that still sends grants is told, not silently ignored.
    grants: SkipJsonSchema[Any] = Field(default=None, exclude=True)

    #: Confirms that switching the login's OAuth mode may make connected users connect again.
    confirm_reconnect: bool = False


class GatewayMcpServerGrantView(BaseModel):
    group_id: int
    group_name: str | None = None
    tools: list[str] | None = None
    #: How many people the grant reaches.
    member_count: int = 0


class GatewayMcpServerLoginView(BaseModel):
    """The connection server, without its secret."""

    connection_server_id: int
    #: Where the provider sends users back after they sign in (never changes).
    redirect_uri: str
    auth_mode: AuthMode
    enabled: bool
    resource_url: str | None = None
    client_id: str | None = None
    has_client_secret: bool = False
    authorize_url: str | None = None
    token_url: str | None = None
    revocation_url: str | None = None
    token_endpoint_auth_method: TokenEndpointAuthMethod | None = None
    scopes: list[str] = Field(default_factory=list)
    #: Users signed in now, and users whose sign-in expired (they must connect again).
    connected_users: int = 0
    expired_users: int = 0


#: How long a content-logging debug session may run, in hours (ADR-0018 Amendment 3).
ContentLoggingHours = Literal[1, 4, 24]


class GatewayMcpServerContentLogging(BaseModel):
    """A running debug session: the gateway logs this server's tool-call arguments and
    results, with PII and secrets masked, until ``until``. Absent = metadata only."""

    until: datetime
    enabled_by: str
    #: The admin's display name, for the page; the audit log keeps the id.
    enabled_by_name: str | None = None
    enabled_at: datetime


class GatewayMcpServerContentLoggingEnable(BaseModel):
    hours: ContentLoggingHours


class GatewayMcpServer(BaseModel):
    name: str
    gateway: str
    source: McpServerSource
    editable: bool
    display_name: str | None = None
    description: str | None = None
    url: str | None = None
    transport: str | None = None
    auth: McpServerAuth
    #: The names of the shared headers the gateway sends, never their values.
    shared_header_names: list[str] = Field(default_factory=list)
    login: GatewayMcpServerLoginView | None = None
    grants: list[GatewayMcpServerGrantView] = Field(default_factory=list)
    gateway_server_id: str | None = None
    updated_at: datetime | None = None
    #: Whether the gateway can log this server's tool-call content at all (LiteLLM only).
    content_logging_supported: bool = False
    content_logging: GatewayMcpServerContentLogging | None = None


class ToolGatewayInfo(BaseModel):
    name: str
    #: Whether servers can be registered at this gateway from the console.
    supports_admin: bool


class GatewayMcpServerList(BaseModel):
    gateways: list[ToolGatewayInfo]
    servers: list[GatewayMcpServer]


#: How a read of Gatana went: ``ok``; ``unauthorized`` (the admin's Gatana login lacks the rights,
#: 401/403, or no Gatana token could be had); ``unreachable`` (timeout, connection, 5xx or another
#: error); ``not_configured`` (no Gatana gateway on this deployment).
GatanaReadStatus = Literal["ok", "unauthorized", "unreachable", "not_configured"]


class GatanaServerGroup(BaseModel):
    """A Nannos group (synced to Gatana) whose Gatana team may use a server."""

    group_id: int
    name: str


class GatanaServer(BaseModel):
    """A server Gatana serves, as the calling admin's Gatana account sees it."""

    name: str
    description: str | None = None
    #: ``organization`` (everyone in the Gatana org) or ``private`` (its members only).
    visibility: str | None = None
    enabled: bool = True
    #: How users sign in, on the console's three labels, mapped from Gatana's authorization
    #: (method none: none; user-scoped credentials: user_login; one server-wide credential:
    #: shared_key). ``None`` when Gatana did not say ("Set in Gatana").
    auth: McpServerAuth | None = None
    #: The Nannos groups synced to Gatana whose team may use it (from Gatana's access preview
    #: per team). ``None`` when access was not asked for or could not be read (see
    #: ``GatanaServerList.access_status``): never an empty list for "unknown".
    groups: list[GatanaServerGroup] | None = None


class GatanaServerList(BaseModel):
    """The servers Gatana serves, for the console's admin pages, read with the calling admin's
    own Gatana login. ``available`` is false when the server list could not be had
    (``status`` and ``detail`` say why); ``servers`` is then empty and means nothing, never
    "Gatana serves nothing". Group access is read separately (``access_status``): a failure
    there leaves every server's ``groups`` unknown (``None``), never empty."""

    available: bool
    status: GatanaReadStatus = "ok"
    servers: list[GatanaServer] = Field(default_factory=list)
    detail: str | None = None
    #: Group access: ``None`` when not asked for.
    access_status: GatanaReadStatus | None = None
    access_detail: str | None = None
    #: How many Nannos groups are synced to Gatana (each costs one access-preview call).
    synced_groups: int = 0
    #: When this answer was read from Gatana (cached answers keep their time).
    fetched_at: datetime | None = None


class GatewayMcpServerTool(BaseModel):
    name: str
    description: str | None = None


class GatewayMcpServerToolList(BaseModel):
    """The server's last listed tools and when (``None`` until it was first listed)."""

    tools: list[GatewayMcpServerTool] = Field(default_factory=list)
    listed_at: datetime | None = None


class GatewayMcpServerRemoval(BaseModel):
    """How a removal went, step by step. ``gateway_removed`` false with an error: access
    and sign-ins are gone in Nannos, but the gateway kept the server (remove again)."""

    groups_withdrawn: int = 0
    signins_deleted: int = 0
    #: Revoked at the provider; the rest had no revocation URL or the provider refused.
    signins_revoked: int = 0
    gateway_removed: bool = True
    gateway_error: str | None = None


class GatewayMcpServerTestResult(BaseModel):
    ok: bool
    tools: list[GatewayMcpServerTool] = Field(default_factory=list)
    #: Why the test could not list tools; never a secret or a response body.
    error: str | None = None
    #: The server needs the testing admin's own login first (``user_login`` not connected).
    needs_login: bool = False
    connect_url: str | None = None
    elapsed_ms: int = 0


# --------------------------------------------------------------------- discovery (prefill only)


class GatewayMcpServerDiscoverRequest(BaseModel):
    url: str = Field(min_length=1, max_length=2048)


class GatewayMcpServerDiscoveryStep(BaseModel):
    step: str
    ok: bool
    #: Why, in our words: a status code or an error class, never a response body.
    detail: str


class GatewayMcpServerDiscoveredLogin(BaseModel):
    """What the server's OAuth metadata says, to prefill a per-user login."""

    #: ``mcp_oauth`` when the provider offers dynamic client registration, else
    #: ``preregistered`` (an OAuth app must be created at the provider).
    auth_mode: AuthMode
    resource_url: str | None = None
    resource_name: str | None = None
    authorization_server: str | None = None
    authorize_url: str | None = None
    token_url: str | None = None
    revocation_url: str | None = None
    token_endpoint_auth_methods: list[str] = Field(default_factory=list)
    registration_supported: bool = False
    scopes_supported: list[str] = Field(default_factory=list)
    #: For a pre-registered client with a secret: from ``token_endpoint_auth_methods``,
    #: else RFC 8414's default (``client_secret_basic``). ``None`` for ``mcp_oauth`` (the
    #: dynamic registration settles it).
    suggested_token_endpoint_auth_method: TokenEndpointAuthMethod | None = None


class GatewayMcpServerDiscovery(BaseModel):
    """A prefill for the form. Nothing is registered by discovering."""

    url: str
    transport: McpTransport | None = None
    server_name: str | None = None
    server_title: str | None = None
    suggested_name: str | None = None
    suggested_display_name: str | None = None
    #: ``None`` when discovery could not tell (see ``note``).
    auth: McpServerAuth | None = None
    note: str | None = None
    login: GatewayMcpServerDiscoveredLogin | None = None
    #: The tools a server without a login lists (a preview); ``None`` when not listed.
    tools: list[str] | None = None
    steps: list[GatewayMcpServerDiscoveryStep] = Field(default_factory=list)
