"""The LiteLLM tool gateway's per-user key, for Nannos services (ADR-0018 Amendment 1).

  POST /api/v1/tool-gateway/litellm/key — the calling service's user's LiteLLM virtual key
                                          and the servers their grant names, minted on the
                                          user's first need
  GET  /api/v1/tool-gateway/litellm/content-logging — for the proxy itself: the servers whose
                                          tool-call content is being logged, until when
                                          (ADR-0018 Amendment 3; the gateway's service secret)
  POST /api/v1/tool-gateway/front-door/token — for the tool-gateway service (the MCP front
                                          door, Amendment 10): an outside app's front-door
                                          token traded for the user's token with the
                                          gateway's audience

Authenticated exactly like the connections ``access-token`` route
(``require_connection_caller``): the USER's token, exchanged for this backend's audience by
a Nannos service whose ``azp`` is in ``CONNECTIONS_TOKEN_CALLERS``. A browser session's token
and a service's own client-credentials token are refused, so a leaked service secret alone
reaches no one's key. The answer is never cached by intermediaries (``no-store``); the
caller caches it for ``cache_seconds``.

The front-door trade is authenticated differently: the caller's OWN client-credentials token
(``azp`` in ``FRONT_DOOR_TOKEN_CALLERS``, audience this backend), plus the app's front-door
token in the body, which this backend validates itself (``services/front_door_token_service``).
Its refusals are ``{"code", "message"}``.
"""

from __future__ import annotations

import logging

from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse

from ..config import config
from ..db.session import DbSession
from ..dependencies import get_token_claims_from_request, own_client_credentials_client
from ..models.tool_access import LiteLLMContentLogging, LiteLLMContentLoggingSession, LiteLLMKeyResponse
from ..models.tool_gateway import FrontDoorTokenRequest, FrontDoorTokenResponse, ToolGatewayError
from ..services.front_door_token_service import FrontDoorTokenRefusal, FrontDoorTokenService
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
    min_ttl_seconds: Annotated[
        int | None,
        Query(
            ge=0,
            le=24 * 3600,
            description="Seconds the caller keeps the key without asking again (e.g. a voice call's "
            "longest duration): a key with less left is renewed into one that lasts that long, up to "
            "LITELLM_USER_KEY_MAX_MIN_TTL_SECONDS.",
        ),
    ] = None,
) -> JSONResponse:
    """The user's LiteLLM key (confined to the MCP routes, no models) and their servers."""
    service = _service(request)
    try:
        result = await service.access_for(db, caller.user, min_ttl_seconds=min_ttl_seconds)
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


# ------------------------------------------------------------------ front-door token trade


class _CallerRefused(Exception):
    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code, self.code, self.message = status_code, code, message


def _refusal(status_code: int, code: str, message: str) -> JSONResponse:
    headers = dict(_NO_STORE)
    if status_code == 401 and code == "caller_unauthenticated":
        headers["WWW-Authenticate"] = "Bearer"
    return JSONResponse({"code": code, "message": message}, status_code=status_code, headers=headers)


async def _front_door_caller(request: Request) -> str:
    """The client trading a front-door token: its own client-credentials token, addressed to
    this backend (``own_client_credentials_client``), of a client in ``FRONT_DOOR_TOKEN_CALLERS``.
    A person's token, even one issued to that client, is refused."""
    claims = await get_token_claims_from_request(request)
    if claims is None:
        raise _CallerRefused(401, "caller_unauthenticated", "Not authenticated")
    client_id = own_client_credentials_client(claims)
    if client_id is None or client_id not in config.tool_gateway.front_door_token_callers:
        logger.warning(
            "Front-door trade refused: not the own client-credentials token of an allowed caller (azp=%s)",
            claims.get("azp") or claims.get("client_id"),
        )
        raise _CallerRefused(
            403, "caller_forbidden", "Only the tool-gateway, with its own client-credentials token, may trade tokens"
        )
    return client_id


@router.post(
    "/front-door/token",
    response_model=FrontDoorTokenResponse,
    responses={
        401: {"model": ToolGatewayError, "description": "No caller token, or the front-door token is not valid."},
        403: {"model": ToolGatewayError, "description": "Not an allowed caller, or the user is not active."},
        404: {"model": ToolGatewayError, "description": "No Nannos user with that subject."},
        409: {"model": ToolGatewayError, "description": "The user must sign in to the console once."},
        502: {"model": ToolGatewayError, "description": "The identity provider could not be reached."},
    },
)
async def front_door_token(request: Request, db: DbSession, body: FrontDoorTokenRequest) -> JSONResponse:
    """Trade an outside app's front-door token for its user's token with the tool-gateway's
    audience, minted from the user's vaulted offline token. Audited per mint; never cached."""
    try:
        caller = await _front_door_caller(request)
    except _CallerRefused as e:
        return _refusal(e.status_code, e.code, e.message)
    service: FrontDoorTokenService = request.app.state.front_door_token_service
    try:
        result = await service.trade(db, body.token, caller=caller)
    except FrontDoorTokenRefusal as e:
        await db.rollback()
        return _refusal(e.status_code, e.code, e.message)
    return JSONResponse(content=result.model_dump(mode="json"), headers=_NO_STORE)
