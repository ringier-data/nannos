"""Router for sub-agent management endpoints."""

import logging
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from ..db.session import DbSession
from ..dependencies import (
    has_capability,
    is_admin_mode,
    require_admin,
    require_approver,
    require_auth,
    require_auth_or_bearer_token,
    require_session_or_service_account,
)
from ..models.listing import ActivationFilter, OwnershipFilter
from ..models.tool_entries import ToolEntryError, check_tool_entries
from ..models.sub_agent import (
    SubAgent,
    SubAgentApproval,
    SubAgentConfigVersion,
    SubAgentCreate,
    SubAgentGroupPermissionResponse,
    SubAgentListFullResponse,
    SubAgentListItem,
    SubAgentListResponse,
    SubAgentPermissionsUpdate,
    SubAgentSetDefaultVersion,
    SubAgentStatus,
    SubAgentSubmitRequest,
    SubAgentType,
    SubAgentUpdate,
    SubAgentVersionApproval,
)
from ..models.embed_binding import (
    EmbedBinding,
    EmbedBindingProbe,
    EmbedBindingProbeRequest,
    EmbedBindingUpsert,
)
from ..models.user import User
from ..public_api import PUBLIC_TAG
from ..services.model_status import annotate_models
from ..services.embed_binding_service import EmbedBindingError, EmbedBindingService
from ..services.sub_agent_service import SubAgentService

logger = logging.getLogger(__name__)

router: APIRouter = APIRouter(prefix="/api/v1/sub-agents", tags=["sub-agents"])


def get_sub_agent_service(request: Request) -> SubAgentService:
    """Get sub-agent service from app state."""
    return request.app.state.sub_agent_service


def get_embed_binding_service(request: Request) -> EmbedBindingService:
    """Get the embed binding service (ADR-0006) from app state."""
    return request.app.state.embed_binding_service


#: Fields the host ALWAYS publishes for a bound sub-agent (ADR-0006).
_HOST_MANAGED_FIELDS = ("description", "system_prompt", "skills")


async def _ensure_readable(
    request: Request, db: AsyncSession, service: SubAgentService, sub_agent: SubAgent, user: User
) -> None:
    """403 unless *user* may read *sub_agent*: an administrator in admin mode, else
    ``SubAgentService.can_read`` (anyone the console lists it for, or the principal holding a
    resource grant on it; ADR-0019, every grant role includes viewer). A deleted agent is 404
    outside admin mode: a grant left on it must not keep it readable."""
    if is_admin_mode(request, user):
        return
    if sub_agent.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Sub-agent not found")
    if not await service.can_read(db, sub_agent, user.id):
        raise HTTPException(status_code=403, detail="Access denied")


async def _reject_if_embed_bound(
    request: Request,
    db: AsyncSession,
    sub_agent_id: int,
    data: SubAgentUpdate | None = None,
    *,
    deleting: bool = False,
) -> None:
    """Refuse edits the embed sync would overwrite (ADR-0006).

    A host-bound sub-agent's prompt, description and skills are written by the sync;
    so are the tool list, model tier and thinking level WHEN the host publishes them.
    Whatever the host leaves out stays a Nannos-side setting and remains editable
    here. Whole-version operations (revert, delete, default) pass ``data=None`` and are
    refused outright, since they swap the content under the binding.

    Deleting the sub-agent (``deleting=True``) is refused too: the delete is soft, so
    the binding and its azps would stay behind — the sync would keep writing versions
    into a deleted agent, connects would keep activating users for it, and the azps
    would stay claimed against any replacement binding.
    """
    service = getattr(request.app.state, "embed_binding_service", None)
    if service is None:
        return
    binding = await service.get_binding(db, sub_agent_id)
    if binding is None:
        return
    if deleting:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Sub-agent {sub_agent_id} is managed by {binding.base_url}. "
                "Remove the embed binding first, then delete the sub-agent."
            ),
        )
    if data is None:
        touched = ["the version"]
    else:
        touched = [f for f in _HOST_MANAGED_FIELDS if getattr(data, f) is not None]
        published = binding.agent
        if published is not None:
            if published.tools is not None and data.mcp_tools is not None:
                touched.append("mcp_tools")
            if published.model_tier is not None and (
                data.model_tier is not None or data.model is not None
            ):
                touched.append("model_tier/model")
            if published.thinking_level is not None and (
                data.thinking_level is not None or data.enable_thinking is not None
            ):
                touched.append("thinking")
    if touched:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Sub-agent {sub_agent_id} is managed by {binding.base_url}: {', '.join(touched)} "
                "is published there and would be overwritten by the next sync. Change it in the host's "
                "repository, or remove the embed binding first."
            ),
        )


@router.get(
    "", response_model=SubAgentListResponse, tags=["MCP", PUBLIC_TAG], operation_id="console_list_sub_agents"
)
async def list_sub_agents(
    request: Request,
    db: DbSession,
    user: User = Depends(require_auth_or_bearer_token),
    status: SubAgentStatus | None = Query(None, description="Filter by status"),
    ownership: OwnershipFilter | None = Query(
        None, description="Restrict to sub-agents the caller owns, or ones shared with them"
    ),
    activated_only: bool = Query(False, description="Only show activated sub-agents"),
    activation: ActivationFilter | None = Query(
        None, description="Filter by whether the sub-agent is activated for the caller"
    ),
    type_filter: SubAgentType | None = Query(
        None, alias="type", description="Filter by sub-agent type"
    ),
    search: str | None = Query(None, description="Search by name or description"),
    page: int = Query(1, ge=1, description="Page number"),
    # Unbounded by default: the orchestrator builds a user's whole registry from
    # this endpoint, so a page size must never be assumed on its behalf.
    limit: int | None = Query(None, ge=1, le=100, description="Items per page"),
) -> SubAgentListResponse:
    """List sub-agents accessible to the current user.

    Supports both user session authentication and Bearer token authentication.
    The orchestrator can call this endpoint on behalf of a user by passing
    the user's access token as a Bearer token.

    - Regular users see their own sub-agents + public sub-agents + those assigned to their groups
    - Admins (with admin mode enabled) see all sub-agents
    - When impersonating, shows only what the impersonated user can see (not admin view)
    - Use `status` to filter by status (e.g., pending_approval for admin queue)
    - Use `ownership=owned` (or `shared`) to see only one side of that split
    - Use `activated_only=true` to see only activated sub-agents (for orchestrator)
    """
    sub_agent_service = get_sub_agent_service(request)
    try:
        # When impersonating, always use impersonated user's view (not admin view)
        # Admin privileges are for operations, not for seeing everything the user sees
        is_impersonating = hasattr(request.state, "original_user") and request.state.original_user
        effective_admin = is_admin_mode(request, user) and not is_impersonating

        sub_agents, total = await sub_agent_service.get_accessible_sub_agents(
            db,
            user.id,
            # An ownership split is a question about this user's own relation to
            # each agent, so it is answered from their view, not the admin one.
            is_admin=False if ownership else effective_admin,
            status_filter=status,
            include_owned=True,
            activated_only=activated_only,
            activation=activation,
            ownership=ownership,
            type_filter=type_filter,
            search=search,
            page=page,
            limit=limit,
        )

        # Resolve skill references so names/descriptions are populated (needed by orchestrator)
        await sub_agent_service.resolve_imported_skills_bulk(db, sub_agents)

        items = [SubAgentListItem.from_sub_agent(sa) for sa in sub_agents]
        return SubAgentListResponse(items=items, total=total)
    except Exception as e:
        logger.error(f"Failed to list sub-agents: {e}")
        raise HTTPException(status_code=500, detail="Failed to list sub-agents")


@router.get("/activated", response_model=SubAgentListFullResponse, operation_id="list_activated_sub_agents")
async def list_activated_sub_agents(
    request: Request,
    db: DbSession,
    user: User = Depends(require_auth_or_bearer_token),
) -> SubAgentListFullResponse:
    """List activated sub-agents with full skill content (body + files).

    Internal endpoint used by the orchestrator to build sub-agent configs
    with complete skill data for execution. Not exposed as an MCP tool.
    """
    sub_agent_service = get_sub_agent_service(request)
    try:
        # Deliberately unpaged: the orchestrator builds the user's whole registry
        # from this response.
        sub_agents, _ = await sub_agent_service.get_accessible_sub_agents(
            db, user.id, is_admin=False, status_filter=SubAgentStatus.APPROVED, activated_only=True
        )

        # Resolve skill references with full body content
        await sub_agent_service.resolve_imported_skills_bulk(db, sub_agents)
        # Resolve model lifecycle so the orchestrator runs effective_model directly.
        await annotate_models(request, db, [sa.config_version for sa in sub_agents])
        # Mark embed-bound sub-agents (ADR-0006): the orchestrator gives a bound agent
        # with no tool list every tool the user has, so it must know which ones are bound.
        embed_service = getattr(request.app.state, "embed_binding_service", None)
        if embed_service is not None:
            bindings = await embed_service.get_bindings_for(db, [sa.id for sa in sub_agents])
            for sa in sub_agents:
                sa.embed_binding = bindings.get(sa.id)

        return SubAgentListFullResponse(items=sub_agents, total=len(sub_agents))
    except Exception as e:
        logger.error(f"Failed to list activated sub-agents: {e}")
        raise HTTPException(status_code=500, detail="Failed to list activated sub-agents")


@router.get("/pending", response_model=SubAgentListResponse)
async def list_pending_approvals(
    request: Request,
    db: DbSession,
    user: User = Depends(require_admin),
    search: str | None = Query(None, description="Search by name or description"),
    page: int = Query(1, ge=1, description="Page number"),
    limit: int | None = Query(None, ge=1, le=100, description="Items per page"),
) -> SubAgentListResponse:
    """List sub-agents pending approval (admin only)."""
    sub_agent_service = get_sub_agent_service(request)
    try:
        sub_agents, total = await sub_agent_service.get_pending_approvals(
            db, search=search, page=page, limit=limit
        )
        items = [SubAgentListItem.from_sub_agent(sa) for sa in sub_agents]
        return SubAgentListResponse(items=items, total=total)
    except Exception as e:
        logger.error(f"Failed to list pending approvals: {e}")
        raise HTTPException(status_code=500, detail="Failed to list pending approvals")


@router.get("/configs/by-hash/{version_hash}", response_model=SubAgent)
async def get_sub_agent_by_config_hash(
    request: Request,
    version_hash: str,
    db: DbSession,
    user: User = Depends(require_auth_or_bearer_token),
) -> SubAgent:
    """Get a sub-agent by config version hash.

    Used by the orchestrator to fetch a specific version for playground testing.
    Returns the sub-agent with the specified version's data embedded in config_version.

    User must be owner or have group access to the sub-agent.
    """
    sub_agent_service = get_sub_agent_service(request)
    try:
        sub_agent = await sub_agent_service.get_sub_agent_by_version_hash(db, version_hash)
        if not sub_agent:
            raise HTTPException(status_code=404, detail="Config version not found")

        await _ensure_readable(request, db, sub_agent_service, sub_agent, user)

        await sub_agent_service.resolve_imported_skills(db, sub_agent)
        await annotate_models(request, db, [sub_agent.config_version])
        # Same marker as the activated list, so the playground runs a bound agent the same way.
        embed_service = getattr(request.app.state, "embed_binding_service", None)
        if embed_service is not None:
            sub_agent.embed_binding = await embed_service.get_binding(db, sub_agent.id)
        return sub_agent
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to get sub-agent by version hash {version_hash}: {e}")
        raise HTTPException(status_code=500, detail="Failed to get sub-agent")


@router.get("/configs/{config_version_id}", response_model=SubAgent)
async def get_sub_agent_by_config_version(
    request: Request,
    config_version_id: int,
    db: DbSession,
    user: User = Depends(require_auth_or_bearer_token),
) -> SubAgent:
    """Get a sub-agent by config version ID.

    Used by the orchestrator to fetch a specific version for playground testing.
    Returns the sub-agent with the specified version's data embedded in config_version.

    User must be owner or have group access to the sub-agent.
    """
    sub_agent_service = get_sub_agent_service(request)
    try:
        sub_agent = await sub_agent_service.get_sub_agent_by_config_version_id(db, config_version_id)
        if not sub_agent:
            raise HTTPException(status_code=404, detail="Config version not found")

        await _ensure_readable(request, db, sub_agent_service, sub_agent, user)

        await sub_agent_service.resolve_imported_skills(db, sub_agent)
        await annotate_models(request, db, [sub_agent.config_version])
        return sub_agent
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to get sub-agent by config version {config_version_id}: {e}")
        raise HTTPException(status_code=500, detail="Failed to get sub-agent")


@router.post("", response_model=SubAgent, status_code=201, tags=["MCP"], operation_id="console_create_sub_agent")
async def create_sub_agent(
    request: Request,
    data: SubAgentCreate,
    db: DbSession,
    user: User = Depends(require_auth_or_bearer_token),
) -> SubAgent:
    """Create a new sub-agent.

    The sub-agent will be created in 'draft' status.
    Use POST /{id}/submit to submit for approval.

    Supports both session-based authentication and Bearer token authentication.
    """
    sub_agent_service = get_sub_agent_service(request)
    try:
        check_tool_entries(data.mcp_tools, field="mcp_tools")
        sub_agent = await sub_agent_service.create_sub_agent(db, data, actor=user)
        return sub_agent
    except ToolEntryError as e:
        raise e.to_http() from e
    except ValueError as e:
        logger.debug(f"Validation error creating sub-agent: {e}")
        raise HTTPException(status_code=422, detail=str(e))
    except Exception as e:
        logger.error(f"Failed to create sub-agent: {e}")
        raise HTTPException(status_code=500, detail="Failed to create sub-agent")


# --- Embed bindings (ADR-0006): a sub-agent whose definition is published by a host ------


@router.get("/embed-bindings", response_model=list[EmbedBinding])
async def list_embed_bindings(
    request: Request,
    db: DbSession,
    user: User = Depends(require_admin),
) -> list[EmbedBinding]:
    """Every sub-agent bound to a host, with the state of its last sync. Admin only."""
    return await get_embed_binding_service(request).list_bindings(db)


@router.post("/embed-bindings/probe", response_model=EmbedBindingProbe)
async def probe_embed_authority(
    request: Request,
    data: EmbedBindingProbeRequest,
    user: User = Depends(require_admin),
) -> EmbedBindingProbe:
    """Read an authority's published definition without creating anything. Admin only.

    A dry run of what ``POST /embed-bindings`` would read: the same fetch, digest checks
    and validation. Always answers 200 — ``ok`` says whether the authority could be read,
    and ``error`` carries the reason when it could not.
    """
    return await get_embed_binding_service(request).probe(data.base_url)


@router.post("/embed-bindings", response_model=EmbedBinding, status_code=201)
async def create_embed_bound_sub_agent(
    request: Request,
    data: EmbedBindingUpsert,
    db: DbSession,
    user: User = Depends(require_admin),
) -> EmbedBinding:
    """Create a local sub-agent from a host's published definition and bind it. Admin only.

    The host is read first; if it cannot be read, nothing is created. The new sub-agent
    is named after the published agent, owned by the calling admin, private, and gets
    version 1 as its approved default. Use ``PUT /{id}/embed-binding`` to bind a
    sub-agent that already exists.
    """
    try:
        return await get_embed_binding_service(request).create_bound_sub_agent(
            db, user, data
        )
    except EmbedBindingError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.put("/{sub_agent_id}/embed-binding", response_model=EmbedBinding)
async def set_embed_binding(
    request: Request,
    sub_agent_id: int,
    data: EmbedBindingUpsert,
    db: DbSession,
    user: User = Depends(require_admin),
) -> EmbedBinding:
    """Bind a local sub-agent to the host that publishes its definition.

    ``base_url`` serves ``/.well-known/agent-skills/``; ``azps`` are the OAuth client ids
    whose tokens select this sub-agent for embed mode and activate their users on arrival.
    Syncs immediately: the response carries the synced revision, or ``last_error`` when
    the host could not be read. From now on the sub-agent's content is read-only here.
    """
    try:
        return await get_embed_binding_service(request).upsert_binding(
            db, user, sub_agent_id, data
        )
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except EmbedBindingError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.delete("/{sub_agent_id}/embed-binding", status_code=204)
async def remove_embed_binding(
    request: Request,
    sub_agent_id: int,
    db: DbSession,
    user: User = Depends(require_admin),
) -> None:
    """Unbind. The sub-agent keeps its last synced version and becomes editable again."""
    if not await get_embed_binding_service(request).delete_binding(db, user, sub_agent_id):
        raise HTTPException(
            status_code=404, detail=f"Sub-agent {sub_agent_id} has no embed binding"
        )


@router.post("/{sub_agent_id}/embed-binding/refresh", response_model=EmbedBinding)
async def refresh_embed_binding(
    request: Request,
    sub_agent_id: int,
    db: DbSession,
    user: User = Depends(require_admin),
) -> EmbedBinding:
    """Fetch the host definition now, bypassing the cache, and sync if it changed."""
    try:
        return await get_embed_binding_service(request).sync_binding(
            db, sub_agent_id, force=True
        )
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.get("/{sub_agent_id}", response_model=SubAgent, tags=[PUBLIC_TAG], operation_id="get_sub_agent")
async def get_sub_agent(
    request: Request,
    sub_agent_id: int,
    db: DbSession,
    user: User = Depends(require_auth_or_bearer_token),
    version: int | Literal["default"] | None = Query(
        None,
        description=(
            "Which version's config to embed: a version number, `default` for the approved "
            "default version (whatever a reviewer signed off, the one delegations and scheduled "
            "runs execute), or omitted for the current version (the newest, possibly a draft). "
            "`default` on an agent with no approved version returns the agent with `config_version` null."
        ),
    ),
) -> SubAgent:
    """Get a sub-agent by ID.

    Returns the sub-agent with owner info and the specified version's config.
    If no version is specified, returns the current version; ``default`` names the
    approved default version by role rather than by number, so a caller that wants
    "what was approved" gets it in one read instead of reading the number first and
    the version second (with a default change able to land in between).
    User must be owner, have group access, or be admin (with admin mode enabled).
    """
    sub_agent_service = get_sub_agent_service(request)
    try:
        sub_agent = await sub_agent_service.get_sub_agent_by_id(db, sub_agent_id, version=version)
        if not sub_agent:
            raise HTTPException(status_code=404, detail="Sub-agent not found")
        await _ensure_readable(request, db, sub_agent_service, sub_agent, user)

        await sub_agent_service.resolve_imported_skills(db, sub_agent)
        await annotate_models(request, db, [sub_agent.config_version])
        # The bearer's own standing on the agent, as the listings report it. A run that
        # reads one agent by id (agent-runner, for the subscriber of a scheduled job)
        # gets the same value a delegation from a conversation would.
        await sub_agent_service.populate_effective_permissions(db, [sub_agent], user.id)
        embed_service = getattr(request.app.state, "embed_binding_service", None)
        if embed_service is not None:
            sub_agent.embed_binding = await embed_service.get_binding(db, sub_agent_id)
        return sub_agent
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to get sub-agent {sub_agent_id}: {e}")
        raise HTTPException(status_code=500, detail="Failed to get sub-agent")


@router.patch(
    "/{sub_agent_id}", response_model=SubAgent, tags=["MCP", PUBLIC_TAG], operation_id="console_update_sub_agent"
)
async def update_sub_agent(
    request: Request,
    sub_agent_id: int,
    data: SubAgentUpdate,
    db: DbSession,
    user: User = Depends(require_auth_or_bearer_token),
) -> SubAgent:
    """Update a sub-agent's core configuration (name, system prompt, model, MCP tools).

    **IMPORTANT**: Do NOT use this tool for skill operations (create/update/delete).
    Use the dedicated skill tools instead:
    - console_create_skill (scope='personal', 'group', or 'default')
    - console_update_skill (scope='personal', 'group', or 'default')
    - console_remove_skill (scope='personal', 'group', or 'default')
    - console_activate_skill (scope='personal', 'group', or 'default')
    - console_update_playbook (scope='personal' or 'group')

    Use this tool ONLY for: system_prompt, model, name, mcp_tools, is_public.

    Requires write permission: the caller owns the agent, or a group they have write access
    in can reach it, or they are an admin in admin mode. Anything else — a system agent,
    another user's agent, admin mode off — is refused with 403, so do not propose this call
    for an agent the user can only read (its page offers no edit): tell them they lack write
    access here and who has it. Configuration changes create a new version that may require
    approval.

    (A maintainer or owner resource grant, ADR-0019, also allows it, but only on the holder's
    own session, service-account token or CLI login, never through the assistant. Through a
    grant, changing is_public needs the owner role.)
    """
    sub_agent_service = get_sub_agent_service(request)
    try:
        await _reject_if_embed_bound(request, db, sub_agent_id, data)
        sub_agent = await sub_agent_service.update_sub_agent(db, sub_agent_id, data, actor=user)
        if not sub_agent:
            raise HTTPException(status_code=404, detail="Sub-agent not found")
        return sub_agent
    except PermissionError as e:
        raise HTTPException(
            status_code=403,
            detail=(
                f"[ERROR_TYPE: auth] {e}. "
                "If you want to customize this agent's behavior, try console_create_skill or "
                "console_update_playbook with scope='personal' instead."
            ),
        )
    except ToolEntryError as e:
        raise e.to_http() from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to update sub-agent {sub_agent_id}: {e}")
        raise HTTPException(status_code=500, detail="Failed to update sub-agent")


@router.delete("/{sub_agent_id}", status_code=204)
async def delete_sub_agent(
    request: Request,
    sub_agent_id: int,
    db: DbSession,
    user: User = Depends(require_session_or_service_account),
) -> None:
    """Delete a sub-agent. Refused (409) while an embed binding exists (ADR-0006)."""
    sub_agent_service = get_sub_agent_service(request)
    try:
        await _reject_if_embed_bound(request, db, sub_agent_id, deleting=True)
        deleted = await sub_agent_service.delete_sub_agent(
            db, sub_agent_id, actor=user, is_admin=is_admin_mode(request, user)
        )
        if not deleted:
            raise HTTPException(status_code=404, detail="Sub-agent not found")
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to delete sub-agent {sub_agent_id}: {e}")
        raise HTTPException(status_code=500, detail="Failed to delete sub-agent")


@router.post("/{sub_agent_id}/activate", status_code=200)
async def activate_sub_agent(
    request: Request,
    sub_agent_id: int,
    db: DbSession,
    user: User = Depends(require_auth),
) -> dict:
    """Activate a sub-agent for the current user.

    User must have access to the sub-agent (owner, public, or group member).
    Sub-agent must be approved (have a default_version).
    """
    sub_agent_service = get_sub_agent_service(request)
    try:
        effective_admin = is_admin_mode(request, user)
        activated = await sub_agent_service.activate_sub_agent(db, sub_agent_id, is_admin=effective_admin, actor=user)
        if activated:
            return {"message": "Sub-agent activated successfully"}
        else:
            return {"message": "Sub-agent was already activated"}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to activate sub-agent {sub_agent_id}: {e}")
        raise HTTPException(status_code=500, detail="Failed to activate sub-agent")


@router.post("/{sub_agent_id}/deactivate", status_code=200)
async def deactivate_sub_agent(
    request: Request,
    sub_agent_id: int,
    db: DbSession,
    user: User = Depends(require_auth),
) -> dict:
    """Deactivate a sub-agent for the current user."""
    sub_agent_service = get_sub_agent_service(request)
    try:
        deactivated = await sub_agent_service.deactivate_sub_agent(db, sub_agent_id, actor=user)
        if deactivated:
            return {"message": "Sub-agent deactivated successfully"}
        else:
            return {"message": "Sub-agent was not activated"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to deactivate sub-agent {sub_agent_id}: {e}")
        raise HTTPException(status_code=500, detail="Failed to deactivate sub-agent")


@router.post("/{sub_agent_id}/submit", response_model=SubAgent)
async def submit_for_approval(
    request: Request,
    sub_agent_id: int,
    data: SubAgentSubmitRequest,
    db: DbSession,
    user: User = Depends(require_auth),
) -> SubAgent:
    """Submit a draft sub-agent for admin approval.

    Only the owner can submit. Sub-agent must be in 'draft' or 'rejected' status.
    Requires a change_summary describing what changed in this version.
    """
    sub_agent_service = get_sub_agent_service(request)
    try:
        sub_agent = await sub_agent_service.submit_for_approval(db, sub_agent_id, data.change_summary, actor=user)
        if not sub_agent:
            raise HTTPException(status_code=404, detail="Sub-agent not found")
        return sub_agent
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to submit sub-agent {sub_agent_id}: {e}")
        raise HTTPException(status_code=500, detail="Failed to submit for approval")


@router.post("/{sub_agent_id}/approve", response_model=SubAgent)
async def approve_sub_agent(
    request: Request,
    sub_agent_id: int,
    data: SubAgentApproval,
    db: DbSession,
    user: User = Depends(require_approver),
) -> SubAgent:
    """Approve or reject a sub-agent (approver/admin only).

    - action: 'approve' or 'reject'
    - rejection_reason: Required when action is 'reject'
    """
    sub_agent_service = get_sub_agent_service(request)
    try:
        if data.action == "reject" and not data.rejection_reason:
            raise HTTPException(status_code=400, detail="Rejection reason is required when rejecting")

        sub_agent = await sub_agent_service.approve_sub_agent(
            db,
            sub_agent_id,
            actor=user,
            approve=(data.action == "approve"),
            rejection_reason=data.rejection_reason,
        )
        if not sub_agent:
            raise HTTPException(status_code=404, detail="Sub-agent not found")
        return sub_agent
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to approve/reject sub-agent {sub_agent_id}: {e}")
        raise HTTPException(status_code=500, detail="Failed to approve/reject sub-agent")


@router.get(
    "/{sub_agent_id}/permissions",
    response_model=list[SubAgentGroupPermissionResponse],
    tags=[PUBLIC_TAG],
    operation_id="list_sub_agent_permissions",
)
async def get_sub_agent_permissions(
    request: Request,
    response: Response,
    sub_agent_id: int,
    db: DbSession,
    user: User = Depends(require_auth_or_bearer_token),
    search: str | None = Query(None, description="Search by group name"),
    page: int = Query(1, ge=1, description="Page number"),
    limit: int | None = Query(None, ge=1, le=100, description="Items per page"),
) -> list[SubAgentGroupPermissionResponse]:
    """List the groups this sub-agent is shared with and what each may do (read/write).

    Owner, admin (with admin mode enabled, a browser session only), or users with write
    permission (a ``maintainer`` or ``owner`` grant included) can view permissions; a
    ``viewer`` grant cannot. Changing them (``PUT``) is managing the agent and is not public:
    only a session or a service account reaches it (ADR-0019). Unpaged unless `limit` is
    given; `X-Total-Count` carries how many grants match.
    """
    sub_agent_service = get_sub_agent_service(request)
    try:
        effective_admin = is_admin_mode(request, user)
        sub_agent = await sub_agent_service.get_sub_agent_by_id(db, sub_agent_id)
        if not sub_agent:
            raise HTTPException(status_code=404, detail="Sub-agent not found")

        # Check if user is owner or admin
        if not effective_admin and sub_agent.owner_user_id != user.id:
            # Check if user has write permission for this sub-agent
            has_write = await sub_agent_service.check_user_permission(db, sub_agent_id, user.id, "write")
            if not has_write:
                raise HTTPException(status_code=403, detail="Insufficient permissions or admin mode not enabled")

        permissions, total = await sub_agent_service.get_permissions(
            db, sub_agent_id, search=search, page=page, limit=limit
        )
        response.headers["X-Total-Count"] = str(total)
        return [SubAgentGroupPermissionResponse(**perm) for perm in permissions]
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to get permissions for sub-agent {sub_agent_id}: {e}")
        raise HTTPException(status_code=500, detail="Failed to get permissions")


@router.get(
    "/{sub_agent_id}/versions",
    response_model=list[SubAgentConfigVersion],
    tags=[PUBLIC_TAG],
    operation_id="list_sub_agent_versions",
)
async def get_sub_agent_versions(
    request: Request,
    response: Response,
    sub_agent_id: int,
    db: DbSession,
    user: User = Depends(require_auth_or_bearer_token),
    search: str | None = Query(None, description="Search by change summary or version hash"),
    page: int = Query(1, ge=1, description="Page number"),
    limit: int | None = Query(None, ge=1, le=100, description="Items per page"),
) -> list[SubAgentConfigVersion]:
    """Get configuration versions for a sub-agent, newest first.

    Returns version history with all configuration data.
    User must be owner, have group access, hold a resource grant on it (ADR-0019), or be
    admin. `X-Total-Count` carries how many versions match; history only grows, so the
    console pages it.
    """
    sub_agent_service = get_sub_agent_service(request)
    try:
        sub_agent = await sub_agent_service.get_sub_agent_by_id(db, sub_agent_id)
        if not sub_agent:
            raise HTTPException(status_code=404, detail="Sub-agent not found")
        await _ensure_readable(request, db, sub_agent_service, sub_agent, user)

        versions, total = await sub_agent_service.get_config_versions(
            db, sub_agent_id, search=search, page=page, limit=limit
        )
        await annotate_models(request, db, list(versions))
        response.headers["X-Total-Count"] = str(total)
        return versions
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to get versions for sub-agent {sub_agent_id}: {e}")
        raise HTTPException(status_code=500, detail="Failed to get versions")


@router.put("/{sub_agent_id}/permissions", status_code=204)
async def update_sub_agent_permissions(
    request: Request,
    sub_agent_id: int,
    data: SubAgentPermissionsUpdate,
    db: DbSession,
    user: User = Depends(require_session_or_service_account),
) -> None:
    """Update group permissions (read/write) for this sub-agent.

    Owner, admin (with admin mode enabled), or users with write permission can update permissions.
    """
    sub_agent_service = get_sub_agent_service(request)
    try:
        effective_admin = is_admin_mode(request, user)

        # Check if user has write permission if not owner or admin
        sub_agent = await sub_agent_service.get_sub_agent_by_id(db, sub_agent_id)
        if not sub_agent:
            raise HTTPException(status_code=404, detail="Sub-agent not found")

        has_permission = effective_admin or sub_agent.owner_user_id == user.id
        if not has_permission:
            # Sharing with groups is managing the agent: through a grant it takes owner.
            has_permission = await sub_agent_service.check_user_permission(db, sub_agent_id, user.id, "manage")

        if not has_permission:
            raise HTTPException(status_code=403, detail="Insufficient permissions or admin mode not enabled")

        # Convert Pydantic models to dicts for service layer
        group_permissions = [
            {"user_group_id": gp.user_group_id, "permissions": gp.permissions} for gp in data.group_permissions
        ]

        # If we get here, user is authorized
        success = await sub_agent_service.update_permissions(
            db,
            sub_agent_id,
            group_permissions,
            actor=user,
        )
        if not success:
            raise HTTPException(status_code=404, detail="Sub-agent not found")
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to update permissions for sub-agent {sub_agent_id}: {e}")
        raise HTTPException(status_code=500, detail="Failed to update permissions")


@router.post("/{sub_agent_id}/versions/{version}/revert", response_model=SubAgent)
async def revert_to_version(
    request: Request,
    sub_agent_id: int,
    version: int,
    db: DbSession,
    user: User = Depends(require_auth),
) -> SubAgent:
    """Revert a local sub-agent to a previous configuration version.

    Creates a new version with the reverted configuration.
    Owner, admin, or users with write access can revert. Only works for local sub-agents.
    """
    sub_agent_service = get_sub_agent_service(request)
    try:
        await _reject_if_embed_bound(request, db, sub_agent_id)
        effective_admin = is_admin_mode(request, user)
        sub_agent = await sub_agent_service.revert_to_version(
            db, sub_agent_id, version, actor=user, is_admin=effective_admin
        )
        if not sub_agent:
            raise HTTPException(status_code=404, detail="Sub-agent not found")
        return sub_agent
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to revert sub-agent {sub_agent_id} to version {version}: {e}")
        raise HTTPException(status_code=500, detail="Failed to revert to version")


@router.post(
    "/{sub_agent_id}/versions/{version}/submit",
    response_model=SubAgent,
    tags=[PUBLIC_TAG],
    operation_id="submit_sub_agent_version",
)
async def submit_version_for_approval(
    request: Request,
    sub_agent_id: int,
    version: int,
    data: SubAgentSubmitRequest,
    db: DbSession,
    user: User = Depends(require_auth_or_bearer_token),
) -> SubAgent:
    """Submit a specific version for admin approval.

    Owner, admin, or users with write access (a ``maintainer`` or ``owner`` resource grant
    included, ADR-0019) can submit. Version must be in 'draft' or 'rejected' status.
    Requires a change_summary describing what changed in this version.
    """
    sub_agent_service = get_sub_agent_service(request)
    try:
        effective_admin = is_admin_mode(request, user)
        sub_agent = await sub_agent_service.submit_version_for_approval(
            db, sub_agent_id, version, data.change_summary, actor=user, is_admin=effective_admin
        )
        if not sub_agent:
            raise HTTPException(status_code=404, detail="Sub-agent not found")
        return sub_agent
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to submit version {version} of sub-agent {sub_agent_id}: {e}")
        raise HTTPException(status_code=500, detail="Failed to submit version for approval")


@router.delete("/{sub_agent_id}/versions/{version}", response_model=dict)
async def delete_version(
    request: Request,
    sub_agent_id: int,
    version: int,
    db: DbSession,
    user: User = Depends(require_auth),
) -> dict:
    """Delete a specific version (soft-delete).

    Owner, admin, or users with write access can delete versions.
    Only draft, pending_approval, or rejected versions can be deleted.
    Approved versions cannot be deleted to preserve release history.
    """
    sub_agent_service = get_sub_agent_service(request)
    try:
        await _reject_if_embed_bound(request, db, sub_agent_id)
        effective_admin = is_admin_mode(request, user)
        deleted = await sub_agent_service.delete_version(
            db, sub_agent_id, version, actor=user, is_admin=effective_admin
        )
        if not deleted:
            raise HTTPException(status_code=404, detail="Version not found")
        return {"success": True, "message": f"Version {version} deleted successfully"}
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to delete version {version} of sub-agent {sub_agent_id}: {e}")
        raise HTTPException(status_code=500, detail="Failed to delete version")


@router.post("/{sub_agent_id}/versions/{version}/review", response_model=SubAgent)
async def review_version(
    request: Request,
    sub_agent_id: int,
    version: int,
    data: SubAgentVersionApproval,
    db: DbSession,
    user: User = Depends(require_auth),
) -> SubAgent:
    """Approve or reject a specific version.

    Requires approver or admin system role.
    Permission intersection ensures approvers can only approve resources they have access to
    (owned sub-agents or sub-agents in groups where they have write permission).

    - action: 'approve' or 'reject'
    - rejection_reason: Required when action is 'reject'

    When approved, the version automatically becomes the default version.
    """
    sub_agent_service = get_sub_agent_service(request)
    try:
        # Check if user has approval capabilities
        can_approve = has_capability(user, "sub_agents", "approve") or has_capability(
            user, "sub_agents", "approve.admin"
        )

        if not can_approve:
            raise HTTPException(status_code=403, detail="Approval requires approver or admin role")

        if data.action == "reject" and not data.rejection_reason:
            raise HTTPException(status_code=400, detail="Rejection reason is required when rejecting")

        sub_agent = await sub_agent_service.approve_version(
            db,
            sub_agent_id,
            version,
            approve=(data.action == "approve"),
            rejection_reason=data.rejection_reason,
            actor=user,
        )
        if not sub_agent:
            raise HTTPException(status_code=404, detail="Sub-agent not found")
        return sub_agent
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to review version {version} of sub-agent {sub_agent_id}: {e}")
        raise HTTPException(status_code=500, detail="Failed to review version")


@router.put("/{sub_agent_id}/default-version", response_model=SubAgent)
async def set_default_version(
    request: Request,
    sub_agent_id: int,
    data: SubAgentSetDefaultVersion,
    db: DbSession,
    user: User = Depends(require_auth),
) -> SubAgent:
    """Set an approved version as the default version.

    Owner, admin, or users with write access can set the default version.
    The version must be in 'approved' status.
    """
    sub_agent_service = get_sub_agent_service(request)
    try:
        await _reject_if_embed_bound(request, db, sub_agent_id)
        effective_admin = is_admin_mode(request, user)
        sub_agent = await sub_agent_service.set_default_version(
            db, sub_agent_id, data.version, actor=user, is_admin=effective_admin
        )
        if not sub_agent:
            raise HTTPException(status_code=404, detail="Sub-agent not found")
        return sub_agent
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to set default version for sub-agent {sub_agent_id}: {e}")
        raise HTTPException(status_code=500, detail="Failed to set default version")


@router.get("/admin/pending-versions")
async def list_pending_version_approvals(
    request: Request,
    response: Response,
    db: DbSession,
    user: User = Depends(require_admin),
    search: str | None = Query(
        None, description="Search by agent name, description, change summary, or owner name/email"
    ),
    page: int = Query(1, ge=1, description="Page number"),
    limit: int | None = Query(None, ge=1, le=100, description="Items per page"),
) -> list[dict]:
    """List versions pending approval across all sub-agents (admin only), oldest first.

    Returns version info with sub-agent context for approval queue.
    `X-Total-Count` carries how many pending versions match.
    """
    sub_agent_service = get_sub_agent_service(request)
    try:
        pending, total = await sub_agent_service.get_pending_version_approvals(
            db, search=search, page=page, limit=limit
        )
        response.headers["X-Total-Count"] = str(total)
        return pending
    except Exception as e:
        logger.error(f"Failed to list pending version approvals: {e}")
        raise HTTPException(status_code=500, detail="Failed to list pending approvals")


@router.put("/{sub_agent_id}/system-role", status_code=200)
async def set_system_role(
    request: Request,
    sub_agent_id: int,
    db: DbSession,
    user: User = Depends(require_admin),
    role: str | None = Query(default=None, description="System role to assign (e.g. 'debug'), or null to clear"),
) -> dict:
    """Set or clear the system_role of a sub-agent (admin only).

    System roles identify agents with special platform purposes (e.g. 'debug').
    Setting a role on one agent automatically clears it from any other agent with the same role.
    """
    sub_agent_service = get_sub_agent_service(request)
    try:
        await sub_agent_service.set_system_role(db=db, actor=user, sub_agent_id=sub_agent_id, role=role)
        return {"sub_agent_id": sub_agent_id, "system_role": role}
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        logger.error(f"Failed to set system_role for sub-agent {sub_agent_id}: {e}")
        raise HTTPException(status_code=500, detail="Failed to set system role")
