"""Skills Registry API endpoints.

Provides endpoints for:
- Internal registry search (platform catalog)
- External source search (skills.sh, GitHub browse)
- Import from source into registry
- Activate from registry to agent filesystem
- MCP tools for skill CRUD (create, update, remove, write/delete files)
"""

import logging
import re
from collections.abc import Callable
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from console_backend.db.session import DbSession, get_db_session
from console_backend.dependencies import is_admin_mode, require_auth, require_auth_or_bearer_token
from console_backend.models.skills_registry import (
    ActivationMode,
    ActivationScope,
    McpSkillCreate,
    McpSkillDeleteFile,
    McpSkillRemove,
    McpSkillResponse,
    McpSkillUpdate,
    McpSkillWriteFile,
    RegistryScope,
    RegistryVisibility,
    SkillFile,
    SkillImportRequest,
    SkillImportResponse,
    SkillRegistryEntry,
    SkillSearchResponse,
    SkillSourceInfo,
)
from console_backend.models.user import User
from console_backend.public_api import PUBLIC_TAG
from console_backend.services.skill_registry_service import OwnerVersion, SkillReferencedError, SkillRegistryService
from console_backend.services.skills_registry_service import skills_registry_service
from console_backend.services.sub_agent_service import PromptLimitError

if TYPE_CHECKING:
    from console_backend.services.skill_activation_service import SkillActivationService
    from console_backend.services.sub_agent_service import SubAgentService

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/skills/registry", tags=["skills-registry"])


def get_skill_registry_service(request: Request) -> SkillRegistryService:
    return request.app.state.skill_registry_service


def _owner_version_note(owner_version: OwnerVersion | None) -> str:
    """What an own-skill edit did to the owning agent's config (ADR-0013), for a tool reply."""
    if owner_version is None:
        return ""
    if owner_version.approved:
        return f" The owning agent now runs it as config version {owner_version.version}."
    return (
        f" Config version {owner_version.version} of the owning agent is a draft: it must be submitted "
        "for approval in the console, and the agent runs the previous skill content until it is approved."
    )


class OwnerVersionResponse(BaseModel):
    """The owning agent's config version an own-skill edit left current (ADR-0013).

    ``approved`` False: the version is a draft to submit for approval, and the agent runs
    the previous content until then.
    """

    sub_agent_id: int
    version: int
    approved: bool


def _owner_version_response(owner_version: OwnerVersion | None) -> OwnerVersionResponse | None:
    if owner_version is None:
        return None
    return OwnerVersionResponse(
        sub_agent_id=owner_version.sub_agent_id, version=owner_version.version, approved=owner_version.approved
    )


class SkillDetailFile(BaseModel):
    path: str
    content: str
    encoding: Literal["base64"] | None = Field(default=None, description="None for UTF-8 text, 'base64' for a binary file")


class SkillRegistryDetail(BaseModel):
    """A registry skill with its files (``GET /detail/{skill_id}``).

    ``scope`` 'sub-agent' with ``sub_agent_id``: the skill belongs to that agent (ADR-0011:
    other agents reference it, never copy it); 'standalone': an agent-agnostic import.
    """

    id: str
    name: str
    slug: str
    description: str | None = None
    source_type: str
    source_repo: str | None = None
    source_ref: str | None = None
    visibility: RegistryVisibility
    scope: RegistryScope | None = None
    sub_agent_id: int | None = None
    sandbox_required: bool = False
    content_hash: str
    security_verdict: str | None = None
    files: list[SkillDetailFile]
    created_at: str
    updated_at: str


class RegistrySkillUpdateResponse(BaseModel):
    id: str
    slug: str
    content_hash: str
    owner_version: OwnerVersionResponse | None = None


class RegistryFileWriteResponse(BaseModel):
    id: str
    file_path: str
    content_hash: str
    owner_version: OwnerVersionResponse | None = None


def _with_file(path: str, content: str) -> Callable[[list[SkillFile]], list[SkillFile]]:
    """An ``edit_files`` that writes one file: replaced in place, or appended when new."""

    def edit(files: list[SkillFile]) -> list[SkillFile]:
        if any(f.path == path for f in files):
            return [SkillFile(path=path, content=content) if f.path == path else f for f in files]
        return [*files, SkillFile(path=path, content=content)]

    return edit


def _without_file(path: str) -> Callable[[list[SkillFile]], list[SkillFile]]:
    """An ``edit_files`` that removes one file (a no-op when it is already gone)."""
    return lambda files: [f for f in files if f.path != path]


def _referenced_conflict(exc: SkillReferencedError) -> HTTPException:
    """ADR-0011: publishing is a commitment. A referenced row cannot be withdrawn; name the referrers."""
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail={
            "message": str(exc),
            "referrers": [{"sub_agent_id": sid, "name": name} for sid, name in exc.referrers],
        },
    )


async def _check_sub_agent_skill_access(
    entry: SkillRegistryEntry,
    user: User,
    db: AsyncSession,
    request: Request,
    *,
    read_only: bool = False,
) -> None:
    """For sub-agent-scoped skills, verify the user can access the parent agent.

    Raises 404 if the parent agent doesn't exist or the user has no access.
    Standalone skills are not checked here (they use visibility scoping).
    With `read_only`, a public sub-agent skill is readable by every user, like any
    public registry entry; writes always go through the parent-agent check.
    """
    if entry.scope != "sub-agent" or not entry.sub_agent_id:
        return
    if read_only and entry.visibility == "public":
        return
    if read_only:
        # The agent's one read rule (SubAgentService.can_read): whoever may read the agent
        # reads its own skills (ADR-0019: "viewer on an agent reads it ... and its own skills").
        agents = request.app.state.sub_agent_service
        agent = await agents.get_sub_agent_by_id(db, entry.sub_agent_id)
        # can_read refuses a deleted agent: a grant left on it does not keep its skills readable.
        if agent is not None and (is_admin_mode(request, user) or await agents.can_read(db, agent, user.id)):
            return
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Skill '{entry.id}' not found in registry",
        )

    from sqlalchemy import text as sa_text

    # Check if user is owner, has group access, or agent is public
    result = await db.execute(
        sa_text("""
            SELECT sa.id FROM sub_agents sa
            WHERE sa.id = :agent_id AND sa.deleted_at IS NULL
              AND (
                  sa.owner_user_id = :user_id
                  OR sa.is_public = TRUE
                  OR EXISTS (
                      SELECT 1 FROM sub_agent_permissions sap
                      JOIN user_group_members ugm ON sap.user_group_id = ugm.user_group_id
                      WHERE sap.sub_agent_id = sa.id AND ugm.user_id = :user_id
                  )
              )
        """),
        {"agent_id": entry.sub_agent_id, "user_id": user.id},
    )
    if result.scalar_one_or_none() is not None:
        return
    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail=f"Skill '{entry.id}' not found in registry",
    )


@router.get("/search", response_model=SkillSearchResponse, tags=[PUBLIC_TAG], operation_id="search_skills")
async def search_skills(
    request: Request,
    q: str = Query(..., min_length=1, max_length=200, description="Search query ('*' lists every skill)"),
    source: str = Query(default="registry", description="'registry' (internal) or 'external' (skills.sh)"),
    limit: int = Query(default=50, ge=1, le=200, description="Max results to return"),
    offset: int = Query(default=0, ge=0, description="Offset for pagination"),
    user: User = Depends(require_auth_or_bearer_token),
    db: AsyncSession = Depends(get_db_session),
) -> SkillSearchResponse:
    """Search for skills.

    source='registry': Searches the internal platform catalog (default).
    source='external': Searches skills.sh for community skills.
    """
    if source == "external":
        results, search_type = await skills_registry_service.search_external(query=q, limit=limit)
        return SkillSearchResponse(
            data=results,
            query=q,
            search_type=search_type,
            count=len(results),
            total=len(results),
            offset=0,
            has_more=False,
        )

    # Internal registry search
    skill_registry_service = get_skill_registry_service(request)
    entries, total = await skill_registry_service.search(
        db=db,
        query=q,
        limit=limit,
        offset=offset,
        owner_id=user.id,
    )
    from console_backend.models.skills_registry import SkillSearchResult

    results = [
        SkillSearchResult(
            id=str(e.id),
            slug=e.slug,
            name=e.name,
            description=e.description,
            source=e.source_repo or "platform",
            installs=0,
            source_type=e.source_type,
            author=e.author_name,
            visibility=e.visibility,
            url=None,
        )
        for e in entries
    ]
    return SkillSearchResponse(
        data=results,
        query=q,
        search_type="fulltext",
        count=len(results),
        total=total,
        offset=offset,
        has_more=(offset + len(results)) < total,
    )


@router.get("/browse", response_model=SkillSearchResponse)
async def browse_repo(
    repo: str = Query(..., min_length=3, max_length=200, description="Git repo (owner/repo)"),
    ref: str = Query(default="main", max_length=100, description="Git ref (branch/tag/SHA)"),
    limit: int = Query(default=50, ge=1, le=100, description="Max results to return"),
    offset: int = Query(default=0, ge=0, description="Pagination offset"),
    user: User = Depends(require_auth),
) -> SkillSearchResponse:
    """Browse skills available in a Git repository.

    Scans the repo's tree for SKILL.md files and returns available skills.
    Works with any public GitHub repo. Uses authenticated API if GITHUB_TOKEN is configured.
    """
    parts = repo.strip("/").split("/")
    if len(parts) != 2 or not all(parts):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="repo must be in 'owner/repo' format",
        )

    results, total = await skills_registry_service.browse_repo(repo=repo, ref=ref, limit=limit, offset=offset)
    return SkillSearchResponse(
        data=results,
        query=repo,
        count=len(results),
        total=total,
        offset=offset,
        has_more=(offset + len(results)) < total,
    )


@router.get(
    "/detail/{skill_id}", response_model=SkillRegistryDetail, tags=[PUBLIC_TAG], operation_id="get_skill"
)
async def get_skill_detail(
    request: Request,
    skill_id: str,
    user: User = Depends(require_auth_or_bearer_token),
    db: AsyncSession = Depends(get_db_session),
) -> SkillRegistryDetail:
    """Get a skill's detail from the internal registry by ID or slug.

    Readable when it is public, the caller owns it, or it belongs to an agent the caller can
    reach or holds a resource grant on (ADR-0019); anything else is 404."""
    skill_registry_service = get_skill_registry_service(request)
    entry = await skill_registry_service.get_by_id_or_slug(db, skill_id)
    if entry is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Skill '{skill_id}' not found in registry",
        )
    await _check_registry_read_access(request, db, entry, user)

    return SkillRegistryDetail(
        id=entry.id,
        name=entry.name,
        slug=entry.slug,
        description=entry.description,
        source_type=entry.source_type,
        source_repo=entry.source_repo,
        source_ref=entry.source_ref,
        visibility=entry.visibility,
        scope=entry.scope,
        sub_agent_id=entry.sub_agent_id,
        sandbox_required=entry.sandbox_required,
        content_hash=entry.content_hash,
        security_verdict=entry.security_verdict,
        files=[SkillDetailFile(path=f.path, content=f.content, encoding=f.encoding) for f in entry.files],
        created_at=entry.created_at.isoformat(),
        updated_at=entry.updated_at.isoformat(),
    )


@router.get("/detail/{skill_id}/versions")
async def get_skill_versions(
    request: Request,
    skill_id: str,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db_session),
):
    """Get the version history for a skill."""
    skill_registry_service = get_skill_registry_service(request)
    entry = await skill_registry_service.get_by_id(db, skill_id)
    if entry is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Skill not found")
    await _check_registry_read_access(request, db, entry, user)

    versions = await skill_registry_service.get_version_history(db, skill_id)
    return {
        "skill_id": skill_id,
        "current_hash": entry.content_hash,
        "versions": [
            {
                "content_hash": v.content_hash,
                "description": v.description,
                "created_by": v.created_by,
                "created_at": v.created_at.isoformat() if v.created_at else None,
            }
            for v in versions
        ],
    }


@router.get("/detail/{skill_id}/versions/{content_hash}")
async def get_skill_version_detail(
    request: Request,
    skill_id: str,
    content_hash: str,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db_session),
):
    """Get a specific version's files by content_hash."""
    skill_registry_service = get_skill_registry_service(request)
    entry = await skill_registry_service.get_by_id(db, skill_id)
    if entry is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Skill not found")
    await _check_registry_read_access(request, db, entry, user)

    version = await skill_registry_service.get_version(db, skill_id, content_hash)
    if version is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Version not found")

    return {
        "skill_id": skill_id,
        "files": version.files,
        "content_hash": version.content_hash,
        "description": version.description,
        "created_by": version.created_by,
        "created_at": version.created_at.isoformat() if version.created_at else None,
    }


@router.post("/import", response_model=SkillImportResponse, status_code=status.HTTP_201_CREATED)
async def import_skill(
    body: SkillImportRequest,
    request: Request,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db_session),
) -> SkillImportResponse:
    """Import a skill from a Git repository into the registry and activate it.

    Two-phase flow:
    1. Fetch files from source (Git or skills.sh resolution)
    2. Add to the skill registry (platform catalog)
    3. Activate to agent filesystem (docstore)

    Returns 409 if the skill already exists (unless overwrite=True).
    Returns 404 if the skill cannot be found at the source.
    Returns 403 if security assessment is 'unsafe' (unless force=True with approver role).
    """
    from console_backend.routers.playbook_router import get_playbook_service
    from console_backend.services.skill_security_service import skill_security_service

    playbook_service = get_playbook_service(request)

    # Step 1: Resolve Git coordinates
    repo: str
    skill_name: str
    ref: str = body.ref
    registry_id: str | None = None

    if body.repo:
        repo = body.repo
        skill_name = body.skill or body.repo.split("/")[-1]
    elif body.registry_id:
        try:
            repo, skill_name = skills_registry_service.resolve_registry_id(body.registry_id)
        except ValueError as e:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
        registry_id = body.registry_id
        if body.skill:
            skill_name = body.skill
    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Must provide 'repo' (Git source) or 'registry_id' (registry resolution)",
        )

    # Step 2: Fetch files from Git
    git_detail = await skills_registry_service.fetch_skill_files_from_github(repo=repo, skill_name=skill_name, ref=ref)
    if git_detail is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Skill '{skill_name}' not found in repo '{repo}' (ref: {ref})",
        )

    # Extract SKILL.md and bundled files
    skill_content: str | None = None
    bundled_files: list[SkillFile] = []
    for f in git_detail.files:
        if f.path == "SKILL.md":
            skill_content = f.content
        else:
            bundled_files.append(f)

    if not skill_content:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Skill '{skill_name}' in '{repo}' has no SKILL.md file",
        )

    # Step 3: Security assessment
    user_access_token = getattr(request.state, "access_token", None)
    security_verdict = await skill_security_service.assess_skill(
        files=git_detail.files,
        registry_audit=None,
        db=db,
        user_access_token=user_access_token,
    )

    if security_verdict.verdict == "unsafe" and not body.force:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "message": f"Skill '{skill_name}' failed security assessment.",
                "verdict": security_verdict.verdict,
                "reasoning": security_verdict.reasoning,
                "indicators": [ind.model_dump() for ind in security_verdict.indicators],
                "hint": "Set force=true with approver role to override.",
            },
        )

    # Step 4: Import into registry (catalog)
    from console_backend.services.skill_sources.base import SkillSourceDetail

    visibility = body.visibility

    source_detail = SkillSourceDetail(
        name=skill_name,
        slug=skill_name,
        description=_extract_description(skill_content) if skill_content else "",
        files=git_detail.files,
        source_repo=repo,
        source_ref=ref,
        source_path=None,
        tree_sha=git_detail.tree_sha,
    )
    skill_registry_service = get_skill_registry_service(request)
    registry_entry = await skill_registry_service.import_from_source(
        db=db,
        actor=user,
        detail=source_detail,
        source_type="github",
        visibility=visibility,
    )

    # Steps 5-6: Activation (only if target agent is specified)
    if body.agent:
        # Step 5: Check for existing skill in filesystem (conflict detection)
        if not body.overwrite:
            existing = await playbook_service.get_skill(
                user_id=user.id,
                agent_name=body.agent,
                skill_name=skill_name,
                scope=body.scope,
                group_id=body.group_id,
            )
            if existing:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Skill '{skill_name}' already exists for agent '{body.agent}'. Set overwrite=true to replace.",
                )

        # Step 6: Activate to agent filesystem (docstore)
        files_data = (
            [{"path": f.path, "content": f.content, "encoding": f.encoding} for f in bundled_files]
            if bundled_files
            else None
        )

        try:
            await playbook_service.put_skill_with_files(
                user_id=user.id,
                agent_name=body.agent,
                skill_name=skill_name,
                scope=body.scope,
                content=skill_content,
                files=files_data,
                group_id=body.group_id,
                replace_files=body.overwrite,
            )
        except ValueError as e:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

    source_info = SkillSourceInfo(
        type="registry" if registry_id else "git",
        repo=repo,
        skill=skill_name,
        ref=ref,
        hash=git_detail.tree_sha,
        registry_id=registry_id,
        imported_at=datetime.now(timezone.utc).isoformat(),
    )

    logger.info(
        "Imported skill '%s' from %s/%s (ref=%s, scope=%s, user=%s, verdict=%s)",
        skill_name,
        repo,
        skill_name,
        ref,
        body.scope,
        user.id,
        security_verdict.verdict,
    )

    return SkillImportResponse(
        skill_name=skill_name,
        agent=body.agent,
        scope=body.scope,
        source=source_info,
        files_count=1 + len(bundled_files),
        overwritten=body.overwrite,
        security=security_verdict,
    )


@router.delete("/{skill_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_skill(
    request: Request,
    skill_id: str,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db_session),
):
    """Remove a skill from the registry."""
    skill_registry_service = get_skill_registry_service(request)
    entry = await skill_registry_service.get_by_id(db, skill_id)
    if entry is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Skill not found")
    await _require_registry_write(request, db, entry, user)
    try:
        await skill_registry_service.remove(db, user, skill_id)
    except SkillReferencedError as e:
        raise _referenced_conflict(e)
    await db.commit()


# ─── Registry Authoring REST Endpoints ────────────────────────────────────────


class RegistryCreateRequest(BaseModel):
    """Request to create a new skill in the registry."""

    name: str = Field(description="Display name for the skill")
    slug: str | None = Field(default=None, description="URL-safe identifier. Auto-derived from name if omitted.")
    description: str = Field(default="", description="What the skill does")
    files: list[SkillFile] = Field(
        default_factory=list, description="Skill files. Defaults to a stub SKILL.md if empty."
    )
    visibility: str = Field(default="private", description="'private' or 'public'")


class RegistryUpdateRequest(BaseModel):
    """Request to update a skill in the registry."""

    name: str | None = Field(default=None, description="Updated name")
    description: str | None = Field(default=None, description="Updated description")
    files: list[SkillFile] | None = Field(default=None, description="Full replacement file list")
    sandbox_required: bool | None = Field(default=None, description="Whether skill requires sandbox execution")
    visibility: str | None = Field(default=None, description="Visibility: private or public")


class RegistryFileWriteRequest(BaseModel):
    """Request to write a single file in a registry skill."""

    content: str = Field(description="File content (text)")


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_registry_skill(
    body: RegistryCreateRequest,
    request: Request,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db_session),
):
    """Create a new skill in the registry.

    Creates a skill entry with the provided files and visibility settings.
    The skill can then be activated on agents.
    """
    if body.visibility not in ("private", "public"):
        raise HTTPException(status_code=400, detail="visibility must be 'private' or 'public'")

    skill_registry_service = get_skill_registry_service(request)
    try:
        entry = await skill_registry_service.create_skill(
            db=db,
            actor=user,
            name=body.name,
            description=body.description,
            files=body.files or [SkillFile(path="SKILL.md", content=f"# {body.name}\n\n{body.description}")],
            visibility=body.visibility,
            slug=body.slug if body.slug else None,
        )
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

    await db.commit()

    return {
        "id": entry.id,
        "slug": entry.slug,
        "name": entry.name,
        "content_hash": entry.content_hash,
        "visibility": entry.visibility,
    }


@router.put("/{skill_id}", response_model=RegistrySkillUpdateResponse)
async def update_registry_skill(
    skill_id: str,
    body: RegistryUpdateRequest,
    request: Request,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db_session),
):
    """Update a skill in the registry.

    Updates description and/or file contents. If files are provided, they replace
    all existing files. Content hash is recomputed automatically.
    Only locally-authored skills (source_type='nannos') can be edited.
    """
    skill_registry_service = get_skill_registry_service(request)
    entry = await skill_registry_service.get_by_id(db, skill_id)
    if entry is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Skill not found")
    await _require_registry_write(request, db, entry, user)
    if entry.source_type != "nannos":
        # Imported skills: only sandbox_required and visibility can be changed
        if body.name is not None or body.description is not None or body.files is not None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Imported skills are read-only. Only sandbox mode and visibility can be changed.",
            )
        if body.sandbox_required is None and body.visibility is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="No updatable fields provided for imported skill.",
            )

    if body.visibility is not None and body.visibility not in ("private", "public"):
        raise HTTPException(status_code=400, detail="visibility must be 'private' or 'public'")

    try:
        updated = await skill_registry_service.update_skill(
            db=db,
            actor=user,
            skill_id=skill_id,
            name=body.name,
            files=body.files,
            description=body.description,
            sandbox_required=body.sandbox_required,
            visibility=body.visibility,
        )
    except SkillReferencedError as e:
        raise _referenced_conflict(e)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    await db.commit()

    return RegistrySkillUpdateResponse(
        id=updated.entry.id,
        slug=updated.entry.slug,
        content_hash=updated.entry.content_hash,
        owner_version=_owner_version_response(updated.owner_version),
    )


@router.put("/{skill_id}/files/{file_path:path}", response_model=RegistryFileWriteResponse)
async def write_registry_file(
    skill_id: str,
    file_path: str,
    body: RegistryFileWriteRequest,
    request: Request,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db_session),
):
    """Write a single file within a registry skill.

    Creates or replaces a file at the given path. Content hash is recomputed.
    Only locally-authored skills (source_type='nannos') can be edited.
    """
    skill_registry_service = get_skill_registry_service(request)
    entry = await skill_registry_service.get_by_id(db, skill_id)
    if entry is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Skill not found")
    await _require_registry_write(request, db, entry, user)
    if entry.source_type != "nannos":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Imported skills are read-only. Use the copy endpoint to create an editable copy.",
        )

    try:
        updated = await skill_registry_service.update_skill(
            db=db,
            actor=user,
            skill_id=skill_id,
            edit_files=_with_file(file_path, body.content),
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    await db.commit()

    return RegistryFileWriteResponse(
        id=updated.entry.id,
        file_path=file_path,
        content_hash=updated.entry.content_hash,
        owner_version=_owner_version_response(updated.owner_version),
    )


@router.delete("/{skill_id}/files/{file_path:path}", response_model=RegistryFileWriteResponse)
async def delete_registry_file(
    skill_id: str,
    file_path: str,
    request: Request,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db_session),
):
    """Delete a single file from a registry skill.

    Removes the file from the files list. Cannot delete SKILL.md.
    Content hash is recomputed.
    Only locally-authored skills (source_type='nannos') can be edited.
    """
    if file_path == "SKILL.md":
        raise HTTPException(
            status_code=400,
            detail="Cannot delete SKILL.md. Delete the entire skill instead.",
        )

    skill_registry_service = get_skill_registry_service(request)
    entry = await skill_registry_service.get_by_id(db, skill_id)
    if entry is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Skill not found")
    await _require_registry_write(request, db, entry, user)
    if entry.source_type != "nannos":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Imported skills are read-only. Use the copy endpoint to create an editable copy.",
        )

    if not any(f.path == file_path for f in entry.files):
        raise HTTPException(status_code=404, detail=f"File '{file_path}' not found in skill")

    try:
        updated = await skill_registry_service.update_skill(
            db=db,
            actor=user,
            skill_id=skill_id,
            edit_files=_without_file(file_path),
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    await db.commit()

    return RegistryFileWriteResponse(
        id=updated.entry.id,
        file_path=file_path,
        content_hash=updated.entry.content_hash,
        owner_version=_owner_version_response(updated.owner_version),
    )


class CopyRequest(BaseModel):
    """Request to copy a skill (creating an editable local version)."""

    name: str | None = Field(default=None, description="Name for the copy (defaults to original + ' (copy)')")
    slug: str | None = Field(default=None, description="Slug for the copy. Auto-derived from name if omitted.")


@router.post("/{skill_id}/copy", status_code=status.HTTP_201_CREATED)
async def copy_skill(
    skill_id: str,
    body: CopyRequest,
    request: Request,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db_session),
):
    """Create an editable copy of a skill.

    Copies all files from the source skill into a new locally-authored (source_type='nannos')
    registry entry that can be freely edited.
    """
    skill_registry_service = get_skill_registry_service(request)
    entry = await skill_registry_service.get_by_id(db, skill_id)
    if entry is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Skill not found")

    # Copying hands the caller a permanent copy of every file, so it is a read of the
    # whole body — the most direct disclosure of the endpoints on this router.
    await _check_registry_read_access(request, db, entry, user)

    copy_name = body.name or f"{entry.name} (copy)"

    try:
        new_entry = await skill_registry_service.create_skill(
            db=db,
            actor=user,
            name=copy_name,
            slug=body.slug if body.slug else None,
            description=entry.description or "",
            files=list(entry.files),
            visibility="private",
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    await db.commit()
    return {
        "id": new_entry.id,
        "name": new_entry.name,
        "slug": new_entry.slug,
        "content_hash": new_entry.content_hash,
    }


@router.post("/{skill_id}/check-update")
async def check_skill_update(
    skill_id: str,
    request: Request,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db_session),
):
    """Check if an imported skill has upstream updates.

    Fetches the latest version from the source repository and compares
    content hashes. If different, returns file-level diffs.
    """
    skill_registry_service = get_skill_registry_service(request)
    entry = await skill_registry_service.get_by_id(db, skill_id)
    if entry is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Skill not found")
    # The response carries file-level diffs of the entry's contents.
    await _check_registry_read_access(request, db, entry, user)
    if entry.source_type != "github":
        raise HTTPException(
            status_code=400,
            detail="Only skills imported from GitHub can be checked for upstream updates.",
        )
    if not entry.source_repo:
        raise HTTPException(
            status_code=400,
            detail="Skill has no source repository configured.",
        )

    # Reconstruct the source_id for GitHubSource.fetch_skill
    source_path = entry.source_path
    source_ref = entry.source_ref or "main"
    repo = entry.source_repo
    # Determine skill name from source_path or slug
    if source_path:
        # source_path is like "skills/my-skill" — extract last component
        skill_name = source_path.rstrip("/").rsplit("/", 1)[-1]
        source_id = f"{repo}/{skill_name}@{source_ref}"
    else:
        source_id = f"{repo}/{entry.slug}@{source_ref}"

    # Fast path: compare tree SHA first (avoids fetching all file contents)
    stored_tree_sha = entry.metadata.get("tree_sha") if entry.metadata else None
    if stored_tree_sha:
        try:
            latest_tree_sha = await skills_registry_service.github_source.get_tree_sha(source_id)
        except Exception as e:
            logger.warning("Failed to fetch tree SHA for skill %s: %s", skill_id, e)
            latest_tree_sha = None

        if latest_tree_sha and latest_tree_sha == stored_tree_sha:
            return {"update_available": False}

    # Tree SHA differs or unavailable — do full file fetch for detailed diff
    try:
        latest = await skills_registry_service.github_source.fetch_skill(source_id)
    except Exception as e:
        logger.warning("Failed to fetch upstream for skill %s: %s", skill_id, e)
        raise HTTPException(
            status_code=502,
            detail=f"Failed to fetch from source repository: {e}",
        )

    if latest is None:
        raise HTTPException(
            status_code=404,
            detail="Skill no longer found in the source repository.",
        )

    # Compute hash of latest files
    from console_backend.services.skill_registry_service import _compute_content_hash

    latest_hash = _compute_content_hash(latest.files)
    if latest_hash == entry.content_hash:
        return {"update_available": False}

    # Build file-level diff
    current_files_map = {f.path: f.content for f in entry.files}
    latest_files_map = {f.path: f.content for f in latest.files}
    all_paths = sorted(set(list(current_files_map.keys()) + list(latest_files_map.keys())))

    file_diffs = []
    for path in all_paths:
        current_content = current_files_map.get(path)
        latest_content = latest_files_map.get(path)
        if current_content == latest_content:
            continue
        file_diffs.append(
            {
                "path": path,
                "current": current_content,
                "latest": latest_content,
                "status": "added" if current_content is None else "removed" if latest_content is None else "modified",
            }
        )

    return {
        "update_available": True,
        "current_hash": entry.content_hash,
        "latest_hash": latest_hash,
        "latest_tree_sha": latest.tree_sha,
        "files": file_diffs,
    }


class ApplyUpdateRequest(BaseModel):
    """Request to apply an upstream update to an imported skill."""

    latest_hash: str = Field(description="Expected latest hash (from check-update response)")


@router.post("/{skill_id}/apply-update")
async def apply_skill_update(
    skill_id: str,
    body: ApplyUpdateRequest,
    request: Request,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db_session),
):
    """Apply upstream updates to an imported skill.

    Re-fetches files from the source repository and replaces the current files.
    """
    skill_registry_service = get_skill_registry_service(request)
    entry = await skill_registry_service.get_by_id(db, skill_id)
    if entry is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Skill not found")
    # Replaces the entry's files in place from upstream.
    await _require_registry_write(request, db, entry, user)
    if entry.source_type != "github":
        raise HTTPException(status_code=400, detail="Only skills imported from GitHub can be updated from source.")
    if not entry.source_repo:
        raise HTTPException(status_code=400, detail="Skill has no source repository configured.")

    # Re-fetch from source
    source_path = entry.source_path
    source_ref = entry.source_ref or "main"
    repo = entry.source_repo
    if source_path:
        skill_name = source_path.rstrip("/").rsplit("/", 1)[-1]
        source_id = f"{repo}/{skill_name}@{source_ref}"
    else:
        source_id = f"{repo}/{entry.slug}@{source_ref}"

    try:
        latest = await skills_registry_service.github_source.fetch_skill(source_id)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Failed to fetch from source: {e}")
    if latest is None:
        raise HTTPException(status_code=404, detail="Skill no longer found in source repository.")

    from console_backend.services.skill_registry_service import _compute_content_hash

    latest_hash = _compute_content_hash(latest.files)
    if latest_hash != body.latest_hash:
        raise HTTPException(
            status_code=409,
            detail="Source has changed since you checked. Please re-check for updates.",
        )

    # Apply the update
    try:
        updated = await skill_registry_service.update_skill(
            db=db,
            actor=user,
            skill_id=skill_id,
            files=latest.files,
            description=latest.description or entry.description,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    # Update metadata with new tree_sha
    from sqlalchemy import text as sql_text

    if latest.tree_sha:
        await db.execute(
            sql_text(
                "UPDATE skill_registry SET metadata = jsonb_set(COALESCE(metadata, '{}'), '{tree_sha}', :sha) WHERE id = :id"
            ),
            {"sha": f'"{latest.tree_sha}"', "id": skill_id},
        )

    await db.commit()

    return {
        "id": updated.entry.id,
        "content_hash": updated.entry.content_hash,
        "files_updated": len(latest.files),
    }


# ─── Shared MCP Helpers ──────────────────────────────────────────────────────
# These helpers are used by MCP skill tool endpoints across routers.


def _get_sub_agent_service(request: Request) -> "SubAgentService":
    """Get the sub-agent service from app state."""
    return request.app.state.sub_agent_service


# Agents that do not support the skills feature.
_SKILLS_EXCLUDED_AGENTS = frozenset({"voice-agent"})

# Orchestrator delegates skill ownership to general-purpose.
# When the orchestrator calls skill tools, resolve to GP's sub_agent_id.
_AGENT_NAME_ALIASES: dict[str, str] = {"orchestrator": "general-purpose"}


def _require_agent_name(agent_name: str | None) -> str:
    """Validate that agent_name was provided (either by caller or auto-injected).

    agent_name is always required — even when registry_id is provided — because
    it identifies which sub-agent to operate on (for activation refresh, etc.).
    """
    if not agent_name or agent_name == "self":
        raise HTTPException(
            status_code=400,
            detail=(
                "agent_name is required (even when registry_id is provided). "
                "Sub-agents auto-inject this; if calling directly, provide it explicitly."
            ),
        )
    if agent_name in _SKILLS_EXCLUDED_AGENTS:
        raise HTTPException(
            status_code=400,
            detail=f"Skills are not supported for '{agent_name}'.",
        )
    return agent_name


def _get_skill_activation_service(request: Request) -> "SkillActivationService":
    """Get the skill activation service from app state."""
    return request.app.state.skill_activation_service


async def _resolve_sub_agent_id(request: Request, db: AsyncSession, agent_name: str) -> tuple[int, str]:
    """Resolve sub_agent_id from agent_name.

    Applies agent name aliases (e.g., orchestrator → general-purpose) before lookup.
    Returns (sub_agent_id, resolved_agent_name).
    """
    resolved_name = _AGENT_NAME_ALIASES.get(agent_name, agent_name)

    from sqlalchemy import text as sa_text

    result = await db.execute(
        sa_text("SELECT id FROM sub_agents WHERE name = :name AND deleted_at IS NULL"),
        {"name": resolved_name},
    )
    row = result.scalar_one_or_none()
    if not row:
        raise HTTPException(
            status_code=404,
            detail=f"Sub-agent '{resolved_name}' not found. Cannot resolve sub_agent_id.",
        )
    return row, resolved_name


async def _check_sub_agent_write_permission(
    request: Request, db: AsyncSession, sub_agent_id: int, user_id: str
) -> None:
    """Verify the user has write permission on the target sub-agent.

    Uses SubAgentService.check_user_permission (owner check + group RBAC intersection).
    Raises 403 if denied.
    """
    sub_agent_service = _get_sub_agent_service(request)
    has_write = await sub_agent_service.check_user_permission(
        db, sub_agent_id=sub_agent_id, user_id=user_id, required_permission="write"
    )
    if not has_write:
        raise HTTPException(
            status_code=403,
            detail="[ERROR_TYPE: auth] You do not have write permission on this sub-agent.",
        )


async def _check_registry_write_access(
    request: Request,
    db: AsyncSession,
    entry: SkillRegistryEntry,
    user_id: str,
    sub_agent_id: int,
) -> None:
    """Verify the user has write access to a registry entry.

    Authorization model:
    - Owner always has write access.
    - Sub-agent scoped entries: inherit from sub-agent permissions
      (uses SubAgentService.check_user_permission on entry.sub_agent_id).
    - Standalone entries not owned by user: denied.

    Raises 403 if denied.
    """
    registry_service = get_skill_registry_service(request)
    if not await registry_service.check_write_access(db, entry, user_id):
        raise HTTPException(
            status_code=403,
            detail="[ERROR_TYPE: auth] You do not have write access to this skill registry entry.",
        )


async def _check_registry_read_access(
    request: Request,
    db: AsyncSession,
    entry: SkillRegistryEntry,
    user: User,
) -> None:
    """Verify the user may read a registry entry's contents.

    Activation copies the entry's SKILL.md and bundled files into the caller's own
    docstore, so it discloses the full body — it needs the same gate as a GET, not
    merely an authenticated session.

    Readable when: the entry is public, it is sub-agent scoped and the caller can read the
    parent agent, or it is standalone and the caller owns it. Anything else 404s, matching
    ``_check_sub_agent_skill_access`` so a probe cannot distinguish "exists but is
    private" from "does not exist".
    """
    if entry.visibility == "public":
        return
    # A sub-agent's own skill is read by whoever may read its agent, not by owner_id (the one
    # who saved it, possibly through a grant since revoked).
    if entry.scope == "sub-agent" and entry.sub_agent_id:
        await _check_sub_agent_skill_access(entry, user, db, request, read_only=True)
        return
    if entry.owner_id == user.id:
        return
    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail=f"Skill '{entry.id}' not found in registry",
    )


async def _require_registry_write(
    request: Request,
    db: AsyncSession,
    entry: SkillRegistryEntry,
    user: User,
) -> None:
    """The write gate for a registry entry, for both scopes.

    ``_check_sub_agent_skill_access`` alone is not a write gate: it returns early for
    anything not sub-agent scoped, so a standalone entry owned by somebody else passed
    straight through it. And it cannot run first, because it answers "can you reach the
    parent agent", which an owner may have lost while still owning the row.

    So ownership decides, and nothing else: ``check_write_access`` covers the owner
    and, for sub-agent entries, write permission on the parent agent, plus an
    administrator bypass for pulling back a skill nobody else can reach. A refusal is
    404, not 403 — it must not confirm that an id exists.
    """
    registry_service = get_skill_registry_service(request)
    if await registry_service.check_write_access(db, entry, user.id) or user.is_administrator:
        return
    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail=f"Skill '{entry.id}' not found in registry",
    )


def _validate_skill_name(name: str) -> None:
    """Validate skill name per the SKILL.md spec (agentskills.io/specification).

    Rules:
    - 1-64 characters
    - Lowercase alphanumeric + hyphens only
    - Must not start or end with a hyphen
    - Must not contain consecutive hyphens (--)
    """
    if not name:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Skill name is required",
        )
    if len(name) > 64:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Skill name must be at most 64 characters",
        )
    if "--" in name:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Skill name must not contain consecutive hyphens (--)",
        )
    if not re.match(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$", name):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Skill name must contain only lowercase letters, numbers, and hyphens, and must not start or end with a hyphen",
        )


def _validate_file_path(file_path: str) -> None:
    """Validate a skill file path.

    Rules:
    - Must be relative (no leading / or ~)
    - No path traversal (..)
    - Max 3 segments deep
    - Cannot be SKILL.md (managed via skill create/update)
    """
    if not file_path:
        raise HTTPException(status_code=400, detail="file_path is required")
    if file_path.startswith("/") or file_path.startswith("~"):
        raise HTTPException(status_code=400, detail="File path must be relative")
    segments = file_path.split("/")
    if ".." in segments:
        raise HTTPException(status_code=400, detail="Path traversal not allowed")
    if len(segments) > 6:
        raise HTTPException(status_code=400, detail="File path exceeds max depth (6 segments)")
    if not all(segments):
        raise HTTPException(status_code=400, detail="Invalid file path (empty segments)")
    if file_path == "SKILL.md":
        raise HTTPException(
            status_code=400,
            detail="Cannot manage SKILL.md as a file — use the skill create/update endpoints instead.",
        )


def _build_skill_content(name: str, description: str, body: str) -> str:
    """Build SKILL.md content with YAML frontmatter.

    Follows the Agent Skills spec (agentskills.io/specification).
    """
    lines = ["---", f"name: {name}"]
    if description:
        lines.append(f"description: {description}")
    lines.append("---")
    lines.append("")
    if body:
        lines.append(body)
    content = "\n".join(lines)
    if not content.endswith("\n"):
        content += "\n"
    return content


async def _get_user_group_context(
    request: Request, db: AsyncSession, user: User, group_id: str | None = None
) -> list[dict[str, Any]]:
    """Get the user's group memberships.

    Returns list of dicts with 'id', 'name', 'group_role'.
    """
    user_group_service = request.app.state.user_group_service
    return await user_group_service.get_user_group_memberships(db, user.id)


def _resolve_group(memberships: list[dict[str, Any]], group_id: str | None) -> tuple[str | None, str | None]:
    """Resolve which group to use and the user's role in it.

    If group_id is provided, validates the user is a member.
    If not provided, uses the first group (primary).
    Returns (group_id, group_role).
    """
    if not memberships:
        return None, None

    if group_id:
        for m in memberships:
            if str(m["id"]) == group_id:
                return str(m["id"]), m["group_role"]
        return None, None  # User is not a member of requested group

    # Default to first group
    primary = memberships[0]
    return str(primary["id"]), primary["group_role"]


class McpActivateSkillInput(BaseModel):
    """Input for console_activate_skill MCP tool."""

    agent_name: str = Field(
        default="self",
        description="Target sub-agent name. Defaults to 'self' (the calling agent).",
    )
    registry_id: str | None = Field(default=None, description="Registry entry UUID to activate")
    skill_name: str | None = Field(
        default=None, description="Skill slug to search in registry (alternative to registry_id)"
    )
    scope: ActivationScope = Field(
        default="personal",
        description=(
            "Activation scope: 'personal' (only you), 'group' (shared with group members), "
            "or 'sub-agent' (baked into sub-agent config, visible to all users — requires owner/write access)"
        ),
    )
    group_id: str | None = Field(default=None, description="Group ID (required when scope='group')")
    mode: ActivationMode = Field(
        default="pinned",
        description=(
            "Sub-agent scope only; how a skill this agent does not own is kept. "
            "'pinned': the agent keeps the skill's current content until someone updates it. "
            "'following': every change the publisher makes becomes a new approved version of this agent "
            "automatically, so the publisher can change this agent's behaviour without review. "
            "Use 'following' only when the user has asked for it. "
            "Activating an already active skill with the other mode switches its mode."
        ),
    )
    inline: bool | None = Field(
        default=None,
        description=(
            "Sub-agent scope only. true puts the skill's full SKILL.md into the agent's system prompt on "
            "every turn, so it never needs load_skill. Every turn then costs more, and the text counts toward "
            "the auto-approve prompt limit. Set it only when the user has asked for it. "
            "false stops inlining; omit it to keep the current setting."
        ),
    )


class McpActivateSkillResponse(BaseModel):
    """Response for console_activate_skill."""

    skill_name: str
    agent_name: str
    scope: str
    registry_id: str
    mode: ActivationMode = "pinned"
    inline: bool | None = None
    pending_approval: bool = False
    message: str


@router.post(
    "/mcp/activate",
    response_model=McpActivateSkillResponse,
    tags=["MCP"],
    operation_id="console_activate_skill",
    status_code=status.HTTP_201_CREATED,
)
async def mcp_activate_skill(
    body: McpActivateSkillInput,
    request: Request,
    user: User = Depends(require_auth_or_bearer_token),
    db: AsyncSession = Depends(get_db_session),
) -> McpActivateSkillResponse:
    """Activate an existing registry skill on the calling agent.

    Use this to adopt a skill created by someone else, or to re-activate
    a previously deactivated skill. The skill must exist in the registry.

    Provide either registry_id (exact) or skill_name (searches by slug).

    A skill this agent does not own is REFERENCED, never copied (ADR-0011). With
    scope='sub-agent', `mode` says how the reference moves: 'pinned' (default) until
    someone updates it, or 'following' every publisher change automatically.
    """
    agent_name = _require_agent_name(body.agent_name)

    if body.scope not in ("personal", "group", "sub-agent"):
        raise HTTPException(
            status_code=400,
            detail=(
                f"Invalid scope '{body.scope}'. Must be 'personal', 'group', "
                "or 'sub-agent' (bakes skill into sub-agent config for all users)."
            ),
        )
    if body.mode == "following" and body.scope != "sub-agent":
        raise HTTPException(
            status_code=400,
            detail="mode='following' is only available with scope='sub-agent'; personal and group activations are pinned.",
        )
    if body.inline is not None and body.scope != "sub-agent":
        raise HTTPException(
            status_code=400,
            detail="inline is only available with scope='sub-agent'; personal and group activations are never inlined.",
        )

    if not body.registry_id and not body.skill_name:
        raise HTTPException(status_code=400, detail="Either registry_id or skill_name must be provided")

    # Resolve sub_agent_id
    sub_agent_id, resolved_name = await _resolve_sub_agent_id(request, db, agent_name)

    # Scope-specific authorization
    if body.scope == "sub-agent":
        # Sub-agent scope bakes the skill into the sub-agent config — requires write access
        sub_agent_service = _get_sub_agent_service(request)
        has_write = await sub_agent_service.check_user_permission(
            db=db, sub_agent_id=sub_agent_id, user_id=user.id, required_permission="write"
        )
        if not has_write:
            raise HTTPException(
                status_code=403,
                detail=(
                    "[ERROR_TYPE: auth] You need owner or write access on the sub-agent to activate sub-agent-scope skills. "
                    "You can still activate the skill with 'personal' scope for your own use."
                ),
            )
        resolved_group_id = None
        group_role = None
    else:
        # Resolve group context for personal/group scopes
        memberships = await _get_user_group_context(request, db, user)
        resolved_group_id, group_role = _resolve_group(memberships, body.group_id)

        if body.scope == "group":
            if not resolved_group_id:
                raise HTTPException(
                    status_code=400,
                    detail="No group context available or not a member of the specified group",
                )
            if group_role not in ("write", "manager"):
                raise HTTPException(
                    status_code=403,
                    detail="[ERROR_TYPE: auth] You need at least 'write' group role to activate group skills.",
                )

    # Find registry entry
    skill_registry_service = get_skill_registry_service(request)
    if body.registry_id:
        entry = await skill_registry_service.get_by_id(db, body.registry_id)
        if not entry:
            raise HTTPException(status_code=404, detail=f"Registry entry '{body.registry_id}' not found")
        # get_by_slug filters to public; the by-id path has to gate for itself.
        await _check_registry_read_access(request, db, entry, user)
    else:
        entry = await skill_registry_service.get_by_slug(db, body.skill_name)
        if not entry:
            raise HTTPException(status_code=404, detail=f"Skill '{body.skill_name}' not found in registry")

    # Activate
    activation_service = _get_skill_activation_service(request)

    # Sub-agent-scoped registry skills can only be activated with 'sub-agent' scope
    # (they're embedded in a sub-agent's config and need owner access).
    if entry.scope == "sub-agent" and body.scope != "sub-agent":
        raise HTTPException(
            status_code=400,
            detail=(
                f"Skill '{entry.slug}' is scoped to a sub-agent. Use scope='sub-agent' "
                "to activate it on your agent, or use 'console_create_skill' to create a new copy."
            ),
        )

    # A public sub-agent skill is activatable on other agents (ADR 0006): that is what
    # publishing it means. The activation is a read-only REFERENCE to the publisher's
    # registry row, never a copy (ADR-0011) — _persist_and_strip_skills refuses to upsert
    # a row belonging to another sub-agent, so the borrowing agent can never write back
    # to it, resolve_imported_skills pins it by hash, and the publisher cannot withdraw
    # the row while this agent refers to it.
    if entry.scope == "sub-agent" and sub_agent_id != entry.sub_agent_id and entry.visibility != "public":
        raise HTTPException(
            status_code=400,
            detail=(
                f"Skill '{entry.slug}' is private to a specific sub-agent and cannot be activated on a different "
                "agent. Ask its owner to publish it, use 'console_create_skill' to create a new copy, or use "
                "'console_update_skill' to change the scope to 'standalone' to make it agent-agnostic."
            ),
        )

    switched = False
    if body.scope == "sub-agent":
        existing = await activation_service.find_activation_by_registry_id(
            db, registry_id=entry.id, sub_agent_id=sub_agent_id, scope="sub-agent"
        )
        switched = existing is not None and existing.mode != body.mode

    try:
        _, pending_approval = await activation_service.activate_with_outcome(
            db=db,
            registry_id=entry.id,
            sub_agent_id=sub_agent_id,
            agent_name=resolved_name,
            scope=body.scope,
            user_id=user.id,
            group_id=int(resolved_group_id) if resolved_group_id and body.scope == "group" else None,
            activated_by=user.id,
            actor=user,
            mode=body.mode,
            inline=body.inline,
        )
    except PromptLimitError as e:
        raise HTTPException(status_code=422, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))

    if switched:
        message = (
            f"Skill '{entry.slug}' was already active on agent '{agent_name}'; its mode is now '{body.mode}'"
            + (" and the agent has been caught up to the publisher's current version." if body.mode == "following" else ".")
        )
    elif body.scope == "sub-agent":
        how = (
            "following: every publisher change becomes a new approved version of this agent"
            if body.mode == "following"
            else "pinned: it keeps this content until someone updates it"
        )
        message = f"Skill '{entry.slug}' activated on agent '{agent_name}' (sub-agent scope, {how})."
    else:
        message = f"Skill '{entry.slug}' activated on agent '{agent_name}' ({body.scope} scope)."
    if body.inline is not None and body.scope == "sub-agent":
        message += " Its full text is inlined in the system prompt." if body.inline else " It is not inlined."
    if pending_approval:
        message += " The new version was not auto-approved: it waits for approval in the console before it takes effect."

    return McpActivateSkillResponse(
        skill_name=entry.slug,
        agent_name=agent_name,
        scope=body.scope,
        registry_id=entry.id,
        mode=body.mode if body.scope == "sub-agent" else "pinned",
        inline=body.inline if body.scope == "sub-agent" else None,
        pending_approval=pending_approval,
        message=message,
    )


class ActivateRequest(BaseModel):
    """Request to activate a registry skill for an agent."""

    agent: str = Field(description="Target sub-agent name")
    scope: ActivationScope = Field(default="personal", description="'personal' or 'group'")
    group_id: str | None = Field(default=None, description="Group ID (required when scope='group')")
    overwrite: bool = Field(default=False, description="Overwrite if already activated")


@router.post("/{skill_id}/activate", status_code=status.HTTP_201_CREATED)
async def activate_skill(
    skill_id: str,
    body: ActivateRequest,
    request: Request,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db_session),
):
    """Activate a registry skill for an agent/scope (copy to filesystem).

    The skill must exist in the registry. Files are copied to the docstore
    for the specified agent and scope.
    """
    from console_backend.routers.playbook_router import get_playbook_service

    skill_registry_service = get_skill_registry_service(request)
    entry = await skill_registry_service.get_by_id(db, skill_id)
    if entry is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Skill not found in registry")

    # Activation copies the body into the caller's docstore — gate it like a read.
    await _check_registry_read_access(request, db, entry, user)

    playbook_service = get_playbook_service(request)

    # Check for existing activation
    if not body.overwrite:
        existing = await playbook_service.get_skill(
            user_id=user.id,
            agent_name=body.agent,
            skill_name=entry.slug,
            scope=body.scope,
            group_id=body.group_id,
        )
        if existing:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Skill '{entry.slug}' already activated for agent '{body.agent}'. Set overwrite=true to replace.",
            )

    # Extract SKILL.md and bundled files
    skill_content: str | None = None
    bundled_files: list[dict[str, str | None]] = []
    for f in entry.files:
        if f.path == "SKILL.md":
            skill_content = f.content
        else:
            bundled_files.append({"path": f.path, "content": f.content, "encoding": f.encoding})

    if not skill_content:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Registry skill '{entry.slug}' has no SKILL.md file",
        )

    try:
        await playbook_service.put_skill_with_files(
            user_id=user.id,
            agent_name=body.agent,
            skill_name=entry.slug,
            scope=body.scope,
            content=skill_content,
            files=bundled_files or None,
            group_id=body.group_id,
            replace_files=body.overwrite,
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

    return {"skill": entry.slug, "agent": body.agent, "scope": body.scope, "activated": True}


class VisibilityUpdate(BaseModel):
    """Request to change a skill's visibility."""

    visibility: str = Field(description="'private' or 'public'")


@router.patch("/{skill_id}/visibility")
async def update_visibility(
    request: Request,
    skill_id: str,
    body: VisibilityUpdate,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db_session),
):
    """Change a skill's visibility (promote/demote)."""
    if body.visibility not in ("private", "public"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="visibility must be 'private' or 'public'")

    skill_registry_service = get_skill_registry_service(request)
    entry = await skill_registry_service.get_by_id(db, skill_id)
    if entry is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Skill not found")

    # Publishing is the one write that changes who can read the body, so it takes the
    # same write gate as editing it. Without this any authenticated user could flip
    # another team's private sub-agent skill to public and then read it.
    #
    await _require_registry_write(request, db, entry, user)

    try:
        await skill_registry_service.update_visibility(
            db=db,
            actor=user,
            skill_id=skill_id,
            visibility=body.visibility,
        )
    except SkillReferencedError as e:
        raise _referenced_conflict(e)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

    await db.commit()
    return {"id": skill_id, "visibility": body.visibility}


# ─── Helpers ─────────────────────────────────────────────────────────────────


def _extract_description(content: str) -> str:
    """Extract description from SKILL.md frontmatter."""
    if not content.startswith("---"):
        for line in content.split("\n"):
            line = line.strip()
            if line and not line.startswith("#"):
                return line[:200]
        return ""
    end_idx = content.find("---", 3)
    if end_idx == -1:
        return ""
    frontmatter = content[3:end_idx]
    for line in frontmatter.split("\n"):
        line = line.strip()
        if line.startswith("description:"):
            desc = line[len("description:") :].strip()
            if (desc.startswith('"') and desc.endswith('"')) or (desc.startswith("'") and desc.endswith("'")):
                desc = desc[1:-1]
            return desc
    return ""


# ─── MCP Tool Endpoints ──────────────────────────────────────────────────────
# The console's /mcp (routers/console_mcp.py) serves these endpoints via the "MCP" tag.
# They provide skill search/import capabilities to orchestrator and sub-agents.


class McpSearchSkillsInput(BaseModel):
    """Input for console_search_skills MCP tool."""

    query: str = Field(description="Search query (keywords, skill name, or description fragment)")
    source: str = Field(
        default="registry",
        description=(
            "Where to search: 'registry' (platform catalog, fast), "
            "'external' (skills.sh community index), "
            "or 'repo:owner/name' (browse a specific GitHub repository for skills)"
        ),
    )
    limit: int = Field(default=10, description="Maximum number of results (1-50)", ge=1, le=50)


class McpSearchSkillResult(BaseModel):
    """A single skill search result."""

    id: str = Field(description="Skill identifier (use this for import)")
    name: str = Field(description="Human-readable skill name")
    description: str | None = Field(default=None, description="Brief description of what the skill does")
    source: str = Field(description="Source repository or provider")


class McpSearchSkillsResponse(BaseModel):
    """Response for console_search_skills."""

    results: list[McpSearchSkillResult] = Field(default_factory=list)
    count: int = Field(default=0)
    source: str = Field(description="Where results came from")


@router.post(
    "/mcp/search",
    response_model=McpSearchSkillsResponse,
    tags=["MCP"],
    operation_id="console_search_skills",
)
async def mcp_search_skills(
    body: McpSearchSkillsInput,
    request: Request,
    user: User = Depends(require_auth_or_bearer_token),
    db: AsyncSession = Depends(get_db_session),
) -> McpSearchSkillsResponse:
    """Search for skills in the platform registry, community index, or a GitHub repo.

    Use source='registry' (default) to search the platform's internal catalog.
    Use source='external' to discover community skills from skills.sh.
    Use source='repo:owner/name' to browse a specific GitHub repository for SKILL.md directories.

    Results include an 'id' field that can be passed to console_import_skill.
    """
    results: list[McpSearchSkillResult] = []

    if body.source == "registry":
        skill_registry_service = get_skill_registry_service(request)
        entries, _total = await skill_registry_service.search(db, body.query, limit=body.limit, owner_id=user.id)
        for entry in entries:
            results.append(
                McpSearchSkillResult(
                    id=entry.id,
                    name=entry.name,
                    description=entry.description,
                    source=entry.source_repo or "nannos",
                )
            )
    elif body.source == "external":
        external_results, _ = await skills_registry_service.search_external(body.query, body.limit)
        for r in external_results:
            results.append(McpSearchSkillResult(id=r.id, name=r.name, description=None, source=r.source))
    elif body.source.startswith("repo:"):
        repo = body.source[5:]
        browse_results, _ = await skills_registry_service.browse_repo(repo, ref="main", limit=body.limit)
        for r in browse_results:
            results.append(McpSearchSkillResult(id=r.id, name=r.name, description=None, source=r.source))
    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="source must be 'registry', 'external', or 'repo:owner/name'",
        )

    return McpSearchSkillsResponse(results=results, count=len(results), source=body.source)


class McpImportSkillInput(BaseModel):
    """Input for console_import_skill MCP tool."""

    repo: str = Field(description="Git repository in 'owner/repo' format (e.g. 'anthropics/skills')")
    skill: str = Field(
        description="Skill name/directory within the repo (e.g. 'next-js-development'). If the repo IS the skill, use the repo name."
    )
    agent_name: str = Field(
        default="self",
        description=(
            "Target sub-agent name. Defaults to 'self' (the calling agent). "
            "Prefer using the exact name — agent names may have hyphens, underscores, or unexpected spelling."
        ),
    )
    scope: ActivationScope = Field(default="personal", description="Scope: 'personal', 'group', or 'sub-agent'")
    ref: str = Field(default="main", description="Git branch/tag/commit to fetch from")
    group_id: str | None = Field(default=None, description="Group ID (required when scope='group')")
    overwrite: bool = Field(default=False, description="Overwrite if skill already exists")
    force: bool = Field(default=False, description="Force import even if security assessment is 'unsafe'")


class McpImportSkillResponse(BaseModel):
    """Response for console_import_skill."""

    skill_name: str = Field(description="Imported skill name")
    agent: str = Field(description="Target sub-agent")
    scope: str = Field(description="Activation scope")
    security_verdict: str = Field(description="'safe', 'caution', or 'unsafe'")
    files_count: int = Field(description="Number of files imported")
    message: str = Field(description="Human-readable summary")


@router.post(
    "/mcp/import",
    response_model=McpImportSkillResponse,
    tags=["MCP"],
    operation_id="console_import_skill",
    status_code=status.HTTP_201_CREATED,
)
async def mcp_import_skill(
    body: McpImportSkillInput,
    request: Request,
    user: User = Depends(require_auth_or_bearer_token),
    db: AsyncSession = Depends(get_db_session),
) -> McpImportSkillResponse:
    """Import a skill from a GitHub repository and activate it for a sub-agent.

    This performs: Git fetch → security assessment → registry entry → filesystem activation.

    The skill is fetched from the specified repo+skill, assessed for security risks,
    added to the platform registry, and activated for the target agent/scope.

    Security verdicts:
    - 'safe': No issues detected, import proceeds normally
    - 'caution': Minor concerns detected, import proceeds with warnings
    - 'unsafe': High-risk patterns detected. Blocked unless force=true (requires approver role)
    """
    from console_backend.routers.playbook_router import get_playbook_service
    from console_backend.services.skill_security_service import skill_security_service
    from console_backend.services.skill_sources.base import SkillSourceDetail

    # Fetch skill files from GitHub
    source_detail = await skills_registry_service.fetch_skill_files_from_github(
        repo=body.repo, skill_name=body.skill, ref=body.ref
    )
    if source_detail is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Skill '{body.skill}' not found in repo '{body.repo}' (ref: {body.ref})",
        )

    files = source_detail.files

    # Security assessment
    user_access_token = getattr(request.state, "access_token", None)
    security_verdict = await skill_security_service.assess_skill(
        files,
        db=db,
        user_access_token=user_access_token,
    )

    if security_verdict.verdict == "unsafe" and not body.force:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Skill blocked: {security_verdict.reasoning}. Use force=true to override (requires approver role).",
        )

    # Find SKILL.md
    skill_md_content: str | None = None
    bundled_files: list[dict[str, str | None]] = []
    for f in files:
        if f.path == "SKILL.md":
            skill_md_content = f.content
        else:
            bundled_files.append({"path": f.path, "content": f.content, "encoding": f.encoding})

    if not skill_md_content:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"No SKILL.md found in '{body.skill}' from '{body.repo}'",
        )

    # Determine skill name from the path
    skill_name = body.skill.rstrip("/").rsplit("/", 1)[-1] if "/" in body.skill else body.skill

    # Import to registry
    detail_for_registry = SkillSourceDetail(
        name=skill_name.replace("-", " ").title(),
        slug=skill_name,
        description=_extract_description(skill_md_content),
        files=files,
        source_repo=body.repo,
        source_ref=body.ref,
        source_path=body.skill,
        tree_sha=source_detail.tree_sha,
    )
    skill_registry_service = get_skill_registry_service(request)
    await skill_registry_service.import_from_source(
        db=db,
        actor=user,
        detail=detail_for_registry,
        source_type="github",
        visibility="public",
    )
    await db.commit()

    # Activate to filesystem
    playbook_service = get_playbook_service(request)
    try:
        await playbook_service.put_skill_with_files(
            user_id=user.id,
            agent_name=body.agent_name,
            skill_name=skill_name,
            scope=body.scope,
            content=skill_md_content,
            files=bundled_files or None,
            group_id=body.group_id,
            replace_files=body.overwrite,
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

    return McpImportSkillResponse(
        skill_name=skill_name,
        agent=body.agent_name,
        scope=body.scope,
        security_verdict=security_verdict.verdict,
        files_count=1 + len(bundled_files),
        message=f"Skill '{skill_name}' imported and activated for agent '{body.agent_name}' ({body.scope} scope). Security: {security_verdict.verdict}.",
    )


# ─── MCP Skill CRUD Endpoints ────────────────────────────────────────────────


@router.post(
    "/mcp/skills",
    response_model=McpSkillResponse,
    tags=["MCP"],
    operation_id="console_create_skill",
    status_code=status.HTTP_201_CREATED,
)
async def mcp_create_skill(
    body: McpSkillCreate,
    request: Request,
    db: DbSession,
    user: User = Depends(require_auth_or_bearer_token),
) -> McpSkillResponse:
    """Create a new skill and activate it on the calling agent.

    Creates a skill in the registry and auto-activates it on the calling agent.
    The skill is immediately usable after creation.

    Scope determines the activation target:
    - **personal**: Only your conversations with this agent see the skill.
    - **group**: All group members' conversations see it. Requires 'write' group role.
    - **sub-agent**: Baked into the sub-agent config, visible to all users. Requires owner/write access.

    Visibility determines who can discover and activate the skill from the registry:
    - **private**: Only you (default).
    - **group**: Members of your groups.
    - **public**: Everyone on the platform.
    """
    agent_name = _require_agent_name(body.agent_name)

    _validate_skill_name(body.skill_name)

    # Resolve sub_agent_id
    sub_agent_id, resolved_name = await _resolve_sub_agent_id(request, db, agent_name)

    # Scope-specific authorization
    if body.scope == "sub-agent":
        # Sub-agent scope bakes the skill into the sub-agent config — requires write access
        sub_agent_service = _get_sub_agent_service(request)
        has_write = await sub_agent_service.check_user_permission(
            db=db, sub_agent_id=sub_agent_id, user_id=user.id, required_permission="write"
        )
        if not has_write:
            raise HTTPException(
                status_code=403,
                detail=(
                    "[ERROR_TYPE: auth] You need owner or write access on the sub-agent to create sub-agent-scope skills. "
                    "Try scope='personal' instead."
                ),
            )
        resolved_group_id = None
        group_role = None
    else:
        # Resolve group context for personal/group scopes
        memberships = await _get_user_group_context(request, db, user)
        resolved_group_id, group_role = _resolve_group(memberships, body.group_id)

        if body.scope == "group":
            if not resolved_group_id:
                raise HTTPException(
                    status_code=400,
                    detail="No group context available or not a member of the specified group",
                )
            if group_role not in ("write", "manager"):
                raise HTTPException(
                    status_code=403,
                    detail=(
                        "[ERROR_TYPE: auth] You need at least 'write' group role to create group skills. "
                        "Try scope='personal' instead."
                    ),
                )

    # Build skill files for registry
    skill_content = _build_skill_content(body.skill_name, body.description, body.body)
    registry_files = [SkillFile(path="SKILL.md", content=skill_content)]
    if body.files:
        for f in body.files:
            registry_files.append(SkillFile(path=f.path, content=f.content, encoding=f.encoding))

    # Create in registry
    registry_service = get_skill_registry_service(request)
    try:
        entry = await registry_service.create_skill(
            db=db,
            actor=user,
            name=body.skill_name.replace("-", " ").title(),
            slug=body.skill_name,
            description=body.description,
            files=registry_files,
            visibility=body.visibility,
        )
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

    # Auto-activate on calling agent
    activation_service = _get_skill_activation_service(request)
    try:
        await activation_service.activate(
            db=db,
            registry_id=entry.id,
            sub_agent_id=sub_agent_id,
            agent_name=resolved_name,
            scope=body.scope,
            user_id=user.id,
            group_id=int(resolved_group_id) if resolved_group_id and body.scope == "group" else None,
            activated_by=user.id,
            actor=user if body.scope == "sub-agent" else None,
        )
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))

    return McpSkillResponse(
        skill_name=body.skill_name,
        scope=body.scope,
        agent_name=agent_name,
        registry_id=entry.id,
        message=f"Skill '{body.skill_name}' created and activated ({body.scope} scope).",
    )


@router.put(
    "/mcp/skills",
    response_model=McpSkillResponse,
    tags=["MCP"],
    operation_id="console_update_skill",
)
async def mcp_update_skill(
    body: McpSkillUpdate,
    request: Request,
    db: DbSession,
    user: User = Depends(require_auth_or_bearer_token),
) -> McpSkillResponse:
    """Update a skill in the registry and refresh the calling agent's activation.

    Finds the registry entry via the calling agent's activation, updates it,
    and refreshes the docstore snapshot for this agent. Other agents' activations
    remain pinned at their current content_hash until they explicitly self-update.
    """
    agent_name = _require_agent_name(body.agent_name)

    if body.scope not in ("personal", "group", "sub-agent"):
        raise HTTPException(status_code=400, detail="scope must be 'personal', 'group', or 'sub-agent'")

    _validate_skill_name(body.skill_name)

    # Resolve sub_agent_id
    sub_agent_id, resolved_name = await _resolve_sub_agent_id(request, db, agent_name)

    # Scope-specific authorization
    if body.scope == "sub-agent":
        # Sub-agent scope requires write access on the sub-agent
        sub_agent_service = _get_sub_agent_service(request)
        has_write = await sub_agent_service.check_user_permission(
            db=db, sub_agent_id=sub_agent_id, user_id=user.id, required_permission="write"
        )
        if not has_write:
            raise HTTPException(
                status_code=403,
                detail=(
                    "[ERROR_TYPE: auth] You need owner or write access on the sub-agent to update sub-agent-scope skills. "
                    "Try scope='personal' instead."
                ),
            )
        resolved_group_id = None
        group_role = None
    else:
        # Resolve group context for personal/group scopes
        memberships = await _get_user_group_context(request, db, user)
        resolved_group_id, group_role = _resolve_group(memberships, body.group_id)

        if body.scope == "group":
            if not resolved_group_id:
                raise HTTPException(
                    status_code=400, detail="No group context available or not a member of the specified group"
                )
            if group_role not in ("write", "manager"):
                raise HTTPException(
                    status_code=403,
                    detail="[ERROR_TYPE: auth] You need at least 'write' group role to modify group skills.",
                )

    # Find registry entry: by registry_id or by activation on calling agent
    registry_service = get_skill_registry_service(request)
    activation_service = _get_skill_activation_service(request)

    if body.registry_id:
        entry = await registry_service.get_by_id(db, body.registry_id)
        if not entry:
            raise HTTPException(status_code=404, detail=f"Registry entry '{body.registry_id}' not found")
    else:
        # Look up via activation
        activation = await activation_service.find_activation_by_skill_name(
            db,
            sub_agent_id=sub_agent_id,
            skill_name=body.skill_name,
            scope=body.scope,
            user_id=user.id if body.scope == "personal" else None,
            group_id=int(resolved_group_id) if resolved_group_id else None,
        )
        if not activation:
            raise HTTPException(
                status_code=404,
                detail=f"Skill '{body.skill_name}' not found in {body.scope} scope on this agent.",
            )
        entry = await registry_service.get_by_id(db, activation.registry_id)
        if not entry:
            raise HTTPException(status_code=404, detail="Registry entry for this activation no longer exists")

    # Authorization: verify user can write to this registry entry
    await _check_registry_write_access(request, db, entry, user.id, sub_agent_id)

    # Build updated SKILL.md
    if body.content is not None:
        skill_content = body.content
    elif body.body is not None:
        skill_content = _build_skill_content(body.skill_name, body.description or "", body.body)
    else:
        raise HTTPException(status_code=400, detail="Either 'body' or 'content' must be provided")
    skill_md = SkillFile(path="SKILL.md", content=skill_content)

    # `files` given: the caller replaces the whole set. Otherwise only SKILL.md changes and
    # the other files are kept as the row holds them under the write's lock, not as read
    # above: a concurrent single-file write would otherwise be dropped.
    registry_files: list[SkillFile] | None = None
    keep_other_files: Callable[[list[SkillFile]], list[SkillFile]] | None = None
    if body.files is not None:
        registry_files = [skill_md, *(SkillFile(path=f.path, content=f.content, encoding=f.encoding) for f in body.files)]
    else:
        keep_other_files = lambda files: [skill_md, *(f for f in files if f.path != "SKILL.md")]  # noqa: E731

    # Update registry (bumps following referrers in the same transaction, ADR-0011, and
    # writes the owning agent's config version for an own skill, ADR-0013)
    try:
        result = await registry_service.update_skill(
            db=db,
            actor=user,
            skill_id=entry.id,
            files=registry_files,
            edit_files=keep_other_files,
            description=body.description,
        )
    except SkillReferencedError as e:
        raise _referenced_conflict(e)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

    # Self-update: refresh this agent's activation / docstore snapshot
    await activation_service.self_update(
        db=db,
        registry_id=entry.id,
        sub_agent_id=sub_agent_id,
        agent_name=resolved_name,
        actor=user,
    )

    return McpSkillResponse(
        skill_name=body.skill_name,
        scope=body.scope,
        agent_name=agent_name,
        registry_id=entry.id,
        message=f"Skill '{body.skill_name}' updated in registry and refreshed on this agent."
        + _owner_version_note(result.owner_version),
    )


@router.post(
    "/mcp/skills/remove",
    response_model=McpSkillResponse,
    tags=["MCP"],
    operation_id="console_remove_skill",
)
async def mcp_remove_skill(
    body: McpSkillRemove,
    request: Request,
    db: DbSession,
    user: User = Depends(require_auth_or_bearer_token),
) -> McpSkillResponse:
    """Deactivate a skill from the calling agent.

    Removes the skill's activation and cleans up the docstore snapshot.
    The registry entry is preserved so other consumers are unaffected.

    For sub-agent-scope skills, also removes the skill from the sub-agent's config version.
    """
    agent_name = _require_agent_name(body.agent_name)

    if body.scope not in ("personal", "group", "sub-agent"):
        raise HTTPException(status_code=400, detail="scope must be 'personal', 'group', or 'sub-agent'")

    _validate_skill_name(body.skill_name)

    # Resolve sub_agent_id
    sub_agent_id, resolved_name = await _resolve_sub_agent_id(request, db, agent_name)

    # Scope-specific authorization
    if body.scope == "sub-agent":
        # Sub-agent scope requires write access on the sub-agent
        sub_agent_service = _get_sub_agent_service(request)
        has_write = await sub_agent_service.check_user_permission(
            db=db, sub_agent_id=sub_agent_id, user_id=user.id, required_permission="write"
        )
        if not has_write:
            raise HTTPException(
                status_code=403,
                detail=(
                    "[ERROR_TYPE: auth] You need owner or write access on the sub-agent to remove sub-agent-scope skills. "
                    "Try scope='personal' instead."
                ),
            )
        resolved_group_id = None
        group_role = None
    else:
        # Resolve group context for personal/group scopes
        memberships = await _get_user_group_context(request, db, user)
        resolved_group_id, group_role = _resolve_group(memberships, body.group_id)

        if body.scope == "group":
            if not resolved_group_id:
                raise HTTPException(
                    status_code=400, detail="No group context available or not a member of the specified group"
                )
            if group_role not in ("write", "manager"):
                raise HTTPException(
                    status_code=403,
                    detail="[ERROR_TYPE: auth] You need at least 'write' group role to deactivate group skills.",
                )

    # Authorization: verify user can write on this sub-agent
    await _check_sub_agent_write_permission(request, db, sub_agent_id, user.id)

    # Find and deactivate
    activation_service = _get_skill_activation_service(request)

    if body.registry_id:
        # Direct lookup by registry_id
        activation = await activation_service.find_activation_by_registry_id(
            db,
            registry_id=body.registry_id,
            sub_agent_id=sub_agent_id,
            scope=body.scope,
            user_id=user.id if body.scope == "personal" else None,
        )
        if not activation:
            raise HTTPException(
                status_code=404,
                detail=f"No activation found for registry '{body.registry_id}' in {body.scope} scope on this agent.",
            )
    else:
        activation = await activation_service.find_activation_by_skill_name(
            db,
            sub_agent_id=sub_agent_id,
            skill_name=body.skill_name,
            scope=body.scope,
            user_id=user.id if body.scope == "personal" else None,
            group_id=int(resolved_group_id) if resolved_group_id else None,
        )
        if not activation:
            raise HTTPException(
                status_code=404,
                detail=f"Skill '{body.skill_name}' not found in {body.scope} scope on this agent.",
            )

    try:
        deactivated = await activation_service.deactivate(
            db=db,
            activation_id=activation.id,
            agent_name=resolved_name,
            user_id=user.id,
            sub_agent_id=sub_agent_id if body.scope == "sub-agent" else None,
            actor=user if body.scope == "sub-agent" else None,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    if not deactivated:
        raise HTTPException(
            status_code=404,
            detail=f"Skill '{body.skill_name}' not found in {body.scope} scope on this agent.",
        )

    return McpSkillResponse(
        skill_name=body.skill_name,
        scope=body.scope,
        agent_name=agent_name,
        message=f"Skill '{body.skill_name}' deactivated from this agent ({body.scope} scope).",
    )


@router.post(
    "/mcp/skills/files",
    response_model=McpSkillResponse,
    tags=["MCP"],
    operation_id="console_write_skill_file",
)
async def mcp_write_skill_file(
    body: McpSkillWriteFile,
    request: Request,
    db: DbSession,
    user: User = Depends(require_auth_or_bearer_token),
) -> McpSkillResponse:
    """Write a file to a skill in the registry.

    Creates or updates a single file within an existing skill. Updates the registry
    entry and refreshes the calling agent's docstore snapshot.
    Cannot be used to write SKILL.md (use console_update_skill instead).

    - **personal** scope: immediate effect, no approval needed.
    - **group** scope: requires 'write' or 'manager' group role.
    """
    agent_name = _require_agent_name(body.agent_name)

    if body.scope not in ("personal", "group"):
        raise HTTPException(status_code=400, detail="scope must be 'personal' or 'group'")

    _validate_skill_name(body.skill_name)
    _validate_file_path(body.file_path)

    # Resolve sub_agent_id
    sub_agent_id, resolved_name = await _resolve_sub_agent_id(request, db, agent_name)

    # Resolve group context
    memberships = await _get_user_group_context(request, db, user)
    resolved_group_id, group_role = _resolve_group(memberships, body.group_id)

    if body.scope == "group":
        if not resolved_group_id:
            raise HTTPException(
                status_code=400,
                detail="No group context available or not a member of the specified group",
            )
        if group_role not in ("write", "manager"):
            raise HTTPException(
                status_code=403,
                detail="[ERROR_TYPE: auth] You need at least 'write' group role to write group skill files.",
            )

    # Find registry entry via activation or registry_id
    activation_service = _get_skill_activation_service(request)
    registry_service = get_skill_registry_service(request)

    if body.registry_id:
        entry = await registry_service.get_by_id(db, body.registry_id)
        if not entry:
            raise HTTPException(status_code=404, detail=f"Registry entry '{body.registry_id}' not found")
    else:
        activation = await activation_service.find_activation_by_skill_name(
            db,
            sub_agent_id=sub_agent_id,
            skill_name=body.skill_name,
            scope=body.scope,
            user_id=user.id if body.scope == "personal" else None,
            group_id=int(resolved_group_id) if resolved_group_id else None,
        )
        if not activation:
            raise HTTPException(
                status_code=404,
                detail=f"Skill '{body.skill_name}' not found in {body.scope} scope on this agent.",
            )
        entry = await registry_service.get_by_id(db, activation.registry_id)
        if not entry:
            raise HTTPException(status_code=404, detail="Registry entry for this activation no longer exists")

    # Authorization: verify user can write to this registry entry
    await _check_registry_write_access(request, db, entry, user.id, sub_agent_id)

    # Update registry
    try:
        result = await registry_service.update_skill(
            db=db,
            actor=user,
            skill_id=entry.id,
            edit_files=_with_file(body.file_path, body.content),
        )
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

    # Self-update: refresh this agent's activation / docstore snapshot
    await activation_service.self_update(
        db=db,
        registry_id=entry.id,
        sub_agent_id=sub_agent_id,
        agent_name=resolved_name,
        actor=user,
    )

    return McpSkillResponse(
        skill_name=body.skill_name,
        scope=body.scope,
        agent_name=agent_name,
        registry_id=entry.id,
        message=f"File '{body.file_path}' written to skill '{body.skill_name}' in registry."
        + _owner_version_note(result.owner_version),
    )


@router.post(
    "/mcp/skills/files/remove",
    response_model=McpSkillResponse,
    tags=["MCP"],
    operation_id="console_delete_skill_file",
)
async def mcp_delete_skill_file(
    body: McpSkillDeleteFile,
    request: Request,
    db: DbSession,
    user: User = Depends(require_auth_or_bearer_token),
) -> McpSkillResponse:
    """Delete a file from a skill in the registry.

    Removes a single file from an existing skill. Updates the registry entry
    and refreshes the calling agent's docstore snapshot.
    Cannot delete SKILL.md (use console_remove_skill to deactivate the skill instead).

    - **personal** scope: immediate effect.
    - **group** scope: requires 'write' or 'manager' group role.
    """
    agent_name = _require_agent_name(body.agent_name)

    if body.scope not in ("personal", "group"):
        raise HTTPException(status_code=400, detail="scope must be 'personal' or 'group'")

    _validate_skill_name(body.skill_name)
    _validate_file_path(body.file_path)

    # Resolve sub_agent_id
    sub_agent_id, resolved_name = await _resolve_sub_agent_id(request, db, agent_name)

    # Resolve group context
    memberships = await _get_user_group_context(request, db, user)
    resolved_group_id, group_role = _resolve_group(memberships, body.group_id)

    if body.scope == "group":
        if not resolved_group_id:
            raise HTTPException(
                status_code=400,
                detail="No group context available or not a member of the specified group",
            )
        if group_role not in ("write", "manager"):
            raise HTTPException(
                status_code=403,
                detail="[ERROR_TYPE: auth] You need at least 'write' group role to delete group skill files.",
            )

    # Find registry entry via activation or registry_id
    activation_service = _get_skill_activation_service(request)
    registry_service = get_skill_registry_service(request)

    if body.registry_id:
        entry = await registry_service.get_by_id(db, body.registry_id)
        if not entry:
            raise HTTPException(status_code=404, detail=f"Registry entry '{body.registry_id}' not found")
    else:
        activation = await activation_service.find_activation_by_skill_name(
            db,
            sub_agent_id=sub_agent_id,
            skill_name=body.skill_name,
            scope=body.scope,
            user_id=user.id if body.scope == "personal" else None,
            group_id=int(resolved_group_id) if resolved_group_id else None,
        )
        if not activation:
            raise HTTPException(
                status_code=404,
                detail=f"Skill '{body.skill_name}' not found in {body.scope} scope on this agent.",
            )
        entry = await registry_service.get_by_id(db, activation.registry_id)
        if not entry:
            raise HTTPException(status_code=404, detail="Registry entry for this activation no longer exists")

    # Authorization: verify user can write to this registry entry
    await _check_registry_write_access(request, db, entry, user.id, sub_agent_id)

    # Remove the file from the registry files list
    if not any(f.path == body.file_path for f in entry.files or []):
        raise HTTPException(
            status_code=404,
            detail=f"File '{body.file_path}' not found in skill '{body.skill_name}'",
        )

    # Update registry
    try:
        result = await registry_service.update_skill(
            db=db,
            actor=user,
            skill_id=entry.id,
            edit_files=_without_file(body.file_path),
        )
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

    # Self-update: refresh this agent's activation / docstore snapshot
    await activation_service.self_update(
        db=db,
        registry_id=entry.id,
        sub_agent_id=sub_agent_id,
        agent_name=resolved_name,
        actor=user,
    )

    return McpSkillResponse(
        skill_name=body.skill_name,
        scope=body.scope,
        agent_name=agent_name,
        registry_id=entry.id,
        message=f"File '{body.file_path}' removed from skill '{body.skill_name}' in registry."
        + _owner_version_note(result.owner_version),
    )
