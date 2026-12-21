"""Authentication router."""

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import config
from ..controllers.auth_controller import AuthController, register_oauth_provider
from ..db.session import get_db_session
from ..dependencies import require_admin, require_auth, require_auth_or_bearer_token
from ..models.audit import AuditAction, AuditEntityType
from ..models.tool_entries import ToolEntryError, check_tool_entries
from ..models.user import (
    PhoneVerificationCheckRequest,
    PhoneVerificationRequest,
    User,
    UserSettingsResponse,
    UserSettingsUpdate,
)
from ..services.audit_service import AuditService
from ..services.entitlement_version import compute_user_stamps
from ..services.keycloak_admin_service import KeycloakAdminService, KeycloakSyncError
from ..services.phone_verification_service import PhoneVerificationService
from ..services.session_service import SessionService
from ..services.user_group_service import UserGroupService
from ..services.user_service import UserService
from ..services.model_status import annotate_user_settings
from ..services.user_settings_service import _UNSET, UserSettingsService

logger = logging.getLogger(__name__)

# Create router
router: APIRouter = APIRouter(prefix="/api/v1/auth", tags=["auth"])

# Singleton phone verification service
_phone_verification_service = PhoneVerificationService()


def get_user_settings_service(request: Request) -> UserSettingsService:
    """Get user settings service from app state."""
    return request.app.state.user_settings_service


def get_session_service(request: Request) -> SessionService:
    """Get session service from app state."""
    return request.app.state.session_service


def get_user_service(request: Request) -> UserService:
    """Get user service from app state."""
    return request.app.state.user_service


def get_audit_service(request: Request) -> AuditService:
    """Get audit service from app state."""
    return request.app.state.audit_service


def get_user_group_service(request: Request) -> UserGroupService:
    """Get user group service from app state."""
    return request.app.state.user_group_service


def get_keycloak_admin_service(request: Request) -> KeycloakAdminService | None:
    """Get Keycloak admin service from app state if configured.

    Returns None if Keycloak sync is not configured (e.g., in local dev).
    """
    return getattr(request.app.state, "keycloak_admin_service", None)


def get_auth_controller(request: Request) -> AuthController:
    session_service = get_session_service(request)
    user_service = get_user_service(request)
    scheduler_token_service = getattr(request.app.state, "scheduler_token_service", None)
    keycloak_admin_service = getattr(request.app.state, "keycloak_admin_service", None)
    auth_controller = AuthController(
        session_service=session_service,
        user_service=user_service,
        scheduler_token_service=scheduler_token_service,
        keycloak_admin_service=keycloak_admin_service,
        scheduler_service=getattr(request.app.state, "scheduler_service", None),
    )
    return auth_controller


# Initialize auth controller (needs to be created at module load time for OAuth registration)
register_oauth_provider()

DbSession = Annotated[AsyncSession, Depends(get_db_session)]


@router.get("/login")
async def login(request: Request) -> RedirectResponse:
    """Initiate OIDC login flow.

    Query Parameters:
        redirectTo: URL to redirect to after successful login

    Returns:
        Redirect to OIDC authorization endpoint
    """
    auth_controller = get_auth_controller(request)
    return await auth_controller.get_login(request)


@router.get("/login-callback")
async def login_callback(request: Request, response: Response, db: DbSession) -> RedirectResponse:
    """Handle OIDC login callback.

    Query Parameters:
        code: Authorization code from OIDC
        state: State parameter for CSRF protection

    Returns:
        Redirect to the originally requested page with session cookie set
    """
    auth_controller = get_auth_controller(request)
    return await auth_controller.get_login_callback(request, response, db=db)


class FederatedExchangeRequest(BaseModel):
    """A foreign (trusted external IdP) access token to exchange for a nannos one."""

    token: str


class FederatedExchangeResponse(BaseModel):
    access_token: str
    token_type: str = "Bearer"


@router.post("/federated-exchange", response_model=FederatedExchangeResponse)
async def federated_exchange(
    payload: FederatedExchangeRequest,
    request: Request,
    db: DbSession,
) -> FederatedExchangeResponse:
    """Cross-IdP token exchange — the embedded browser leg (ADR-0002 Amendment 2).

    A host whose user is authenticated to a *foreign* IdP (e.g. the Alloy cockpit)
    posts that foreign access token here. We:
      1. pick the trusted IdP by the token's issuer (allowlist = ``FEDERATED_IDPS``),
      2. validate the token OFFLINE against that IdP's JWKS,
      3. require a **verified email** (guardrail),
      4. map it to a **provisioned** nannos user by email (existence == the link),
      5. mint a fresh nannos access token from that user's vaulted offline token
         (``user_offline_tokens``, via SchedulerTokenService — no new store).

    The widget then presents the returned nannos token on the socket. Inert unless
    ``FEDERATED_IDPS`` lists trusted issuers.
    """
    import jwt as _pyjwt

    from ringier_a2a_sdk.auth.jwt_validator import JWTValidationError

    from ..utils.jwt_validators import get_jwt_validator

    federation = config.federation
    if not federation.idps:
        raise HTTPException(status_code=404, detail="Federated exchange is not enabled")

    # 1. Peek the (unverified) issuer to select the trusted IdP; the signature is
    #    verified in step 2 against that IdP's JWKS.
    try:
        unverified = _pyjwt.decode(payload.token, options={"verify_signature": False})
    except Exception as exc:  # noqa: BLE001
        logger.warning("Federated exchange: malformed token (%s)", exc)
        raise HTTPException(status_code=400, detail="Malformed token")

    issuer = unverified.get("iss")
    idp = federation.issuer_map().get(issuer) if issuer else None
    if not idp:
        raise HTTPException(status_code=403, detail="Token issuer is not a trusted IdP")

    # 2. Validate against the FOREIGN issuer's JWKS (pins iss/exp; aud if configured).
    validator = get_jwt_validator(issuer=idp.issuer, expected_aud=idp.audience)
    try:
        claims = await validator.validate(payload.token)
    except JWTValidationError as exc:
        logger.warning("Federated exchange: token validation failed (%s)", exc)
        raise HTTPException(status_code=401, detail="Foreign token failed validation")

    # 3. Guardrail: only a verified email may be used as the identity join key.
    email = claims.get("email")
    if not email or claims.get("email_verified") is not True:
        raise HTTPException(status_code=403, detail="A verified email is required to federate")

    # 4. Map to a PROVISIONED nannos user (the user existing here IS the link).
    user_service = get_user_service(request)
    user = await user_service.get_user_by_email(db, email)
    if user is None:
        logger.warning("Federated exchange: no provisioned nannos user for asserted identity")
        raise HTTPException(status_code=403, detail="No provisioned nannos account for this identity")

    # 5. Mint from the vaulted offline token (user_offline_tokens).
    scheduler_token_service = getattr(request.app.state, "scheduler_token_service", None)
    if scheduler_token_service is None:
        raise HTTPException(status_code=503, detail="Token minting is not configured")
    try:
        access_token = await scheduler_token_service.mint_user_access_token(db, user.id)
    except ValueError:
        # User exists but never logged into nannos, so no offline token is vaulted.
        raise HTTPException(status_code=409, detail="User has not enrolled with nannos (no offline token)")
    except Exception as exc:  # noqa: BLE001
        logger.error("Federated exchange: mint failed (%s)", exc)
        raise HTTPException(status_code=502, detail="Failed to mint nannos token")

    logger.info("Federated exchange succeeded for user %s via IdP %s", user.id, idp.name)
    return FederatedExchangeResponse(access_token=access_token)


@router.get("/logout")
async def logout(request: Request) -> RedirectResponse:
    """Initiate logout flow.

    Query Parameters:
        redirectTo: URL to redirect to after logout (optional)

    Returns:
        Redirect to OIDC logout endpoint
    """
    auth_controller = get_auth_controller(request)
    return await auth_controller.get_logout(request)


@router.get("/logout-callback")
async def logout_callback(request: Request) -> RedirectResponse:
    """Handle OIDC logout callback.

    Query Parameters:
        state: State parameter

    Returns:
        Redirect to the specified page
    """
    auth_controller = get_auth_controller(request)
    return await auth_controller.get_logout_callback(request)


@router.get("/me")
async def get_current_user(
    request: Request,
    db: DbSession,
    user: User = Depends(require_auth_or_bearer_token),
) -> dict:
    """Get the current authenticated user's information.

    Returns:
        User information including id, email, name, role, and group memberships.

    Raises:
        401 Unauthorized: If the user is not authenticated.
    """
    user_group_service = get_user_group_service(request)
    user_settings_service = get_user_settings_service(request)
    # Get user's group memberships with their roles
    groups = await user_group_service.get_user_group_memberships(db, user.id)
    # Get settings for phone_number_override (lives in user_settings)
    settings = await user_settings_service.get_settings(db, user.id)
    effective_phone = settings.phone_number_override or user.phone_number_idp

    return {
        "id": user.id,
        "email": user.email,
        "first_name": user.first_name,
        "last_name": user.last_name,
        "company_name": user.company_name,
        "is_administrator": user.is_administrator,
        "role": user.role.value,  # Add user's system role
        "groups": groups,  # Add user's group memberships
        "phone_number": effective_phone,
        "phone_number_idp": user.phone_number_idp,
        "phone_number_override": settings.phone_number_override,
    }


@router.get("/me/settings", response_model=UserSettingsResponse)
async def get_current_user_settings(
    request: Request,
    db: DbSession,
    user: User = Depends(require_auth_or_bearer_token),
) -> UserSettingsResponse:
    """Get the current authenticated user's settings.

    Supports both session-based authentication and Bearer token authentication.
    The orchestrator can call this endpoint on behalf of a user.

    Returns:
        User settings including language and custom_prompt.

    Raises:
        401 Unauthorized: If the user is not authenticated.
    """
    user_settings_service = get_user_settings_service(request)
    settings = await user_settings_service.get_settings(db, user.id)
    await annotate_user_settings(request, db, settings)
    return UserSettingsResponse(data=settings)


class EntitlementVersionResponse(BaseModel):
    version: str
    settings_version: str


@router.get("/me/entitlement-version", response_model=EntitlementVersionResponse)
async def get_current_user_entitlement_version(
    db: DbSession,
    user: User = Depends(require_auth_or_bearer_token),
) -> EntitlementVersionResponse:
    """Opaque versions of the current user's entitlements and of their settings.

    The orchestrator fetches this once per turn and folds ``version`` into its per-user
    cache keys, so any entitlement change (tools, sub-agents, role) is picked up on the
    user's next turn on every replica without a push-based invalidation. ``settings_version``
    keys only its caches that bake in preferences (user record, embedded runnable), so a
    preference change (model, thinking, custom prompt) applies on the next turn without
    evicting capability discovery. Compare for
    equality only; the values have no other meaning. See ``services.entitlement_version``.
    """
    stamps = await compute_user_stamps(db, user.id)
    if stamps is None:
        raise HTTPException(status_code=404, detail="User not found")
    version, settings_version = stamps
    return EntitlementVersionResponse(version=version, settings_version=settings_version)


@router.patch("/me/settings", response_model=UserSettingsResponse)
async def update_current_user_settings(
    update_request: UserSettingsUpdate,
    request: Request,
    db: DbSession,
    user: User = Depends(require_auth),
    keycloak_admin_service: KeycloakAdminService | None = Depends(get_keycloak_admin_service),
) -> UserSettingsResponse:
    """Update the current authenticated user's settings.

    Args:
        update_request: Fields to update (language, timezone, custom_prompt, etc.)
                       Fields not provided will keep current values.
                       Fields explicitly set to null will be cleared.

    Returns:
        Updated user settings.

    Raises:
        401 Unauthorized: If the user is not authenticated.
    """

    user_settings_service = get_user_settings_service(request)

    # Guard: block direct phone_number_override via PATCH when Verify is configured
    if (
        "phone_number_override" in update_request.model_fields_set
        and update_request.phone_number_override is not None
        and _phone_verification_service.is_configured
    ):
        raise HTTPException(
            status_code=400,
            detail="Phone number override can only be set through the verified phone flow. "
            "Use POST /me/phone/verify and /me/phone/confirm instead.",
        )

    # Tool entries are keys or console names; one the user already has is kept as it is.
    if "mcp_tools" in update_request.model_fields_set and update_request.mcp_tools:
        current = await user_settings_service.get_settings(db, user.id)
        try:
            check_tool_entries(update_request.mcp_tools, field="mcp_tools", already_stored=current.mcp_tools)
        except ToolEntryError as e:
            raise e.to_http() from e

    # Use model_fields_set to detect which fields were explicitly provided
    # If field is in model_fields_set, pass its value (including None)
    # If field is not in model_fields_set, pass _UNSET to keep current value
    settings = await user_settings_service.upsert_settings(
        db,
        user.id,
        language=update_request.language if "language" in update_request.model_fields_set else _UNSET,
        timezone_str=update_request.timezone if "timezone" in update_request.model_fields_set else _UNSET,
        custom_prompt=update_request.custom_prompt if "custom_prompt" in update_request.model_fields_set else _UNSET,
        mcp_tools=update_request.mcp_tools if "mcp_tools" in update_request.model_fields_set else _UNSET,
        preferred_model=update_request.preferred_model
        if "preferred_model" in update_request.model_fields_set
        else _UNSET,
        enable_thinking=update_request.enable_thinking
        if "enable_thinking" in update_request.model_fields_set
        else _UNSET,
        thinking_level=update_request.thinking_level if "thinking_level" in update_request.model_fields_set else _UNSET,
        phone_number_override=update_request.phone_number_override
        if "phone_number_override" in update_request.model_fields_set
        else _UNSET,
        tool_bypass_rules=update_request.tool_bypass_rules
        if "tool_bypass_rules" in update_request.model_fields_set
        else _UNSET,
    )
    await db.commit()

    # Sync phone override to Keycloak if it was updated
    if "phone_number_override" in update_request.model_fields_set and keycloak_admin_service is not None:
        try:
            await keycloak_admin_service.sync_phone_number_override(user.sub, update_request.phone_number_override)
        except KeycloakSyncError as e:
            logger.warning(f"Failed to sync phone override to Keycloak for user {user.id}: {e}")
            # Non-blocking: log but don't fail the request

    await annotate_user_settings(request, db, settings)
    return UserSettingsResponse(data=settings)


class ToolBypassRuleRequest(BaseModel):
    """Request to set or remove a tool bypass rule."""

    tool_name: str
    server_slug: str = "_self"
    bypass_all: bool | None = None
    bypass_patterns: dict[str, list[str]] | None = None
    remove: bool = False


class ToolBypassRuleResponse(BaseModel):
    """Response after modifying a bypass rule."""

    tool_bypass_rules: dict


@router.put("/me/settings/tool-bypass", response_model=ToolBypassRuleResponse)
async def upsert_tool_bypass_rule(
    body: ToolBypassRuleRequest,
    request: Request,
    db: DbSession,
    user: User = Depends(require_auth_or_bearer_token),
) -> ToolBypassRuleResponse:
    """Set or remove a tool bypass rule for the current user.

    Used by the orchestrator after a user approves with "don't ask again".
    Also used by the frontend settings page to manage bypass rules.
    """
    user_settings_service = get_user_settings_service(request)
    settings = await user_settings_service.get_settings(db, user.id)

    rules: dict = dict(settings.tool_bypass_rules)
    key = f"{body.tool_name}::{body.server_slug}"

    if body.remove:
        rules.pop(key, None)
    elif body.bypass_all:
        rules[key] = {"bypass_all": True}
    elif body.bypass_patterns:
        existing = rules.get(key, {})
        existing_patterns: dict = existing.get("bypass_patterns", {}) if isinstance(existing, dict) else {}
        # Merge new patterns into existing
        for param, patterns in body.bypass_patterns.items():
            current = set(existing_patterns.get(param, []))
            current.update(patterns)
            existing_patterns[param] = sorted(current)
        rules[key] = {"bypass_patterns": existing_patterns}
    else:
        # No bypass_all and no bypass_patterns — treat as bypass_all
        rules[key] = {"bypass_all": True}

    await user_settings_service.upsert_settings(db, user.id, tool_bypass_rules=rules)
    await db.commit()

    return ToolBypassRuleResponse(tool_bypass_rules=rules)


@router.post("/me/phone/verify")
async def send_phone_verification(
    request_body: PhoneVerificationRequest,
    user: User = Depends(require_auth),
) -> dict:
    """Send a verification code to the given phone number.

    Args:
        request_body: Phone number and channel (sms or call).

    Returns:
        Status confirmation.

    Raises:
        400: If phone number format is invalid.
        503: If Twilio Verify is not configured.
    """
    if not _phone_verification_service.is_configured:
        raise HTTPException(status_code=503, detail="Phone verification is not configured")

    if not PhoneVerificationService.validate_e164(request_body.phone_number):
        raise HTTPException(status_code=400, detail="Invalid phone number. Use E.164 format (e.g. +41791234567).")

    if request_body.channel not in ("sms", "call"):
        raise HTTPException(status_code=400, detail="Channel must be 'sms' or 'call'.")

    try:
        sent = await _phone_verification_service.send_verification(request_body.phone_number, request_body.channel)
        if not sent:
            raise HTTPException(status_code=500, detail="Failed to send verification code")
        return {"status": "pending", "phone_number": request_body.phone_number}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error("Phone verification send error: %s", e)
        raise HTTPException(status_code=500, detail="Failed to send verification code")


@router.post("/me/phone/confirm")
async def confirm_phone_verification(
    request_body: PhoneVerificationCheckRequest,
    request: Request,
    db: DbSession,
    user: User = Depends(require_auth),
    keycloak_admin_service: KeycloakAdminService | None = Depends(get_keycloak_admin_service),
) -> dict:
    """Verify the code and save the phone number as the user's override.

    Args:
        request_body: Phone number and the 6-digit code.

    Returns:
        Updated user with the verified phone number.

    Raises:
        400: If the code is incorrect.
        503: If Twilio Verify is not configured.
    """
    if not _phone_verification_service.is_configured:
        raise HTTPException(status_code=503, detail="Phone verification is not configured")

    approved = await _phone_verification_service.check_verification(request_body.phone_number, request_body.code)
    if not approved:
        raise HTTPException(status_code=400, detail="Invalid or expired verification code")

    # Code verified — save the phone number override in user settings
    user_settings_service = get_user_settings_service(request)
    settings = await user_settings_service.upsert_settings(db, user.id, phone_number_override=request_body.phone_number)
    await db.commit()

    # Sync phone override to Keycloak
    if keycloak_admin_service is not None:
        try:
            await keycloak_admin_service.sync_phone_number_override(user.sub, request_body.phone_number)
        except KeycloakSyncError as e:
            logger.warning(f"Failed to sync phone override to Keycloak for user {user.id}: {e}")
            # Non-blocking: log but don't fail the request

    logger.info("Phone number verified and saved for user %s", user.id)
    return {
        "phone_number": settings.phone_number_override or user.phone_number_idp,
        "phone_number_idp": user.phone_number_idp,
        "phone_number_override": settings.phone_number_override,
    }


@router.delete("/me/phone/override")
async def clear_phone_override(
    request: Request,
    db: DbSession,
    user: User = Depends(require_auth),
    keycloak_admin_service: KeycloakAdminService | None = Depends(get_keycloak_admin_service),
) -> dict:
    """Clear the user's phone number override, reverting to the IdP number.

    Returns:
        Updated phone number fields.
    """
    user_settings_service = get_user_settings_service(request)
    await user_settings_service.upsert_settings(db, user.id, phone_number_override=None)
    await db.commit()

    # Sync phone override to Keycloak — reset to IdP phone so the attribute is never empty.
    # The direct attribute mapper requires phoneNumberOverride to always be populated.
    if keycloak_admin_service is not None:
        try:
            await keycloak_admin_service.sync_phone_number_override(user.sub, user.phone_number_idp)
        except KeycloakSyncError as e:
            logger.warning(f"Failed to sync phone override reset to Keycloak for user {user.id}: {e}")
            # Non-blocking: log but don't fail the request

    return {
        "phone_number": user.phone_number_idp,
        "phone_number_idp": user.phone_number_idp,
        "phone_number_override": None,
    }


class AdminModeToggleRequest(BaseModel):
    """Request model for admin mode toggle."""

    enabled: bool


class AdminModeToggleResponse(BaseModel):
    """Response model for admin mode toggle."""

    success: bool
    enabled: bool


@router.post("/admin-mode", response_model=AdminModeToggleResponse)
async def toggle_admin_mode(
    toggle_request: AdminModeToggleRequest,
    request: Request,
    db: DbSession,
    user: User = Depends(require_auth),
) -> AdminModeToggleResponse:
    """Log admin mode toggle for audit trail.

    This endpoint is called when a user toggles admin mode on or off.
    It logs the action for audit purposes.

    Args:
        request: Admin mode toggle request with enabled state

    Returns:
        Success response with the new admin mode state.

    Raises:
        401 Unauthorized: If the user is not authenticated.
        403 Forbidden: If the user is not an administrator.
    """
    if not user.is_administrator:
        raise HTTPException(
            status_code=403,
            detail="Only administrators can toggle admin mode",
        )

    audit_service = get_audit_service(request)
    # Log the admin mode toggle for audit
    await audit_service.log_action(
        db=db,
        actor=user,
        entity_type=AuditEntityType.SESSION,
        entity_id=user.sub,
        action=AuditAction.ADMIN_MODE_ACTIVATED,
        changes={"enabled": toggle_request.enabled},
    )
    await db.commit()

    logger.info("Admin mode %s by user %s", "enabled" if toggle_request.enabled else "disabled", user.id)

    return AdminModeToggleResponse(success=True, enabled=toggle_request.enabled)


class ImpersonateStartRequest(BaseModel):
    """Request model for starting user impersonation."""

    target_user_id: str


class ImpersonateResponse(BaseModel):
    """Response model for impersonation endpoints."""

    success: bool
    message: str


@router.post("/impersonate/start", response_model=ImpersonateResponse)
async def start_impersonation(
    impersonate_request: ImpersonateStartRequest,
    request: Request,
    db: DbSession,
    user: User = Depends(require_admin),
) -> ImpersonateResponse:
    """Start impersonating another user (admin only).

    This endpoint allows administrators to impersonate other users for support and troubleshooting.
    Requires admin mode to be enabled and logs the impersonation start for audit purposes.

    Args:
        impersonate_request: Request containing the target user ID to impersonate

    Returns:
        Success response with impersonation details.

    Raises:
        401 Unauthorized: If the user is not authenticated.
        403 Forbidden: If the user is not an active administrator or admin mode is not enabled.
        404 Not Found: If the target user does not exist.
    """
    # Validate target user exists
    user_service = get_user_service(request)
    target_user = await user_service.get_user(db, impersonate_request.target_user_id)
    if not target_user:
        raise HTTPException(
            status_code=404,
            detail=f"User {impersonate_request.target_user_id} not found",
        )

    # Log the impersonation start
    audit_service = get_audit_service(request)
    await audit_service.log_action(
        db=db,
        actor=user,
        entity_type=AuditEntityType.SESSION,
        entity_id=impersonate_request.target_user_id,
        action=AuditAction.IMPERSONATION_START,
        changes={
            "admin_user_id": user.id,
            "admin_email": user.email,
            "target_user_id": target_user.id,
            "target_email": target_user.email,
        },
    )
    await db.commit()

    logger.info(f"Impersonation started: admin {user.id} -> target user {target_user.id}")

    return ImpersonateResponse(
        success=True,
        message=f"Successfully started impersonating {target_user.email}",
    )


@router.post("/impersonate/stop", response_model=ImpersonateResponse)
async def stop_impersonation(
    request: Request,
    db: DbSession,
    user: User = Depends(require_auth),
) -> ImpersonateResponse:
    """Stop impersonating a user (admin only).

    This endpoint stops the current impersonation session and logs the event for audit purposes.
    The user parameter will be the original admin user if called from impersonation context,
    or the admin themselves if impersonation already ended.

    Args:
        request: FastAPI request

    Returns:
        Success response.

    Raises:
        401 Unauthorized: If the user is not authenticated.
        403 Forbidden: If the user is not an administrator.
    """
    if not user.is_administrator:
        raise HTTPException(
            status_code=403,
            detail="Only administrators can stop impersonation",
        )

    # Check if there's an original user in request state (means impersonation is active)
    original_user = getattr(request.state, "original_user", None)

    # Determine who to log as (original admin if impersonating, current user otherwise)
    actor_user = original_user if original_user else user

    # Log the impersonation stop
    audit_service = get_audit_service(request)
    await audit_service.log_action(
        db=db,
        actor=actor_user,
        entity_type=AuditEntityType.SESSION,
        entity_id=actor_user.sub,
        action=AuditAction.IMPERSONATION_END,
        changes={
            "admin_user_id": actor_user.id,
            "admin_email": actor_user.email,
        },
    )
    await db.commit()

    logger.info(f"Impersonation stopped by {actor_user.id}")

    return ImpersonateResponse(
        success=True,
        message="Successfully stopped impersonation",
    )
