"""The LiteLLM tool gateway's per-user key, for Nannos services (ADR-0018 Amendment 1).

  POST /api/v1/tool-gateway/litellm/key — the calling service's user's LiteLLM virtual key
                                          and the servers their grant names, minted on the
                                          user's first need
  GET  /api/v1/tool-gateway/litellm/content-logging — for the proxy itself: the servers whose
                                          tool-call content is being logged, until when
                                          (ADR-0018 Amendment 3; the gateway's service secret)

Authenticated exactly like the connections ``access-token`` route
(``require_connection_caller``): the USER's token, exchanged for this backend's audience by
a Nannos service whose ``azp`` is in ``CONNECTIONS_TOKEN_CALLERS``. A browser session's token
and a service's own client-credentials token are refused, so a leaked service secret alone
reaches no one's key. The answer is never cached by intermediaries (``no-store``); the
caller caches it for ``cache_seconds``.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from fastapi.responses import JSONResponse

from ..db.session import DbSession
from ..models.tool_access import LiteLLMContentLogging, LiteLLMContentLoggingSession, LiteLLMKeyResponse
from ..services.tool_access_service import ToolAccessError, ToolAccessService
from .connection_router import ConnectionCaller, require_connection_caller
from .usage_router import _verify_gateway_token

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/tool-gateway", tags=["tool-gateway"])

_NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}


def _service(request: Request) -> ToolAccessService:
    service = getattr(request.app.state, "tool_access_service", None)
    if service is None or not service.enabled:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="The LiteLLM tool gateway is not used here")
    return service


@router.post(
    "/litellm/key",
    response_model=LiteLLMKeyResponse,
    responses={
        403: {"description": "Not a Nannos service acting for an active user."},
        404: {"description": "This deployment does not route tools through LiteLLM."},
        503: {"description": "The proxy could not be reached; try again."},
    },
)
async def litellm_key(
    request: Request,
    db: DbSession,
    caller: ConnectionCaller = Depends(require_connection_caller),
) -> JSONResponse:
    """The user's LiteLLM key (confined to the MCP routes, no models) and their servers."""
    service = _service(request)
    try:
        result = await service.access_for(db, caller.user)
    except ToolAccessError as e:
        await db.rollback()
        raise HTTPException(status_code=e.status_code, detail=str(e)) from e
    await db.commit()
    logger.debug("LiteLLM key handed to %s for user %s", caller.client_id, caller.user.id)
    return JSONResponse(content=result.model_dump(mode="json"), headers=_NO_STORE)


@router.get(
    "/litellm/content-logging",
    response_model=LiteLLMContentLogging,
    responses={401: {"description": "Not the gateway's service secret."}},
)
async def litellm_content_logging(
    request: Request, db: DbSession, authorization: str = Header(default="")
) -> JSONResponse:
    """The servers whose tool-call content the proxy logs (masked) right now, by LiteLLM name,
    each until when. Every other server: metadata only. Read by the proxy's callback."""
    _verify_gateway_token(authorization)
    service = getattr(request.app.state, "mcp_server_admin_service", None)
    sessions = await service.content_logging_sessions(db) if service is not None else []
    body = LiteLLMContentLogging(
        servers=[LiteLLMContentLoggingSession(server=name, until=until) for name, until in sessions]
    )
    return JSONResponse(body.model_dump(mode="json"), headers=_NO_STORE)
