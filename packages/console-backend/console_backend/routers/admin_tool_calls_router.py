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
    user_id: list[str] = Query(default=[], description="Calls of one of these console users (repeat the key)."),
    user_id_not: list[str] = Query(default=[], alias="user_id__not", description="Calls of none of these users."),
    channel: list[str] = Query(default=[]),
    channel_not: list[str] = Query(default=[], alias="channel__not"),
    client: list[str] = Query(default=[], description="The outside apps' OAuth client ids."),
    client_not: list[str] = Query(default=[], alias="client__not"),
    server: list[str] = Query(default=[]),
    server_not: list[str] = Query(default=[], alias="server__not"),
    tool: list[str] = Query(default=[]),
    tool_not: list[str] = Query(default=[], alias="tool__not"),
    outcome: list[str] = Query(default=[]),
    outcome_not: list[str] = Query(default=[], alias="outcome__not"),
    conversation: list[str] = Query(default=[]),
    conversation_not: list[str] = Query(default=[], alias="conversation__not"),
    conversation_contains: str | None = Query(
        default=None, alias="conversation__contains", description="A substring of the conversation id."
    ),
    conversation_not_contains: str | None = Query(
        default=None, alias="conversation__not_contains", description="Not a substring of the conversation id."
    ),
    client_request: list[str] = Query(default=[]),
    client_request_not: list[str] = Query(default=[], alias="client_request__not"),
    client_request_contains: str | None = Query(
        default=None, alias="client_request__contains", description="A substring of the app's request id."
    ),
    client_request_not_contains: str | None = Query(
        default=None, alias="client_request__not_contains", description="Not a substring of the app's request id."
    ),
    script_id: list[str] = Query(default=[]),
    script_id_not: list[str] = Query(default=[], alias="script_id__not"),
    script_id_contains: str | None = Query(
        default=None, alias="script_id__contains", description="A substring of the code-mode script id."
    ),
    script_id_not_contains: str | None = Query(
        default=None, alias="script_id__not_contains", description="Not a substring of the code-mode script id."
    ),
    tool_set: list[str] = Query(default=[], description="Calls made through one of these tool sets (slugs)."),
    tool_set_not: list[str] = Query(default=[], alias="tool_set__not"),
    tool_set_contains: str | None = Query(
        default=None, alias="tool_set__contains", description="A substring of the tool set's slug."
    ),
    tool_set_not_contains: str | None = Query(
        default=None, alias="tool_set__not_contains", description="Not a substring of the tool set's slug."
    ),
    since: datetime | None = Query(default=None),
    until: datetime | None = Query(default=None),
    q: str | None = Query(default=None, description="A substring of the server or tool name."),
    limit: int = Query(default=50, ge=1, le=200),
    cursor: str | None = Query(default=None, description="``next_cursor`` of the previous page."),
) -> JSONResponse:
    """Tool calls the tool-gateway served, newest first, filtered as the parameters say. The
    parameters are documented here and passed on unchanged; the gateway applies them: a filter
    repeats its key for several values (any matches), its ``__not`` twin excludes, and the ids'
    ``__contains`` twin matches a substring (``__not_contains`` leaves it out). The gateway refuses an unknown parameter (400)."""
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
