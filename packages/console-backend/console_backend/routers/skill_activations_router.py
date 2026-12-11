"""Skill Activations REST API endpoints.

Provides endpoints for managing skill activations on agents:
- List activations for an agent (with update-available status)
- Activate a registry skill on an agent
- Deactivate a skill from an agent
- Pull latest from registry (update activation)
- Bulk update multiple activations
"""

import logging

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from console_backend.db.session import get_db_session
from console_backend.dependencies import require_auth, require_auth_or_bearer_token
from console_backend.models.skills_registry import (
    ActivationMode,
    ActivationScope,
    SkillActivationListResponse,
    SkillActivationRequest,
)
from console_backend.models.sub_agent import SubAgentUpdate
from console_backend.models.user import User
from console_backend.routers.sub_agent_router import _reject_if_embed_bound
from console_backend.public_api import PUBLIC_TAG
from console_backend.services.skill_activation_service import SkillActivationService
from console_backend.services.skill_registry_service import SkillRegistryService
from console_backend.services.sub_agent_service import PromptLimitError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/skills/activations", tags=["skill-activations"])


def _get_activation_service(request: Request) -> "SkillActivationService":
    return request.app.state.skill_activation_service


def _get_registry_service(request: Request) -> "SkillRegistryService":
    return request.app.state.skill_registry_service


def _get_user_group_service(request: Request):
    return request.app.state.user_group_service


async def _get_user_group_ids(request: Request, db: AsyncSession, user: User) -> list[int]:
    """Get group IDs the user belongs to."""
    user_group_service = _get_user_group_service(request)
    groups = await user_group_service.list_user_groups(db, user.id)
    return [g.id for g in groups] if groups else []


def _get_sub_agent_service(request: Request):
    return request.app.state.sub_agent_service


async def _authorize_activation_mutation(
    request: Request,
    db: AsyncSession,
    user: User,
    *,
    scope: str,
    owner_user_id: str | None,
    group_id: int | None,
    sub_agent_id: int,
) -> None:
    """Authorize a mutation (deactivate/update) on a specific activation.

    Activation rows are addressed by a sequential integer id, so resolving one by id
    alone lets any authenticated user act on another user's or group's activation. Gate
    the mutation on the activation's scope:
      - personal: caller must own it
      - group: caller must belong to the group
      - sub-agent: caller must have write permission on the sub-agent

    Raises 404 (not 403) on mismatch so existence of others' activations is not confirmed.
    """
    if scope == "personal":
        if owner_user_id == user.id:
            return
    elif scope == "group":
        if group_id is not None and group_id in await _get_user_group_ids(request, db, user):
            return
    elif scope == "sub-agent":
        sub_agent_service = _get_sub_agent_service(request)
        if await sub_agent_service.check_user_permission(db, sub_agent_id, user.id, "write"):
            return

    raise HTTPException(status_code=404, detail="Activation not found")


# --- Response Models ---


class ActivationUpdateResponse(BaseModel):
    """Response after updating an activation."""

    id: int
    new_hash: str
    message: str


class SkillActivationCreated(BaseModel):
    """What ``POST /skills/activations`` did.

    ``switched``: the skill was already active on the agent and its mode changed (ADR-0011).
    ``pending_approval``: the config version the activation wrote was not auto-approved and
    waits for review (ADR-0012).
    """

    id: int
    skill: str
    scope: ActivationScope
    mode: ActivationMode
    switched: bool
    inline: bool | None = None
    pending_approval: bool


class BulkUpdateRequest(BaseModel):
    """Request to update multiple activations at once."""

    activation_ids: list[int] = Field(description="List of activation IDs to update")


class BulkUpdateResponse(BaseModel):
    """Response for bulk update."""

    updated: list[int] = Field(default_factory=list, description="IDs that were updated")
    failed: list[dict] = Field(default_factory=list, description="IDs that failed with reason")


# --- Endpoints ---



#: An activation on an agent changes its skills: what an embed binding's host publishes.
_SKILLS_CHANGE = SubAgentUpdate(skills=[])

@router.get(
    "/{sub_agent_id}",
    response_model=SkillActivationListResponse,
    tags=[PUBLIC_TAG],
    operation_id="list_skill_activations",
)
async def list_activations(
    sub_agent_id: int,
    request: Request,
    user: User = Depends(require_auth_or_bearer_token),
    db: AsyncSession = Depends(get_db_session),
) -> SkillActivationListResponse:
    """List all skill activations for an agent.

    Returns personal activations for the current user, group activations
    for user's groups, and sub-agent-scoped activations. Each item includes
    an `update_available` flag when the registry has newer content.

    Only for an agent the caller may read (its owner, anyone the console lists it for, the
    holder of a resource grant on it, an administrator in admin mode); 404 otherwise, so the
    sub-agent-scoped activations of an agent the caller cannot see are not disclosed.
    """
    from console_backend.routers.sub_agent_router import _ensure_readable

    sub_agent_service = _get_sub_agent_service(request)
    agent = await sub_agent_service.get_sub_agent_by_id(db, sub_agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail="Sub-agent not found")
    try:
        await _ensure_readable(request, db, sub_agent_service, agent, user)
    except HTTPException:
        raise HTTPException(status_code=404, detail="Sub-agent not found") from None
    group_ids = await _get_user_group_ids(request, db, user)

    activation_service = _get_activation_service(request)
    items = await activation_service.list_for_agent(
        db=db,
        sub_agent_id=sub_agent_id,
        user_id=user.id,
        group_ids=group_ids,
    )

    return SkillActivationListResponse(items=items, total=len(items))


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=SkillActivationCreated,
    tags=[PUBLIC_TAG],
    operation_id="create_skill_activation",
)
async def activate_skill(
    body: SkillActivationRequest,
    request: Request,
    user: User = Depends(require_auth_or_bearer_token),
    db: AsyncSession = Depends(get_db_session),
) -> SkillActivationCreated:
    """Activate a registry skill on an agent.

    Personal/group: creates an activation record and writes the skill snapshot to the
    docstore, pinned to the current content hash.

    Sub-agent (write access on the agent required): the agent's config gains a REFERENCE
    to the registry row (ADR-0011) in the requested ``mode`` — 'pinned' (default) or
    'following'. Re-activating an already active skill with the other mode switches it.
    ``inline`` (ADR-0012) is written into the config version; over the auto-approve prompt
    limit an automated agent is refused with 422 and a local agent's version waits for
    approval (``pending_approval``).
    """
    if body.scope not in ("personal", "group", "sub-agent"):
        raise HTTPException(status_code=400, detail="scope must be 'personal', 'group' or 'sub-agent'")

    if body.scope == "group" and not body.group_id:
        raise HTTPException(status_code=400, detail="group_id is required for group scope")

    if body.mode == "following" and body.scope != "sub-agent":
        raise HTTPException(
            status_code=400,
            detail="mode 'following' is only available with scope 'sub-agent'; personal and group activations are pinned",
        )
    if body.inline is not None and body.scope != "sub-agent":
        raise HTTPException(
            status_code=400,
            detail="inline is only available with scope 'sub-agent'; personal and group activations are never inlined",
        )

    # Verify registry entry exists
    registry_service = _get_registry_service(request)
    entry = await registry_service.get_by_id(db, body.registry_id)
    if not entry:
        raise HTTPException(status_code=404, detail="Registry skill not found")

    # Activation discloses the body — into the caller's docstore, or to every reader of the
    # agent through resolution — so it takes the registry's READ gate (public, owner, or a
    # reachable parent agent; 404 otherwise), the same one the registry router's own
    # activate endpoint uses. One encoding of the rule, not a second hand-rolled one.
    from console_backend.routers.skills_registry_router import _check_registry_read_access

    await _check_registry_read_access(request, db, entry, user)

    sub_agent_service = _get_sub_agent_service(request)
    if body.scope == "sub-agent":
        if not await sub_agent_service.check_user_permission(db, body.sub_agent_id, user.id, "write"):
            raise HTTPException(status_code=403, detail="You need write access on the sub-agent to activate skills on it")
        # The embed host's sync owns a bound agent's skills (ADR-0006/0011): a reference added
        # here would be silently undone by its next sync.
        await _reject_if_embed_bound(request, db, body.sub_agent_id, _SKILLS_CHANGE)
        # Another agent's sub-agent skill is referenceable only once published (ADR 0006/0011):
        # reachability of the parent agent lets you READ it, publishing lets you USE it.
        if entry.scope == "sub-agent" and entry.sub_agent_id != body.sub_agent_id and entry.visibility != "public":
            raise HTTPException(status_code=404, detail="Registry skill not found")
    else:
        # A personal or group activation is on an agent the caller may use, and a group one on
        # a group the caller is in: its snapshot is served to every member of that group.
        agent = await sub_agent_service.get_sub_agent_by_id(db, body.sub_agent_id)
        if agent is None or not await sub_agent_service.can_read(db, agent, user.id):
            raise HTTPException(status_code=404, detail="Sub-agent not found")
        if body.scope == "group" and body.group_id not in await _get_user_group_ids(request, db, user):
            raise HTTPException(status_code=404, detail="Group not found")

    # Get agent name for docstore key
    from sqlalchemy import text as sa_text

    result = await db.execute(
        sa_text("SELECT name FROM sub_agents WHERE id = :id AND deleted_at IS NULL"),
        {"id": body.sub_agent_id},
    )
    agent_name = result.scalar_one_or_none()
    if not agent_name:
        raise HTTPException(status_code=404, detail="Sub-agent not found")

    # Activate
    activation_service = _get_activation_service(request)
    switched = False
    if body.scope == "sub-agent":
        existing = await activation_service.find_activation_by_registry_id(
            db, registry_id=body.registry_id, sub_agent_id=body.sub_agent_id, scope="sub-agent"
        )
        switched = existing is not None and existing.mode != body.mode
    try:
        activation_id, pending_approval = await activation_service.activate_with_outcome(
            db=db,
            registry_id=body.registry_id,
            sub_agent_id=body.sub_agent_id,
            agent_name=agent_name,
            scope=body.scope,
            user_id=user.id,
            group_id=body.group_id,
            activated_by=user.id,
            actor=user if body.scope == "sub-agent" else None,
            mode=body.mode,
            inline=body.inline,
        )
    except PromptLimitError as e:
        raise HTTPException(status_code=422, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))

    await db.commit()

    return SkillActivationCreated(
        id=activation_id,
        skill=entry.slug,
        scope=body.scope,
        mode=body.mode,
        switched=switched,
        inline=body.inline,
        pending_approval=pending_approval,
    )


@router.delete(
    "/{activation_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=[PUBLIC_TAG],
    operation_id="delete_skill_activation",
)
async def deactivate_skill(
    activation_id: int,
    request: Request,
    user: User = Depends(require_auth_or_bearer_token),
    db: AsyncSession = Depends(get_db_session),
):
    """Deactivate a skill from an agent.

    Removes the activation record and cleans up appropriately based on scope:
    - Personal/group: removes docstore snapshot
    - Sub-agent: removes skill from config version
    The registry entry is preserved for other consumers.
    """
    activation_service = _get_activation_service(request)

    # Get agent name for docstore cleanup
    from sqlalchemy import text as sa_text

    result = await db.execute(
        sa_text("""
            SELECT sa.sub_agent_id, sa.scope, sa.user_id, sa.group_id, s.name as agent_name
            FROM skill_activations sa
            JOIN sub_agents s ON s.id = sa.sub_agent_id
            WHERE sa.id = :id
        """),
        {"id": activation_id},
    )
    row = result.mappings().first()
    if not row:
        raise HTTPException(status_code=404, detail="Activation not found")

    await _authorize_activation_mutation(
        request,
        db,
        user,
        scope=row["scope"],
        owner_user_id=row["user_id"],
        group_id=row["group_id"],
        sub_agent_id=row["sub_agent_id"],
    )
    if row["scope"] == "sub-agent":
        await _reject_if_embed_bound(request, db, row["sub_agent_id"], _SKILLS_CHANGE)

    try:
        deactivated = await activation_service.deactivate(
            db=db,
            activation_id=activation_id,
            agent_name=row["agent_name"],
            user_id=user.id,
            sub_agent_id=row["sub_agent_id"],
            actor=user,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    if not deactivated:
        raise HTTPException(status_code=404, detail="Activation not found")

    await db.commit()


@router.post("/{activation_id}/update", response_model=ActivationUpdateResponse)
async def update_activation(
    activation_id: int,
    request: Request,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db_session),
) -> ActivationUpdateResponse:
    """Pull latest content from registry for this activation.

    Updates the activation's content hash and refreshes the docstore snapshot.
    Cannot update sub-agent-scoped activations (managed by config versions).
    """
    activation_service = _get_activation_service(request)

    # Get agent name
    from sqlalchemy import text as sa_text

    result = await db.execute(
        sa_text("""
            SELECT sa.sub_agent_id, sa.scope, sa.user_id, sa.group_id, s.name as agent_name
            FROM skill_activations sa
            JOIN sub_agents s ON s.id = sa.sub_agent_id
            WHERE sa.id = :id
        """),
        {"id": activation_id},
    )
    row = result.mappings().first()
    if not row:
        raise HTTPException(status_code=404, detail="Activation not found")

    await _authorize_activation_mutation(
        request,
        db,
        user,
        scope=row["scope"],
        owner_user_id=row["user_id"],
        group_id=row["group_id"],
        sub_agent_id=row["sub_agent_id"],
    )

    try:
        new_hash = await activation_service.update_activation(
            db=db,
            activation_id=activation_id,
            agent_name=row["agent_name"],
            user_id=user.id,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    if not new_hash:
        raise HTTPException(status_code=404, detail="Activation not found")

    await db.commit()

    return ActivationUpdateResponse(
        id=activation_id,
        new_hash=new_hash,
        message="Activation updated to latest registry content.",
    )


@router.post("/bulk-update", response_model=BulkUpdateResponse)
async def bulk_update_activations(
    body: BulkUpdateRequest,
    request: Request,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db_session),
) -> BulkUpdateResponse:
    """Update multiple activations to their latest registry content.

    Skips sub-agent-scoped activations and reports failures individually.
    """
    activation_service = _get_activation_service(request)
    updated: list[int] = []
    failed: list[dict] = []

    for activation_id in body.activation_ids:
        # Get agent name for each
        from sqlalchemy import text as sa_text

        result = await db.execute(
            sa_text("""
                SELECT sa.sub_agent_id, sa.scope, sa.user_id, sa.group_id, s.name as agent_name
                FROM skill_activations sa
                JOIN sub_agents s ON s.id = sa.sub_agent_id
                WHERE sa.id = :id
            """),
            {"id": activation_id},
        )
        row = result.mappings().first()
        if not row:
            failed.append({"id": activation_id, "reason": "Activation not found"})
            continue

        try:
            await _authorize_activation_mutation(
                request,
                db,
                user,
                scope=row["scope"],
                owner_user_id=row["user_id"],
                group_id=row["group_id"],
                sub_agent_id=row["sub_agent_id"],
            )
        except HTTPException:
            # Not authorized — report as not-found to avoid confirming existence.
            failed.append({"id": activation_id, "reason": "Activation not found"})
            continue

        try:
            new_hash = await activation_service.update_activation(
                db=db,
                activation_id=activation_id,
                agent_name=row["agent_name"],
                user_id=user.id,
            )
            if new_hash:
                updated.append(activation_id)
            else:
                failed.append({"id": activation_id, "reason": "Activation not found"})
        except ValueError as e:
            failed.append({"id": activation_id, "reason": str(e)})

    await db.commit()

    return BulkUpdateResponse(updated=updated, failed=failed)
