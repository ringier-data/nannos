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

Every write is audited through the grant and connection-server repositories. Secrets in a
request (shared header values, an OAuth client secret) are write-only and never logged.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Request, status
from ringier_a2a_sdk.tools import GatanaGateway

from ..db.session import DbSession
from ..dependencies import require_admin
from ..models.mcp_server_admin import (
    GatewayMcpServer,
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
from ..models.user import User
from ..services.gatana_server_overview import GatanaServerOverview
from ..services.mcp_server_admin import McpServerAdminError, McpServerAdminService
from ..services.tool_gateways import registry
from ..utils.gatana_auth import get_gatana_token

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/admin/mcp-servers", tags=["admin-mcp-servers"])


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


@router.get("", response_model=GatewayMcpServerList)
async def list_mcp_servers(request: Request, db: DbSession, _: User = Depends(require_admin)) -> GatewayMcpServerList:
    try:
        return await _service(request).list(db)
    except McpServerAdminError as e:
        raise _refused(e) from None


@router.post("", response_model=GatewayMcpServer, status_code=status.HTTP_201_CREATED)
async def create_mcp_server(
    body: GatewayMcpServerCreate,
    request: Request,
    db: DbSession,
    admin: User = Depends(require_admin),
) -> GatewayMcpServer:
    try:
        return await _service(request).create(db, admin, body)
    except McpServerAdminError as e:
        raise _refused(e) from None


@router.post("/discover", response_model=GatewayMcpServerDiscovery)
async def discover_mcp_server(
    body: GatewayMcpServerDiscoverRequest, request: Request, _: User = Depends(require_admin)
) -> GatewayMcpServerDiscovery:
    """Probe a server's URL and suggest the form's fields (transport, name, login, OAuth
    endpoints, scopes, a tool preview). Registers nothing."""
    try:
        return await _service(request).discover(body.url)
    except McpServerAdminError as e:
        raise _refused(e) from None


@router.post("/redirect-uri", response_model=GatewayMcpServerRedirectUri)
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


@router.get("/{name}", response_model=GatewayMcpServer)
async def get_mcp_server(
    name: str, request: Request, db: DbSession, _: User = Depends(require_admin)
) -> GatewayMcpServer:
    try:
        return await _service(request).get(db, name)
    except McpServerAdminError as e:
        raise _refused(e) from None


@router.patch("/{name}", response_model=GatewayMcpServer)
async def update_mcp_server(
    name: str,
    body: GatewayMcpServerUpdate,
    request: Request,
    db: DbSession,
    admin: User = Depends(require_admin),
) -> GatewayMcpServer:
    try:
        return await _service(request).update(db, admin, name, body)
    except McpServerAdminError as e:
        raise _refused(e) from None


@router.delete("/{name}", response_model=GatewayMcpServerRemoval)
async def delete_mcp_server(
    name: str, request: Request, db: DbSession, admin: User = Depends(require_admin)
) -> GatewayMcpServerRemoval:
    """Remove a server: access withdrawn, sign-ins revoked and deleted, then removed at the
    gateway. Says how each step went; a gateway that keeps the server is a partial result
    (``gateway_removed: false``), not an error — removing again retries it."""
    try:
        return await _service(request).delete(db, admin, name)
    except McpServerAdminError as e:
        raise _refused(e) from None


@router.get("/{name}/tools", response_model=GatewayMcpServerToolList)
async def get_mcp_server_tools(
    name: str, request: Request, db: DbSession, _: User = Depends(require_admin)
) -> GatewayMcpServerToolList:
    """The server's last listed tools and when, without listing it live."""
    try:
        return await _service(request).cached_tools(db, name)
    except McpServerAdminError as e:
        raise _refused(e) from None


@router.post("/{name}/test", response_model=GatewayMcpServerTestResult)
async def test_mcp_server(
    name: str, request: Request, db: DbSession, admin: User = Depends(require_admin)
) -> GatewayMcpServerTestResult:
    try:
        return await _service(request).test(db, admin, name)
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
