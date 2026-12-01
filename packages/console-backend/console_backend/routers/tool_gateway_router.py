"""The LiteLLM tool gateway's per-user key, for Nannos services (ADR-0018 Amendment 1).

  POST /api/v1/tool-gateway/litellm/key — the calling service's user's LiteLLM virtual key
                                          and the servers their grant names, minted on the
                                          user's first need

Authenticated exactly like the connections ``access-token`` route
(``require_connection_caller``): the USER's token, exchanged for this backend's audience by
a Nannos service whose ``azp`` is in ``CONNECTIONS_TOKEN_CALLERS``. A browser session's token
and a service's own client-credentials token are refused, so a leaked service secret alone
reaches no one's key. The answer is never cached by intermediaries (``no-store``); the
caller caches it for ``cache_seconds``.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse

from ..db.session import DbSession
from ..models.tool_access import LiteLLMKeyResponse
from ..services.tool_access_service import ToolAccessError, ToolAccessService
from .connection_router import ConnectionCaller, require_connection_caller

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
