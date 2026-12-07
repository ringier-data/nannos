"""The tool-gateway's tool-call log, for admins (ADR-0018 Amendment 10).

  GET /api/v1/admin/tool-calls — the query string passed on to the gateway's
                                 ``GET /api/v1/tool-calls``, its JSON answered as is

The log is the gateway's own data; console-backend reads it with its own client-credentials
token (``services/tool_call_log_client``). 404 when ``TOOL_GATEWAY_URL`` is unset, 502 when the
gateway (or the identity provider, for that token) cannot be reached.
"""

from __future__ import annotations

import logging
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse

from ..dependencies import require_admin
from ..models.tool_gateway import ToolCallFacets, ToolCallPage
from ..models.user import User
from ..services.tool_call_log_client import ToolCallLogClient, ToolCallLogUnavailable

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/admin/tool-calls", tags=["admin-tool-calls"])


def _client(request: Request) -> ToolCallLogClient:
    client = getattr(request.app.state, "tool_call_log_client", None)
    if client is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No tool-gateway is configured here")
    return client


@router.get(
    "",
    response_model=ToolCallPage,
    responses={
        404: {"description": "No tool-gateway is configured (TOOL_GATEWAY_URL)."},
        502: {"description": "The tool-gateway could not be reached."},
    },
)
async def list_tool_calls(
    request: Request,
    _admin: User = Depends(require_admin),
    user_id: str | None = Query(default=None),
    channel: str | None = Query(default=None),
    client: str | None = Query(default=None, description="The outside app's OAuth client id."),
    server: str | None = Query(default=None),
    tool: str | None = Query(default=None),
    outcome: str | None = Query(default=None),
    conversation: str | None = Query(default=None),
    client_request: str | None = Query(default=None),
    script_id: str | None = Query(default=None),
    since: datetime | None = Query(default=None),
    until: datetime | None = Query(default=None),
    q: str | None = Query(default=None, description="A substring of the server or tool name."),
    limit: int = Query(default=50, ge=1, le=200),
    cursor: str | None = Query(default=None, description="``next_cursor`` of the previous page."),
) -> JSONResponse:
    """Tool calls the tool-gateway served, newest first, filtered as the parameters say. The
    parameters are documented here and passed on unchanged; the gateway applies them."""
    log = _client(request)
    try:
        answer = await log.list_tool_calls(list(request.query_params.multi_items()))
    except ToolCallLogUnavailable as e:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(e)) from None
    return JSONResponse(content=answer.body, status_code=answer.status_code, headers={"Cache-Control": "no-store"})


@router.get(
    "/facets",
    response_model=ToolCallFacets,
    responses={
        404: {"description": "No tool-gateway is configured (TOOL_GATEWAY_URL)."},
        502: {"description": "The tool-gateway could not be reached."},
    },
)
async def tool_call_facets(
    request: Request,
    _admin: User = Depends(require_admin),
    since: datetime | None = Query(default=None),
    until: datetime | None = Query(default=None),
) -> JSONResponse:
    """The servers, tools, apps, channels and outcomes the log holds (default: its retention
    window), for the page's filters. Passed on to the gateway unchanged."""
    log = _client(request)
    try:
        answer = await log.facets(list(request.query_params.multi_items()))
    except ToolCallLogUnavailable as e:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(e)) from None
    return JSONResponse(content=answer.body, status_code=answer.status_code, headers={"Cache-Control": "no-store"})
