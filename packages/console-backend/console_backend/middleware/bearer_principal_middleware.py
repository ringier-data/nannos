"""Recognise the Bearer principals of the admin API (ADR-0019): managed service accounts and
platform administrators calling from the CLI with a ``console:admin`` token.

Runs inside the session middleware. A request with no session whose Bearer token names a
managed service account as its client (``azp`` starting ``sa-``) acts only as that account,
on every route:

- the token must be the account's own client-credentials token whose ``aud`` names this
  backend, in either ``OIDC_BEARER_AUDIENCE_MODE`` (report mode never admits a service
  account's token for another audience);
- the account must exist and be enabled, so a deleted or disabled account's tokens stop
  working at once while they are otherwise still valid.

Anything else naming an ``sa-`` client is refused here with 401. Every other request (browser
sessions, people's Bearer tokens, the platform's own services) passes untouched and is not
validated twice: only a token whose unverified ``azp`` names a service account is looked at.

``require_admin`` then decides an admin route by the account's platform role, and resource
checks by its grants. The admin-mode header plays no part.

A request with no session whose token carries the ``console:admin`` scope from the CLI client
is looked at too (``cli_admin_person_sub``): when it is a person's token for this backend, the
person's user row is resolved for this request (``request.state.cli_admin_user``; never
onboarded here) and ``require_admin`` admits them as ``owner`` only while that row says
platform administrator. Anything else is left to the route, which refuses a person's Bearer
token on admin routes as before.

Every write a service account makes is audited (method, path and status; never the body), and
every admin call made with a CLI admin token, reads included, with the CLI as its channel.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

import jwt
from fastapi import Request, Response
from fastapi.responses import JSONResponse
from ringier_a2a_sdk.auth import JWTValidationError
from starlette.middleware.base import BaseHTTPMiddleware

from ..db import get_async_session_factory
from ..dependencies import (
    ADMIN_CHANNEL_CLI,
    cli_admin_person_sub,
    managed_service_account_client,
    names_service_account,
    requests_cli_admin,
)
from ..models.audit import AuditAction, AuditEntityType
from ..utils.jwt_validators import validate_console_bearer

logger = logging.getLogger(__name__)

_WRITE_ACTIONS = {
    "POST": AuditAction.CREATE,
    "PUT": AuditAction.UPDATE,
    "PATCH": AuditAction.UPDATE,
    "DELETE": AuditAction.DELETE,
}


def _refuse(detail: str) -> JSONResponse:
    return JSONResponse(status_code=401, content={"detail": detail}, headers={"WWW-Authenticate": "Bearer"})


def _unverified_claims(token: str) -> dict | None:
    """A cheap first look (no signature check) so that only tokens claiming a service account
    or the CLI admin scope pay for a second validation here. The decision is always taken on
    validated claims."""
    try:
        claims = jwt.decode(token, options={"verify_signature": False})
    except jwt.PyJWTError:
        return None
    return claims if isinstance(claims, dict) else None


class BearerPrincipalMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        request.state.bearer_user = None
        request.state.service_account = None
        request.state.cli_admin_user = None
        request.state.cli_admin_auth_time = None
        request.state.admin_channel = None
        auth = request.headers.get("Authorization", "")
        if getattr(request.state, "user", None) is not None or not auth.startswith("Bearer "):
            return await call_next(request)
        token = auth[len("Bearer ") :].strip()
        unverified = _unverified_claims(token)
        if unverified is None:
            return await call_next(request)
        if names_service_account(unverified):
            return await self._service_account(request, call_next, token)
        if requests_cli_admin(unverified):
            return await self._cli_admin(request, call_next, token)
        return await call_next(request)

    async def _cli_admin(
        self, request: Request, call_next: Callable[[Request], Awaitable[Response]], token: str
    ) -> Response:
        """A token with the ``console:admin`` scope from the CLI client. Never refused here: a
        token that is not a person's CLI admin token for this backend, or whose person has no
        user row, simply resolves nobody, and the route answers as for any person's token."""
        try:
            claims = await validate_console_bearer(token)
        except JWTValidationError:
            return await call_next(request)
        sub = cli_admin_person_sub(claims)
        if sub is None:
            logger.warning(
                "A token with the CLI admin scope is not a person's CLI token for this backend; "
                "it resolves no admin (client=%s)",
                claims.get("azp"),
            )
            return await call_next(request)
        state = request.app.state
        async with get_async_session_factory()() as db:
            user = await state.user_service.get_user_by_sub(db, sub)
        if user is None:
            return await call_next(request)
        request.state.cli_admin_user = user
        request.state.cli_admin_auth_time = claims.get("auth_time")
        request.state.bearer_azp = claims.get("azp") or ""

        response = await call_next(request)

        # Set by require_admin only when it admitted this person on an admin route.
        if getattr(request.state, "admin_channel", None) == ADMIN_CHANNEL_CLI:
            try:
                async with get_async_session_factory()() as db:
                    await state.audit_service.log_action(
                        db,
                        actor=user,
                        entity_type=AuditEntityType.API_REQUEST,
                        entity_id=f"{request.method} {request.url.path}",
                        action=_WRITE_ACTIONS.get(request.method, AuditAction.READ),
                        changes={
                            "status": response.status_code,
                            "channel": ADMIN_CHANNEL_CLI,
                            "client": claims.get("azp"),
                        },
                    )
                    await db.commit()
            except Exception:  # noqa: BLE001 - auditing must not turn a done call into an error
                logger.exception("Could not audit a CLI admin call (user=%s)", user.id)
        return response

    async def _service_account(
        self, request: Request, call_next: Callable[[Request], Awaitable[Response]], token: str
    ) -> Response:
        try:
            # No route template yet (routing runs after middleware); a service account's token
            # is never a host token, which is the only thing the template decides.
            claims = await validate_console_bearer(token)
        except JWTValidationError:
            return await call_next(request)  # the route's own dependency answers 401

        client_id = managed_service_account_client(claims)
        if client_id is None:
            logger.warning(
                "Refused a token naming a service account that is not its own client-credentials "
                "token for this backend (client=%s)",
                claims.get("azp") or claims.get("client_id"),
            )
            return _refuse("A service account must call with its own client-credentials token for this backend")
        sub = claims.get("sub")
        if not sub:
            return _refuse("Invalid token: missing subject")

        state = request.app.state
        async with get_async_session_factory()() as db:
            account = await state.service_account_repository.get_by_client_id(db, client_id)
            if account is None or not account.enabled:
                logger.warning("Refused a token of an unknown or disabled service account (client=%s)", client_id)
                return _refuse("This service account is disabled or does not exist")
            user = await state.user_service.get_user_by_sub(db, sub)
            if user is None:
                user = await state.user_service.upsert_user(
                    db,
                    sub=sub,
                    email="",
                    first_name=account.name,
                    last_name="",
                    is_service_account=True,
                )
            await state.service_account_repository.touch(db, account.id, user.id)
            await db.commit()
        request.state.service_account = account
        request.state.bearer_user = user
        request.state.bearer_azp = client_id

        response = await call_next(request)

        action = _WRITE_ACTIONS.get(request.method)
        if action is not None:
            try:
                async with get_async_session_factory()() as db:
                    await state.audit_service.log_action(
                        db,
                        actor=user,
                        entity_type=AuditEntityType.API_REQUEST,
                        entity_id=f"{request.method} {request.url.path}",
                        action=action,
                        changes={"status": response.status_code, "service_account": client_id},
                    )
                    await db.commit()
            except Exception:  # noqa: BLE001 - auditing must not turn a done write into an error
                logger.exception("Could not audit a service-account write (client=%s)", client_id)
        return response
