"""Admin API for MCP servers registered through a tool gateway (ADR-0018).

``/api/v1/admin/mcp-servers``:
  GET    ""             — every server the admin-capable gateways serve, with its login and grants,
                          and which gateways accept registrations
  POST   ""             — register a server: at its gateway, its per-user login, its grants
  GET    /{name}        — one server
  PATCH  /{name}        — change it (name and gateway are fixed)
  DELETE /{name}        — withdraw access, remove the login (users' connections revoked), remove it
                          at the gateway
  POST   /{name}/test   — list its tools through the gateway, as the calling admin (and remember them)
  GET    /{name}/tools  — the tools it last listed, and when (no live call)
  POST   /discover      — probe a URL and suggest the form's fields (registers nothing)
  POST   /redirect-uri  — reserve the redirect URI of a login that does not exist yet (stores nothing)
  GET    /gatana-servers — the servers Gatana serves, as the admin's Gatana account sees them
                          (``access=true``: and which synced Nannos groups may use each; cached)
  PUT    /{name}/content-logging — log its tool calls' arguments and results (PII masked) for
                          1, 4 or 24 hours, then metadata only again (ADR-0018 Amendment 3)
  DELETE /{name}/content-logging — end that session now
  PUT    /{name}/access/{group_id} — let a group use the server (every tool, or the listed ones)
  DELETE /{name}/access/{group_id} — withdraw that

Who may call them (ADR-0019, "MCP servers"): a platform administrator every route; anyone else
by a resource grant on the server (or on ``*``), held by them, one of their groups or their
service account. ``viewer`` reads the server and its tools; ``maintainer`` also changes its
description and transport, its URL while it sends no credential, and tests it; ``owner`` also
changes how it signs in (auth, shared key, per-user login), who may use it, and removes it.
Registering, discovery and the Gatana and content-logging routes stay with administrators. The
listing shows a grant holder the servers it holds a role on.

Routes tagged ``public`` are the supported API for CLIs and CI. Every write is audited through
the grant and connection-server repositories. Secrets in a request (shared header values, an
OAuth client secret) are write-only and never logged, nor ever returned.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Request, status
from ringier_a2a_sdk.tools import GatanaGateway

from ..db.session import DbSession
from ..dependencies import McpServerCaller, mcp_server_lister, require_admin, require_mcp_server_role
from ..models.mcp_server_admin import (
    GatewayMcpServer,
    GatewayMcpServerGrantView,
    GatewayMcpServerContentLoggingEnable,
    GatewayMcpServerCreate,
    GatewayMcpServerDiscoverRequest,
    GatewayMcpServerDiscovery,
    GatanaServerList,
    GatewayMcpServerList,
    GatewayMcpServerRedirectUri,
    GatewayMcpServerRemoval,
    GatewayMcpServerTestResult,
    GatewayMcpServerToolList,
    GatewayMcpServerUpdate,
)
from ..models.service_account import GrantRole
from ..models.tool_access import ToolServerGrantWrite
from ..models.user import User
from ..services.gatana_server_overview import GatanaServerOverview
from ..services.mcp_server_admin import McpServerAdminError, McpServerAdminService
from ..services.tool_gateways import registry
from ..utils.gatana_auth import get_gatana_token

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/admin/mcp-servers", tags=["admin-mcp-servers"])

#: Route tags of the supported API subset (ADR-0019).
PUBLIC = ["public"]
viewer = require_mcp_server_role(GrantRole.VIEWER)
maintainer = require_mcp_server_role(GrantRole.MAINTAINER)
owner = require_mcp_server_role(GrantRole.OWNER)


def _service(request: Request) -> McpServerAdminService:
    service = getattr(request.app.state, "mcp_server_admin_service", None)
    if service is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Server admin is not available",
        )
    return service


def _refused(e: McpServerAdminError) -> HTTPException:
    return HTTPException(status_code=e.status_code, detail=e.detail)


@router.get("", response_model=GatewayMcpServerList, operation_id="list_mcp_servers", tags=PUBLIC)
async def list_mcp_servers(
    request: Request, db: DbSession, visible: set[str] | None = Depends(mcp_server_lister)
) -> GatewayMcpServerList:
    """Every server the admin-capable gateways serve, with its sign-in and who may use it. A
    caller that is no administrator sees the servers it holds a role on."""
    service = _service(request)
    if visible is not None and not visible:
        # No role on any server: nothing to show, so no gateway is read for it.
        return GatewayMcpServerList(gateways=service.gateways(), servers=[])
    try:
        listing = await service.list(db)
    except McpServerAdminError as e:
        raise _refused(e) from None
    if visible is not None:
        listing.servers = [s for s in listing.servers if s.name in visible]
    return listing


@router.post(
    "",
    response_model=GatewayMcpServer,
    status_code=status.HTTP_201_CREATED,
    operation_id="create_mcp_server",
    tags=PUBLIC,
)
async def create_mcp_server(
    body: GatewayMcpServerCreate,
    request: Request,
    db: DbSession,
    admin: User = Depends(require_admin),
) -> GatewayMcpServer:
    """Register a server at its gateway, with its per-user login and the groups that may use it,
    in one call. Administrators only: a grant is on a server that exists."""
    try:
        return await _service(request).create(db, admin, body)
    except McpServerAdminError as e:
        raise _refused(e) from None


@router.post("/discover", response_model=GatewayMcpServerDiscovery, operation_id="discover_mcp_server", tags=PUBLIC)
async def discover_mcp_server(
    body: GatewayMcpServerDiscoverRequest, request: Request, _: User = Depends(require_admin)
) -> GatewayMcpServerDiscovery:
    """Probe a server's URL and suggest the form's fields (transport, name, login, OAuth
    endpoints, scopes, a tool preview). Registers nothing."""
    try:
        return await _service(request).discover(body.url)
    except McpServerAdminError as e:
        raise _refused(e) from None


@router.post(
    "/redirect-uri",
    response_model=GatewayMcpServerRedirectUri,
    operation_id="reserve_mcp_server_redirect_uri",
    tags=PUBLIC,
)
async def reserve_mcp_server_redirect_uri(
    request: Request, _: User = Depends(require_admin)
) -> GatewayMcpServerRedirectUri:
    """A redirect URI for a per-user login that does not exist yet: show it to copy into the
    provider's OAuth app, and send its ``callback_id`` with the login. Keyed on an opaque id,
    never the server's name, and fixed once the login is created. Stores nothing."""
    return _service(request).reserve_redirect_uri()


@router.get("/gatana-servers", response_model=GatanaServerList)
async def list_gatana_servers(
    request: Request,
    admin: User = Depends(require_admin),
    access: bool = False,
    refresh: bool = False,
) -> GatanaServerList:
    """The servers Gatana serves, read-only, as the calling admin's own Gatana login lists them.

    ``access=true`` adds which Nannos groups (synced to Gatana) may use each one: one Gatana
    access-preview call per synced group, never one per server. Answers are cached per admin
    for a short while; ``refresh=true`` reads Gatana again (the page's manual refresh). A failed
    read is a status (``unauthorized`` / ``unreachable``), never an empty list. The console's
    own servers are listed by ``GET /api/v1/admin/mcp-servers``, which never waits on Gatana.
    """
    gatana = next((g for g in registry() if isinstance(g, GatanaGateway)), None)
    if gatana is None:
        return GatanaServerList(
            available=False, status="not_configured", detail="Gatana is not configured on this deployment."
        )
    overview = getattr(request.app.state, "gatana_server_overview", None)
    if not isinstance(overview, GatanaServerOverview):
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Gatana overview is not available")
    return await overview.read(
        admin_id=admin.id,
        token_for=lambda: get_gatana_token(request, admin),
        gateway=gatana,
        access=access,
        refresh=refresh,
    )


@router.get("/{name}", response_model=GatewayMcpServer, operation_id="get_mcp_server", tags=PUBLIC)
async def get_mcp_server(
    name: str, request: Request, db: DbSession, _: McpServerCaller = Depends(viewer)
) -> GatewayMcpServer:
    """One server: its gateway, URL, how it signs in (header names, never values; whether a
    client secret is stored, never the secret) and who may use it. ``viewer``."""
    try:
        return await _service(request).get(db, name)
    except McpServerAdminError as e:
        raise _refused(e) from None


@router.patch("/{name}", response_model=GatewayMcpServer, operation_id="update_mcp_server", tags=PUBLIC)
async def update_mcp_server(
    name: str,
    body: GatewayMcpServerUpdate,
    request: Request,
    db: DbSession,
    caller: McpServerCaller = Depends(maintainer),
) -> GatewayMcpServer:
    """Change a server (its name and gateway are fixed). ``maintainer``: name, description,
    transport, and the URL while the server sends no credential. ``owner``: also ``auth``,
    ``shared_headers``, ``login``, and the URL of a server that sends one."""
    try:
        return await _service(request).update(db, caller.user, name, body, owner=caller.role is GrantRole.OWNER)
    except McpServerAdminError as e:
        raise _refused(e) from None


@router.delete("/{name}", response_model=GatewayMcpServerRemoval, operation_id="delete_mcp_server", tags=PUBLIC)
async def delete_mcp_server(
    name: str, request: Request, db: DbSession, caller: McpServerCaller = Depends(owner)
) -> GatewayMcpServerRemoval:
    """Remove a server: access withdrawn, sign-ins revoked and deleted, then removed at the
    gateway, and then the roles granted on it. Says how each step went; a gateway that keeps the
    server is a partial result (``gateway_removed: false``), not an error — removing again
    retries it. ``owner``."""
    try:
        return await _service(request).delete(db, caller.user, name)
    except McpServerAdminError as e:
        raise _refused(e) from None


@router.get("/{name}/tools", response_model=GatewayMcpServerToolList, operation_id="list_mcp_server_tools", tags=PUBLIC)
async def list_mcp_server_tools(
    name: str, request: Request, db: DbSession, _: McpServerCaller = Depends(viewer)
) -> GatewayMcpServerToolList:
    """The server's last listed tools and when, without listing it live. ``viewer``."""
    try:
        return await _service(request).cached_tools(db, name)
    except McpServerAdminError as e:
        raise _refused(e) from None


@router.post("/{name}/test", response_model=GatewayMcpServerTestResult, operation_id="test_mcp_server", tags=PUBLIC)
async def test_mcp_server(
    name: str, request: Request, db: DbSession, caller: McpServerCaller = Depends(maintainer)
) -> GatewayMcpServerTestResult:
    """List the server's tools through its gateway now, as the caller (a server with per-user
    sign-in needs the caller's own connection), and remember them. ``maintainer``."""
    try:
        return await _service(request).test(db, caller.user, name)
    except McpServerAdminError as e:
        raise _refused(e) from None


@router.put(
    "/{name}/access/{group_id}",
    response_model=GatewayMcpServerGrantView,
    operation_id="put_mcp_server_access",
    tags=PUBLIC,
)
async def put_mcp_server_access(
    name: str,
    group_id: int,
    body: ToolServerGrantWrite,
    request: Request,
    db: DbSession,
    caller: McpServerCaller = Depends(owner),
) -> GatewayMcpServerGrantView:
    """Let a group use the server: every tool (``tools`` null) or the listed upstream tools,
    replacing what it had. ``owner``."""
    try:
        return await _service(request).grant_access(db, caller.user, name, group_id, body.tools)
    except McpServerAdminError as e:
        raise _refused(e) from None


@router.delete(
    "/{name}/access/{group_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    operation_id="delete_mcp_server_access",
    tags=PUBLIC,
)
async def delete_mcp_server_access(
    name: str, group_id: int, request: Request, db: DbSession, caller: McpServerCaller = Depends(owner)
) -> None:
    """Withdraw a group's use of the server. ``owner``."""
    try:
        await _service(request).withdraw_access(db, caller.user, name, group_id)
    except McpServerAdminError as e:
        raise _refused(e) from None


@router.put("/{name}/content-logging", response_model=GatewayMcpServer)
async def enable_mcp_server_content_logging(
    name: str,
    body: GatewayMcpServerContentLoggingEnable,
    request: Request,
    db: DbSession,
    admin: User = Depends(require_admin),
) -> GatewayMcpServer:
    """Log this server's tool-call arguments and results, PII and secrets masked, for a short
    debugging session; it ends by itself. Audited (who, which server, until when)."""
    try:
        return await _service(request).enable_content_logging(db, admin, name, body.hours)
    except McpServerAdminError as e:
        raise _refused(e) from None


@router.delete("/{name}/content-logging", response_model=GatewayMcpServer)
async def disable_mcp_server_content_logging(
    name: str, request: Request, db: DbSession, admin: User = Depends(require_admin)
) -> GatewayMcpServer:
    """End this server's content-logging session now: metadata only again. Audited."""
    try:
        return await _service(request).disable_content_logging(db, admin, name)
    except McpServerAdminError as e:
        raise _refused(e) from None
