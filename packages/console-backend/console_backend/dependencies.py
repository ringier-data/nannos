"""Authentication dependencies for FastAPI routes."""

import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import jwt
from fastapi import HTTPException, Request, status
from ringier_a2a_sdk.auth import JWTValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .authorization import SYSTEM_ROLE_CAPABILITIES, check_action_allowed
from .config import config
from .db.session import DbSession
from .models.service_account import (
    ROLE_RANK,
    SERVICE_ACCOUNT_CLIENT_PREFIX,
    GrantRole,
    PlatformRole,
    ResourceType,
    ServiceAccount,
)
from .models.user import User, UserRole, UserStatus
from .repositories.service_account_repository import granted_resource_ids_for_user, granted_role_for_user
from .services.user_service import EmailOwnedByAnotherUser, UserService
from .utils.embed_host import is_embed_host_token
from .utils.jwt_validators import console_audience_accepted, validate_console_bearer

logger = logging.getLogger(__name__)

# Header name for admin mode toggle
ADMIN_MODE_HEADER = "X-Admin-Mode"
# Header name for user impersonation
IMPERSONATE_USER_HEADER = "X-Impersonate-User-Id"


def get_admin_mode(request: Request) -> bool:
    """Get admin mode status from request header.

    Returns True only if the X-Admin-Mode header is set to 'true' (case-insensitive).
    """
    header_value = request.headers.get(ADMIN_MODE_HEADER, "").lower()
    return header_value == "true"


def get_impersonated_user_id(request: Request) -> str | None:
    """Get impersonated user ID from request header.

    Returns the user ID if the X-Impersonate-User-Id header is set, otherwise None.
    """
    return request.headers.get(IMPERSONATE_USER_HEADER) or None


def get_user_service(request: Request) -> UserService:
    """Get UserService instance from FastAPI app state."""
    return request.app.state.user_service


def bearer_route(request: Request) -> str | None:
    """The matched route's template (never the raw path, which carries ids)."""
    scope = getattr(request, "scope", None)
    route = scope.get("route") if isinstance(scope, dict) else None
    path = getattr(route, "path", None)
    return path if isinstance(path, str) else None


def _admin_mode_allowed(request: Request) -> bool:
    """Admin mode is a browser-session affordance and is never honoured for a Bearer token:
    a public client's token (an embedded widget, a CLI) must not drive admin branches, and a
    client id cannot tell a first-party caller from a broker-minted token (both carry the
    console's own client as ``azp``)."""
    return not isinstance(getattr(request.state, "bearer_azp", None), str)


def require_session_or_service_account(request: Request) -> User:
    """A browser session's user, or a managed service account acting with its own token (as
    BearerPrincipalMiddleware resolved it), and nobody else: for the routes an ``owner`` grant
    opens (deleting an agent, sharing it) that no other client's token may reach (ADR-0019)."""
    user = getattr(request.state, "user", None)
    if isinstance(user, User):
        return user
    account_user = getattr(request.state, "bearer_user", None)
    if isinstance(getattr(request.state, "service_account", None), ServiceAccount) and isinstance(account_user, User):
        return account_user
    raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")


def require_auth(request: Request) -> User:
    """Dependency to require authentication.

    Raises HTTPException 401 if user is not authenticated.

    Usage:
        @app.get("/protected")
        async def protected_route(user: User = Depends(require_auth)):
            return {"user_email": user.email}
    """
    if not hasattr(request.state, "user") or not request.state.user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return request.state.user


async def _require_bound_host(request: Request, db: AsyncSession, claims: dict) -> None:
    """A host token (utils/embed_host) is confined to its host's bound agent: without a
    resolved binding it is refused before any user row is written, 403 when there is none and
    503 when the lookup fails. The resolved sub-agent id is kept on ``request.state`` so the
    route scopes by the same answer (``embed_bound_sub_agent_id``). Other tokens are not
    looked up."""
    if not is_embed_host_token(claims):
        return
    embed_service = getattr(request.app.state, "embed_binding_service", None)
    bound = None
    if embed_service is not None:
        try:
            bound = await embed_service.sub_agent_id_for_token_claims(claims, db)
        except Exception:  # noqa: BLE001 - fail closed
            logger.exception("Embed binding lookup failed for a host token; refusing")
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="The embedded host's binding could not be checked; try again",
            ) from None
    if bound is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This embedded host is not bound to an agent",
        )
    request.state.embed_bound_sub_agent_id = bound


async def require_auth_or_bearer_token(request: Request, db: DbSession) -> User:
    """Dependency to require authentication via session OR Bearer JWT token.

    First checks for session-based user authentication (request.state.user).
    If not present, attempts to validate a Bearer token against the OIDC provider,
    extracts the user's `sub` claim, and looks up the user in the database.

    This supports the orchestrator calling on behalf of a user by passing
    the user's access token.

    Returns:
        User: The authenticated user (from session or token)

    Raises:
        HTTPException 401: If neither authentication method succeeds
        HTTPException 401: If token is valid but user not found in database

    Usage:
        @app.get("/sub-agents")
        async def list_sub_agents(
            user: User = Depends(require_auth_or_bearer_token)
        ):
            # Same user object regardless of auth method
            ...
    """
    # Try session-based authentication first
    if hasattr(request.state, "user") and request.state.user:
        return request.state.user

    # A service account's token: BearerPrincipalMiddleware already validated it and resolved
    # its user row; validating and loading again would only repeat that work.
    account_user = getattr(request.state, "bearer_user", None)
    if isinstance(getattr(request.state, "service_account", None), ServiceAccount) and isinstance(
        account_user, User
    ):
        return account_user

    # Try Bearer token authentication (used by orchestrator on behalf of user)
    auth_header = request.headers.get("Authorization")
    if auth_header and auth_header.startswith("Bearer "):
        token = auth_header.split(" ", 1)[1]
        try:
            # The token must be meant for this backend (its audience): callers exchange the
            # user's token for the console's client id before calling.
            payload = await validate_console_bearer(token, route=bearer_route(request))
            request.state.bearer_azp = payload.get("azp") or payload.get("client_id") or ""
            await _require_bound_host(request, db, payload)
            sub = payload.get("sub")

            if not sub:
                logger.warning("Token missing 'sub' claim")
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Invalid token: missing subject",
                    headers={"WWW-Authenticate": "Bearer"},
                )

            # Look up user in database using service from app state
            user_service = get_user_service(request)

            user = await user_service.get_user_by_sub(db, sub)
            if not user:
                # since we trust the token is valid, we can auto-onboard the user based on the token claims
                logger.info(f"User not found for sub={sub}, auto-onboarding")
                try:
                    machine = token_is_service_account(payload)
                    user = await user_service.upsert_user(
                        db,
                        sub=sub,
                        email=payload.get("email", ""),
                        # A client's service account carries no name claim: its client id names
                        # it, so the audit log and user lists show who acted.
                        first_name=payload.get("given_name")
                        or ((payload.get("azp") or payload.get("client_id") or "") if machine else ""),
                        last_name=payload.get("family_name", ""),
                        company_name=payload.get("company_name"),
                        is_service_account=machine,
                        # A person's token must vouch for its e-mail before it may adopt a row
                        # by it; a client-credentials token (it needs the client's secret)
                        # keeps the previous matching.
                        email_verified=None
                        if is_own_client_credentials(payload, payload.get("azp") or payload.get("client_id"))
                        else payload.get("email_verified") is True,
                    )
                except EmailOwnedByAnotherUser:
                    # Never onboard as someone else: the address belongs to an existing user
                    # and this token may not take that row over (see upsert_user).
                    logger.warning("Bearer sign-in refused: its e-mail belongs to another user (sub %s)", sub)
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail=(
                            "This sign-in's e-mail belongs to an existing Nannos user. Sign in to the "
                            "Nannos console once in a browser to link this account."
                        ),
                    )

            logger.info("Bearer token validated for user %s", user.id)
            return user

        except JWTValidationError as e:
            logger.warning(f"Bearer token validation failed: {e}")
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid token",
                headers={"WWW-Authenticate": "Bearer"},
            )

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Not authenticated",
        headers={"WWW-Authenticate": "Bearer"},
    )


#: Keycloak names a client's service account `service-account-<clientId>` and puts that in
#: `preferred_username`. It is the one claim that distinguishes a client-credentials token
#: from a person's, since a service account also carries `azp` — every token does.
_SERVICE_ACCOUNT_USERNAME_PREFIX = "service-account-"


def token_is_service_account(payload: dict) -> bool:
    """Whether this token belongs to a machine identity rather than a person.

    Used when auto-onboarding from token claims, so the row is marked at creation instead
    of being inferred later from a naming convention (see issue #198).

    One signal only: `preferred_username` carrying Keycloak's `service-account-` prefix,
    which is the issuer *stating* that this is a client's service account. Absence of
    identity claims is deliberately not treated as a second signal, however tempting —
    `require_auth_or_bearer_token` onboards a person from a token carrying nothing but a
    `sub`, filling the rest with empty strings, so "no email and no name" describes a
    real person with sparse claims as readily as a machine.

    Errs towards "person", which is the cheaper way to be wrong: an unflagged machine
    collects notifications nobody reads, while a flagged person silently stops receiving
    theirs. Anything the prefix misses is a row an operator can flag directly.
    """
    username = str(payload.get("preferred_username") or "")
    return username.startswith(_SERVICE_ACCOUNT_USERNAME_PREFIX)


def is_own_client_credentials(claims: dict, client_id: str | None) -> bool:
    """Whether *claims* are a client-credentials token that *client_id* got for itself.

    Keycloak opens no user session for the client-credentials grant, so its tokens carry
    no ``sid``, while every token of a signed-in user does. The issuer writes that claim
    and nothing a user controls changes it, so it is the gate. The subject must also be
    that client's own service account (``service-account-<client id>``). The username
    alone is not enough: usernames come from the identity provider.
    """
    if not client_id or "sid" in claims:
        return False
    username = str(claims.get("preferred_username") or "").lower()
    return username == f"{_SERVICE_ACCOUNT_USERNAME_PREFIX}{client_id}".lower()


def _own_console_client_credentials(claims: dict) -> str | None:
    """The client of *claims* when they are its own client-credentials token (see
    ``is_own_client_credentials``) whose ``aud`` names this backend, else None, in any
    ``OIDC_BEARER_AUDIENCE_MODE``.

    The audience matters because such a token is also what the client sends to other
    services (the orchestrator), and a token minted for one of them must not act here."""
    client_id = claims.get("azp") or claims.get("client_id")
    audiences = claims.get("aud") or []
    if isinstance(audiences, str):
        audiences = [audiences]
    if not is_own_client_credentials(claims, client_id) or config.oidc.client_id not in audiences:
        return None
    return client_id


def names_service_account(claims: dict) -> bool:
    """Whether *claims* name a Nannos-managed service account as their client (``azp``
    starting ``sa-``, ADR-0019). Such a token acts only as that account: it must be the
    account's own client-credentials token for this backend, and the account must exist and
    be enabled (``BearerPrincipalMiddleware``); anything else is refused."""
    client_id = claims.get("azp") or claims.get("client_id")
    return isinstance(client_id, str) and client_id.startswith(SERVICE_ACCOUNT_CLIENT_PREFIX)


def own_client_credentials_client(claims: dict) -> str | None:
    """The platform client of *claims* when they are its own client-credentials token
    addressed to this backend, else None.

    The gate for every client-to-backend call with a write effect: the token broker, the
    delivery reports, and the orchestrator and voice-agent service principals. A managed
    service account (``names_service_account``) is never such a client: it has the grants and
    the platform role Nannos gives it (ADR-0019), never a platform service's powers."""
    if names_service_account(claims):
        return None
    return _own_console_client_credentials(claims)


def managed_service_account_client(claims: dict) -> str | None:
    """The client id when *claims* are a managed service account's own client-credentials
    token addressed to this backend (ADR-0019), else None. Whether that account exists and
    is enabled is the caller's lookup."""
    if not names_service_account(claims):
        return None
    return _own_console_client_credentials(claims)


#: The client scope that carries a person's admin right in a token (ADR-0019). Only the CLI
#: client may request it; the identity provider grants it on demand (``nannos auth login --admin``).
CLI_ADMIN_SCOPE = "console:admin"
#: ``request.state.admin_channel`` (and the audit row's ``channel``) for an admin call made with
#: a CLI admin token.
ADMIN_CHANNEL_CLI = "cli"


def token_scopes(claims: dict) -> set[str]:
    """The token's OAuth scopes: ``scope`` space-separated (RFC 9068, Keycloak) or a list."""
    scope = claims.get("scope")
    if isinstance(scope, str):
        return set(scope.split())
    if isinstance(scope, list):
        return {s for s in scope if isinstance(s, str)}
    return set()


def requests_cli_admin(claims: dict) -> bool:
    """Whether *claims* (validated or not) carry the ``console:admin`` scope from the CLI client,
    so are worth looking at as a CLI admin token. The decision is ``cli_admin_person_sub``."""
    cli_client_id = config.oidc.cli_client_id
    return bool(cli_client_id) and claims.get("azp") == cli_client_id and CLI_ADMIN_SCOPE in token_scopes(claims)


def cli_person_sub(claims: dict) -> str | None:
    """The person's subject when validated *claims* are a person's token from the CLI client for
    this backend, with or without the admin elevation, else None:

    - ``azp`` the CLI client (``OIDC_CLI_CLIENT_ID``): a token another client holds, the console's
      own (a broker-minted token) included, is nothing;
    - ``aud`` names this backend, in either ``OIDC_BEARER_AUDIENCE_MODE`` (report mode never
      admits such a token for another audience);
    - a person's token, never a client-credentials one.

    Such a token exercises its person's resource grants on resource-scoped admin routes
    (``require_mcp_server_role``); with ``console:admin`` it is also a CLI admin token
    (``cli_admin_person_sub``)."""
    cli_client_id = config.oidc.cli_client_id
    if not cli_client_id or claims.get("azp") != cli_client_id or not console_audience_accepted(claims):
        return None
    if token_is_service_account(claims) or is_own_client_credentials(claims, cli_client_id):
        return None
    sub = claims.get("sub")
    return sub if isinstance(sub, str) and sub else None


def cli_admin_person_sub(claims: dict) -> str | None:
    """The person's subject when validated *claims* are a CLI admin token (ADR-0019), else None:
    a person's CLI token (``cli_person_sub``) that carries the ``console:admin`` scope. The scope
    from any other client is nothing.

    Whether that person is a platform administrator is decided per request from their user row
    (``_bearer_admin``), never from the token."""
    if not requests_cli_admin(claims):
        return None
    return cli_person_sub(claims)


async def get_token_claims_from_request(request: Request) -> dict | None:
    """The validated claims of the request's Bearer JWT, or None.

    None when there is no Bearer token or it does not validate against the nannos issuer.
    Does not raise — use ``require_auth_or_bearer_token`` to require a token.
    """
    auth_header = request.headers.get("Authorization")
    if not auth_header or not auth_header.startswith("Bearer "):
        return None
    token = auth_header.split(" ", 1)[1]
    try:
        return await validate_console_bearer(token, route=bearer_route(request))
    except JWTValidationError:
        return None


async def get_client_id_from_request(request: Request) -> str | None:
    """Extract the Keycloak client_id from a client-credentials Bearer JWT.

    Reads the ``azp`` (authorised party) claim from the validated Bearer token,
    which Keycloak sets to the client ID on client-credential tokens.
    Falls back to ``client_id`` claim if ``azp`` is absent.

    Returns None if no Bearer token is present or the token has no azp/client_id claim.
    Does not raise on missing token — use ``require_auth_or_bearer_token`` for that.
    """
    payload = await get_token_claims_from_request(request)
    if payload is None:
        return None
    return payload.get("azp") or payload.get("client_id") or None


def require_active_user(request: Request) -> User:
    """Dependency to require an active (non-suspended, non-deleted) user.

    Raises HTTPException 401 if user is not authenticated.
    Raises HTTPException 403 if user is suspended or deleted.

    Usage:
        @app.post("/sub-agents")
        async def create_sub_agent(user: User = Depends(require_active_user)):
            return {"created_by": user.email}
    """
    return _ensure_active(require_auth(request))


def _ensure_active(user: User) -> User:
    """Raise 403 unless the user's account is active (not suspended or deleted)."""
    if user.status != UserStatus.ACTIVE:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"User account is {user.status.value}",
        )
    return user


def _ensure_fresh_cli_elevation(auth_time: object) -> None:
    """401 unless the sign-in that obtained a CLI admin token (``auth_time``) is at most
    ``OIDC_CLI_ADMIN_MAX_AGE_SECONDS`` old (ADR-0019): the elevation lasts that long, however
    long the token or its refreshes stay valid. A token without ``auth_time`` is refused."""
    if isinstance(auth_time, bool) or not isinstance(auth_time, (int, float)):
        fresh = False
    else:
        fresh = time.time() - auth_time <= config.oidc.cli_admin_max_age_seconds
    if not fresh:
        max_age = config.oidc.cli_admin_max_age_seconds
        minutes = max_age // 60
        limit = f"{minutes} minute{'s' if minutes != 1 else ''}" if max_age % 60 == 0 else f"{max_age} seconds"
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"The admin sign-in is older than {limit} (or undated); run `nannos auth login --admin` again",
            headers={"WWW-Authenticate": "Bearer"},
        )


def _bearer_admin(request: Request) -> tuple[User, PlatformRole] | None:
    """The Bearer principal admitted on admin routes (ADR-0019), with the platform role it acts
    with, as ``BearerPrincipalMiddleware`` resolved it. None when there is none (a browser
    session, or any other Bearer token, which then has no session and is 401).

    - A managed service account: its platform role decides; ``none`` is 403 (grants only).
    - A person with a CLI admin token (``cli_admin_person_sub``): admitted only while their user
      row says platform administrator, read for this request, and only within
      ``OIDC_CLI_ADMIN_MAX_AGE_SECONDS`` of the sign-in that obtained the scope (401 after, so
      the CLI signs in again); they act as ``owner``. The call is audited with the CLI as its
      channel (``request.state.admin_channel``).

    The admin-mode header plays no part for either: it is never honoured for a Bearer token.
    Any other person's Bearer token never reaches an admin route: it may be one the token
    broker minted for a client (``azp`` is then the console's own), held by that client."""
    if getattr(request.state, "user", None):
        return None  # a browser session decides as before
    account = getattr(request.state, "service_account", None)
    bearer = getattr(request.state, "bearer_user", None)
    if isinstance(account, ServiceAccount) and isinstance(bearer, User):
        _ensure_active(bearer)
        if account.platform_role is PlatformRole.NONE:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="This service account has no platform role; use resource grants",
            )
        return bearer, account.platform_role
    person = getattr(request.state, "cli_admin_user", None)
    if isinstance(person, User):
        _ensure_active(person)
        if not person.is_administrator or person.is_service_account:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="The console:admin scope needs a platform administrator",
            )
        _ensure_fresh_cli_elevation(getattr(request.state, "cli_admin_auth_time", None))
        request.state.admin_channel = ADMIN_CHANNEL_CLI
        return person, PlatformRole.OWNER
    return None


def _refuse_plain_cli_token(request: Request) -> None:
    """A CLI login without the admin elevation on an admin route: say how to elevate, instead of
    the session check's "Not authenticated" (the caller is signed in, just not elevated). Only
    picks the answer for a request that is refused either way, so the token's claims are read
    without verification."""
    if getattr(request.state, "user", None):
        return
    header = request.headers.get("Authorization") or ""
    if not header.startswith("Bearer "):
        return
    try:
        claims = jwt.decode(header.split(" ", 1)[1], options={"verify_signature": False})
    except jwt.PyJWTError:
        return
    cli_client_id = config.oidc.cli_client_id
    if cli_client_id and claims.get("azp") == cli_client_id and CLI_ADMIN_SCOPE not in token_scopes(claims):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin routes need the admin elevation: run `nannos auth login --admin` (platform administrators)",
        )


def _admin_principal(request: Request) -> tuple[User, PlatformRole]:
    """The caller of an admin route and the platform role it acts with: a Bearer principal
    (``_bearer_admin``), else a browser session's administrator with admin mode (``owner``)."""
    bearer = _bearer_admin(request)
    if bearer is not None:
        return bearer

    # Check if currently impersonating - if so, use the original admin user
    if hasattr(request.state, "original_user") and request.state.original_user:
        user = request.state.original_user
    else:
        _refuse_plain_cli_token(request)
        user = require_auth(request)
    _ensure_active(user)

    admin_mode = get_admin_mode(request)

    # Detect privilege escalation attempt: non-admin trying to use admin mode header
    if admin_mode and not user.is_administrator:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Privilege escalation attempt: admin mode not allowed for non-administrators",
        )

    # Must be admin AND have admin mode enabled
    if not user.is_administrator or not admin_mode:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Insufficient permissions or admin mode not enabled",
        )

    return user, PlatformRole.OWNER


def require_identity_admin(request: Request) -> User:
    """``require_admin`` for the routes that manage identities and access (ADR-0019): service
    accounts, broker clients and SCIM tokens (create, update, rotate, disable, delete, and every
    response that carries a secret), outbound SCIM endpoints (writes, tests and pushes: each
    sends the stored token to the endpoint URL), and resource grants (who may do what on a
    resource). Only
    ``owner`` passes; an ``editor`` service account is 403, so a leaked ``editor`` key cannot mint
    more keys or identities, nor widen its own or anyone else's access. Reading those resources
    (lists and details, which never carry a secret) stays on ``require_admin``.

    A route that edits harmless fields beside one of these powers stays on ``require_admin`` and
    calls ``ensure_owner`` when a request touches the power (field level)."""
    user, role = _admin_principal(request)
    if role is not PlatformRole.OWNER:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Managing identities and access needs the owner platform role",
        )
    return user


def caller_is_owner(request: Request) -> bool:
    """Whether the caller acts as ``owner``: everyone but a service account whose platform role
    is not ``owner`` (a browser session, a person's token, a CLI admin, an owner account)."""
    if getattr(request.state, "user", None):
        return True  # a browser session
    account = getattr(request.state, "service_account", None)
    return not isinstance(account, ServiceAccount) or account.platform_role is PlatformRole.OWNER


def ensure_owner(request: Request, action: str) -> None:
    """The field-level form of ``require_identity_admin``: 403 when the caller is a service
    account whose platform role is not ``owner``; every other caller passes (on an admin route,
    ``require_admin`` has already admitted them as ``owner``). For a request that would change
    who is a platform administrator (the flag, the ``admin`` system role, an administrator's
    status) or a service account's group memberships, on a route whose other uses an ``editor``
    keeps. *action* names what was refused, for the 403 detail."""
    if not caller_is_owner(request):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"{action} needs the owner platform role",
        )


async def ensure_owner_for_service_account_members(request: Request, db: AsyncSession, user_ids: list[str]) -> None:
    """``ensure_owner`` when any of *user_ids* is a service account's user row: a service
    account's group memberships give it access that would outlive a later downgrade of its
    platform role, so only an owner changes them (ADR-0019). People's memberships stay open.
    Looked up only for a caller that is not an owner."""
    if caller_is_owner(request) or not user_ids:
        return
    result = await db.execute(
        text("SELECT 1 FROM users WHERE id = ANY(:ids) AND is_service_account IS TRUE LIMIT 1"),
        {"ids": list(user_ids)},
    )
    if result.first() is not None:
        ensure_owner(request, "Changing a service account's group memberships")


def is_platform_administrator(user: User) -> bool:
    """Whether *user* holds platform-admin powers an ``editor`` may neither grant nor take away:
    the administrator flag, or the ``admin`` system role (``.admin`` capabilities)."""
    return bool(user.is_administrator) or user.role == UserRole.ADMIN


def require_admin(request: Request) -> User:
    """Dependency to require admin authentication with admin mode enabled.

    Requires:
    1. User must be authenticated
    2. User must have is_administrator=True
    3. X-Admin-Mode header must be set to 'true'

    This allows admin users to operate as regular users when admin mode is disabled.

    Two Bearer principals are admitted (ADR-0019, ``_bearer_admin``): a managed service account
    with a platform role, and a platform administrator calling with a CLI admin token. The
    header plays no part for either. Any other Bearer token (a person's, a platform service's)
    has no session and is 401. Routes that manage identities use ``require_identity_admin``.

    NOTE: When impersonating, this returns the ORIGINAL ADMIN user, not the impersonated user.
    This ensures admin-only endpoints remain accessible during impersonation.

    Raises HTTPException 401 if user is not authenticated.
    Raises HTTPException 403 if:
        - User is not an administrator, or
        - Admin mode header is not enabled, or
        - Non-admin attempts to use admin mode header (privilege escalation), or
        - A service account has no platform role, or
        - A CLI admin token's person is not (or no longer) a platform administrator

    Usage:
        @app.post("/admin/users")
        async def create_user(user: User = Depends(require_admin)):
            return {"created_by": user.email}
    """
    return _admin_principal(request)[0]


@dataclass(frozen=True)
class ResourceCaller:
    """The caller of a resource-scoped admin route (ADR-0019): a platform administrator
    (``is_admin``, as ``require_admin`` admits one), or a principal that may act on a resource
    only by its grants (``refusal`` is why it is no admin)."""

    user: User
    is_admin: bool
    refusal: HTTPException | None = None


async def _grant_principal(request: Request, db: AsyncSession) -> User | None:
    """Who acts by grants when the caller is no platform administrator: a browser session's user
    (the impersonated one while impersonating), a service account (any platform role, ``none``
    included), or a person calling from the CLI (``cli_person_sub``, elevated or not). Any other
    Bearer token (one the broker minted for a client, a platform service's) resolves nobody: a
    grant is a person's or an account's, never a client's that holds their token."""
    user = getattr(request.state, "user", None)
    if isinstance(user, User):
        return user
    account = getattr(request.state, "service_account", None)
    bearer = getattr(request.state, "bearer_user", None)
    if isinstance(account, ServiceAccount) and isinstance(bearer, User):
        return bearer
    person = getattr(request.state, "cli_admin_user", None)
    if isinstance(person, User):
        request.state.cli_user = person
        return person
    claims = await get_token_claims_from_request(request)
    sub = cli_person_sub(claims) if claims else None
    if sub is None:
        return None
    person = await get_user_service(request).get_user_by_sub(db, sub)  # never onboarded here
    if isinstance(person, User):
        request.state.cli_user = person
        return person
    return None


async def resource_caller(request: Request, db: AsyncSession) -> ResourceCaller:
    """A platform administrator as ``require_admin`` admits one, else the principal that acts by
    its grants (``_grant_principal``); with neither, ``require_admin``'s refusal stands."""
    try:
        user, _ = _admin_principal(request)
        return ResourceCaller(user=user, is_admin=True)
    except HTTPException as refused:
        user = await _grant_principal(request, db)
        if user is None:
            raise
        _ensure_active(user)
        return ResourceCaller(user=user, is_admin=False, refusal=refused)


def _grant_refusal(caller: ResourceCaller, needed: str, resource: str, held: GrantRole | None) -> HTTPException:
    if caller.refusal is not None and caller.refusal.status_code == 401:
        # e.g. a CLI admin elevation that ran out: say how to renew it, whatever grant is held
        return caller.refusal
    detail = f"{resource} needs the {needed} role or a platform administrator"
    if held is not None:
        detail += f" (you hold {held.value})"
    else:
        detail += " (you hold no role on it)"
        if caller.refusal is not None:
            detail += f". {caller.refusal.detail}"  # e.g. how an administrator elevates
    return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)


def _admitted_by_grant(request: Request, user: User) -> None:
    """A CLI person admitted by a grant: their call is audited with the CLI as its channel,
    like a CLI admin call (BearerPrincipalMiddleware)."""
    if getattr(request.state, "cli_user", None) is user:
        request.state.admin_channel = ADMIN_CHANNEL_CLI


@dataclass(frozen=True)
class McpServerCaller:
    """The caller of a route on one MCP server and the role it acts with there: a platform
    administrator acts as ``owner``; anyone else with its best grant."""

    user: User
    role: GrantRole


def require_mcp_server_role(
    needed: GrantRole,
) -> Callable[[str, Request, AsyncSession], Awaitable[McpServerCaller]]:
    """A route on MCP server ``{name}`` (ADR-0019 resource grants): a platform administrator
    passes (browser admin mode, an ``editor``/``owner`` service account, a CLI admin), as does a
    principal holding *needed* or a higher role on the server or on ``*``, granted to it, to one
    of its groups, or to its service account. The check runs before the server is looked up, so a
    caller without a role learns nothing about which servers exist."""

    async def dependency(name: str, request: Request, db: DbSession) -> McpServerCaller:
        caller = await resource_caller(request, db)
        if caller.is_admin:
            return McpServerCaller(user=caller.user, role=GrantRole.OWNER)
        held = await granted_role_for_user(db, caller.user.id, ResourceType.MCP_SERVER, name)
        if held is None or ROLE_RANK[held] < ROLE_RANK[needed]:
            raise _grant_refusal(caller, needed.value, f"MCP server '{name}'", held)
        _admitted_by_grant(request, caller.user)
        return McpServerCaller(user=caller.user, role=held)

    return dependency


async def mcp_server_lister(request: Request, db: DbSession) -> set[str] | None:
    """What the caller of the MCP server listing may see: every server (``None``) for a platform
    administrator, else the names it holds any role on (``*`` among them: all)."""
    caller = await resource_caller(request, db)
    if caller.is_admin:
        return None
    names = await granted_resource_ids_for_user(db, caller.user.id, ResourceType.MCP_SERVER)
    # No grant: an expired elevation (401) or a platform administrator on a plain CLI login
    # (403 "run `nannos auth login --admin`") is told so, not shown an empty list.
    if not names and caller.refusal is not None and (
        caller.refusal.status_code == 401 or caller.user.is_administrator
    ):
        raise caller.refusal
    _admitted_by_grant(request, caller.user)
    return None if "*" in names else names


async def require_admin_or_orchestrator(request: Request, db: DbSession) -> User:
    """Dependency allowing admin users OR the orchestrator service to proceed.

    Accepts:
    1. Admin user with admin mode enabled (same as require_admin)
    2. Bearer token with azp matching the orchestrator client_id (service call)

    Used for system-level write operations that are triggered by the orchestrator
    service on behalf of the platform (e.g., persisting LLM-generated risk scores).

    For orchestrator service calls, returns a synthetic User object (not persisted)
    with the token's sub claim for audit trail purposes.

    Raises HTTPException 401 if not authenticated.
    Raises HTTPException 403 if neither admin nor orchestrator.
    """
    # Check if orchestrator service call (by azp claim). One validation: the claims carry
    # both the caller (azp) and the subject recorded for audit.
    claims = await get_token_claims_from_request(request)
    # Only the orchestrator's OWN client-credentials token: a user's token the orchestrator
    # exchanged (azp is the orchestrator for those too) must never become this principal.
    client_id = own_client_credentials_client(claims) if claims else None
    orchestrator_client_id = config.orchestrator.client_id
    if client_id and orchestrator_client_id and client_id == orchestrator_client_id:
        # Orchestrator service — return synthetic user for audit (don't auto-onboard)
        sub = claims.get("sub", "") if claims else ""
        return User(
            id=f"service:{client_id}",
            sub=sub or f"service:{client_id}",
            email=f"{client_id}@service.internal",
            first_name="Orchestrator",
            last_name="Service",
            is_administrator=True,
            role=UserRole.ADMIN,
        )

    # A service account with a platform role, or a CLI admin token (ADR-0019); never through
    # admin mode.
    bearer = _bearer_admin(request)
    if bearer is not None:
        return bearer[0]

    # Fall back to admin check (same guards as require_admin)
    # Check if currently impersonating - if so, use the original admin user
    if hasattr(request.state, "original_user") and request.state.original_user:
        user = request.state.original_user
    else:
        user = await require_auth_or_bearer_token(request, db)
    _ensure_active(user)

    admin_mode = get_admin_mode(request) and _admin_mode_allowed(request)

    # Detect privilege escalation attempt: non-admin trying to use admin mode header
    if admin_mode and not user.is_administrator:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Privilege escalation attempt: admin mode not allowed for non-administrators",
        )

    # Must be admin AND have admin mode enabled
    if not user.is_administrator or not admin_mode:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Insufficient permissions: requires admin with admin mode enabled, or orchestrator service",
        )
    return user


def is_admin_mode(request: Request, user: User) -> bool:
    """Check if effective admin mode is active for a user.

    Returns True only if:
    1. User is an administrator, AND
    2. X-Admin-Mode header is set to 'true'

    Use this for inline admin checks in routers where admin privileges
    are optional (e.g., list endpoints with different visibility).

    Raises HTTPException 403 if non-admin attempts to use admin mode header.

    Usage:
        @app.get("/sub-agents")
        async def list_sub_agents(request: Request, user: User = Depends(require_auth)):
            effective_admin = is_admin_mode(request, user)
            return await service.list(is_admin=effective_admin)
    """
    # Check if currently impersonating - if so, use the original admin user for admin checks
    effective_user = (
        request.state.original_user if hasattr(request.state, "original_user") and request.state.original_user else user
    )

    admin_mode = get_admin_mode(request) and _admin_mode_allowed(request)

    # Detect privilege escalation attempt
    if admin_mode and not effective_user.is_administrator:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Privilege escalation attempt: admin mode not allowed for non-administrators",
        )

    return effective_user.is_administrator and admin_mode and effective_user.status == UserStatus.ACTIVE


def has_capability(user: User, resource_type: str, action: str) -> bool:
    """Check if a user has a specific capability based on their role.

    Checks both is_administrator flag and role-based capabilities from SYSTEM_ROLE_CAPABILITIES.
    System admins (is_administrator=True) have all capabilities.

    Args:
        user: The user to check
        resource_type: Type of resource (e.g., 'sub_agents', 'members', 'users', 'groups')
        action: Action to check (e.g., 'read', 'write', 'approve', 'read.admin', 'approve.admin')

    Returns:
        True if user has the capability
    """
    # System admins have all capabilities
    if user.is_administrator:
        return True

    # Check role-based capabilities
    role_str = user.role.value if isinstance(user.role, UserRole) else user.role
    if role_str not in SYSTEM_ROLE_CAPABILITIES:
        return False

    role_capabilities = SYSTEM_ROLE_CAPABILITIES[role_str]
    if resource_type not in role_capabilities:
        return False

    return action in role_capabilities[resource_type]


def require_approver(request: Request) -> User:
    """Dependency to require approver authentication with admin mode enabled.

    According to SYSTEM_ROLE_CAPABILITIES, users with 'approver' or 'admin' role
    can approve sub-agents when admin-mode is enabled. System admins (is_administrator=True)
    can also approve.

    Requires:
    1. User must be authenticated
    2. User must have capability for 'sub_agents.approve' or 'sub_agents.approve.admin'
    3. X-Admin-Mode header must be set to 'true'

    This allows approvers to operate as regular users when admin mode is disabled,
    preventing accidental approvals.

    Raises HTTPException 401 if user is not authenticated.
    Raises HTTPException 403 if:
        - User doesn't have approval permissions, or
        - Admin mode header is not enabled, or
        - Non-approver attempts to use admin mode header (privilege escalation)

    Usage:
        @app.post("/sub-agents/{id}/approve")
        async def approve_sub_agent(user: User = Depends(require_approver)):
            return {"approved_by": user.email}
    """
    # Check if currently impersonating - if so, use the original admin user for approval checks
    if hasattr(request.state, "original_user") and request.state.original_user:
        user = request.state.original_user
    else:
        user = require_auth(request)
    _ensure_active(user)

    admin_mode = get_admin_mode(request)

    # Check if user has approval capabilities (either regular approve or approve.admin)
    can_approve = has_capability(user, "sub_agents", "approve") or has_capability(user, "sub_agents", "approve.admin")

    # Detect privilege escalation attempt: non-approver trying to use admin mode header
    if admin_mode and not can_approve:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Privilege escalation attempt: admin mode not allowed for users without approval permissions",
        )

    # Must have approval permissions AND have admin mode enabled
    if not can_approve or not admin_mode:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Insufficient permissions or admin mode not enabled. Approval requires approver/admin role with admin mode enabled.",
        )

    return user


class GroupAdminChecker:
    """Dependency class to check if user is group admin or system admin.

    Usage:
        @app.post("/groups/{group_id}/members")
        async def add_member(
            group_id: int,
            user: User = Depends(require_auth),
            db: AsyncSession = Depends(get_db_session),
            _: None = Depends(GroupAdminChecker(group_id_param="group_id")),
        ):
            ...
    """

    def __init__(self, group_id_param: str = "group_id"):
        """Initialize with the name of the path parameter containing group_id."""
        self.group_id_param = group_id_param

    async def __call__(
        self,
        request: Request,
    ) -> User:
        """Check if user is group admin or system admin."""
        user_group_service = request.app.state.user_group_service

        user = require_auth(request)

        # System admins can do anything
        if user.is_administrator:
            return user

        # Get group_id from path parameters
        group_id = request.path_params.get(self.group_id_param)
        if group_id is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Missing {self.group_id_param} path parameter",
            )

        try:
            group_id = int(group_id)
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid group_id",
            )

        # Get DB session from app state
        async_session_factory = request.app.state.async_session_factory
        async with async_session_factory() as db:
            is_admin = await user_group_service.is_group_manager(db, group_id, user.id)

        if not is_admin:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Must be group admin or system admin",
            )

        return user


async def require_group_admin_or_admin(
    request: Request,
    group_id: int,
    db: AsyncSession,
) -> User:
    """Check if user is group admin or system admin.

    Args:
        request: FastAPI request
        group_id: Group ID
        db: Database session

    Returns:
        Authenticated user

    Raises:
        HTTPException 403 if user is not group admin or system admin
    """
    user_group_service = request.app.state.user_group_service

    user = require_auth(request)

    # System admins can do anything
    if user.is_administrator:
        return user

    # Check if user is group admin
    is_admin = await user_group_service.is_group_manager(db, group_id, user.id)
    if not is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Must be group admin or system admin",
        )

    return user


async def require_group_member_management_permission(
    request: Request,
    group_id: int,
    db: AsyncSession,
    user: User,
) -> User:
    """Check if user can manage members in a group.

    Requires either:
    - System admin
    - Group manager role (which has 'write' permission on members)

    Args:
        request: FastAPI request
        group_id: Group ID
        db: Database session
        user: Authenticated user (from route-level dependency injection)

    Returns:
        Authenticated user

    Raises:
        HTTPException 403 if user doesn't have permission
    """
    user_group_service = request.app.state.user_group_service

    # System admins can do anything
    if user.is_administrator:
        return user

    # Check if user is group manager
    is_manager = await user_group_service.is_group_manager(db, group_id, user.id)
    if not is_manager:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Must be group manager or system admin to manage members",
        )

    # Verify the manager role has write capability on members
    if not check_action_allowed("manager", "members", "write"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Group managers cannot perform write action on members",
        )

    return user


async def require_group_member(
    request: Request,
    group_id: int,
    db: AsyncSession,
    user: User,
) -> User:
    """Check if user is a member of the group.

    Args:
        request: FastAPI request
        group_id: Group ID
        db: Database session
        user: Authenticated user

    Returns:
        Authenticated user

    Raises:
        HTTPException 403 if user is not a group member
    """
    user_group_service = request.app.state.user_group_service

    # System admins can access everything
    if user.is_administrator:
        return user

    # Check if user is group member
    is_member = await user_group_service.is_group_member(db, group_id, user.id)
    if not is_member:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Must be a group member",
        )

    return user


async def require_scim_token(request: Request, db: DbSession) -> None:
    """Dependency to require a valid SCIM bearer token.

    Extracts the token from the Authorization header, validates it against
    the scim_tokens table (not revoked, not expired), and updates last_used_at.

    Raises HTTPException 401 if token is missing, invalid, revoked, or expired.
    """
    auth_header = request.headers.get("Authorization")
    if not auth_header or not auth_header.startswith("Bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid Authorization header",
            headers={"WWW-Authenticate": "Bearer"},
        )

    token_value = auth_header.split(" ", 1)[1]
    scim_token_service = request.app.state.scim_token_service

    is_valid = await scim_token_service.validate_token(db, token_value)
    if not is_valid:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid, expired, or revoked SCIM token",
            headers={"WWW-Authenticate": "Bearer"},
        )
