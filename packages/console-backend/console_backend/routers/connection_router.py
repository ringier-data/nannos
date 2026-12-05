"""Nannos-held connections (``/api/v1/connections``, ADR-0018 point 4, Contract 3).

Signed-in console user:
  GET    ""                       — the user's connection state per Nannos-held server
  DELETE /{server}                — disconnect (revoke upstream where supported)

Browser leg (the console session cookie; the user is sent to sign in first if needed):
  GET    /{server}/authorize      — start a connect; ``connect_url`` of a NeedCredentials
  GET    /callback/{callback_id}  — the authorization server's redirect target, keyed on the
                                    server's immutable callback id (never its name)

Service to service:
  POST   /{server}/access-token   — a short-lived upstream access token for a user, or a
                                    409 with a NeedCredentials body

How a service calls ``access-token``: with the user's own access token, exchanged for this
backend's audience (RFC 8693) by the calling service, which is how the orchestrator and
agent-runner already call console-backend on a user's behalf (``/mcp``, the per-turn
stamps). One issuer-signed token then says both things: ``azp`` is the calling service,
which must be one of ``CONNECTIONS_TOKEN_CALLERS``, and ``sub`` is the user. A browser
session's token (``azp`` = the console) and a service's own client-credentials token (no
user) are refused. So a leaked service secret alone reaches no one's upstream account: a
live token of the user is needed too.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from urllib.parse import quote, urlencode

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    HTTPException,
    Query,
    Request,
    status,
)
from fastapi.responses import JSONResponse, RedirectResponse
from ringier_a2a_sdk.auth.need_credentials import NeedCredentials

from ..config import config
from ..db.session import DbSession
from ..dependencies import (
    get_token_claims_from_request,
    require_auth,
    require_auth_or_bearer_token,
    token_is_service_account,
)
from ..models.connection import (
    AccessTokenRequest,
    AccessTokenResponse,
    DisconnectResult,
    UserConnection,
    is_server_slug,
)
from ..models.user import User, UserStatus
from ..services.connection_service import (
    ConnectionRefusal,
    ConnectionService,
    ConnectOutcome,
    UNKNOWN_SERVER,
    NeedCredentialsRefusal,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/connections", tags=["connections"])

_NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}


def _service(request: Request) -> ConnectionService:
    service = getattr(request.app.state, "connection_service", None)
    if service is None or not config.connections.enabled:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Connections are not enabled")
    return service


def _refused(e: ConnectionRefusal) -> HTTPException:
    return HTTPException(status_code=e.status_code, detail=e.detail)


def _impersonating(request: Request) -> bool:
    return getattr(request.state, "original_user", None) is not None


@dataclass(frozen=True)
class ConnectionCaller:
    """A Nannos service acting for a user."""

    user: User
    client_id: str


async def require_connection_caller(request: Request, db: DbSession) -> ConnectionCaller:
    """Accept the user's token exchanged for this backend by an allowed Nannos service."""
    claims = await get_token_claims_from_request(request)
    if claims is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated", headers={"WWW-Authenticate": "Bearer"}
        )
    caller = claims.get("azp") or claims.get("client_id")
    audiences = claims.get("aud") or []
    if isinstance(audiences, str):
        audiences = [audiences]
    if config.oidc.client_id not in audiences or caller not in config.connections.token_callers:
        logger.warning("access-token refused: caller azp=%s is not an allowed Nannos service", caller)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only a Nannos service acting for a user may ask for an upstream token",
        )
    if token_is_service_account(claims) or not claims.get("sub"):
        logger.warning("access-token refused: a service's own token from azp=%s names no user", caller)
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="The token must be a user's")
    user = await request.app.state.user_service.get_user_by_sub(db, claims["sub"])
    if user is None or user.status != UserStatus.ACTIVE:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Unknown or inactive user")
    return ConnectionCaller(user=user, client_id=str(caller))


@router.get("", response_model=list[UserConnection])
async def list_connections(
    request: Request,
    db: DbSession,
    user: User = Depends(require_auth_or_bearer_token),
) -> list[UserConnection]:
    """The signed-in user's state for every server whose connections Nannos holds and one
    of their groups grants. A server no group grants is listed only while the user still
    holds a connection to it, marked ``available: false``, so it can be removed. (The
    connect link itself works for any server: an authorization card names it.)"""
    connections = await _service(request).list_connections(db, user)
    tool_access = getattr(request.app.state, "tool_access_service", None)
    granted = await tool_access.granted_servers(db, user.id) if tool_access is not None else None
    if granted is None:
        return connections
    listed = []
    for connection in connections:
        if connection.server in granted:
            listed.append(connection)
        elif connection.state != "not_connected":
            listed.append(connection.model_copy(update={"available": False}))
    return listed


@router.get("/{server}/authorize", include_in_schema=True, response_class=RedirectResponse, status_code=303)
async def authorize(
    server: str,
    request: Request,
    db: DbSession,
    return_to: str | None = Query(default=None, max_length=2048),
) -> RedirectResponse:
    """Start connecting *server* for the signed-in user and send the browser upstream.

    Not signed in: the browser signs in to the console first and comes back here.
    ``return_to`` must be a page of this console (default: the Connections page); the
    browser lands there at the end with ``connection``, ``connection_status`` and, on
    failure, ``connection_error``.
    """
    service = _service(request)
    if not is_server_slug(server):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unknown server")
    try:
        target = service.validate_return_to(return_to)
    except ConnectionRefusal as e:
        raise _refused(e) from e

    user: User | None = getattr(request.state, "user", None)
    if user is None:
        here = f"{config.frontend_url}/api/v1/connections/{quote(server)}/authorize?{urlencode({'return_to': target})}"
        login = f"{config.frontend_url}/api/v1/auth/login?{urlencode({'redirectTo': here})}"
        return RedirectResponse(url=login, status_code=303)
    if _impersonating(request):
        # The upstream account would be the admin's, stored under someone else.
        return RedirectResponse(ConnectOutcome(server, target, None, False, "impersonation").redirect_url(), 303)
    if user.status != UserStatus.ACTIVE:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=f"User account is {user.status.value}")

    try:
        upstream = await service.begin_connect(db, user, server, target)
    except ConnectionRefusal as e:
        if e.status_code == 404:
            raise _refused(e) from e
        await db.rollback()
        return RedirectResponse(ConnectOutcome(server, target, user.id, False, e.code).redirect_url(), 303)
    # The connect in flight must exist before the authorization server sends the browser back.
    await db.commit()
    return RedirectResponse(url=upstream, status_code=303)


# Declared after ``/{server}/authorize``: a server named "callback" still authorizes there,
# and no callback id is ever "authorize" (they start with "cs_").
@router.get("/callback/{callback_id}", response_class=RedirectResponse, status_code=303)
async def callback(
    callback_id: str,
    request: Request,
    db: DbSession,
    background_tasks: BackgroundTasks,
    state: str | None = Query(default=None, max_length=512),
    code: str | None = Query(default=None, max_length=4096),
    error: str | None = Query(default=None, max_length=256),
) -> RedirectResponse:
    """The authorization server's redirect target. Registered upstream as
    ``<console>/api/v1/connections/callback/<callback_id>``: one redirect URI per server, on
    an id that never changes, so a login coming back on another server's URI is refused
    (RFC 9700 mix-up defense). ``error_description`` is ignored on purpose: upstream prose
    is never repeated to the user or logged."""
    service = _service(request)
    session_user: User | None = None if _impersonating(request) else getattr(request.state, "user", None)
    try:
        outcome = await service.complete_connect(
            db, callback_id=callback_id, session_user=session_user, state=state, code=code, error=error
        )
    except ConnectionRefusal as e:
        raise _refused(e) from e
    if outcome.connected and session_user is not None:
        await _release_parked_runs(request, db, service, session_user, outcome.server, background_tasks)
    return RedirectResponse(url=outcome.redirect_url(), status_code=303)


async def _release_parked_runs(
    request: Request,
    db: DbSession,
    service: ConnectionService,
    user: User,
    server: str,
    background_tasks: BackgroundTasks,
) -> None:
    """A connect completed: answer "approved" for the user's scheduled runs parked on this
    server's sign-in (ADR-0009), as the resume endpoint does when the owner presses the
    card, and switch on the subscriptions held for a connection. Best effort, after the
    connection is committed: a failure leaves them parked (answerable from their card as
    before) or held."""
    scheduler = getattr(request.app.state, "scheduler_service", None)
    engine = getattr(request.app.state, "scheduler_engine", None)
    if scheduler is None or engine is None:
        return
    released = 0
    try:
        for parked in await service.parked_runs_for(db, user.id, server):
            job = await scheduler.get_job(db=db, job_id=parked["job_id"], user_id=user.id)
            if job is None or job.suspended_at is not None:
                continue
            run = await scheduler.get_run(db=db, job_id=parked["job_id"], run_id=parked["run_id"], user_id=user.id)
            if run is None:
                continue
            resumed_run_id = await engine.claim_parked_resume(db, job, run.id)
            if resumed_run_id is None:
                continue
            await db.commit()
            background_tasks.add_task(engine.resume_parked_run, job, run, "approved", None, resumed_run_id)
            released += 1
    except Exception:  # noqa: BLE001 — the connection itself has succeeded
        await db.rollback()
        logger.warning("Could not resume runs of user %s parked on %s", user.id, server, exc_info=True)
    if released:
        logger.info("Resumed %d run(s) of user %s parked on %s", released, user.id, server)
    # Subscriptions held before a run because this user had not connected a server their
    # job needs (ADR-0018 pre-flight). Each is re-checked, so one still missing another
    # server stays held, naming that one.
    try:
        switched_on = await scheduler.release_connection_holds(db, user)
    except Exception:  # noqa: BLE001 — the connection itself has succeeded
        await db.rollback()
        logger.warning("Could not release jobs of user %s held for %s", user.id, server, exc_info=True)
    else:
        if switched_on:
            logger.info("Switched on %d job(s) of user %s held for a connection", switched_on, user.id)


@router.delete("/{server}", response_model=DisconnectResult)
async def disconnect(
    server: str,
    request: Request,
    db: DbSession,
    user: User = Depends(require_auth),
) -> DisconnectResult:
    """Disconnect *server*: the connection is deleted, and revoked upstream where the
    authorization server supports revocation (``revoked``: true, false, or null for none)."""
    if _impersonating(request):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not while impersonating")
    try:
        return await _service(request).disconnect(db, user, server)
    except ConnectionRefusal as e:
        raise _refused(e) from e


@router.post(
    "/{server}/access-token",
    response_model=AccessTokenResponse,
    responses={
        404: {
            "description": (
                "No enabled connection server by that name: Nannos does not hold this server's logins. "
                'The body\'s `code` is `"unknown_server"`; callers then call the server without an '
                "upstream credential."
            )
        },
        409: {"model": NeedCredentials, "description": "The user must connect (again); the body says why and where."},
        502: {"description": "The authorization server failed for a reason unrelated to the grant; try again."},
    },
)
async def access_token(
    server: str,
    request: Request,
    db: DbSession,
    body: AccessTokenRequest | None = None,
    caller: ConnectionCaller = Depends(require_connection_caller),
) -> JSONResponse:
    """A short-lived upstream access token for the calling service's user. Refresh tokens
    never leave console-backend. Every token handed out is audited (``token_read``)."""
    try:
        result = await _service(request).access_token(
            db, caller.user, server, body or AccessTokenRequest(), caller.client_id
        )
    except NeedCredentialsRefusal as e:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT, content=e.body.model_dump(mode="json"), headers=_NO_STORE
        )
    except ConnectionRefusal as e:
        if e.code == UNKNOWN_SERVER:
            # Machine-readable: a caller reads it as "not Nannos-held" and calls on without
            # an upstream credential (a server without per-user logins).
            return JSONResponse(
                status_code=e.status_code, content={"detail": e.detail, "code": e.code}, headers=_NO_STORE
            )
        raise _refused(e) from e
    return JSONResponse(content=result.model_dump(mode="json"), headers=_NO_STORE)
