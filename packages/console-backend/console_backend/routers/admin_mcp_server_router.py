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
  PUT    /{name}/content-logging — log its tool calls' arguments and results (PII masked) for
                          1, 4 or 24 hours, then metadata only again (ADR-0018 Amendment 3)
  DELETE /{name}/content-logging — end that session now

Every write is audited through the grant and connection-server repositories. Secrets in a
request (shared header values, an OAuth client secret) are write-only and never logged.
"""

from __future__ import annotations

import logging

import httpx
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
    GatanaServer,
    GatanaServerList,
    GatewayMcpServerList,
    GatewayMcpServerRedirectUri,
    GatewayMcpServerRemoval,
    GatewayMcpServerTestResult,
    GatewayMcpServerToolList,
    GatewayMcpServerUpdate,
)
from ..models.user import User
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
async def list_gatana_servers(request: Request, admin: User = Depends(require_admin)) -> GatanaServerList:
    """The servers Gatana serves, as the calling admin's Gatana account lists them: for the Add
    wizard's takeover warning and the group page's Gatana grants. One Gatana request per call
    (the console asks once per page or wizard, never per keystroke). Never a server another
    gateway serves."""
    gatana = next((g for g in registry() if isinstance(g, GatanaGateway)), None)
    if gatana is None:
        return GatanaServerList(available=False, detail="Gatana is not configured on this deployment.")
    token = await get_gatana_token(request, admin)
    try:
        servers = await gatana.list_servers_with_token(token)
    except httpx.HTTPStatusError as e:
        logger.warning("Gatana server list for admin %s answered %s", admin.id, e.response.status_code)
        return GatanaServerList(available=False, detail=f"Gatana answered HTTP {e.response.status_code}.")
    except httpx.HTTPError as e:
        logger.warning("Gatana server list for admin %s failed: %s", admin.id, type(e).__name__)
        return GatanaServerList(available=False, detail="Gatana could not be reached.")
    return GatanaServerList(
        available=True,
        servers=[
            GatanaServer(name=s.slug, description=s.description, visibility=s.visibility, enabled=s.enabled)
            for s in sorted(servers, key=lambda s: s.slug)
        ],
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
