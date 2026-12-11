"""Service for sub-agent CRUD operations using PostgreSQL."""

import hashlib
import json
import logging
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.service_account import ROLE_RANK, GrantRole, ResourceType
from ..request_context import admitted_by_grant, grants_count_for
from ..repositories.service_account_repository import (
    audited_resource_grants,
    granted_role_for_user,
    granted_roles_for_user,
)
from ..authorization import SYSTEM_ROLE_CAPABILITIES, check_action_allowed
from ..config import config
from ..models.notification import NotificationData, NotificationType
from ..models.listing import ActivationFilter, OwnershipFilter
from ..models.tool_entries import check_tool_entries
from ..models.sub_agent import (
    ActivationSource,
    SkillDefinition,
    SkillFile,
    SkillRef,
    SubAgent,
    SubAgentConfigVersion,
    SubAgentConfigVersionRaw,
    SubAgentCreate,
    SubAgentOwner,
    SubAgentStatus,
    SubAgentType,
    SubAgentUpdate,
    ThinkingLevel,
)
from ..models.user import User
from ..repositories.sub_agent_repository import ApprovalContext
from ..services.model_gateway_service import ModelGatewayError
from ..services.notification_service import NotificationService
from ..services.skill_registry_service import OwnerVersion
from ..utils.sql_search import like_clause, like_contains

if TYPE_CHECKING:
    from ..repositories.sub_agent_repository import SubAgentRepository
    from ..services.model_gateway_service import ModelGatewayService
    from ..services.skill_registry_service import SkillRegistryService


logger = logging.getLogger(__name__)


class PromptLimitError(ValueError):
    """The effective prompt (system prompt plus inlined skills, ADR-0012) is over the auto-approve limit."""


def _validate_automated_constraints(
    system_prompt: str | None, mcp_tools: list[str] | None, is_public: bool | None, inlined_length: int = 0
) -> None:
    """Validate that an automated sub-agent meets the required constraints.

    ``inlined_length`` is the total body length of the version's inlined skills
    (ADR-0012): they are part of the prompt the model runs with, so they count.

    Raises ValueError if any constraint is violated.
    """
    max_prompt = config.auto_approve.max_system_prompt_length
    max_tools = config.auto_approve.max_mcp_tools_count
    system_prompt_len = len(system_prompt or "")
    mcp_tools_count = len(mcp_tools or [])
    if system_prompt_len + inlined_length > max_prompt:
        if inlined_length:
            raise PromptLimitError(
                f"Automated sub-agent system_prompt plus inlined skills must be ≤ {max_prompt} characters "
                f"(got {system_prompt_len} + {inlined_length})."
            )
        raise PromptLimitError(
            f"Automated sub-agent system_prompt must be ≤ {max_prompt} characters (got {system_prompt_len})."
        )
    if mcp_tools_count > max_tools:
        raise ValueError(f"Automated sub-agent may reference at most {max_tools} MCP tools (got {mcp_tools_count}).")
    if is_public:
        raise ValueError("Automated sub-agents must be private (is_public=False).")


def _auto_approve_blockers(
    sub_agent_type: SubAgentType,
    system_prompt: str | None,
    mcp_tools: list[str] | None,
    is_public: bool | None,
    inlined_length: int = 0,
) -> list[str]:
    """Why a version is NOT approved automatically, measured; empty when it is.

    The prompt limit applies to the effective prompt: ``system_prompt`` plus the
    inlined skills' bodies (ADR-0012). The reasons are returned to the caller, so the
    assistant states the real one instead of guessing (it once blamed "more than 3 MCP
    tools" on an agent that had 2).
    """
    if sub_agent_type not in {SubAgentType.AUTOMATED, SubAgentType.LOCAL}:
        return [f"{sub_agent_type.value} sub-agents are never approved automatically"]
    blockers: list[str] = []
    prompt_length = len(system_prompt or "") + inlined_length
    if prompt_length > config.auto_approve.max_system_prompt_length:
        blockers.append(
            f"system prompt plus inlined skills is {prompt_length} characters "
            f"(limit {config.auto_approve.max_system_prompt_length})"
        )
    if len(mcp_tools or []) > config.auto_approve.max_mcp_tools_count:
        blockers.append(f"{len(mcp_tools or [])} MCP tools (limit {config.auto_approve.max_mcp_tools_count})")
    if is_public:
        blockers.append("public sub-agents always need approval")
    return blockers


def _meets_auto_approve_constraints(
    sub_agent_type: SubAgentType,
    system_prompt: str | None,
    mcp_tools: list[str] | None,
    is_public: bool | None,
    inlined_length: int = 0,
) -> bool:
    """Whether a sub-agent meets the constraints for auto-approval (see ``_auto_approve_blockers``)."""
    return not _auto_approve_blockers(sub_agent_type, system_prompt, mcp_tools, is_public, inlined_length)


def _left_pending(sub_agent: "SubAgent | None") -> bool:
    """After update_sub_agent: True when the version it just wrote waits for approval."""
    return sub_agent is not None and sub_agent.current_version != sub_agent.default_version


def _skill_file_from_row(f: dict[str, Any]) -> SkillFile:
    """A file as a registry row stores it. A row without ``content`` reads as empty; ``encoding``
    marks a binary file's base64 text."""
    return SkillFile.model_validate({"content": "", **f})


def _strip_skill_frontmatter(content: str) -> str:
    """Strip YAML frontmatter from SKILL.md, returning only the body."""
    trimmed = content.strip()
    if not trimmed.startswith("---"):
        return trimmed
    end_idx = trimmed.find("---", 3)
    if end_idx == -1:
        return trimmed
    return trimmed[end_idx + 3 :].lstrip("\n")


def _normalize_thinking_config(
    model: str | None,
    model_tier: str | None,
    enable_thinking: bool | None,
    thinking_level: ThinkingLevel | None,
    supported_models: set[str] | None,
) -> tuple[bool | None, ThinkingLevel | None]:
    """Normalize Extended Thinking configuration against live model support.

    Returns (enable_thinking, thinking_level) with automatic nullification:
    - If neither a model nor a tier is set (agent inherits the orchestrator's model): both None
    - If a concrete model is set and known NOT to support thinking: both None
    - If enable_thinking is False: thinking_level set to None
    - Otherwise: preserve the provided values

    Args:
        model: The concrete model alias (e.g., 'claude-sonnet-4.6'), or None when the agent
            inherits the orchestrator's model or is bound to a tier.
        model_tier: The capability tier ('low'/'standard'/'premium') the agent binds to, or
            None. Mutually exclusive with model. A tier resolves to a concrete model at
            runtime, so its thinking capability can't be checked here — the user's choice is
            preserved rather than dropped.
        enable_thinking: Whether Extended Thinking is enabled.
        thinking_level: The thinking level ('minimal', 'low', 'medium', 'high', ...).
        supported_models: Aliases the gateway reports as thinking-capable — the source of
            truth (see ModelGatewayService.thinking_capable_aliases). Pass None when the
            capability set couldn't be determined (e.g. gateway unreachable): the caller's
            choice is then preserved rather than silently dropped.

    Returns:
        Tuple of (normalized_enable_thinking, normalized_thinking_level)
    """
    # Only a truly model-less agent (no concrete model AND no tier) inherits the
    # orchestrator's model, so the orchestrator owns thinking — drop it. A tier-bound
    # agent resolves to a concrete model at runtime; preserve the user's choice.
    if model is None and model_tier is None:
        return (None, None)
    # Drop thinking only when we have a concrete alias that we positively know doesn't
    # support it. When supported_models is None the capability is unknown, and a tier has
    # no concrete alias to check here — in both cases preserve the user's choice instead of
    # silently nullifying it (the gateway is the source of truth).
    if model is not None and supported_models is not None and model not in supported_models:
        return (None, None)

    # If thinking is explicitly disabled, set level to None
    if enable_thinking is False:
        return (False, None)

    # Preserve the provided values
    return (enable_thinking, thinking_level)


class SubAgentService:
    """Service for managing sub-agents in PostgreSQL.

    The data model is normalized:
    - sub_agents table: metadata only (id, name, owner, type, current_version, default_version)
    - sub_agent_config_versions table: all configuration data (description, model, config, status)

    When fetching sub-agents, we join with the appropriate version:
    - For list views: join with current_version to show latest state
    - For orchestrator: join with default_version to get approved config
    - For specific version: join with the requested version
    """

    def __init__(
        self,
        sub_agent_repository: "SubAgentRepository | None" = None,
        notification_service: NotificationService | None = None,
    ):
        """Initialize sub-agent service.

        Args:
            sub_agent_repository: Optional sub-agent repository instance.
                If None, must be set via set_repository() before use.
            notification_service: Optional notification service instance.
        """
        self._repo = sub_agent_repository
        self._notification_service = notification_service
        self._skill_registry_service: "SkillRegistryService | None" = None
        self._model_gateway_service: "ModelGatewayService | None" = None

    def set_repository(self, sub_agent_repository: "SubAgentRepository") -> None:
        """Set the sub-agent repository (dependency injection)."""
        self._repo = sub_agent_repository

    @property
    def repo(self) -> "SubAgentRepository":
        """Get the sub-agent repository, raising error if not set."""
        if self._repo is None:
            raise RuntimeError("SubAgentRepository not injected. Call set_repository() during initialization.")
        return self._repo

    def set_notification_service(self, notification_service: NotificationService) -> None:
        """Set the notification service (dependency injection)."""
        self._notification_service = notification_service

    def set_model_gateway_service(self, service: "ModelGatewayService") -> None:
        """Set the model gateway client (dependency injection)."""
        self._model_gateway_service = service

    async def _thinking_capable_models(self) -> set[str] | None:
        """Live set of thinking-capable model aliases, or None if it can't be determined.

        Returning None signals "unknown" so _normalize_thinking_config preserves the user's
        choice rather than dropping it — a transient gateway hiccup must not silently wipe a
        valid Extended Thinking config.
        """
        if self._model_gateway_service is None:
            return None
        try:
            return await self._model_gateway_service.thinking_capable_aliases()
        except ModelGatewayError as e:
            logger.warning("Could not fetch thinking-capable models from gateway: %s", e)
            return None

    def set_skill_registry_service(self, service: "SkillRegistryService") -> None:
        """Set the skill registry service (dependency injection)."""
        self._skill_registry_service = service

    @property
    def notification_service(self) -> NotificationService | None:
        """Get the notification service."""
        return self._notification_service

    async def get_accessible_sub_agents(
        self,
        db: AsyncSession,
        user_id: str,
        is_admin: bool = False,
        status_filter: SubAgentStatus | None = None,
        include_owned: bool = True,
        activated_only: bool = False,
        activation: ActivationFilter | None = None,
        ownership: OwnershipFilter | None = None,
        type_filter: SubAgentType | None = None,
        search: str | None = None,
        page: int = 1,
        limit: int | None = None,
    ) -> tuple[list[SubAgent], int]:
        """Get sub-agents accessible to the user.

        Returns sub-agents that are:
        - Owned by the user (if include_owned=True)
        - Public sub-agents (is_public=true)
        - Assigned to user's groups
        - Activated for the user by an embed binding (activated_by='embed', ADR-0006):
          the binding's azp authorised the user, there is no owner/public/group relation
        - All sub-agents if user is admin

        Always joins with current_version to show the latest state.
        Includes is_activated field showing if user has activated the sub-agent.
        If activated_only=True, only returns activated sub-agents.

        `limit=None` returns every accessible sub-agent — the orchestrator builds
        a user's whole registry from this — and the console asks for a page.
        Returns (sub_agents, total matching).
        """
        base_select = """
            SELECT sa.id, sa.name, sa.owner_user_id, sa.owner_status, sa.type,
                   sa.system_role,
                   sa.current_version, sa.default_version, sa.is_public, sa.deleted_at,
                   sa.created_at, sa.updated_at,
                   u.email as owner_email, u.first_name, u.last_name,
                   cv.id as cv_id, cv.version as cv_version,
                   cv.version_hash as cv_version_hash, cv.release_number as cv_release_number,
                   cv.description as cv_description,
                   cv.model as cv_model, cv.model_tier as cv_model_tier, cv.system_prompt as cv_system_prompt,
                   cv.enable_thinking as cv_enable_thinking,
                   cv.thinking_level as cv_thinking_level,
                   cv.agent_url as cv_agent_url,
                   cv.mcp_tools as cv_mcp_tools,
                   cv.foundry_hostname as cv_foundry_hostname,
                   cv.foundry_client_id as cv_foundry_client_id,
                   cv.foundry_client_secret_ref as cv_foundry_client_secret_ref,
                   s.ssm_parameter_name as cv_foundry_client_secret_ssmkey,  -- needed for the orchestrator
                   cv.foundry_ontology_rid as cv_foundry_ontology_rid,
                   cv.foundry_query_api_name as cv_foundry_query_api_name,
                   cv.foundry_scopes as cv_foundry_scopes,
                   cv.foundry_version as cv_foundry_version,
                   cv.pricing_config as cv_pricing_config,
                   cv.skills as cv_skills,
                   cv.sandbox_enabled as cv_sandbox_enabled,
                   cv.change_summary as cv_change_summary, cv.status as cv_status,
                   cv.submitted_by_user_id as cv_submitted_by_user_id,
                   cv.approved_by_user_id as cv_approved_by_user_id,
                   cv.approved_at as cv_approved_at, cv.rejection_reason as cv_rejection_reason,
                   cv.deleted_at as cv_deleted_at, cv.created_at as cv_created_at,
                   (usa.sub_agent_id IS NOT NULL) as is_activated,
                   usa.activated_by as activated_by,
                   usa.activated_by_groups as activated_by_groups
            FROM sub_agents sa
            JOIN users u ON sa.owner_user_id = u.id
            LEFT JOIN sub_agent_config_versions cv 
                ON sa.id = cv.sub_agent_id AND sa.default_version = cv.version
            LEFT JOIN secrets s ON cv.foundry_client_secret_ref = s.id
            LEFT JOIN user_sub_agent_activations usa 
                ON sa.id = usa.sub_agent_id AND usa.user_id = :user_id
        """

        # Two predicates, deliberately different:
        #
        #  * activated_only is the orchestrator's: a public system agent counts as
        #    activated for everyone, because it belongs in every user's registry.
        #  * `activation` is the console's facet, and matches the is_activated
        #    field the card's toggle renders. Reusing the orchestrator's predicate
        #    here listed seeded system agents under "Enabled" while their toggle
        #    read Disabled.
        activation_filter = ""
        if activated_only:
            activation_filter = (
                "AND (usa.sub_agent_id IS NOT NULL "
                "OR (sa.owner_user_id = 'system' AND sa.is_public = TRUE)) "
            )
        elif activation is ActivationFilter.ENABLED:
            activation_filter = "AND usa.sub_agent_id IS NOT NULL "
        elif activation is ActivationFilter.DISABLED:
            activation_filter = "AND usa.sub_agent_id IS NULL "

        params: dict[str, Any] = {"user_id": user_id}

        # Search and ownership are SQL filters, not post-filters: a page has to be
        # cut from the filtered set, and `total` has to count it.
        search_filter = ""
        if search:
            search_filter = "AND " + like_clause("sa.name", "cv.description") + " "
            params["search"] = like_contains(search)

        # Owned vs shared-with-me is decided in SQL, before the page is cut:
        # trimming rows afterwards silently short-changes a page and leaves
        # `total` counting the untrimmed set.
        type_clause = ""
        if type_filter is not None:
            type_clause = "AND sa.type = :type_filter "
            params["type_filter"] = getattr(type_filter, "value", type_filter)

        owned_filter = ""
        if ownership is OwnershipFilter.OWNED:
            owned_filter = "AND sa.owner_user_id = :user_id "
        elif ownership is OwnershipFilter.SHARED:
            owned_filter = "AND sa.owner_user_id <> :user_id "

        if is_admin and status_filter is None:
            # Admins see all sub-agents
            query_str = f"""
                {base_select}
                WHERE sa.deleted_at IS NULL {activation_filter}
                {owned_filter}
                {type_clause}
                {search_filter}
            """
        elif is_admin and status_filter:
            params["status"] = status_filter.value
            query_str = f"""
                {base_select}
                WHERE COALESCE(cv.status, 'draft') = :status AND sa.deleted_at IS NULL {activation_filter}
                {owned_filter}
                {type_clause}
                {search_filter}
            """
        else:
            # Non-admins see owned + public + group-assigned sub-agents
            params["include_owned"] = include_owned
            params["embed_source"] = ActivationSource.EMBED.value
            query_str = f"""
                SELECT DISTINCT sa.id, sa.name, sa.owner_user_id, sa.owner_status, sa.type,
                       sa.system_role,
                       sa.current_version, sa.default_version, sa.is_public, sa.deleted_at,
                       sa.created_at, sa.updated_at,
                       u.email as owner_email, u.first_name, u.last_name,
                       cv.id as cv_id, cv.version as cv_version,
                       cv.version_hash as cv_version_hash, cv.release_number as cv_release_number,
                       cv.description as cv_description,
                       cv.model as cv_model, cv.model_tier as cv_model_tier, cv.system_prompt as cv_system_prompt,
                       cv.enable_thinking as cv_enable_thinking,
                       cv.thinking_level as cv_thinking_level,
                       cv.agent_url as cv_agent_url,
                       cv.mcp_tools as cv_mcp_tools,
                       cv.foundry_hostname as cv_foundry_hostname,
                       cv.foundry_client_id as cv_foundry_client_id,
                       cv.foundry_client_secret_ref as cv_foundry_client_secret_ref,
                       s.ssm_parameter_name as cv_foundry_client_secret_ssmkey,  -- needed for the orchestrator
                       cv.foundry_ontology_rid as cv_foundry_ontology_rid,
                       cv.foundry_query_api_name as cv_foundry_query_api_name,
                       cv.foundry_scopes as cv_foundry_scopes,
                       cv.foundry_version as cv_foundry_version,
                       cv.pricing_config as cv_pricing_config,
                       cv.skills as cv_skills,
                       cv.sandbox_enabled as cv_sandbox_enabled,
                       cv.change_summary as cv_change_summary, cv.status as cv_status,
                       cv.submitted_by_user_id as cv_submitted_by_user_id,
                       cv.approved_by_user_id as cv_approved_by_user_id,
                       cv.approved_at as cv_approved_at, cv.rejection_reason as cv_rejection_reason,
                       cv.deleted_at as cv_deleted_at, cv.created_at as cv_created_at,
                       (usa.sub_agent_id IS NOT NULL) as is_activated,
                       usa.activated_by as activated_by,
                       usa.activated_by_groups as activated_by_groups
                FROM sub_agents sa
                JOIN users u ON sa.owner_user_id = u.id
                LEFT JOIN sub_agent_config_versions cv
                    ON sa.id = cv.sub_agent_id AND sa.default_version = cv.version
                LEFT JOIN secrets s ON cv.foundry_client_secret_ref = s.id
                LEFT JOIN sub_agent_permissions sap ON sa.id = sap.sub_agent_id
                LEFT JOIN user_group_members ugm ON sap.user_group_id = ugm.user_group_id
                LEFT JOIN user_sub_agent_activations usa
                    ON sa.id = usa.sub_agent_id AND usa.user_id = :user_id
                WHERE sa.deleted_at IS NULL AND (
                    (:include_owned AND sa.owner_user_id = :user_id)
                    OR sa.is_public = TRUE
                    OR ugm.user_id = :user_id
                    -- An embed activation (ADR-0006) is itself the grant: the binding's azp
                    -- authorised the user; there is no owner/public/group relation to lean on.
                    OR usa.activated_by = :embed_source
                    -- An inline `automated` agent is part of the scheduled job definition
                    -- that names it and travels with it (ADR-0010): a subscriber runs it
                    -- under their own identity, so they must be able to read its config.
                    -- Only automated agents — sharing a job never grants a regular agent.
                    OR (sa.type = 'automated' AND EXISTS (
                        SELECT 1
                        FROM scheduled_job_subscriptions sjs
                        JOIN scheduled_job_definitions sjd ON sjd.id = sjs.definition_id
                        WHERE sjd.sub_agent_id = sa.id
                          AND sjs.user_id = :user_id
                          AND sjs.deleted_at IS NULL
                          AND sjd.deleted_at IS NULL
                    ))
                ) {activation_filter}
                {owned_filter}
                {type_clause}
                {search_filter}
            """
            if status_filter:
                params["status"] = status_filter.value
                # default_version is only set on approval, so cv is NULL for a
                # never-approved agent. The client-side filter this replaced read
                # `config_version?.status ?? 'draft'`; without the COALESCE the
                # Draft and Pending facets match nothing at all.
                query_str += "AND COALESCE(cv.status, 'draft') = :status "

        pagination = ""
        if limit is not None:
            pagination = "LIMIT :limit OFFSET :offset"
            params["limit"] = limit
            params["offset"] = (page - 1) * limit

        result = await db.execute(
            text(f"{query_str} ORDER BY sa.updated_at DESC, sa.id DESC {pagination}"), params
        )
        rows = result.mappings().all()
        sub_agents = [self._row_to_sub_agent_with_version(row) for row in rows]

        # Compute effective_permission for each sub-agent
        await self._populate_effective_permissions(db, sub_agents, user_id)

        if limit is None:
            return sub_agents, len(sub_agents)

        count_params = {k: v for k, v in params.items() if k not in ("limit", "offset")}
        count_result = await db.execute(
            text(f"SELECT COUNT(*) FROM ({query_str}) AS matches"), count_params
        )
        return sub_agents, count_result.scalar() or 0

    async def get_accessible_sub_agents_for_voice_call(
        self,
        db: AsyncSession,
        user_id: str,
        include_owned: bool = True,
    ) -> list[SubAgent]:
        """Get sub-agents accessible to a user for the voice call menu.

        Access rule: not deleted AND (owned | public | group-assigned | has activation record).
        Joins default_version only — unapproved agents (no default_version) yield no config data.
        Selects only what the voice menu needs (system_prompt and mcp_tools drive the call's
        prompt and MCP/risk-check setup); skips foundry_*, skills, pricing_config, thinking, etc.
        Does not branch on admin status or populate effective_permission.
        """
        query = text("""
            SELECT DISTINCT
                sa.id, sa.name, sa.owner_user_id, sa.owner_status, sa.type,
                sa.system_role, sa.current_version, sa.default_version,
                sa.is_public, sa.deleted_at, sa.created_at, sa.updated_at,
                u.email AS owner_email, u.first_name, u.last_name,
                cv.id AS cv_id, cv.version AS cv_version,
                cv.description AS cv_description,
                cv.model AS cv_model, cv.model_tier AS cv_model_tier,
                cv.system_prompt AS cv_system_prompt, cv.mcp_tools AS cv_mcp_tools,
                cv.status AS cv_status, cv.created_at AS cv_created_at,
                (usa.sub_agent_id IS NOT NULL) AS is_activated,
                usa.activated_by AS activated_by,
                usa.activated_by_groups AS activated_by_groups
            FROM sub_agents sa
            JOIN users u ON sa.owner_user_id = u.id
            LEFT JOIN sub_agent_config_versions cv
                ON sa.id = cv.sub_agent_id AND sa.default_version = cv.version
            LEFT JOIN sub_agent_permissions sap ON sa.id = sap.sub_agent_id
            LEFT JOIN user_group_members ugm ON sap.user_group_id = ugm.user_group_id
            LEFT JOIN user_sub_agent_activations usa
                ON sa.id = usa.sub_agent_id AND usa.user_id = :user_id
            WHERE sa.deleted_at IS NULL AND (
                (:include_owned AND sa.owner_user_id = :user_id)
                OR sa.is_public = TRUE
                OR ugm.user_id = :user_id
                OR usa.sub_agent_id IS NOT NULL
            )
            ORDER BY sa.updated_at DESC
        """)
        result = await db.execute(query, {"user_id": user_id, "include_owned": include_owned})
        rows = result.mappings().all()
        return [self._row_to_sub_agent_for_voice(row) for row in rows]

    def _row_to_sub_agent_for_voice(self, row: Any) -> SubAgent:
        """Convert a lean voice-call query row to a SubAgent."""
        owner = SubAgentOwner(
            id=row["owner_user_id"],
            name=f"{row['first_name']} {row['last_name']}",
            email=row["owner_email"],
        )
        config_version = None
        if row.get("cv_id") is not None:
            config_version = SubAgentConfigVersion(
                id=row["cv_id"],
                sub_agent_id=row["id"],
                version=row["cv_version"],
                description=row["cv_description"],
                model=row.get("cv_model"),
                model_tier=row.get("cv_model_tier"),
                system_prompt=row.get("cv_system_prompt"),
                mcp_tools=row.get("cv_mcp_tools", []),
                status=row["cv_status"],
                created_at=row["cv_created_at"],
            )
        return SubAgent(
            id=row["id"],
            name=row["name"],
            owner_user_id=row["owner_user_id"],
            owner=owner,
            owner_status=row.get("owner_status", "active"),
            type=row["type"],
            system_role=row.get("system_role"),
            current_version=row["current_version"],
            default_version=row.get("default_version"),
            config_version=config_version,
            is_public=row.get("is_public", False),
            is_activated=row.get("is_activated", False),
            activated_by=row.get("activated_by"),
            activated_by_groups=row.get("activated_by_groups", []),
            deleted_at=row.get("deleted_at"),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    async def get_pending_approvals(
        self,
        db: AsyncSession,
        search: str | None = None,
        page: int = 1,
        limit: int | None = None,
    ) -> tuple[list[SubAgent], int]:
        """Get all sub-agents with versions pending approval (admin only).

        Returns (sub_agents, total matching). `limit=None` returns the whole queue.
        """
        params: dict[str, Any] = {}
        search_filter = ""
        if search:
            search_filter = "AND " + like_clause("sa.name", "cv.description")
            params["search"] = like_contains(search)

        pagination = ""
        if limit is not None:
            pagination = "LIMIT :limit OFFSET :offset"
            params["limit"] = limit
            params["offset"] = (page - 1) * limit

        query = text(f"""
            SELECT sa.id, sa.name, sa.owner_user_id, sa.owner_status, sa.type,
                   sa.system_role,
                   sa.current_version, sa.default_version, sa.is_public, sa.deleted_at,
                   sa.created_at, sa.updated_at,
                   u.email as owner_email, u.first_name, u.last_name,
                   cv.id as cv_id, cv.version as cv_version,
                   cv.version_hash as cv_version_hash, cv.release_number as cv_release_number,
                   cv.description as cv_description,
                   cv.model as cv_model, cv.model_tier as cv_model_tier, cv.system_prompt as cv_system_prompt,
                   cv.enable_thinking as cv_enable_thinking,
                   cv.thinking_level as cv_thinking_level,
                   cv.agent_url as cv_agent_url,
                   cv.mcp_tools as cv_mcp_tools,
                   cv.foundry_hostname as cv_foundry_hostname,
                   cv.foundry_client_id as cv_foundry_client_id,
                   cv.foundry_client_secret_ref as cv_foundry_client_secret_ref,
                   cv.foundry_ontology_rid as cv_foundry_ontology_rid,
                   cv.foundry_query_api_name as cv_foundry_query_api_name,
                   cv.foundry_scopes as cv_foundry_scopes,
                   cv.foundry_version as cv_foundry_version,
                   cv.pricing_config as cv_pricing_config,
                   cv.skills as cv_skills,
                   cv.sandbox_enabled as cv_sandbox_enabled,
                   cv.change_summary as cv_change_summary, cv.status as cv_status,
                   cv.submitted_by_user_id as cv_submitted_by_user_id,
                   cv.approved_by_user_id as cv_approved_by_user_id,
                   cv.approved_at as cv_approved_at, cv.rejection_reason as cv_rejection_reason,
                   cv.deleted_at as cv_deleted_at, cv.created_at as cv_created_at
            FROM sub_agents sa
            JOIN users u ON sa.owner_user_id = u.id
            JOIN sub_agent_config_versions cv 
                ON sa.id = cv.sub_agent_id AND sa.current_version = cv.version
            WHERE cv.status = 'pending_approval' AND sa.deleted_at IS NULL
            {search_filter}
            ORDER BY cv.created_at ASC, sa.id ASC
            {pagination}
        """)
        result = await db.execute(query, params)
        rows = result.mappings().all()
        pending = [self._row_to_sub_agent_with_version(row) for row in rows]

        if limit is None:
            return pending, len(pending)

        count_params = {k: v for k, v in params.items() if k not in ("limit", "offset")}
        count_result = await db.execute(
            text(f"""
                SELECT COUNT(*)
                FROM sub_agents sa
                JOIN users u ON sa.owner_user_id = u.id
                JOIN sub_agent_config_versions cv
                    ON sa.id = cv.sub_agent_id AND sa.current_version = cv.version
                WHERE cv.status = 'pending_approval' AND sa.deleted_at IS NULL
                {search_filter}
            """),
            count_params,
        )
        return pending, count_result.scalar() or 0

    async def get_sub_agent_by_id(
        self,
        db: AsyncSession,
        sub_agent_id: int,
        version: int | Literal["default"] | None = None,
    ) -> SubAgent | None:
        """Get a sub-agent by ID.

        Args:
            db: Database session
            sub_agent_id: The sub-agent ID
            version: If a number, join with this specific version. ``"default"`` joins
                     with the approved default version, in the same statement, so the
                     number and the row cannot disagree. Otherwise join with
                     current_version.
        """
        if version == "default":
            version_clause = "cv.version = sa.default_version"
        else:
            version_clause = "cv.version = COALESCE(:version, sa.current_version)"
        query = text(f"""
            SELECT sa.id, sa.name, sa.owner_user_id, sa.owner_status, sa.type,
                   sa.system_role,
                   sa.current_version, sa.default_version, sa.is_public, sa.deleted_at,
                   sa.created_at, sa.updated_at,
                   u.email as owner_email, u.first_name, u.last_name,
                   cv.id as cv_id, cv.version as cv_version,
                   cv.version_hash as cv_version_hash, cv.release_number as cv_release_number,
                   cv.description as cv_description,
                   cv.model as cv_model, cv.model_tier as cv_model_tier, cv.system_prompt as cv_system_prompt,
                   cv.enable_thinking as cv_enable_thinking,
                   cv.thinking_level as cv_thinking_level,
                   cv.agent_url as cv_agent_url, cv.mcp_tools as cv_mcp_tools,
                   cv.foundry_hostname as cv_foundry_hostname,
                   cv.foundry_client_id as cv_foundry_client_id,
                   cv.foundry_client_secret_ref as cv_foundry_client_secret_ref,
                   cv.foundry_ontology_rid as cv_foundry_ontology_rid,
                   cv.foundry_query_api_name as cv_foundry_query_api_name,
                   cv.foundry_scopes as cv_foundry_scopes,
                   cv.foundry_version as cv_foundry_version,
                   cv.pricing_config as cv_pricing_config,
                   cv.skills as cv_skills,
                   cv.sandbox_enabled as cv_sandbox_enabled,
                   cv.change_summary as cv_change_summary, cv.status as cv_status,
                   cv.submitted_by_user_id as cv_submitted_by_user_id,
                   cv.approved_by_user_id as cv_approved_by_user_id,
                   cv.approved_at as cv_approved_at, cv.rejection_reason as cv_rejection_reason,
                   cv.deleted_at as cv_deleted_at, cv.created_at as cv_created_at
            FROM sub_agents sa
            JOIN users u ON sa.owner_user_id = u.id
            LEFT JOIN sub_agent_config_versions cv
                ON sa.id = cv.sub_agent_id
                AND {version_clause}
            WHERE sa.id = :id
        """)
        params: dict[str, Any] = {"id": sub_agent_id}
        if version != "default":
            params["version"] = version
        result = await db.execute(query, params)
        row = result.mappings().first()

        if not row:
            return None

        return self._row_to_sub_agent_with_version(row)

    async def get_sub_agent_by_config_version_id(
        self,
        db: AsyncSession,
        config_version_id: int,
    ) -> SubAgent | None:
        """Get a sub-agent by config version ID.

        Used by the orchestrator to fetch a specific version for testing.
        Returns the sub-agent with the specified version's data in config_version.
        """
        query = text("""
            SELECT sa.id, sa.name, sa.owner_user_id, sa.owner_status, sa.type,
                   sa.system_role,
                   sa.current_version, sa.default_version, sa.is_public, sa.deleted_at,
                   sa.created_at, sa.updated_at,
                   u.email as owner_email, u.first_name, u.last_name,
                   cv.id as cv_id, cv.version as cv_version,
                   cv.version_hash as cv_version_hash, cv.release_number as cv_release_number,
                   cv.description as cv_description,
                   cv.model as cv_model, cv.model_tier as cv_model_tier, cv.system_prompt as cv_system_prompt,
                   cv.enable_thinking as cv_enable_thinking,
                   cv.thinking_level as cv_thinking_level,
                   cv.agent_url as cv_agent_url, cv.mcp_tools as cv_mcp_tools,
                   cv.foundry_hostname as cv_foundry_hostname,
                   cv.foundry_client_id as cv_foundry_client_id,
                   cv.foundry_client_secret_ref as cv_foundry_client_secret_ref,
                   cv.foundry_ontology_rid as cv_foundry_ontology_rid,
                   cv.foundry_query_api_name as cv_foundry_query_api_name,
                   cv.foundry_scopes as cv_foundry_scopes,
                   cv.foundry_version as cv_foundry_version,
                   cv.pricing_config as cv_pricing_config,
                   cv.skills as cv_skills,
                   cv.sandbox_enabled as cv_sandbox_enabled,
                   cv.change_summary as cv_change_summary, cv.status as cv_status,
                   cv.submitted_by_user_id as cv_submitted_by_user_id,
                   cv.approved_by_user_id as cv_approved_by_user_id,
                   cv.approved_at as cv_approved_at, cv.rejection_reason as cv_rejection_reason,
                   cv.deleted_at as cv_deleted_at, cv.created_at as cv_created_at
            FROM sub_agent_config_versions cv
            JOIN sub_agents sa ON cv.sub_agent_id = sa.id
            JOIN users u ON sa.owner_user_id = u.id
            WHERE cv.id = :config_version_id
        """)
        result = await db.execute(query, {"config_version_id": config_version_id})
        row = result.mappings().first()

        if not row:
            return None

        return self._row_to_sub_agent_with_version(row)

    async def get_sub_agent_by_version_hash(
        self,
        db: AsyncSession,
        version_hash: str,
    ) -> SubAgent | None:
        """Get a sub-agent by config version hash.

        Used for playground mode to fetch a specific version by its hash.
        Returns the sub-agent with the specified version's data.
        """
        query = text("""
            SELECT sa.id, sa.name, sa.owner_user_id, sa.owner_status, sa.type,
                   sa.system_role,
                   sa.current_version, sa.default_version, sa.is_public, sa.deleted_at,
                   sa.created_at, sa.updated_at,
                   u.email as owner_email, u.first_name, u.last_name,
                   cv.id as cv_id, cv.version as cv_version,
                   cv.version_hash as cv_version_hash, cv.release_number as cv_release_number,
                   cv.description as cv_description,
                   cv.model as cv_model, cv.model_tier as cv_model_tier, cv.system_prompt as cv_system_prompt,
                   cv.enable_thinking as cv_enable_thinking,
                   cv.thinking_level as cv_thinking_level,
                   cv.agent_url as cv_agent_url, cv.mcp_tools as cv_mcp_tools,
                   cv.foundry_hostname as cv_foundry_hostname,
                   cv.foundry_client_id as cv_foundry_client_id,
                   s.ssm_parameter_name as cv_foundry_client_secret_ssmkey,  -- needed for the orchestrator
                   cv.foundry_ontology_rid as cv_foundry_ontology_rid,
                   cv.foundry_query_api_name as cv_foundry_query_api_name,
                   cv.foundry_scopes as cv_foundry_scopes,
                   cv.foundry_version as cv_foundry_version,
                   cv.pricing_config as cv_pricing_config,
                   cv.skills as cv_skills,
                   cv.sandbox_enabled as cv_sandbox_enabled,
                   cv.change_summary as cv_change_summary, cv.status as cv_status,
                   cv.submitted_by_user_id as cv_submitted_by_user_id,
                   cv.approved_by_user_id as cv_approved_by_user_id,
                   cv.approved_at as cv_approved_at, cv.rejection_reason as cv_rejection_reason,
                   cv.deleted_at as cv_deleted_at, cv.created_at as cv_created_at
            FROM sub_agent_config_versions cv
            JOIN sub_agents sa ON cv.sub_agent_id = sa.id
            JOIN users u ON sa.owner_user_id = u.id
            LEFT JOIN secrets s ON cv.foundry_client_secret_ref = s.id
            WHERE cv.version_hash = :version_hash AND cv.deleted_at IS NULL
        """)
        result = await db.execute(query, {"version_hash": version_hash})
        row = result.mappings().first()

        if not row:
            return None

        return self._row_to_sub_agent_with_version(row)

    async def get_config_versions(
        self,
        db: AsyncSession,
        sub_agent_id: int,
        include_deleted: bool = False,
        search: str | None = None,
        page: int = 1,
        limit: int | None = None,
    ) -> tuple[list[SubAgentConfigVersion], int]:
        """Get configuration versions for a sub-agent, newest first.

        Args:
            db: Database session
            sub_agent_id: The sub-agent ID
            include_deleted: If True, include soft-deleted versions
            search: Matches the change summary or the version hash
            page: 1-based page number, only used with `limit`
            limit: Page size; None returns the whole history

        Returns (versions, total matching).
        """
        params: dict[str, Any] = {"sub_agent_id": sub_agent_id}
        where = "cv.sub_agent_id = :sub_agent_id"
        if not include_deleted:
            where += " AND cv.deleted_at IS NULL"
        if search:
            where += " AND " + like_clause("cv.change_summary", "cv.version_hash")
            params["search"] = like_contains(search)

        pagination = ""
        if limit is not None:
            pagination = "LIMIT :limit OFFSET :offset"
            params["limit"] = limit
            params["offset"] = (page - 1) * limit

        query = text(f"""
            SELECT cv.id, cv.sub_agent_id, cv.version, cv.version_hash, cv.release_number,
                   cv.description, cv.model, cv.model_tier, cv.system_prompt, cv.agent_url, cv.mcp_tools,
                   cv.foundry_hostname, cv.foundry_client_id, cv.foundry_client_secret_ref,
                   s.ssm_parameter_name as foundry_client_secret_ssmkey,
                   cv.foundry_ontology_rid, cv.foundry_query_api_name, cv.foundry_scopes, cv.foundry_version,
                   cv.pricing_config, cv.enable_thinking, cv.thinking_level,
                   cv.skills, cv.sandbox_enabled,
                   cv.change_summary, cv.status,
                   cv.submitted_by_user_id,
                   cv.approved_by_user_id, cv.approved_at, cv.rejection_reason, cv.deleted_at, cv.created_at
            FROM sub_agent_config_versions cv
            LEFT JOIN secrets s ON cv.foundry_client_secret_ref = s.id
            WHERE {where}
            ORDER BY cv.version DESC, cv.id DESC
            {pagination}
        """)
        result = await db.execute(query, params)
        rows = result.mappings().all()
        raw_versions = [self._row_to_config_version(row) for row in rows]

        if limit is None:
            total = len(raw_versions)
        else:
            count_params = {k: v for k, v in params.items() if k not in ("limit", "offset")}
            count_result = await db.execute(
                text(f"SELECT COUNT(*) FROM sub_agent_config_versions cv WHERE {where}"), count_params
            )
            total = count_result.scalar() or 0

        # Resolve skills fully via SQL join on (registry_id, content_hash).
        # _row_to_config_version returns SubAgentConfigVersionRaw with typed SkillRefs;
        # the SQL join below produces complete SkillDefinition objects.
        version_ids = [v.id for v in raw_versions if v.id and v.skill_refs]
        resolved_by_version: dict[int, list[SkillDefinition]] = {}
        if version_ids:
            skills_result = await db.execute(
                text("""
                    SELECT
                        cv.id AS config_version_id,
                        elem_idx,
                        (elem->>'registry_id') AS registry_id,
                        (elem->>'content_hash') AS content_hash,
                        COALESCE((elem->>'inline')::boolean, false) AS inline,
                        sr.slug AS name,
                        sr.scope,
                        COALESCE(srv.description, sr.description, '') AS description,
                        srv.files
                    FROM sub_agent_config_versions cv,
                         jsonb_array_elements(cv.skills) WITH ORDINALITY AS t(elem, elem_idx)
                    LEFT JOIN skill_registry sr
                        ON sr.id = (elem->>'registry_id')::uuid
                    LEFT JOIN skill_registry_versions srv
                        ON srv.skill_id = (elem->>'registry_id')::uuid
                        AND srv.content_hash = elem->>'content_hash'
                    WHERE cv.id = ANY(:version_ids)
                    ORDER BY cv.id, elem_idx
                """),
                {"version_ids": version_ids},
            )

            # Group resolved skills by config_version_id
            for row in skills_result.mappings().all():
                cv_id = row["config_version_id"]
                files_json = row["files"] or []

                # Extract body from SKILL.md, collect other files
                body = ""
                skill_files: list[SkillFile] = []
                for f in files_json:
                    if f.get("path") == "SKILL.md":
                        body = _strip_skill_frontmatter(f.get("content", ""))
                    else:
                        skill_files.append(_skill_file_from_row(f))

                skill = SkillDefinition(
                    name=row["name"] or "",
                    description=row["description"] or "",
                    body=body,
                    files=skill_files,
                    registry_id=row["registry_id"],
                    content_hash=row["content_hash"],
                    scope=row["scope"] or "standalone",
                    inline=row["inline"],
                )
                resolved_by_version.setdefault(cv_id, []).append(skill)

        # Convert raw versions to fully resolved SubAgentConfigVersion objects
        return [v.to_resolved(resolved_by_version.get(v.id, [])) for v in raw_versions], total

    async def create_sub_agent(
        self,
        db: AsyncSession,
        data: SubAgentCreate,
        actor: User,
    ) -> SubAgent:
        """Create a new sub-agent with initial version."""
        now = datetime.now(timezone.utc)

        # Inlined skills count toward the auto-approve prompt limit (ADR-0012).
        inlined_length = await self._inlined_skills_length(db, None, data.skills)

        # For AUTOMATED agents, validate constraints and enforce private visibility
        if data.type == SubAgentType.AUTOMATED:
            _validate_automated_constraints(data.system_prompt, data.mcp_tools, data.is_public, inlined_length)

        # For Foundry agents, validate that all required fields are provided
        if data.type == SubAgentType.FOUNDRY:
            missing_fields = []
            if not data.foundry_hostname:
                missing_fields.append("foundry_hostname")
            if not data.foundry_client_id:
                missing_fields.append("foundry_client_id")
            if not data.foundry_client_secret_ref:
                missing_fields.append("foundry_client_secret_ref")
            if not data.foundry_ontology_rid:
                missing_fields.append("foundry_ontology_rid")
            if not data.foundry_query_api_name:
                missing_fields.append("foundry_query_api_name")
            if not data.foundry_scopes:
                missing_fields.append("foundry_scopes")

            if missing_fields:
                raise ValueError(
                    f"Missing required Foundry fields: {', '.join(missing_fields)}. "
                    "All Foundry configuration fields must be provided."
                )

        # Insert sub-agent with automatic audit
        sub_agent_id = await self.repo.create(
            db=db,
            actor=actor,
            fields={
                "name": data.name,
                "owner_user_id": actor.id,
                "type": data.type.value,
                "is_public": data.is_public,
                "current_version": 1,
                "created_at": now,
                "updated_at": now,
            },
            returning="id",
        )

        # Normalize Extended Thinking configuration against live model support
        normalized_enable_thinking, normalized_thinking_level = _normalize_thinking_config(
            data.model,
            data.model_tier.value if data.model_tier else None,
            data.enable_thinking,
            data.thinking_level,
            await self._thinking_capable_models(),
        )

        # Create initial version with all configuration data
        await self._create_config_version(
            db,
            actor,
            sub_agent_id,
            1,
            "Initial version",
            description=data.description,
            model=data.model,
            model_tier=data.model_tier.value if data.model_tier else None,
            system_prompt=data.system_prompt,
            agent_url=data.agent_url,
            mcp_tools=data.mcp_tools,
            foundry_hostname=data.foundry_hostname,
            foundry_client_id=data.foundry_client_id,
            foundry_client_secret_ref=data.foundry_client_secret_ref,
            foundry_ontology_rid=data.foundry_ontology_rid,
            foundry_query_api_name=data.foundry_query_api_name,
            foundry_scopes=[s.value for s in data.foundry_scopes] if data.foundry_scopes else None,
            foundry_version=data.foundry_version,
            pricing_config=data.pricing_config,
            enable_thinking=normalized_enable_thinking,
            thinking_level=normalized_thinking_level,
            skills=data.skills,
            sandbox_enabled=data.sandbox_enabled,
        )
        await db.commit()

        # Auto-approve logic:
        # - AUTOMATED agents: always auto-approved (constraints already validated above)
        # - All other types: auto-approve if constraints happen to be met
        #   (system_prompt <= max chars, <= max MCP tools, private)
        blockers = (
            []
            if data.type == SubAgentType.AUTOMATED
            else _auto_approve_blockers(data.type, data.system_prompt, data.mcp_tools, data.is_public, inlined_length)
        )
        should_auto_approve = not blockers
        if should_auto_approve:
            approval_ctx = ApprovalContext(
                sub_agent_id=sub_agent_id,
                version=1,
                action="approve",
                release_number=1,
            )
            await self.repo.approve_version(db, actor, approval_ctx)
            await db.commit()

        created = await self.get_sub_agent_by_id(db, sub_agent_id)
        if created and blockers:
            created.approval_blockers = blockers
        return created  # type: ignore

    async def update_sub_agent(
        self,
        db: AsyncSession,
        sub_agent_id: int,
        data: SubAgentUpdate,
        actor: User,
    ) -> SubAgent | None:
        """Update a sub-agent.

        Users with write access can update (owner or group members with write/manager role).

        - Name updates go to sub_agents table
        - Configuration changes (description, model, config) create a new version
        """
        # Serialize concurrent updates per agent: version numbers are assigned
        # MAX(version)+1 from the config read below, so both must happen under
        # the row lock (released on commit).
        await self.repo.lock_for_update(db, sub_agent_id)
        existing = await self.get_sub_agent_by_id(db, sub_agent_id)
        if not existing:
            return None
        # Why the new version (if any) stays a draft — handed back to the caller.
        blockers: list[str] = []

        # Check if user has write permission (owner or group write access)
        has_write_permission = await self.check_user_permission(db, sub_agent_id, actor.id, "write", sub_agent=existing)
        if not has_write_permission:
            raise PermissionError("You don't have permission to update this sub-agent")

        # Sandbox execution is only supported for local agents
        if data.sandbox_enabled and existing.type != SubAgentType.LOCAL:
            raise ValueError("sandbox_enabled is only supported for local agents")

        now = datetime.now(timezone.utc)

        # Update name and/or is_public on sub_agents table if provided
        updates = {}

        if data.name is not None:
            updates["name"] = data.name

        if data.is_public is not None:
            # Who may use the agent is the owner's call, like who may use an MCP server
            # (ADR-0019): a maintainer grant does not open it to everyone.
            if data.is_public != existing.is_public and not await self.check_user_permission(
                db, sub_agent_id, actor.id, "manage", sub_agent=existing
            ):
                raise PermissionError("Making an agent public or private needs the owner role on it")
            updates["is_public"] = data.is_public

        if updates:
            updates["updated_at"] = now
            await self.repo.update_sub_agent(
                db=db,
                actor=actor,
                sub_agent_id=sub_agent_id,
                fields=updates,
            )

        # Check if we need a new version (any config-related changes)
        needs_new_version = (
            data.system_prompt is not None
            or data.agent_url is not None
            or data.description is not None
            or data.model is not None
            or data.model_tier is not None
            or data.mcp_tools is not None
            or data.foundry_hostname is not None
            or data.foundry_client_id is not None
            or data.foundry_client_secret_ref is not None
            or data.foundry_ontology_rid is not None
            or data.foundry_query_api_name is not None
            or data.foundry_scopes is not None
            or data.pricing_config is not None
            or data.thinking_level is not None
            or data.enable_thinking is not None
            or data.skills is not None
            or data.sandbox_enabled is not None
        )

        if needs_new_version:
            # For Foundry agents, ensure secret reference is available
            if existing.type == SubAgentType.FOUNDRY:
                if data.foundry_client_secret_ref is not None:
                    # User is updating the secret reference, use the new one
                    foundry_client_secret_ref = data.foundry_client_secret_ref
                elif existing.config_version and existing.config_version.foundry_client_secret_ref is not None:
                    # Keep the existing secret reference
                    foundry_client_secret_ref = existing.config_version.foundry_client_secret_ref
                else:
                    # No secret reference available - this is an error
                    raise ValueError(
                        "foundry_client_secret_ref is required for Foundry agents. "
                        "Please provide a valid secret reference."
                    )
            else:
                foundry_client_secret_ref = None

            # Get the actual maximum version from database to avoid conflicts
            max_version_result = await db.execute(
                text("""
                    SELECT COALESCE(MAX(version), 0) FROM sub_agent_config_versions
                    WHERE sub_agent_id = :sub_agent_id
                """),
                {"sub_agent_id": sub_agent_id},
            )
            new_version = max_version_result.scalar_one() + 1

            # Get current version values to use as defaults
            current_config = existing.config_version

            # Skills and sandbox_enabled apply to all agent types
            version_skills = (
                data.skills if data.skills is not None else (current_config.skills if current_config else [])
            )
            version_sandbox_enabled = (
                data.sandbox_enabled
                if data.sandbox_enabled is not None
                else (current_config.sandbox_enabled if current_config else False)
            )

            # For local/automated agents, only use system_prompt. For remote agents, only use agent_url. For Foundry agents, use foundry_* fields.
            # This ensures we don't violate the CHECK constraint.
            if existing.type in (SubAgentType.LOCAL, SubAgentType.AUTOMATED):
                version_system_prompt = (
                    data.system_prompt
                    if data.system_prompt is not None
                    else (current_config.system_prompt if current_config else None)
                )
                # model and model_tier are mutually exclusive: setting one clears the other,
                # otherwise the merge keeps whichever the current version had.
                if data.model is not None:
                    version_model = data.model
                    version_model_tier = None
                elif data.model_tier is not None:
                    version_model = None
                    version_model_tier = data.model_tier.value
                else:
                    version_model = current_config.model if current_config else None
                    version_model_tier = current_config.model_tier.value if (current_config and current_config.model_tier) else None
                # Keys or console names; an entry the current version already has is
                # kept as it is (see models/tool_entries.py).
                check_tool_entries(
                    data.mcp_tools,
                    field="mcp_tools",
                    already_stored=current_config.mcp_tools if current_config else None,
                )
                version_mcp_tools = (
                    data.mcp_tools
                    if data.mcp_tools is not None
                    else (current_config.mcp_tools if current_config else [])
                )
                version_thinking_level = (
                    data.thinking_level
                    if data.thinking_level is not None
                    else (current_config.thinking_level if current_config else None)
                )
                version_enable_thinking = (
                    data.enable_thinking
                    if data.enable_thinking is not None
                    else (current_config.enable_thinking if current_config else None)
                )
                version_agent_url = None
                version_foundry_hostname = None
                version_foundry_client_id = None
                version_foundry_client_secret_ref = None
                version_foundry_ontology_rid = None
                version_foundry_query_api_name = None
                version_foundry_scopes = None
                version_foundry_version = None
                version_pricing_config = None
            elif existing.type == SubAgentType.REMOTE:
                version_agent_url = (
                    data.agent_url
                    if data.agent_url is not None
                    else (current_config.agent_url if current_config else None)
                )

                version_system_prompt = None
                version_model = None
                version_model_tier = None
                version_thinking_level = None
                version_enable_thinking = None
                version_mcp_tools = None

                version_foundry_hostname = None
                version_foundry_client_id = None
                version_foundry_client_secret_ref = None
                version_foundry_ontology_rid = None
                version_foundry_query_api_name = None
                version_foundry_scopes = None
                version_foundry_version = None

                version_pricing_config = (
                    data.pricing_config
                    if data.pricing_config is not None
                    else (current_config.pricing_config if current_config else None)
                )

            else:  # foundry
                version_agent_url = None

                version_system_prompt = None
                version_model = None
                version_model_tier = None
                version_thinking_level = None
                version_enable_thinking = None
                version_mcp_tools = None

                # For Foundry agents, gather all required fields with fallback to current config
                version_foundry_hostname = (
                    data.foundry_hostname
                    if data.foundry_hostname is not None
                    else (current_config.foundry_hostname if current_config else None)
                )
                version_foundry_client_id = (
                    data.foundry_client_id
                    if data.foundry_client_id is not None
                    else (current_config.foundry_client_id if current_config else None)
                )
                # foundry_client_secret_ref was already set above with proper validation
                version_foundry_client_secret_ref = foundry_client_secret_ref

                version_foundry_ontology_rid = (
                    data.foundry_ontology_rid
                    if data.foundry_ontology_rid is not None
                    else (current_config.foundry_ontology_rid if current_config else None)
                )
                version_foundry_query_api_name = (
                    data.foundry_query_api_name
                    if data.foundry_query_api_name is not None
                    else (current_config.foundry_query_api_name if current_config else None)
                )
                version_foundry_scopes = (
                    [s.value for s in data.foundry_scopes]
                    if data.foundry_scopes is not None
                    else (current_config.foundry_scopes if current_config else None)
                )
                version_foundry_version = (
                    data.foundry_version
                    if data.foundry_version is not None
                    else (current_config.foundry_version if current_config else None)
                )

                version_pricing_config = (
                    data.pricing_config
                    if data.pricing_config is not None
                    else (current_config.pricing_config if current_config else None)
                )

                # Validate all required Foundry fields are present (per DB constraint)
                missing_fields = []
                if version_foundry_hostname is None:
                    missing_fields.append("foundry_hostname")
                if version_foundry_client_id is None:
                    missing_fields.append("foundry_client_id")
                if version_foundry_client_secret_ref is None:
                    missing_fields.append("foundry_client_secret_ref")
                if version_foundry_ontology_rid is None:
                    missing_fields.append("foundry_ontology_rid")
                if version_foundry_query_api_name is None:
                    missing_fields.append("foundry_query_api_name")
                if version_foundry_scopes is None:
                    missing_fields.append("foundry_scopes")

                if missing_fields:
                    raise ValueError(
                        f"Missing required Foundry fields: {', '.join(missing_fields)}. "
                        "All Foundry configuration fields must be provided."
                    )

            # Inlined skills count toward the auto-approve prompt limit (ADR-0012).
            inlined_length = await self._inlined_skills_length(db, sub_agent_id, version_skills)

            # For AUTOMATED agents, validate constraints
            if existing.type == SubAgentType.AUTOMATED:
                is_public = data.is_public if data.is_public is not None else existing.is_public
                _validate_automated_constraints(version_system_prompt, version_mcp_tools, is_public, inlined_length)

            version_description = (
                data.description
                if data.description is not None
                else (current_config.description if current_config else "")
            )

            # Normalize Extended Thinking configuration against live model support
            version_enable_thinking, version_thinking_level = _normalize_thinking_config(
                version_model,
                version_model_tier,
                version_enable_thinking,
                version_thinking_level,
                await self._thinking_capable_models(),
            )

            # Create new version
            await self._create_config_version(
                db,
                actor,
                sub_agent_id,
                new_version,
                data.change_summary or f"Updated to version {new_version}",
                description=version_description,
                model=version_model,
                model_tier=version_model_tier,
                system_prompt=version_system_prompt,
                agent_url=version_agent_url,
                mcp_tools=version_mcp_tools,
                foundry_hostname=version_foundry_hostname,
                foundry_client_id=version_foundry_client_id,
                foundry_client_secret_ref=version_foundry_client_secret_ref,
                foundry_ontology_rid=version_foundry_ontology_rid,
                foundry_query_api_name=version_foundry_query_api_name,
                foundry_scopes=version_foundry_scopes,
                foundry_version=version_foundry_version,
                pricing_config=version_pricing_config,
                enable_thinking=version_enable_thinking,
                thinking_level=version_thinking_level,
                skills=version_skills,
                sandbox_enabled=version_sandbox_enabled,
            )

            # Update current_version pointer
            await self.repo.update_current_version(
                db=db,
                actor=actor,
                sub_agent_id=sub_agent_id,
                version=new_version,
            )

            # Auto-approve AUTOMATED agents or LOCAL agents that meet the constraints (auto-approve config)
            blockers = (
                []
                if existing.type == SubAgentType.AUTOMATED
                else _auto_approve_blockers(
                    existing.type,
                    version_system_prompt,
                    version_mcp_tools,
                    data.is_public if data.is_public is not None else existing.is_public,
                    inlined_length,
                )
            )
            if not blockers:
                # Get the release number for this version
                result = await db.execute(
                    text("""
                        SELECT COALESCE(MAX(release_number), 0) + 1
                        FROM sub_agent_config_versions
                        WHERE sub_agent_id = :sub_agent_id AND status = 'approved'
                    """),
                    {"sub_agent_id": sub_agent_id},
                )
                next_release_number = result.scalar_one()

                approval_ctx = ApprovalContext(
                    sub_agent_id=sub_agent_id,
                    version=new_version,
                    action="approve",
                    release_number=next_release_number,
                )
                await self.repo.approve_version(db, actor, approval_ctx)

        await db.commit()
        updated = await self.get_sub_agent_by_id(db, sub_agent_id)
        if updated and blockers:
            updated.approval_blockers = blockers
        return updated

    async def delete_sub_agent(
        self,
        db: AsyncSession,
        sub_agent_id: int,
        actor: User,
        *,
        is_admin: bool = False,
    ) -> bool:
        """Delete a sub-agent: its owner, a group that may write it, an ``owner`` grant, or an
        administrator in admin mode (``is_admin``; nobody else could delete a departed user's
        agent). False when it does not exist."""
        existing = await self.get_sub_agent_by_id(db, sub_agent_id)
        if not existing or existing.deleted_at is not None:
            return False
        if not is_admin and not await self.check_user_permission(
            db, sub_agent_id, actor.id, required_permission="manage", sub_agent=existing
        ):
            raise PermissionError("You don't have permission to delete this sub-agent")

        # Soft delete with automatic audit
        await self.repo.delete(db=db, actor=actor, entity_id=sub_agent_id, soft=True)
        # Its resource grants end with it (ADR-0019): a grant left on a deleted agent would keep
        # it, its versions and its private skills readable to the holder.
        await audited_resource_grants().delete_for_resource(db, actor, ResourceType.SUB_AGENT, str(sub_agent_id))
        await db.commit()
        return True

    async def delete_version(
        self,
        db: AsyncSession,
        sub_agent_id: int,
        version: int,
        actor: User,
        is_admin: bool = False,
    ) -> bool:
        """Soft-delete a specific version.

        Only draft, pending_approval, or rejected versions can be deleted.
        Approved versions cannot be deleted to preserve history.

        Args:
            db: Database session
            sub_agent_id: The sub-agent ID
            version: The version number to delete
            actor: The user requesting deletion

        Returns:
            True if deleted, False if version not found

        Raises:
            PermissionError: If user lacks write access (and is not an admin)
            ValueError: If version is approved (cannot delete approved versions)
        """
        existing = await self.get_sub_agent_by_id(db, sub_agent_id, version=version)
        if not existing:
            return False

        # Owner, admin, or group members with write access can delete versions
        if not is_admin:
            can_delete = await self.check_user_permission(
                db, sub_agent_id, actor.id, required_permission="write", sub_agent=existing
            )
            if not can_delete:
                raise PermissionError("You don't have permission to delete this version")

        if not existing.config_version:
            return False

        if existing.config_version.status == SubAgentStatus.APPROVED:
            raise ValueError("Cannot delete approved versions - they are part of the release history")

        # Check if this is the current version - need to handle this case
        if existing.current_version == version:
            # Find the previous non-deleted version to set as current
            prev_result = await db.execute(
                text("""
                    SELECT MAX(version) FROM sub_agent_config_versions
                    WHERE sub_agent_id = :sub_agent_id 
                    AND version < :version 
                    AND deleted_at IS NULL
                """),
                {"sub_agent_id": sub_agent_id, "version": version},
            )
            prev_version = prev_result.scalar()

            if prev_version is None:
                raise ValueError("Cannot delete the only version - delete the entire sub-agent instead")

        # Soft delete the version using repository
        await self.repo.delete_version(
            db=db,
            actor=actor,
            sub_agent_id=sub_agent_id,
            version=version,
        )

        # If this was the current version, update to previous version
        if existing.current_version == version:
            await self.repo.update_current_version_to_previous(
                db=db,
                actor=actor,
                sub_agent_id=sub_agent_id,
            )
        else:
            await self.repo.update_sub_agent_timestamp(
                db=db,
                actor=actor,
                sub_agent_id=sub_agent_id,
            )

        await db.commit()
        return True

    async def submit_for_approval(
        self,
        db: AsyncSession,
        sub_agent_id: int,
        change_summary: str,
        actor: User,
    ) -> SubAgent | None:
        """Submit the current version for approval.

        Args:
            db: Database session
            sub_agent_id: The sub-agent ID
            change_summary: Required description of changes in this version
            actor: The user submitting for approval
        """
        existing = await self.get_sub_agent_by_id(db, sub_agent_id)
        if not existing:
            return None

        # Automated sub-agents are auto-approved on creation; manual submission is not allowed
        if existing.type == SubAgentType.AUTOMATED:
            raise ValueError("Automated sub-agents cannot be submitted for approval manually.")

        # Check if user has write permission (owner or group write access)
        has_write_permission = await self.check_user_permission(db, sub_agent_id, actor.id, "write", sub_agent=existing)
        if not has_write_permission:
            raise PermissionError("You don't have permission to submit this sub-agent for approval")

        if not existing.config_version:
            raise ValueError("No version to submit")

        current_status = existing.config_version.status
        if current_status not in (SubAgentStatus.DRAFT, SubAgentStatus.REJECTED):
            raise ValueError("Only draft or rejected versions can be submitted for approval")

        # Update the current version status and change_summary
        await self.repo.submit_version_for_approval(
            db=db,
            actor=actor,
            sub_agent_id=sub_agent_id,
            version=existing.current_version,
            change_summary=change_summary,
        )

        # Update sub_agents.updated_at
        await self.repo.update_sub_agent_timestamp(
            db=db,
            actor=actor,
            sub_agent_id=sub_agent_id,
        )

        await db.commit()

        # Notify eligible approvers (exclude the submitter)
        if self.notification_service:
            try:
                approver_ids = await self._get_eligible_approvers_for_sub_agent(
                    db, sub_agent_id, exclude_user_id=actor.id
                )
                if approver_ids:
                    agent_name = existing.name
                    notifications = [
                        NotificationData(
                            user_id=approver_id,
                            notification_type=NotificationType.APPROVAL_REQUESTED,
                            title=f"Approval requested: '{agent_name}'",
                            message=f"Version {existing.current_version} of agent '{agent_name}' has been submitted for approval.",
                            metadata={
                                "sub_agent_id": sub_agent_id,
                                "version": existing.current_version,
                                "submitted_by": actor.id,
                            },
                        )
                        for approver_id in approver_ids
                    ]
                    await self.notification_service.bulk_create_notifications(db, notifications)
            except Exception as e:
                logger.error(f"Failed to create approval request notifications: {e}")

        return await self.get_sub_agent_by_id(db, sub_agent_id)

    async def approve_sub_agent(
        self,
        db: AsyncSession,
        sub_agent_id: int,
        actor: User,
        approve: bool,
        rejection_reason: str | None = None,
    ) -> SubAgent | None:
        """Approve or reject a sub-agent's current version.

        Security: This method validates that the user has approval capabilities
        per SYSTEM_ROLE_CAPABILITIES at the service level, providing defense-in-depth
        beyond router-level checks.
        """
        # Defense in depth: Verify approval capabilities at service level
        admin_check = await db.execute(
            text("SELECT is_administrator, sub, role FROM users WHERE id = :user_id"), {"user_id": actor.id}
        )
        admin_row = admin_check.first()

        if not admin_row:
            logger.error(f"SECURITY: approve_sub_agent called with non-existent user {actor.id}")
            raise PermissionError("User not found")

        is_administrator = admin_row[0]
        user_role = admin_row[2]

        # Check if user has approval capabilities per SYSTEM_ROLE_CAPABILITIES
        # System admins have all capabilities
        # Role-based: check if 'approve' or 'approve.admin' is in their role's sub_agents capabilities

        can_approve = is_administrator
        has_approve_admin = False
        if not can_approve and user_role in SYSTEM_ROLE_CAPABILITIES:
            sub_agents_capabilities = SYSTEM_ROLE_CAPABILITIES.get(user_role, {}).get("sub_agents", set())
            has_approve_admin = "approve.admin" in sub_agents_capabilities
            can_approve = "approve" in sub_agents_capabilities or has_approve_admin

        if not can_approve:
            logger.error(
                f"SECURITY: approve_sub_agent called with user {actor.id} without approval capabilities (is_admin={is_administrator}, role={user_role})"
            )
            raise PermissionError(
                "Approval requires 'approve' or 'approve.admin' capability per SYSTEM_ROLE_CAPABILITIES"
            )

        # Defense in depth: For non-admin 'approve' action, verify user has group-based access to the resource
        # 'approve.admin' bypasses intersection check, but plain 'approve' requires group access
        existing = await self.get_sub_agent_by_id(db, sub_agent_id)
        if not is_administrator and not has_approve_admin:
            has_access = await self.check_user_permission(
                db, sub_agent_id, actor.id, "read", sub_agent=existing, include_grants=False
            )
            if not has_access:
                logger.error(
                    f"SECURITY: approve_sub_agent called by user {actor.id} without group access to sub_agent {sub_agent_id}"
                )
                raise PermissionError("Approval with 'approve' capability requires group-based access to the sub-agent")

        if not existing:
            return None

        if not existing.config_version:
            raise ValueError("No version to approve")

        if existing.config_version.status != SubAgentStatus.PENDING_APPROVAL:
            raise ValueError("Only pending versions can be approved/rejected")

        result = await self.approve_version(
            db=db,
            sub_agent_id=sub_agent_id,
            version=existing.current_version,
            actor=actor,
            approve=approve,
            rejection_reason=rejection_reason,
        )

        # Audit logging is handled in approve_version
        return result

    async def approve_version(
        self,
        db: AsyncSession,
        sub_agent_id: int,
        version: int,
        approve: bool,
        actor: User,
        rejection_reason: str | None = None,
    ) -> SubAgent | None:
        """Approve or reject a specific version.

        Security: This method validates that the user has approval capabilities
        per SYSTEM_ROLE_CAPABILITIES at the service level, providing defense-in-depth
        beyond router-level checks. All approval/rejection operations are logged in the audit system.
        """
        # Defense in depth: Verify approval capabilities at service level
        admin_check = await db.execute(
            text("SELECT is_administrator, role FROM users WHERE id = :user_id"), {"user_id": actor.id}
        )
        admin_row = admin_check.first()

        if not admin_row:
            logger.error(f"SECURITY: approve_version called with non-existent user {actor.id}")
            raise PermissionError("User not found")

        is_administrator = admin_row[0]
        user_role = admin_row[1]

        # Check if user has approval capabilities per SYSTEM_ROLE_CAPABILITIES
        # System admins have all capabilities
        # Role-based: check if 'approve' or 'approve.admin' is in their role's sub_agents capabilities
        can_approve = is_administrator
        has_approve_admin = False
        if not can_approve and user_role in SYSTEM_ROLE_CAPABILITIES:
            sub_agents_capabilities = SYSTEM_ROLE_CAPABILITIES.get(user_role, {}).get("sub_agents", set())
            has_approve_admin = "approve.admin" in sub_agents_capabilities
            can_approve = "approve" in sub_agents_capabilities or has_approve_admin

        if not can_approve:
            logger.error(
                f"SECURITY: approve_version called with user {actor.id} without approval capabilities (is_admin={is_administrator}, role={user_role})"
            )
            raise PermissionError(
                "Approval requires 'approve' or 'approve.admin' capability per SYSTEM_ROLE_CAPABILITIES"
            )
        existing = await self.get_sub_agent_by_id(db, sub_agent_id, version=version)

        # Defense in depth: For non-admin 'approve' action, verify user has group-based access to the resource
        # 'approve.admin' bypasses intersection check, but plain 'approve' requires group access
        if not is_administrator and not has_approve_admin:
            has_access = await self.check_user_permission(
                db, sub_agent_id, actor.id, "read", sub_agent=existing, include_grants=False
            )
            if not has_access:
                logger.error(
                    f"SECURITY: approve_version called by user {actor.id} without group access to sub_agent {sub_agent_id}"
                )
                raise PermissionError("Approval with 'approve' capability requires group-based access to the sub-agent")

        if not existing:
            return None

        if not existing.config_version:
            raise ValueError(f"Version {version} not found")

        if existing.config_version.status != SubAgentStatus.PENDING_APPROVAL:
            raise ValueError("Only pending versions can be approved/rejected")

        # === VALIDATION LAYER ===
        # Verify version exists and is in correct state
        status, owner_id = await self.repo.get_version_status(db, sub_agent_id, version)

        if status != SubAgentStatus.PENDING_APPROVAL.value:
            raise ValueError("Only pending versions can be approved/rejected")

        # === DATA LAYER ===
        # Build approval context
        context = ApprovalContext(
            sub_agent_id=sub_agent_id,
            version=version,
            action="approve" if approve else "reject",
            rejection_reason=rejection_reason,
        )

        if approve:
            # Get next release number
            context.release_number = await self.repo.get_next_release_number(db, sub_agent_id)
            # Execute approval (includes audit)
            await self.repo.approve_version(db, actor, context)

            # Notify owner and submitter about approval
            if self.notification_service:
                try:
                    agent_name = existing.name

                    # Get the person who submitted this version for approval
                    submitter_id = existing.config_version.submitted_by_user_id

                    # Collect unique user IDs to notify (exclude the approver)
                    notify_user_ids = set()
                    if owner_id and owner_id != actor.id:
                        notify_user_ids.add(owner_id)
                    if submitter_id and submitter_id != actor.id:
                        notify_user_ids.add(submitter_id)

                    if notify_user_ids:
                        notifications = [
                            NotificationData(
                                user_id=user_id,
                                notification_type=NotificationType.APPROVAL_COMPLETED,
                                title=f"Agent '{agent_name}' approved",
                                message=f"Version {version} of agent '{agent_name}' has been approved and is now available.",
                                metadata={
                                    "sub_agent_id": sub_agent_id,
                                    "version": version,
                                    "release_number": context.release_number,
                                },
                            )
                            for user_id in notify_user_ids
                        ]
                        await self.notification_service.bulk_create_notifications(db, notifications)
                except Exception as e:
                    logger.error(f"Failed to create approval notification: {e}")
        else:
            # Execute rejection (includes audit)
            await self.repo.reject_version(db, context, actor=actor)

            # Notify owner and submitter about rejection
            if self.notification_service:
                try:
                    agent_name = existing.name

                    # Get the person who submitted this version for approval
                    submitter_id = existing.config_version.submitted_by_user_id

                    # Collect unique user IDs to notify (exclude the approver)
                    notify_user_ids = set()
                    if owner_id and owner_id != actor.id:
                        notify_user_ids.add(owner_id)
                    if submitter_id and submitter_id != actor.id:
                        notify_user_ids.add(submitter_id)

                    if notify_user_ids:
                        notifications = [
                            NotificationData(
                                user_id=user_id,
                                notification_type=NotificationType.APPROVAL_REJECTED,
                                title=f"Agent '{agent_name}' rejected",
                                message=f"Version {version} of agent '{agent_name}' was rejected."
                                + (f" Reason: {rejection_reason}" if rejection_reason else ""),
                                metadata={
                                    "sub_agent_id": sub_agent_id,
                                    "version": version,
                                    "rejection_reason": rejection_reason,
                                },
                            )
                            for user_id in notify_user_ids
                        ]
                        await self.notification_service.bulk_create_notifications(db, notifications)
                except Exception as e:
                    logger.error(f"Failed to create rejection notification: {e}")

        await db.commit()

        # After approval, activate for all groups that have this agent as a default
        if approve:
            try:
                await self._activate_for_default_agent_groups(db, sub_agent_id, actor=actor)
            except Exception as e:
                logger.error(f"Failed to activate agent for default groups: {e}")
                # Don't fail the approval - activation can be retried

            # Also auto-activate for the owner
            try:
                await self._activate_for_owner(db, sub_agent_id, owner_id, actor=actor)
            except Exception as e:
                logger.error(f"Failed to auto-activate agent for owner: {e}")
                # Don't fail the approval - owner can activate manually

        return await self.get_sub_agent_by_id(db, sub_agent_id)

    async def _get_group_members(self, db: AsyncSession, group_id: int) -> list[str]:
        """Get all user IDs for members of a group.

        Args:
            db: Database session
            group_id: Group ID

        Returns:
            List of user IDs
        """
        members_query = text("""
            SELECT user_id FROM user_group_members
            WHERE user_group_id = :group_id
        """)
        result = await db.execute(members_query, {"group_id": group_id})
        return [row[0] for row in result.fetchall()]

    async def _get_members_from_groups(self, db: AsyncSession, group_ids: list[int]) -> list[str]:
        """Get all distinct user IDs from multiple groups.

        Args:
            db: Database session
            group_ids: List of group IDs

        Returns:
            List of distinct user IDs
        """
        if not group_ids:
            return []

        members_query = text("""
            SELECT DISTINCT user_id
            FROM user_group_members
            WHERE user_group_id = ANY(:group_ids)
        """)
        result = await db.execute(members_query, {"group_ids": group_ids})
        return [row[0] for row in result.fetchall()]

    async def _get_eligible_approvers_for_sub_agent(
        self,
        db: AsyncSession,
        sub_agent_id: int,
        exclude_user_id: str | None = None,
    ) -> list[str]:
        """Get list of user IDs who can approve the sub-agent.

        Returns approvers and admins who have access to the sub-agent through:
        - Being the owner
        - Having group access with write/manager role
        - System admins (with approve.admin capability)

        Args:
            db: Database session
            sub_agent_id: Sub-agent ID
            exclude_user_id: Optional user ID to exclude (e.g., the submitter)

        Returns:
            List of user IDs eligible to approve
        """
        query = text("""
            SELECT DISTINCT u.id
            FROM users u
            WHERE
                -- Only active users can act on an approval request
                u.status = 'active'
                AND u.deleted_at IS NULL
                -- User has approver or admin role
                AND (u.role IN ('approver', 'admin') OR u.is_administrator = true)
                AND (
                    -- User is the owner
                    EXISTS (
                        SELECT 1 FROM sub_agents sa
                        WHERE sa.id = :sub_agent_id AND sa.owner_user_id = u.id
                    )
                    OR
                    -- User has group access with write or manager role
                    EXISTS (
                        SELECT 1
                        FROM sub_agent_permissions sap
                        JOIN user_group_members ugm ON sap.user_group_id = ugm.user_group_id
                        WHERE sap.sub_agent_id = :sub_agent_id
                          AND ugm.user_id = u.id
                          AND ugm.group_role IN ('write', 'manager')
                          AND 'write' = ANY(sap.permissions)
                    )
                    OR
                    -- System admin (can approve anything with approve.admin)
                    u.is_administrator = true
                )
        """)
        result = await db.execute(query, {"sub_agent_id": sub_agent_id})
        user_ids = [row[0] for row in result.fetchall()]

        # Filter out excluded user
        if exclude_user_id:
            user_ids = [uid for uid in user_ids if uid != exclude_user_id]

        return user_ids

    async def _get_group_name(self, db: AsyncSession, group_id: int) -> str:
        """Get the name of a group.

        Args:
            db: Database session
            group_id: Group ID

        Returns:
            Group name or fallback string
        """
        query = text("SELECT name FROM user_groups WHERE id = :group_id")
        result = await db.execute(query, {"group_id": group_id})
        return result.scalar() or f"Group {group_id}"

    async def _notify_agent_activation(
        self,
        db: AsyncSession,
        user_ids: list[str],
        agent_id: int,
        agent_name: str,
        group_id: int,
        group_name: str,
        reason: str = "default",
        affected_user_ids: list[str] | None = None,
    ) -> None:
        """Send activation notifications to users.

        Args:
            db: Database session
            user_ids: List of user IDs to notify
            agent_id: Sub-agent ID
            agent_name: Sub-agent name
            group_id: Group ID
            group_name: Group name
            reason: Reason for activation (default, approval, etc.)
            affected_user_ids: Optional list of user IDs whose state actually changed (filters user_ids)
        """
        if not self.notification_service or not user_ids:
            return

        # Filter to only users whose state actually changed
        if affected_user_ids is not None:
            user_ids = [uid for uid in user_ids if uid in affected_user_ids]

        if not user_ids:
            return

        notifications = [
            NotificationData(
                user_id=user_id,
                notification_type=NotificationType.AGENT_ACTIVATED,
                title=f"Agent '{agent_name}' now available",
                message=f"The agent '{agent_name}' has been approved and is now active for the group '{group_name}'.",
                metadata={
                    "sub_agent_id": agent_id,
                    "group_id": group_id,
                    "reason": reason,
                },
            )
            for user_id in user_ids
        ]
        await self.notification_service.bulk_create_notifications(db, notifications)

    async def _activate_for_default_agent_groups(
        self,
        db: AsyncSession,
        sub_agent_id: int,
        actor: User,
    ) -> None:
        """
        Internal helper to activate a newly-approved agent for all groups that have it as a default.

        This is called after approval to automatically activate agents for users in groups
        where the agent was set as a default while still non-approved.

        Args:
            db: Database session
            sub_agent_id: The sub-agent ID that was just approved
            actor: The admin user who approved (for audit trail)
        """
        # Find all groups that have this agent as a default
        groups_query = text("""
            SELECT DISTINCT user_group_id
            FROM user_group_default_agents
            WHERE sub_agent_id = :sub_agent_id
        """)
        groups_result = await db.execute(groups_query, {"sub_agent_id": sub_agent_id})
        group_ids = [row[0] for row in groups_result.fetchall()]

        if not group_ids:
            logger.info(f"No groups have agent {sub_agent_id} as default, skipping activation")
            return

        logger.info(f"Agent {sub_agent_id} is a default for {len(group_ids)} groups, activating for members")

        # Get agent name once for all notifications
        agent_names = await self.get_agent_names(db, [sub_agent_id])
        agent_name = agent_names.get(sub_agent_id, f"Agent {sub_agent_id}")

        # For each group, get all members and bulk activate
        for group_id in group_ids:
            try:
                # Get all members of the group
                member_user_ids = await self._get_group_members(db, group_id)
                if not member_user_ids:
                    continue

                # Bulk activate the agent for all members
                await self.repo.bulk_activate_sub_agent(
                    db=db,
                    actor=actor,
                    user_ids=member_user_ids,
                    sub_agent_id=sub_agent_id,
                    activated_by=ActivationSource.GROUP,
                    group_id=group_id,
                )

                # Get group name and notify members
                group_name = await self._get_group_name(db, group_id)
                await self._notify_agent_activation(
                    db=db,
                    user_ids=member_user_ids,
                    agent_id=sub_agent_id,
                    agent_name=agent_name,
                    group_id=group_id,
                    group_name=group_name,
                    reason="approval",
                )

                logger.info(
                    f"Activated agent {sub_agent_id} for {len(member_user_ids)} members of group {group_id} (approval trigger)"
                )

            except Exception as e:
                logger.error(f"Failed to activate agent {sub_agent_id} for group {group_id}: {e}")
                # Continue to next group - don't fail the entire operation

    async def _activate_for_owner(
        self,
        db: AsyncSession,
        sub_agent_id: int,
        owner_id: str,
        actor: User,
    ) -> None:
        """
        Internal helper to auto-activate a newly-approved agent for its owner.

        This is called after approval to automatically activate the agent for the owner,
        just as we do for group members.

        Args:
            db: Database session
            sub_agent_id: The sub-agent ID that was just approved
            owner_id: The owner's user ID
            actor: The admin user who approved (for audit trail)
        """
        try:
            # Check if owner is already activated (e.g., from group membership)
            check_query = text("""
                SELECT 1 FROM user_sub_agent_activations
                WHERE user_id = :user_id AND sub_agent_id = :sub_agent_id
            """)
            result = await db.execute(check_query, {"user_id": owner_id, "sub_agent_id": sub_agent_id})
            if result.scalar_one_or_none():
                logger.info(f"Agent {sub_agent_id} already activated for owner {owner_id}, skipping")
                return

            # Bulk activate the agent for the owner (using USER activation source)
            affected_user_ids = await self.repo.bulk_activate_sub_agent(
                db=db,
                actor=actor,
                user_ids=[owner_id],
                sub_agent_id=sub_agent_id,
                activated_by=ActivationSource.USER,  # Owner self-activates
                group_id=None,
            )

            # Create notification for the owner if activation was successful
            agent_names = await self.get_agent_names(db, [sub_agent_id])
            agent_name = agent_names.get(sub_agent_id, f"Agent {sub_agent_id}")
            if affected_user_ids and self.notification_service:
                notification = NotificationData(
                    user_id=owner_id,
                    notification_type=NotificationType.AGENT_ACTIVATED,
                    title=f"Your agent '{agent_name}' is now active",
                    message=f"Your agent '{agent_name}' has been approved and automatically activated for you.",
                    metadata={
                        "sub_agent_id": sub_agent_id,
                        "reason": "owner_auto_activation",
                    },
                )
                await self.notification_service.bulk_create_notifications(db, [notification])

            logger.info(f"Auto-activated agent {sub_agent_id} for owner {owner_id}")

        except Exception as e:
            logger.error(f"Failed to auto-activate agent {sub_agent_id} for owner {owner_id}: {e}")
            # Don't fail the approval - activation can be done manually

    async def submit_version_for_approval(
        self,
        db: AsyncSession,
        sub_agent_id: int,
        version: int,
        change_summary: str,
        actor: User,
        is_admin: bool = False,
    ) -> SubAgent | None:
        """Submit a specific version for approval.

        Args:
            db: Database session
            sub_agent_id: The sub-agent ID
            version: The version number to submit
            change_summary: Required description of changes in this version
            actor: The user submitting

        """
        existing = await self.get_sub_agent_by_id(db, sub_agent_id, version=version)
        if not existing:
            return None

        # Check if user has write permission (owner, admin, or group write access)
        if not is_admin:
            has_write_permission = await self.check_user_permission(
                db, sub_agent_id, actor.id, "write", sub_agent=existing
            )
            if not has_write_permission:
                raise PermissionError("You don't have permission to submit this sub-agent for approval")

        if not existing.config_version:
            raise ValueError(f"Version {version} not found")

        if existing.config_version.status not in (SubAgentStatus.DRAFT, SubAgentStatus.REJECTED):
            raise ValueError("Only draft or rejected versions can be submitted for approval")

        await self.repo.submit_version_for_approval(
            db=db,
            actor=actor,
            sub_agent_id=sub_agent_id,
            version=version,
            change_summary=change_summary,
        )

        await self.repo.update_sub_agent_timestamp(
            db=db,
            actor=actor,
            sub_agent_id=sub_agent_id,
        )

        await db.commit()

        # Notify eligible approvers (exclude the submitter)
        if self.notification_service:
            try:
                approver_ids = await self._get_eligible_approvers_for_sub_agent(
                    db, sub_agent_id, exclude_user_id=actor.id
                )
                if approver_ids:
                    agent_name = existing.name
                    notifications = [
                        NotificationData(
                            user_id=approver_id,
                            notification_type=NotificationType.APPROVAL_REQUESTED,
                            title=f"Approval requested: '{agent_name}'",
                            message=f"Version {version} of agent '{agent_name}' has been submitted for approval.",
                            metadata={
                                "sub_agent_id": sub_agent_id,
                                "version": version,
                                "submitted_by": actor.id,
                            },
                        )
                        for approver_id in approver_ids
                    ]
                    await self.notification_service.bulk_create_notifications(db, notifications)
            except Exception as e:
                logger.error(f"Failed to create approval request notifications: {e}")

        return await self.get_sub_agent_by_id(db, sub_agent_id)

    async def set_default_version(
        self,
        db: AsyncSession,
        sub_agent_id: int,
        version: int,
        actor: User,
        is_admin: bool = False,
    ) -> SubAgent | None:
        """Set an approved version as the default version.

        The agent's own skill rows are written back to the content the new default pins
        (ADR-0013 decision 5), as on a revert: otherwise the next edit outside a config
        save builds on the row and drops what the agent now runs.
        """
        # Agent before its skill rows, the order every version writer keeps.
        await self.repo.lock_for_update(db, sub_agent_id)
        existing = await self.get_sub_agent_by_id(db, sub_agent_id, version=version)
        if not existing:
            return None

        # Owner, admin, or group members with write access can set the default version
        if not is_admin:
            has_write_permission = await self.check_user_permission(
                db, sub_agent_id, actor.id, "write", sub_agent=existing
            )
            if not has_write_permission:
                raise PermissionError("You don't have permission to set the default version")

        if not existing.config_version:
            raise ValueError(f"Version {version} not found")

        if existing.config_version.status != SubAgentStatus.APPROVED:
            raise ValueError("Only approved versions can be set as default")

        await self.repo.set_default_version(
            db=db,
            actor=actor,
            sub_agent_id=sub_agent_id,
            version=version,
        )
        await self._restore_own_skill_rows(db, actor, sub_agent_id, existing.config_version.skills or [])

        await db.commit()
        return await self.get_sub_agent_by_id(db, sub_agent_id)

    async def add_skill_to_config(
        self,
        db: AsyncSession,
        sub_agent_id: int,
        registry_id: str,
        skill_name: str,
        skill_description: str,
        content_hash: str,
        actor: User,
        inline: bool | None = None,
    ) -> bool:
        """Add a registry skill reference to the agent's config by creating a new version.

        Appends the skill to the current default config version's skills list,
        creating a new version through the standard update path (auto-approved when the
        agent meets the auto-approve constraints). Idempotent — skips if already present,
        unless ``inline`` (ADR-0012) asks for a different value than the config holds;
        then it writes a version that changes only that flag. ``None`` keeps the value
        (``False`` for a skill being added).

        Returns True when it wrote a version that was NOT auto-approved (it waits for
        review), False when it wrote an approved one or nothing at all.

        Args:
            db: Database session
            sub_agent_id: Target sub-agent ID
            registry_id: UUID of the skill in the registry
            skill_name: Lowercase skill identifier (the registry slug)
            skill_description: Skill description
            content_hash: Content hash at activation time (for pinning)
            actor: User performing the action

        Raises:
            ValueError: If the agent has no default version
        """
        # Lock before reading the skills list: concurrent activations each
        # rebuild the list from the current config, so an unserialized read
        # would drop the other transaction's skill.
        await self.repo.lock_for_update(db, sub_agent_id)
        existing = await self.get_sub_agent_by_id(db, sub_agent_id)
        if not existing or not existing.config_version:
            raise ValueError(
                f"Sub-agent {sub_agent_id} has no default config version. "
                "Approve a config version first, then activate default skills."
            )

        current_skills = existing.config_version.skills or []

        # Idempotent: skip if skill already in config (by registry_id reference)
        for s in current_skills:
            if s.registry_id == registry_id:
                if inline is None or s.inline == inline:
                    return False
                updated = await self.update_sub_agent(
                    db=db,
                    sub_agent_id=sub_agent_id,
                    data=SubAgentUpdate(
                        skills=[
                            sk.model_copy(update={"inline": inline}) if sk.registry_id == registry_id else sk
                            for sk in current_skills
                        ],
                        change_summary=f"{'Inlined' if inline else 'Stopped inlining'} skill '{skill_name}'",
                    ),
                    actor=actor,
                )
                return _left_pending(updated)

        # Build the new skill reference
        new_skill = SkillDefinition(
            name=skill_name,
            description=skill_description,
            registry_id=registry_id,
            content_hash=content_hash,
            body="",
            files=[],
            inline=bool(inline),
        )
        updated_skills = list(current_skills) + [new_skill]

        # Create a new version via the standard update path
        updated = await self.update_sub_agent(
            db=db,
            sub_agent_id=sub_agent_id,
            data=SubAgentUpdate(skills=updated_skills),
            actor=actor,
        )
        return _left_pending(updated)

    async def update_skill_hash_in_config(
        self,
        db: AsyncSession,
        sub_agent_id: int,
        registry_id: str,
        new_hash: str,
        actor: User,
    ) -> None:
        """Update a skill's content_hash in the config by creating a new version.

        Finds the skill by its source (registry_id) in the current default
        config's skills list, updates the content_hash, and creates a new
        immutable config version with the change.

        No-op if the skill is not found in the current config or hash is unchanged.

        Args:
            db: Database session
            sub_agent_id: Target sub-agent ID
            registry_id: UUID identifying the skill in the skills list
            new_hash: Updated content hash
            actor: User performing the update
        """
        await self.repo.lock_for_update(db, sub_agent_id)
        existing = await self.get_sub_agent_by_id(db, sub_agent_id)
        if not existing or not existing.config_version:
            return

        current_skills = existing.config_version.skills or []
        updated = False
        updated_skills = []

        for skill in current_skills:
            # Handle both Pydantic models and dicts
            if hasattr(skill, "registry_id"):
                rid = skill.registry_id
            elif isinstance(skill, dict):
                rid = skill.get("registry_id")
            else:
                updated_skills.append(skill)
                continue

            if rid == registry_id:
                current_hash = skill.content_hash if hasattr(skill, "content_hash") else skill.get("content_hash")
                if current_hash == new_hash:
                    # Already there: a second identical version would say nothing.
                    updated_skills.append(skill)
                    continue
                # Clone with updated hash
                if hasattr(skill, "model_copy"):
                    new_skill = skill.model_copy(update={"content_hash": new_hash})
                elif isinstance(skill, dict):
                    new_skill = SkillDefinition(**{**skill, "content_hash": new_hash})
                else:
                    updated_skills.append(skill)
                    continue
                updated_skills.append(new_skill)
                updated = True
            else:
                updated_skills.append(skill)

        if not updated:
            return

        await self.update_sub_agent(
            db=db,
            sub_agent_id=sub_agent_id,
            data=SubAgentUpdate(skills=updated_skills),
            actor=actor,
        )

    async def remove_skill_from_config(
        self,
        db: AsyncSession,
        sub_agent_id: int,
        registry_id: str,
        actor: User,
    ) -> None:
        """Remove a skill from the agent's config by creating a new version without it.

        Finds the skill by its registry_id in the current default config's skills list
        and creates a new version with it removed.

        No-op if the skill is not found in the current config.

        Args:
            db: Database session
            sub_agent_id: Target sub-agent ID
            registry_id: UUID of the skill to remove
            actor: User performing the action
        """
        await self.repo.lock_for_update(db, sub_agent_id)
        existing = await self.get_sub_agent_by_id(db, sub_agent_id)
        if not existing or not existing.config_version:
            return

        current_skills = existing.config_version.skills or []
        updated_skills = []
        found = False

        for skill in current_skills:
            rid = skill.registry_id
            if rid and rid == registry_id:
                found = True  # Skip this skill (remove it)
            else:
                updated_skills.append(skill)

        if not found:
            return

        await self.update_sub_agent(
            db=db,
            sub_agent_id=sub_agent_id,
            data=SubAgentUpdate(skills=updated_skills),
            actor=actor,
        )

    async def set_system_role(
        self,
        db: AsyncSession,
        actor: User,
        sub_agent_id: int,
        role: str | None,
    ) -> None:
        """Set or clear the system_role on a sub-agent (admin only).

        If role is not None, clears that role from any other agent first
        (each system_role is unique across all agents).
        """
        existing = await self.get_sub_agent_by_id(db, sub_agent_id)
        if not existing:
            raise ValueError(f"Sub-agent {sub_agent_id} not found")

        # Clear the role from any other agent that currently holds it
        if role is not None:
            await db.execute(
                text(
                    "UPDATE sub_agents SET system_role = NULL, updated_at = NOW() "
                    "WHERE system_role = :role AND id != :id"
                ),
                {"role": role, "id": sub_agent_id},
            )

        await self.repo.update_sub_agent(
            db=db,
            actor=actor,
            sub_agent_id=sub_agent_id,
            fields={"system_role": role},
        )
        await db.commit()

    async def revert_to_version(
        self,
        db: AsyncSession,
        sub_agent_id: int,
        version: int,
        actor: User,
        is_admin: bool = False,
    ) -> SubAgent | None:
        """Revert to a previous version by creating a new version with its config."""
        # Serialize with other version-creating updates (see lock_for_update)
        await self.repo.lock_for_update(db, sub_agent_id)
        existing = await self.get_sub_agent_by_id(db, sub_agent_id)
        if not existing:
            return None

        # Owner, admin, or group members with write access can create a draft from a version
        if not is_admin:
            has_write_permission = await self.check_user_permission(
                db, sub_agent_id, actor.id, "write", sub_agent=existing
            )
            if not has_write_permission:
                raise PermissionError("You don't have permission to revert versions")

        # Fetch the target version
        target = await self.get_sub_agent_by_id(db, sub_agent_id, version=version)
        if not target or not target.config_version:
            raise ValueError(f"Version {version} not found")

        # Create a new version with the reverted configuration
        new_version = existing.current_version + 1

        await self._create_config_version(
            db,
            actor,
            sub_agent_id,
            new_version,
            f"Reverted to version {version}",
            description=target.config_version.description,
            model=target.config_version.model,
            model_tier=(target.config_version.model_tier.value if target.config_version.model_tier else None),
            system_prompt=target.config_version.system_prompt,
            agent_url=target.config_version.agent_url,
            mcp_tools=target.config_version.mcp_tools,
            foundry_hostname=target.config_version.foundry_hostname,
            foundry_client_id=target.config_version.foundry_client_id,
            foundry_client_secret_ref=target.config_version.foundry_client_secret_ref,
            foundry_ontology_rid=target.config_version.foundry_ontology_rid,
            foundry_query_api_name=target.config_version.foundry_query_api_name,
            foundry_scopes=target.config_version.foundry_scopes,
            foundry_version=target.config_version.foundry_version,
            pricing_config=target.config_version.pricing_config,
            thinking_level=target.config_version.thinking_level,
            enable_thinking=target.config_version.enable_thinking,
            skills=target.config_version.skills,
            # Reverting replays a stored version, so its provenance is ours, not input.
            trust_provenance=True,
            sandbox_enabled=target.config_version.sandbox_enabled,
        )

        await self.repo.update_current_version(
            db=db,
            actor=actor,
            sub_agent_id=sub_agent_id,
            version=new_version,
        )
        await self._restore_own_skill_rows(db, actor, sub_agent_id, target.config_version.skills or [])

        await db.commit()
        return await self.get_sub_agent_by_id(db, sub_agent_id)

    async def _restore_own_skill_rows(
        self, db: AsyncSession, actor: User, sub_agent_id: int, skills: list[SkillDefinition]
    ) -> None:
        """A revert or a new default restores the agent's OWN skill rows to the content the version pins (ADR-0013).

        Otherwise the row keeps the newer content, and the next edit outside a config
        save (MCP file tools, registry UI) builds on it and silently brings the
        reverted content back. Written the way a config save writes the row, so a
        revert is an edit of the skill: following referrers are bumped, pinned ones
        see "update available". References to rows the agent does not own are pinned
        already and are not touched.
        """
        pins = {s.registry_id: s.content_hash for s in skills if s.registry_id and s.content_hash}
        if not pins or await self.is_embed_bound(db, sub_agent_id):
            # An embed-bound agent's rows belong to its host (ADR-0006).
            return
        assert self._skill_registry_service is not None
        registry = self._skill_registry_service
        rows = await db.execute(
            text(
                "SELECT id::text AS id, name, content_hash FROM skill_registry "
                "WHERE sub_agent_id = :sub_agent_id AND scope = 'sub-agent' AND id::text = ANY(:ids)"
            ),
            {"sub_agent_id": sub_agent_id, "ids": list(pins)},
        )
        for row in rows.mappings().all():
            pinned = pins[row["id"]]
            if row["content_hash"] == pinned:
                continue
            snapshot = await registry.get_version(db, row["id"], pinned)
            if snapshot is None:
                logger.warning(
                    "Revert of sub-agent %s: no snapshot of skill %s at %s; the row keeps its content",
                    sub_agent_id,
                    row["id"],
                    pinned[:12],
                )
                continue
            await registry.upsert_agent_skill(
                db=db,
                actor=actor,
                sub_agent_id=sub_agent_id,
                name=row["name"],
                description=snapshot.description or "",
                files=list(snapshot.files),
                registry_id=row["id"],
            )

    async def update_permissions(
        self,
        db: AsyncSession,
        sub_agent_id: int,
        group_permissions: list[dict[str, Any]],
        actor: User,
    ) -> bool:
        """Update group permissions with read/write granularity.

        Args:
            db: Database session
            sub_agent_id: The sub-agent ID
            group_permissions: List of dicts with user_group_id and permissions array
            actor: User making the change

        Returns:
            True if successful, False if sub-agent not found
        """
        existing = await self.get_sub_agent_by_id(db, sub_agent_id)
        if not existing:
            return False

        # Get current permissions to detect changes
        current_perms_query = text("""
            SELECT user_group_id, permissions FROM sub_agent_permissions
            WHERE sub_agent_id = :sub_agent_id
        """)
        current_result = await db.execute(current_perms_query, {"sub_agent_id": sub_agent_id})
        current_perms = {row[0]: set(row[1]) for row in current_result.fetchall()}

        # Detect added and removed groups
        new_perms = {p["user_group_id"]: set(p["permissions"]) for p in group_permissions}
        added_groups = set(new_perms.keys()) - set(current_perms.keys())
        removed_groups = set(current_perms.keys()) - set(new_perms.keys())
        changed_groups = {gid for gid in new_perms if gid in current_perms and new_perms[gid] != current_perms[gid]}

        # Use repository for update with automatic audit logging
        await self.repo.update_permissions(
            db=db,
            actor=actor,
            sub_agent_id=sub_agent_id,
            group_permissions=group_permissions,
        )

        # Commit the permission changes BEFORE notification processing
        # This ensures permissions are persisted even if notifications fail
        await db.commit()
        logger.info(f"Successfully committed permission changes for sub-agent {sub_agent_id}")

        # Notify affected users (after commit, so failures don't rollback permissions)
        if self.notification_service and (added_groups or removed_groups):
            try:
                agent_name = existing.name

                # Notify members of groups gaining access
                if added_groups:
                    member_ids = await self._get_members_from_groups(db, list(added_groups))

                    if member_ids:
                        notifications = [
                            NotificationData(
                                user_id=member_id,
                                notification_type=NotificationType.AGENT_SHARED,
                                title=f"Agent '{agent_name}' shared with you",
                                message=f"The agent '{agent_name}' has been shared with your group.",
                                metadata={"sub_agent_id": sub_agent_id},
                            )
                            for member_id in member_ids
                            if member_id != actor.id  # Don't notify the actor
                        ]
                        await self.notification_service.bulk_create_notifications(db, notifications)

                # Notify members of groups losing access
                if removed_groups:
                    member_ids = await self._get_members_from_groups(db, list(removed_groups))

                    if member_ids:
                        notifications = [
                            NotificationData(
                                user_id=member_id,
                                notification_type=NotificationType.AGENT_ACCESS_REVOKED,
                                title=f"Access to '{agent_name}' revoked",
                                message=f"Your group's access to the agent '{agent_name}' has been revoked.",
                                metadata={"sub_agent_id": sub_agent_id},
                            )
                            for member_id in member_ids
                            if member_id != actor.id  # Don't notify the actor
                        ]
                        await self.notification_service.bulk_create_notifications(db, notifications)

                # Notify members of groups with changed permissions
                if changed_groups:
                    member_ids = await self._get_members_from_groups(db, list(changed_groups))

                    if member_ids:
                        notifications = [
                            NotificationData(
                                user_id=member_id,
                                notification_type=NotificationType.AGENT_PERMISSION_CHANGED,
                                title=f"Permissions changed for agent '{agent_name}'",
                                message=f"The permissions for the agent '{agent_name}' have been updated for your group.",
                                metadata={"sub_agent_id": sub_agent_id},
                            )
                            for member_id in member_ids
                            if member_id != actor.id  # Don't notify the actor
                        ]
                        await self.notification_service.bulk_create_notifications(db, notifications)
                        # Commit notifications separately
                        await db.commit()

            except Exception as e:
                logger.error(f"Failed to create permission change notifications: {e}")
                # Don't re-raise - permissions are already committed

        return True

    async def get_permissions(
        self,
        db: AsyncSession,
        sub_agent_id: int,
        search: str | None = None,
        page: int = 1,
        limit: int | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        """Get group permissions with read/write details for a sub-agent.

        `search` matches the group name. `limit=None` returns every grant.
        Returns (permissions, total matching).
        """
        params: dict[str, Any] = {"id": sub_agent_id}
        search_filter = ""
        if search:
            search_filter = "AND " + like_clause("ug.name")
            params["search"] = like_contains(search)

        pagination = ""
        if limit is not None:
            pagination = "LIMIT :limit OFFSET :offset"
            params["limit"] = limit
            params["offset"] = (page - 1) * limit

        from_where = f"""
            FROM sub_agent_permissions sap
            JOIN user_groups ug ON sap.user_group_id = ug.id
            WHERE sap.sub_agent_id = :id {search_filter}
        """
        result = await db.execute(
            text(f"""
                SELECT sap.user_group_id, ug.name as user_group_name, sap.permissions
                {from_where}
                ORDER BY ug.name, sap.user_group_id
                {pagination}
            """),
            params,
        )
        permissions = [
            {
                "user_group_id": row["user_group_id"],
                "user_group_name": row["user_group_name"],
                "permissions": row["permissions"],
            }
            for row in result.mappings().all()
        ]

        if limit is None:
            return permissions, len(permissions)

        count_params = {k: v for k, v in params.items() if k not in ("limit", "offset")}
        count_result = await db.execute(text(f"SELECT COUNT(*) {from_where}"), count_params)
        return permissions, count_result.scalar() or 0

    async def check_user_permission(
        self,
        db: AsyncSession,
        sub_agent_id: int,
        user_id: str,
        required_permission: str,  # "read", "write" or "manage"
        sub_agent: SubAgent | None = None,
        *,
        include_grants: bool = True,
    ) -> bool:
        """Check if user has specific permission on a sub-agent.

        Authorization model: effective_permissions = resource_permissions ∩ role_capabilities

        User has permission if:
        - User owns the sub-agent (owner has all permissions)
        - Sub-agent is public AND permission is "read" (public allows read-only access)
        - User's group role allows the action AND the group has the permission on the resource

        Args:
            db: Database session
            sub_agent_id: Sub-agent ID
            user_id: User ID
            required_permission: Permission to check: "read", "write", or "manage" (deleting
                the agent and sharing it with groups). "manage" is "write" for the owner and
                for group members; through a resource grant it takes the ``owner`` role, which
                is what owner adds over maintainer (ADR-0019).
            include_grants: False where only group access counts (approval: a grant is not
                a reason to let someone approve).

        Returns:
            True if user has the required permission
        """
        # Check if user owns the sub-agent
        if not sub_agent:
            sub_agent = await self.get_sub_agent_by_id(db, sub_agent_id)
        if not sub_agent:
            return False

        if sub_agent.owner_user_id == user_id:
            return True
        # A deleted agent is its owner's alone: its public flag, group rows and grants stay
        # behind a soft delete, and must not keep it readable or writable to anyone else.
        if sub_agent.deleted_at is not None:
            return False

        # Check if public and requesting read permission
        if sub_agent.is_public and required_permission == "read":
            return True

        group_permission = "write" if required_permission == "manage" else required_permission

        # Check group permissions with role-based access control
        query = text("""
            SELECT sap.permissions, ugm.group_role
            FROM sub_agent_permissions sap
            JOIN user_group_members ugm ON sap.user_group_id = ugm.user_group_id
            WHERE sap.sub_agent_id = :sub_agent_id 
              AND ugm.user_id = :user_id
        """)
        result = await db.execute(query, {"sub_agent_id": sub_agent_id, "user_id": user_id})

        for row in result.fetchall():
            resource_permissions = row[0]  # PostgreSQL array: what the group can do on this sub-agent
            user_group_role = row[1]  # User's role in this group

            # Check if the resource has the required permission
            if group_permission not in resource_permissions:
                continue

            # Check if user's role allows this action (intersection)
            if check_action_allowed(user_group_role, "sub_agents", group_permission):
                return True

        if not include_grants:
            return False
        return await self.grant_admits(db, sub_agent_id, user_id, required_permission)

    async def grant_admits(self, db: AsyncSession, sub_agent_id: int, user_id: str, required_permission: str) -> bool:
        """A resource grant (ADR-0019): viewer reads, maintainer writes, owner also manages. Only
        for the grant's own principal (a session, a service account, a CLI person), never for
        another client holding the user's token; a CLI call it admits is audited."""
        if not await grants_count_for(db, user_id):
            return False
        role = await granted_role_for_user(db, user_id, ResourceType.SUB_AGENT, str(sub_agent_id))
        if role is None:
            return False
        needed = {"read": GrantRole.VIEWER, "write": GrantRole.MAINTAINER, "manage": GrantRole.OWNER}.get(
            required_permission
        )
        admitted = needed is not None and ROLE_RANK[role] >= ROLE_RANK[needed]
        if admitted:
            admitted_by_grant(user_id)
        return admitted

    async def can_read(self, db: AsyncSession, sub_agent: SubAgent, user_id: str) -> bool:
        """Whether ``user_id`` may read one live agent: the console listing's rule for that one
        agent (owner, public, any group it is shared with, an embed activation, a subscription to
        the scheduled job of an ``automated`` agent), else a resource grant. A point query, not a
        scan of everything the user may see."""
        if sub_agent.deleted_at is not None:
            return False
        if sub_agent.owner_user_id == user_id or sub_agent.is_public:
            return True
        found = await db.execute(
            text("""
                SELECT 1 FROM sub_agents sa
                WHERE sa.id = :id AND sa.deleted_at IS NULL AND (
                    EXISTS (
                        SELECT 1 FROM sub_agent_permissions sap
                        JOIN user_group_members ugm ON ugm.user_group_id = sap.user_group_id
                        WHERE sap.sub_agent_id = sa.id AND ugm.user_id = :user_id
                    )
                    OR EXISTS (
                        SELECT 1 FROM user_sub_agent_activations usa
                        WHERE usa.sub_agent_id = sa.id AND usa.user_id = :user_id
                          AND usa.activated_by = :embed_source
                    )
                    OR (sa.type = 'automated' AND EXISTS (
                        SELECT 1 FROM scheduled_job_subscriptions sjs
                        JOIN scheduled_job_definitions sjd ON sjd.id = sjs.definition_id
                        WHERE sjd.sub_agent_id = sa.id AND sjs.user_id = :user_id
                          AND sjs.deleted_at IS NULL AND sjd.deleted_at IS NULL
                    ))
                )
            """),
            {"id": sub_agent.id, "user_id": user_id, "embed_source": ActivationSource.EMBED.value},
        )
        if found.first() is not None:
            return True
        return await self.grant_admits(db, sub_agent.id, user_id, "read")

    async def get_pending_version_approvals(
        self,
        db: AsyncSession,
        search: str | None = None,
        page: int = 1,
        limit: int | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        """Get versions pending approval with sub-agent info (admin only), oldest first.

        `search` matches the agent name, the version's description and change
        summary, and the owner's name or email. `limit=None` returns the whole queue.
        Returns (pending versions, total matching).
        """
        params: dict[str, Any] = {}
        search_filter = ""
        if search:
            search_filter = "AND " + like_clause(
                "sa.name",
                "v.description",
                "v.change_summary",
                "u.email",
                # The full name, so "Ada Love" matches across the two columns.
                "CONCAT_WS(' ', u.first_name, u.last_name)",
            )
            params["search"] = like_contains(search)

        pagination = ""
        if limit is not None:
            pagination = "LIMIT :limit OFFSET :offset"
            params["limit"] = limit
            params["offset"] = (page - 1) * limit

        from_where = f"""
            FROM sub_agent_config_versions v
            JOIN sub_agents sa ON v.sub_agent_id = sa.id
            JOIN users u ON sa.owner_user_id = u.id
            WHERE v.status = 'pending_approval' AND sa.deleted_at IS NULL
            {search_filter}
        """
        query = text(f"""
            SELECT
                sa.id as sub_agent_id, sa.name, sa.type, sa.default_version, sa.owner_user_id,
                u.email as owner_email, u.first_name, u.last_name,
                v.id as version_id, v.version, v.description, v.model,
                v.system_prompt, v.agent_url, v.mcp_tools,
                v.foundry_hostname, v.foundry_client_id, v.foundry_client_secret_ref,
                v.foundry_ontology_rid, v.foundry_query_api_name, v.foundry_scopes, v.foundry_version,
                v.change_summary, v.created_at as version_created_at
            {from_where}
            ORDER BY v.created_at ASC, v.id ASC
            {pagination}
        """)
        result = await db.execute(query, params)
        rows = result.mappings().all()

        if limit is None:
            total = len(rows)
        else:
            count_params = {k: v for k, v in params.items() if k not in ("limit", "offset")}
            count_result = await db.execute(text(f"SELECT COUNT(*) {from_where}"), count_params)
            total = count_result.scalar() or 0

        pending = [
            {
                "sub_agent_id": row["sub_agent_id"],
                "name": row["name"],
                "type": row["type"],
                "default_version": row["default_version"],
                "owner": {
                    "id": row["owner_user_id"],
                    "name": f"{row['first_name']} {row['last_name']}",
                    "email": row["owner_email"],
                },
                "version_id": row["version_id"],
                "version": row["version"],
                "description": row["description"],
                "model": row["model"],
                "system_prompt": row["system_prompt"],
                "agent_url": row["agent_url"],
                "mcp_tools": row["mcp_tools"],
                "change_summary": row["change_summary"],
                "version_created_at": row["version_created_at"],
            }
            for row in rows
        ]
        return pending, total

    def _generate_version_hash(
        self,
        system_prompt: str | None,
        agent_url: str | None,
        mcp_tools: list[str],
        skills: list[SkillRef],
        sandbox_enabled: bool,
        timestamp: datetime,
    ) -> str:
        """Generate a 12-character hash for a version based on content and timestamp."""
        content_dict = {
            "system_prompt": system_prompt,
            "agent_url": agent_url,
            "mcp_tools": mcp_tools,
            "skills": [s.model_dump() if hasattr(s, "model_dump") else s for s in skills],
            "sandbox_enabled": sandbox_enabled,
        }
        content = json.dumps(content_dict, sort_keys=True) + timestamp.isoformat()
        return hashlib.sha256(content.encode()).hexdigest()[:12]

    @staticmethod
    def _strip_imported_skill_content(skills: list) -> list:
        """Strip body and files from registry-backed skills to store only the reference.

        Registry-backed skills (those with a 'registry_id' field) are stored as lightweight
        references in the config version JSONB. Full content is resolved from the
        skill_registry table at read time.
        """
        result = []
        for skill in skills:
            if hasattr(skill, "model_dump"):
                d = skill.model_dump()
            else:
                d = dict(skill) if not isinstance(skill, dict) else skill
            if d.get("registry_id"):
                # Keep only the reference fields
                d = {
                    "name": d["name"],
                    "description": d.get("description", ""),
                    "registry_id": d["registry_id"],
                    "source": d.get("source"),
                    "content_hash": d.get("content_hash"),
                    "inline": bool(d.get("inline", False)),
                    "body": "",
                    "files": [],
                }
            result.append(d)
        return result

    async def _inlined_skills_length(
        self, db: AsyncSession, sub_agent_id: int | None, skills: list[SkillDefinition] | None
    ) -> int:
        """Total SKILL.md body length of the inlined skills in ``skills`` (ADR-0012).

        A skill this agent owns counts with the body it is being saved with, or, when the
        skills came from a stored version (bare refs, no body), with the body stored for
        the ref's hash, which is what an owned skill resolves to (ADR-0013). A skill it
        does not own always counts with the body stored for its pinned hash, never the
        body in the payload: a request could otherwise send a short copy of a long skill
        and pass the auto-approve limit. The count is the body only; the rendered block
        adds a few dozen characters of wrapper per skill.
        """
        inlined = [s for s in skills or [] if s.inline]
        if not inlined:
            return 0
        ref_ids = [s.registry_id for s in inlined if s.registry_id]
        if sub_agent_id is None:
            foreign = {str(r) for r in ref_ids}
        else:
            foreign = await self._foreign_registry_ids(db, sub_agent_id, ref_ids)

        total = 0
        pinned: list[tuple[str, str]] = []  # (registry_id, pinned hash): foreign, or owned with no body in hand
        latest: set[str] = set()  # owned bare ref without a hash: the row's current body
        for skill in inlined:
            if skill.registry_id and skill.registry_id in foreign:
                if not skill.content_hash:
                    raise ValueError(f"Inlined skill '{skill.name}' is missing content_hash.")
                pinned.append((skill.registry_id, skill.content_hash))
            elif skill.body or not skill.registry_id:
                total += len(skill.body or "")
            elif skill.content_hash:
                pinned.append((skill.registry_id, skill.content_hash))
            else:
                latest.add(skill.registry_id)

        # Only the SKILL.md entry is fetched, not every bundled file.
        skill_md = (
            "(SELECT f->>'content' FROM jsonb_array_elements(files) f WHERE f->>'path' = 'SKILL.md' LIMIT 1)"
        )
        at_hash: dict[tuple[str, str], int] = {}
        if pinned:
            conditions = []
            params: dict[str, str] = {}
            for i, (sid, shash) in enumerate(pinned):
                conditions.append(f"(skill_id = CAST(:sid_{i} AS uuid) AND content_hash = :hash_{i})")
                params[f"sid_{i}"] = sid
                params[f"hash_{i}"] = shash
            result = await db.execute(
                text(
                    f"SELECT skill_id::text AS id, content_hash, {skill_md} AS skill_md "
                    f"FROM skill_registry_versions WHERE {' OR '.join(conditions)}"
                ),
                params,
            )
            for row in result.mappings().all():
                at_hash[(row["id"], row["content_hash"])] = len(_strip_skill_frontmatter(row["skill_md"] or ""))

        # A pinned hash with no version snapshot falls back to the row's current body, as
        # the read path does: an estimate, rather than an agent that can no longer be saved.
        need_current = latest | {sid for sid, shash in pinned if (sid, shash) not in at_hash}
        current: dict[str, int] = {}
        if need_current:
            result = await db.execute(
                text(f"SELECT id::text AS id, {skill_md} AS skill_md FROM skill_registry WHERE id = ANY(CAST(:ids AS uuid[]))"),
                {"ids": list(need_current)},
            )
            current = {row["id"]: len(_strip_skill_frontmatter(row["skill_md"] or "")) for row in result.mappings().all()}

        for sid in latest:
            total += current.get(sid, 0)
        for key in pinned:
            if key in at_hash:
                total += at_hash[key]
            else:
                logger.warning(
                    "Inlined skill %s has no snapshot for pinned hash %s; counting its current body", key[0], key[1][:12]
                )
                total += current.get(key[0], 0)
        return total

    @staticmethod
    async def _foreign_registry_ids(db: AsyncSession, sub_agent_id: int, registry_ids: list[str]) -> set[str]:
        """Of ``registry_ids``, those this sub-agent may not write through.

        Anything whose row is not owned by exactly this sub-agent is foreign: another
        agent's row, a standalone/imported row (``sub_agent_id IS NULL``), and an id
        with no row at all. Standalone rows have to be in here rather than left to the
        caller's ``scope`` test — that test reads the CLIENT-supplied scope, so a
        config save claiming ``scope='sub-agent'`` with a standalone row's UUID would
        otherwise reach upsert and rewrite somebody's private standalone skill. The
        whole point of this lookup is that the claimed scope is not evidence.
        """
        if not registry_ids:
            return set()
        result = await db.execute(
            text("SELECT id, sub_agent_id FROM skill_registry WHERE id = ANY(:ids)"),
            {"ids": list({str(r) for r in registry_ids})},
        )
        rows = {str(row["id"]): row["sub_agent_id"] for row in result.mappings().all()}
        return {str(rid) for rid in registry_ids if rows.get(str(rid)) != sub_agent_id}

    async def _persist_and_strip_skills(
        self,
        db: AsyncSession,
        actor: User,
        sub_agent_id: int,
        skills: list[SkillDefinition],
        *,
        trust_provenance: bool = False,
        prune_mirrored: bool = False,
    ) -> list[SkillRef]:
        """Persist all skills to the registry and return lightweight references.

        Every skill lives in skill_registry — the config version only stores SkillRefs.

        Two cases:
        - Imported skills (registry_id set, scope != 'sub-agent'): the registry entry
          exists and is read-only from this agent's perspective. Just extract the ref.
        - Sub-agent scoped skills (scope == 'sub-agent' or no registry_id): directly
          editable from the sub-agent page. Content is upserted to skill_registry with
          scope='sub-agent', keyed by (sub_agent_id, slug).

        Returns a list of SkillRef — the only thing stored in config version JSONB.
        Full content is resolved from skill_registry on read.

        ``trust_provenance`` says the skills came from a host sync or from a stored
        version, not from a request body. SkillDefinition is both the internal sync type
        and the public SubAgentCreate/Update payload, so without this a client could
        stamp ``source_type='well-known'`` on its own skill and permanently lock itself
        out of editing it (update_skill 403s on any non-'nannos' source).

        ``prune_mirrored`` is the separate, stronger claim that this call carries the
        agent's COMPLETE mirrored set, so anything else may be deleted. Only a host sync
        can say that. A revert trusts provenance but replays one stored version, which
        is not a statement about the current upstream set — keeping these two flags
        apart is what stops a revert from deleting rows.
        """

        if self._skill_registry_service is None:
            raise RuntimeError(
                "SkillRegistryService not injected. Call set_skill_registry_service() during initialization."
            )
        registry_service = self._skill_registry_service

        # Rows this agent does not own are read-only to it. A public sub-agent skill
        # activated from another agent is a REFERENCE, and resolve_imported_skills
        # stamps the publisher's scope ('sub-agent') onto the borrowing agent's config
        # entry — which, on the next save, would otherwise land in the upsert branch
        # below and rewrite the publisher's row by id. Ownership, not the claimed
        # scope, decides whether this agent may write.
        foreign_ids = await self._foreign_registry_ids(
            db, sub_agent_id, [s.registry_id for s in skills if s.registry_id]
        )

        result: list[SkillRef] = []
        for skill in skills:
            if skill.registry_id and (skill.scope != "sub-agent" or skill.registry_id in foreign_ids):
                # Imported or borrowed skill — the registry entry exists and belongs to
                # someone else; keep the reference and never write through it.
                if not skill.content_hash:
                    raise ValueError(
                        f"Imported skill '{skill.name}' (registry_id={skill.registry_id}) "
                        "is missing content_hash. Cannot pin version without it."
                    )
                ref = SkillRef(
                    registry_id=skill.registry_id,
                    content_hash=skill.content_hash,
                    inline=skill.inline,
                )
            else:
                # Sub-agent scoped skill — upsert content to registry
                # Compose SKILL.md with frontmatter so the registry page can parse it
                skill_md_lines = ["---", f"name: {skill.name}"]
                if skill.description:
                    skill_md_lines.append(f"description: {skill.description}")
                skill_md_lines.append("---")
                skill_md_lines.append("")
                if skill.body:
                    skill_md_lines.append(skill.body)
                skill_md_content = "\n".join(skill_md_lines)
                if not skill_md_content.endswith("\n"):
                    skill_md_content += "\n"

                # Build registry SkillFile list
                registry_files: list[SkillFile] = [
                    SkillFile(path="SKILL.md", content=skill_md_content),
                ]
                for sf in skill.files:
                    registry_files.append(sf)

                # Upsert into skill_registry with scope='sub-agent'
                skill_id, content_hash = await registry_service.upsert_agent_skill(
                    db=db,
                    actor=actor,
                    sub_agent_id=sub_agent_id,
                    name=skill.name,
                    description=skill.description,
                    files=registry_files,
                    registry_id=skill.registry_id,
                    visibility=skill.visibility,
                    provenance=skill.provenance if trust_provenance else None,
                )

                ref = SkillRef(
                    registry_id=skill_id,
                    content_hash=content_hash,
                    inline=skill.inline,
                )
            result.append(ref)

        # A sync declares the agent's complete mirrored skill set, so rows it did not
        # write this time are withdrawn or renamed upstream and must not outlive it —
        # a public one would otherwise stay world-readable with nothing pointing at it.
        #
        # The source types come from the rows already in the registry, not from the
        # incoming payload: a sync that withdraws its LAST mirrored skill arrives with
        # nothing to derive a type from, and that is exactly the case worth pruning.
        if prune_mirrored:
            await registry_service.prune_mirrored_skills(
                db=db,
                actor=actor,
                sub_agent_id=sub_agent_id,
                keep_ids=[r.registry_id for r in result if r.registry_id],
            )
        return result

    async def resolve_imported_skills(self, db: AsyncSession, sub_agent: "SubAgent") -> None:
        """Resolve skill references in-place by fetching content from the skill registry.

        All skills are stored as lightweight references (registry_id, content_hash) without
        body/files content. This populates body and files from the registry.

        A skill whose registry row THIS agent owns resolves as always-latest: the row is the
        agent's own editable content. A row it does not own — another agent's published
        skill or a standalone import — is a REFERENCE (ADR-0011): pinned to its content_hash,
        with update_available/latest_hash set when the publisher has moved on, and ``mode``
        telling whether the referrer is pinned or following.

        Mutates sub_agent.config_version.skills in-place.
        """
        await self.resolve_imported_skills_bulk(db, [sub_agent])

    async def resolve_imported_skills_bulk(self, db: AsyncSession, sub_agents: list["SubAgent"]) -> None:
        """Resolve skill references for multiple sub-agents in a single batch query.

        Skills are pinned to their content_hash. If a newer version exists,
        update_available is set and latest_hash is populated.
        """
        # Collect all registry_ids across all agents
        registry_ids: list[str] = []
        for sa in sub_agents:
            if sa.config_version and sa.config_version.skills:
                for s in sa.config_version.skills:
                    if s.registry_id and not s.body:
                        registry_ids.append(s.registry_id)

        if not registry_ids:
            return

        # Deduplicate and batch-fetch
        unique_ids = list(set(registry_ids))
        result = await db.execute(
            text(
                "SELECT id, slug, files, scope, sandbox_required, description, content_hash, visibility, "
                "sub_agent_id FROM skill_registry WHERE id = ANY(:ids)"
            ),
            {"ids": unique_ids},
        )
        registry_map: dict[str, dict] = {}
        for row in result.mappings().all():
            registry_map[str(row["id"])] = {
                "slug": row.get("slug") or "",
                "files": row["files"] or [],
                "scope": row.get("scope") or "standalone",
                "sandbox_required": row.get("sandbox_required", False),
                "description": row.get("description") or "",
                "content_hash": row.get("content_hash") or "",
                "visibility": row.get("visibility"),
                "owner_sub_agent_id": row.get("sub_agent_id"),
            }

        # Activation modes for referenced rows (ADR-0011): a referrer with no activation row
        # is pinned by construction, so only 'following' and bump errors need looking up.
        agent_ids = [sa.id for sa in sub_agents if sa.id is not None]
        mode_map: dict[tuple[int, str], dict] = {}
        if agent_ids:
            mode_result = await db.execute(
                text(
                    "SELECT sub_agent_id, registry_id::text AS registry_id, mode, last_bump_error "
                    "FROM skill_activations WHERE scope = 'sub-agent' "
                    "AND sub_agent_id = ANY(:agent_ids) AND registry_id = ANY(:ids)"
                ),
                {"agent_ids": agent_ids, "ids": unique_ids},
            )
            for row in mode_result.mappings().all():
                mode_map[(row["sub_agent_id"], row["registry_id"])] = {
                    "mode": row["mode"],
                    "last_bump_error": row["last_bump_error"],
                }

        # Identify skills that need pinned versions
        pinned_lookups: set[tuple[str, str]] = set()
        for sa in sub_agents:
            if sa.config_version and sa.config_version.skills:
                for skill in sa.config_version.skills:
                    if (
                        skill.registry_id
                        and not skill.body
                        and skill.registry_id in registry_map
                        and skill.content_hash
                        and skill.content_hash != registry_map[skill.registry_id]["content_hash"]
                    ):
                        pinned_lookups.add((skill.registry_id, skill.content_hash))

        # Batch-fetch pinned versions
        pinned_map: dict[tuple[str, str], dict] = {}
        if pinned_lookups:
            conditions = []
            params: dict = {}
            for i, (sid, shash) in enumerate(pinned_lookups):
                conditions.append(f"(skill_id = :sid_{i} AND content_hash = :hash_{i})")
                params[f"sid_{i}"] = sid
                params[f"hash_{i}"] = shash
            where_clause = " OR ".join(conditions)
            ver_result = await db.execute(
                text(
                    f"SELECT skill_id, content_hash, files, description FROM skill_registry_versions WHERE {where_clause}"
                ),
                params,
            )
            for row in ver_result.mappings().all():
                pinned_map[(str(row["skill_id"]), row["content_hash"])] = {
                    "files": row["files"] or [],
                    "description": row.get("description") or "",
                }

        # Populate all skills in-place
        for sa in sub_agents:
            if sa.config_version and sa.config_version.skills:
                for skill in sa.config_version.skills:
                    if skill.registry_id and not skill.body and skill.registry_id in registry_map:
                        entry = registry_map[skill.registry_id]
                        current_hash = entry["content_hash"]

                        # Populate name from registry slug if not already set
                        if not skill.name and entry["slug"]:
                            skill.name = entry["slug"]

                        # Every row, the agent's OWN included, is pinned to the version's
                        # hash (ADR-0011 for references, ADR-0013 for own skills): the
                        # version is what the agent ran with, and a revert restores it. An
                        # own row differs only in what else is reported: its visibility is
                        # the agent's to change, and it has no activation mode.
                        owns_row = entry["owner_sub_agent_id"] is not None and entry["owner_sub_agent_id"] == sa.id
                        if owns_row:
                            skill.mode = None
                            if entry["visibility"] in ("private", "public"):
                                skill.visibility = entry["visibility"]
                        else:
                            activation = mode_map.get((sa.id, skill.registry_id)) if sa.id is not None else None
                            skill.mode = activation["mode"] if activation else "pinned"
                            skill.bump_error = activation["last_bump_error"] if activation else None
                        use_pinned = (
                            skill.content_hash
                            and skill.content_hash != current_hash
                            and (skill.registry_id, skill.content_hash) in pinned_map
                        )

                        if use_pinned:
                            assert skill.content_hash is not None
                            pinned = pinned_map[(skill.registry_id, skill.content_hash)]
                            files = pinned["files"]
                            if not skill.description and pinned["description"]:
                                skill.description = pinned["description"]
                            skill.update_available = True
                            skill.latest_hash = current_hash
                        else:
                            files = entry["files"]
                            if not skill.description and entry["description"]:
                                skill.description = entry["description"]
                            if skill.content_hash and skill.content_hash != current_hash:
                                # No snapshot for the pinned hash: serve the row's current
                                # body and say so, rather than an empty skill.
                                skill.update_available = True
                                skill.latest_hash = current_hash
                                skill.content_hash = current_hash

                        for f in files:
                            if f.get("path") == "SKILL.md":
                                skill.body = _strip_skill_frontmatter(f.get("content", ""))
                            else:
                                skill.files.append(_skill_file_from_row(f))
                        skill.sandbox_required = entry["sandbox_required"]
                        skill.scope = entry["scope"]

    async def is_embed_bound(self, db: AsyncSession, sub_agent_id: int) -> bool:
        """True when a host publishes this agent's definition (ADR-0006); its skill list is the host's."""
        result = await db.execute(
            text("SELECT 1 FROM sub_agent_embed_bindings WHERE sub_agent_id = :id"),
            {"id": sub_agent_id},
        )
        return result.scalar_one_or_none() is not None

    async def bump_followed_skill(
        self,
        db: AsyncSession,
        actor: User,
        sub_agent_id: int,
        *,
        registry_id: str,
        new_hash: str,
        change_summary: str,
    ) -> int | None:
        """Write one auto-approved version of a FOLLOWING referrer carrying a new skill hash (ADR-0011).

        Built from the referrer's APPROVED DEFAULT version — never a pending draft, which
        would otherwise be promoted unreviewed — with the one skill's ``content_hash``
        replaced and nothing else changed. Approved on the spot, like
        :meth:`publish_managed_version`: the referrer's writer chose to follow, so there is
        no review step here. Returns the new version number, or None when the default
        does not hold the skill or already carries ``new_hash``.

        Raises ``ValueError`` when the agent has no approved default or is embed-bound (its
        skill list belongs to the host and the sync would prune the followed skill).
        """
        await self.repo.lock_for_update(db, sub_agent_id)
        existing = await self.get_sub_agent_by_id(db, sub_agent_id)
        if existing is None or existing.deleted_at is not None:
            raise ValueError(f"Sub-agent {sub_agent_id} not found")
        if existing.default_version is None:
            raise ValueError(f"Sub-agent {sub_agent_id} has no approved default version")
        if await self.is_embed_bound(db, sub_agent_id):
            raise ValueError(f"Sub-agent {sub_agent_id} is embed-bound; its skills are published by the host")

        baseline = existing.config_version
        if baseline is None or baseline.version != existing.default_version:
            approved = await self.get_sub_agent_by_id(db, sub_agent_id, version=existing.default_version)
            baseline = approved.config_version if approved and approved.config_version else None
        if baseline is None:
            raise ValueError(f"Sub-agent {sub_agent_id} default version {existing.default_version} is unreadable")

        updated = False
        bumped_inline = False
        skills: list[SkillDefinition] = []
        for skill in baseline.skills or []:
            if skill.registry_id == registry_id:
                if skill.content_hash == new_hash:
                    return None
                skills.append(skill.model_copy(update={"content_hash": new_hash}))
                updated = True
                bumped_inline = skill.inline
            else:
                skills.append(skill)
        if not updated:
            return None

        # An automatic version never goes past the auto-approve prompt limit (ADR-0012):
        # a followed, inlined skill that grew too long stays behind as a failed bump.
        if bumped_inline and existing.type in (SubAgentType.AUTOMATED, SubAgentType.LOCAL):
            prompt_length = len(baseline.system_prompt or "")
            inlined_length = await self._inlined_skills_length(db, sub_agent_id, skills)
            max_prompt = config.auto_approve.max_system_prompt_length
            if prompt_length + inlined_length > max_prompt:
                raise PromptLimitError(
                    f"inlined skills exceed the auto-approve prompt limit: system prompt {prompt_length} + "
                    f"inlined skills {inlined_length} > {max_prompt} characters; update it by hand for review"
                )

        new_version = await self._write_version_with_skills(db, actor, sub_agent_id, baseline, skills, change_summary)
        release_number = await self.repo.get_next_release_number(db, sub_agent_id)
        await self.repo.approve_version(
            db,
            actor,
            ApprovalContext(
                sub_agent_id=sub_agent_id, version=new_version, action="approve", release_number=release_number
            ),
        )
        return new_version

    async def bump_own_skill(
        self,
        db: AsyncSession,
        actor: User,
        sub_agent_id: int,
        registry_id: str,
        previous_hash: str,
        new_hash: str,
    ) -> OwnerVersion | None:
        """Owner-edit hook (ADR-0013): one config version of the OWNER carrying an own skill's new hash.

        Runs inside the registry edit's transaction, for an edit made outside a config
        save (registry UI, MCP skill tools). Built from the agent's APPROVED DEFAULT, like
        a following bump, so a pending draft is never promoted unreviewed; ``current_version``
        moves past such a draft, which survives as a version. An agent with no approved
        default yet builds from its current version instead.

        The version goes through the normal auto-approve rules with the skills it now
        holds (``_meets_auto_approve_constraints``, inlined bodies included, ADR-0012). An
        AUTOMATED agent over a limit REFUSES the edit (``PromptLimitError`` / ``ValueError``,
        the registry write rolls back with it); any other agent's version is left pending,
        and the agent keeps running the previous content until it is approved. Signed by
        the editor: unlike a following bump, this is the actor's own change.

        An own skill that only a pending current version holds (added in a draft) gets
        a DRAFT version built from that version instead, never approved here: approving
        it would promote the draft's unreviewed changes. Left pinned at the old hash, the
        next config save of the draft would write the old body back over the edit.

        Returns None without writing when no version holds the skill. An edit back to the
        hash the baseline already pins writes nothing either, but a pending current version
        that pins other content for the skill stops being current: ``current_version``
        returns to the baseline, and that is what is returned.

        Raises ``ValueError`` for an embed-bound agent: its host publishes its skills
        (ADR-0006), the edit would never run, and the next sync would overwrite it.
        """
        await self.repo.lock_for_update(db, sub_agent_id)
        existing = await self.get_sub_agent_by_id(db, sub_agent_id)
        if existing is None or existing.deleted_at is not None:
            return None
        if await self.is_embed_bound(db, sub_agent_id):
            raise ValueError(
                f"Sub-agent {sub_agent_id} is embed-bound: its skills are published by its host, edit them there"
            )

        baseline = existing.config_version
        if existing.default_version is not None and (baseline is None or baseline.version != existing.default_version):
            approved = await self.get_sub_agent_by_id(db, sub_agent_id, version=existing.default_version)
            baseline = approved.config_version if approved and approved.config_version else None
        if baseline is None:
            return None

        skills: list[SkillDefinition] = []
        held = False
        slug = ""
        # The summary names what THIS version changes: the baseline's pinned hash, which
        # differs from the row's previous hash after a revert or while a version is pending.
        baseline_hash = previous_hash
        for skill in baseline.skills or []:
            if skill.registry_id == registry_id:
                if skill.content_hash == new_hash:
                    current = existing.config_version
                    if current is None or current.version == baseline.version:
                        return None
                    current_pin = next((c.content_hash for c in current.skills or [] if c.registry_id == registry_id), None)
                    if current_pin is None or current_pin == new_hash:
                        return None
                    # The pending current version pins content the row no longer holds; left
                    # current, approving it would bring that content back.
                    await self.repo.update_current_version(db, actor, sub_agent_id, baseline.version)
                    return OwnerVersion(sub_agent_id=sub_agent_id, version=baseline.version, approved=True)
                skills.append(skill.model_copy(update={"content_hash": new_hash}))
                held = True
                slug = skill.name
                baseline_hash = skill.content_hash or previous_hash
            else:
                skills.append(skill)
        if not held:
            return await self._bump_own_skill_in_draft(db, actor, existing, registry_id, previous_hash, new_hash)
        if not slug:
            slug = await self._skill_slug(db, registry_id)

        inlined_length = await self._inlined_skills_length(db, sub_agent_id, skills)
        if existing.type == SubAgentType.AUTOMATED:
            _validate_automated_constraints(baseline.system_prompt, baseline.mcp_tools, existing.is_public, inlined_length)

        summary = f"Edited skill '{slug}' {baseline_hash[:12]} -> {new_hash[:12]}"
        new_version = await self._write_version_with_skills(db, actor, sub_agent_id, baseline, skills, summary)
        approved_now = existing.type == SubAgentType.AUTOMATED or _meets_auto_approve_constraints(
            existing.type, baseline.system_prompt, baseline.mcp_tools, existing.is_public, inlined_length
        )
        if approved_now:
            release_number = await self.repo.get_next_release_number(db, sub_agent_id)
            await self.repo.approve_version(
                db,
                actor,
                ApprovalContext(
                    sub_agent_id=sub_agent_id, version=new_version, action="approve", release_number=release_number
                ),
            )
        return OwnerVersion(sub_agent_id=sub_agent_id, version=new_version, approved=approved_now)

    async def _bump_own_skill_in_draft(
        self,
        db: AsyncSession,
        actor: User,
        existing: SubAgent,
        registry_id: str,
        previous_hash: str,
        new_hash: str,
    ) -> OwnerVersion | None:
        """The owner-edit hook's case of an own skill that only the pending current version holds.

        Writes a DRAFT that is the current version with the new hash, and never approves
        it: that would promote the draft's other, unreviewed changes.
        """
        current = existing.config_version
        if current is None or current.version == existing.default_version:
            return None
        skills: list[SkillDefinition] = []
        old_hash: str | None = None
        slug = ""
        for skill in current.skills or []:
            if skill.registry_id == registry_id:
                if skill.content_hash == new_hash:
                    return None
                old_hash = skill.content_hash or previous_hash
                slug = skill.name
                skills.append(skill.model_copy(update={"content_hash": new_hash}))
            else:
                skills.append(skill)
        if old_hash is None:
            return None
        slug = slug or await self._skill_slug(db, registry_id)
        summary = f"Edited skill '{slug}' {old_hash[:12]} -> {new_hash[:12]}"
        new_version = await self._write_version_with_skills(db, actor, existing.id, current, skills, summary)
        return OwnerVersion(sub_agent_id=existing.id, version=new_version, approved=False)

    async def _skill_slug(self, db: AsyncSession, registry_id: str) -> str:
        row = await db.execute(text("SELECT slug FROM skill_registry WHERE id = CAST(:id AS uuid)"), {"id": registry_id})
        return row.scalar_one_or_none() or registry_id

    async def _write_version_with_skills(
        self,
        db: AsyncSession,
        actor: User,
        sub_agent_id: int,
        baseline: "SubAgentConfigVersion",
        skills: list[SkillDefinition],
        change_summary: str,
    ) -> int:
        """Write a DRAFT version that is ``baseline`` with ``skills`` swapped in, and make it current.

        MAX(version)+1, not current_version+1: a soft-deleted draft keeps its number under
        UNIQUE(sub_agent_id, version). The caller decides whether to approve it.
        """
        max_version_result = await db.execute(
            text(
                "SELECT COALESCE(MAX(version), 0) FROM sub_agent_config_versions WHERE sub_agent_id = :sub_agent_id"
            ),
            {"sub_agent_id": sub_agent_id},
        )
        new_version = max_version_result.scalar_one() + 1
        await self._create_config_version(
            db,
            actor,
            sub_agent_id,
            new_version,
            change_summary,
            status=SubAgentStatus.DRAFT,
            description=baseline.description,
            model=baseline.model,
            model_tier=baseline.model_tier.value if baseline.model_tier else None,
            system_prompt=baseline.system_prompt,
            agent_url=baseline.agent_url,
            mcp_tools=list(baseline.mcp_tools) if baseline.mcp_tools else [],
            foundry_hostname=baseline.foundry_hostname,
            foundry_client_id=baseline.foundry_client_id,
            foundry_client_secret_ref=baseline.foundry_client_secret_ref,
            foundry_ontology_rid=baseline.foundry_ontology_rid,
            foundry_query_api_name=baseline.foundry_query_api_name,
            foundry_scopes=baseline.foundry_scopes,
            foundry_version=baseline.foundry_version,
            pricing_config=baseline.pricing_config,
            enable_thinking=baseline.enable_thinking,
            thinking_level=baseline.thinking_level,
            skills=skills,
            sandbox_enabled=bool(baseline.sandbox_enabled),
        )
        await self.repo.update_current_version(db, actor, sub_agent_id, new_version)
        return new_version

    async def create_managed_sub_agent(
        self, db: AsyncSession, actor: User, *, name: str, is_public: bool = False
    ) -> int:
        """Create the row of a MANAGED local sub-agent (ADR-0006) with no config version yet.

        ``current_version = 0`` so that the first :meth:`publish_managed_version` writes
        version 1 as the approved default. Does not commit: the caller writes the embed
        binding and publishes in the same transaction, so a failed sync leaves nothing
        behind. Returns the new sub-agent id.
        """
        now = datetime.now(timezone.utc)
        return await self.repo.create(
            db=db,
            actor=actor,
            fields={
                "name": name,
                "owner_user_id": actor.id,
                "type": SubAgentType.LOCAL.value,
                "is_public": is_public,
                "current_version": 0,
                "created_at": now,
                "updated_at": now,
            },
            returning="id",
        )

    async def publish_managed_version(
        self,
        db: AsyncSession,
        actor: User,
        sub_agent_id: int,
        *,
        version_hash: str,
        change_summary: str,
        description: str,
        system_prompt: str,
        mcp_tools: list[str] | None,
        model_tier: str | None,
        enable_thinking: bool | None,
        thinking_level: ThinkingLevel | None,
        skills: list[SkillDefinition],
    ) -> int:
        """Write one new version of a MANAGED sub-agent and make it the approved default.

        Used by embed bindings (ADR-0006): the content was authored and reviewed on the
        host, so there is no draft/review cycle here — the version is approved on the
        spot, signed by ``actor`` (the admin who created the binding). Returns the new
        version number.

        What the host does not publish stays a Nannos-side setting: ``mcp_tools=None``
        keeps the tool list, ``model_tier=None`` keeps model/tier, and thinking is kept
        when both thinking arguments are None. Those are carried forward from the
        APPROVED default version — never from a pending draft, which the sync would
        otherwise promote unreviewed.

        A bound sub-agent whose tool list ends up empty (nothing published, nothing set
        here) is NOT tool-less: the orchestrator gives it every tool the user has, the
        same lazy catalog the general-purpose agent gets (registry ``all_tools``).
        """
        # Before _create_config_version writes the mirrored skill rows: the agent-before-row
        # lock order every version writer keeps (see SubAgentRepository.lock_for_update).
        # It also serializes the MAX(version)+1 below.
        await self.repo.lock_for_update(db, sub_agent_id)
        existing = await self.get_sub_agent_by_id(db, sub_agent_id)
        if existing is None:
            raise LookupError(f"Sub-agent {sub_agent_id} not found")
        baseline = existing.config_version
        if existing.default_version is not None and (baseline is None or baseline.version != existing.default_version):
            approved = await self.get_sub_agent_by_id(db, sub_agent_id, version=existing.default_version)
            baseline = approved.config_version if approved and approved.config_version else baseline

        if mcp_tools is None:
            mcp_tools = list(baseline.mcp_tools) if baseline and baseline.mcp_tools else []
        model: str | None = None
        if model_tier is None and baseline is not None:
            model = baseline.model
            model_tier = baseline.model_tier.value if baseline.model_tier else None
        if enable_thinking is None and thinking_level is None and baseline is not None:
            enable_thinking = baseline.enable_thinking
            thinking_level = baseline.thinking_level

        # MAX(version)+1, not current_version+1: a soft-deleted draft keeps its number under
        # UNIQUE(sub_agent_id, version) while delete_version lowers current_version again,
        # so the next sync would collide on every pass and the binding would never advance.
        max_version_result = await db.execute(
            text("""
                SELECT COALESCE(MAX(version), 0) FROM sub_agent_config_versions
                WHERE sub_agent_id = :sub_agent_id
            """),
            {"sub_agent_id": sub_agent_id},
        )
        new_version = max_version_result.scalar_one() + 1
        await self._create_config_version(
            db,
            actor,
            sub_agent_id,
            new_version,
            change_summary,
            status=SubAgentStatus.DRAFT,
            description=description,
            model=model,
            model_tier=model_tier,
            system_prompt=system_prompt,
            mcp_tools=mcp_tools,
            pricing_config=baseline.pricing_config if baseline else None,
            enable_thinking=enable_thinking,
            thinking_level=thinking_level,
            skills=skills,
            sandbox_enabled=bool(baseline.sandbox_enabled) if baseline else False,
            version_hash=version_hash,
            # The host definition is the authority on provenance, and its skill list is
            # the complete mirrored set for this agent (ADR 0006).
            trust_provenance=True,
            prune_mirrored=True,
        )
        await self.repo.update_current_version(db, actor, sub_agent_id, new_version)
        release_number = await self.repo.get_next_release_number(db, sub_agent_id)
        await self.repo.approve_version(
            db,
            actor,
            ApprovalContext(
                sub_agent_id=sub_agent_id, version=new_version, action="approve", release_number=release_number
            ),
        )
        return new_version

    async def _create_config_version(
        self,
        db: AsyncSession,
        actor: User,
        sub_agent_id: int,
        version: int,
        change_summary: str,
        status: SubAgentStatus = SubAgentStatus.DRAFT,
        description: str | None = None,
        model: str | None = None,
        model_tier: str | None = None,
        system_prompt: str | None = None,
        agent_url: str | None = None,
        mcp_tools: list[str] | None = None,
        foundry_hostname: str | None = None,
        foundry_client_id: str | None = None,
        foundry_client_secret_ref: int | None = None,
        foundry_ontology_rid: str | None = None,
        foundry_query_api_name: str | None = None,
        foundry_scopes: list[str] | None = None,
        foundry_version: str | None = None,
        pricing_config: dict | None = None,
        enable_thinking: bool | None = None,
        thinking_level: ThinkingLevel | None = None,
        skills: list[SkillDefinition] | None = None,
        sandbox_enabled: bool = False,
        version_hash: str | None = None,
        trust_provenance: bool = False,
        prune_mirrored: bool = False,
    ) -> int:
        """Create a new configuration version entry. Returns the new version ID.

        ``version_hash`` is normally derived from content + timestamp. A caller that
        already has a content-addressed identity for the version (embed bindings,
        ADR-0006: ``wk<revision>``) passes it so the orchestrator's caches key on it.
        """
        now = datetime.now(timezone.utc)
        mcp_tools_list = mcp_tools if mcp_tools is not None else []
        skills_list: list[SkillDefinition] = skills if skills is not None else []

        # Persist all skills (custom + imported) to the registry and return refs.
        # Full content lives in the skill_registry table and is resolved on read.
        skill_refs = await self._persist_and_strip_skills(
            db, actor, sub_agent_id, skills_list, trust_provenance=trust_provenance, prune_mirrored=prune_mirrored
        )

        if version_hash is None:
            version_hash = self._generate_version_hash(
                system_prompt, agent_url, mcp_tools_list, skill_refs, sandbox_enabled, now
            )

        return await self.repo.create_config_version(
            db=db,
            actor=actor,
            sub_agent_id=sub_agent_id,
            version=version,
            version_hash=version_hash,
            change_summary=change_summary,
            status=status.value,
            description=description,
            model=model,
            model_tier=model_tier,
            system_prompt=system_prompt,
            agent_url=agent_url,
            mcp_tools=mcp_tools_list,
            foundry_hostname=foundry_hostname,
            foundry_client_id=foundry_client_id,
            foundry_client_secret_ref=foundry_client_secret_ref,
            foundry_ontology_rid=foundry_ontology_rid,
            foundry_query_api_name=foundry_query_api_name,
            foundry_scopes=foundry_scopes,
            foundry_version=foundry_version,
            pricing_config=pricing_config,
            enable_thinking=enable_thinking,
            thinking_level=thinking_level,
            skills=skill_refs,
            sandbox_enabled=sandbox_enabled,
        )

    async def populate_effective_permissions(self, db: AsyncSession, sub_agents: list[SubAgent], user_id: str) -> None:
        """Set ``effective_permission`` on *sub_agents* as *user_id* sees them.

        The listings do this on their own; a single-agent read has to ask for it, so
        that what one caller learns about an agent by id agrees with what another
        learns from the list.
        """
        await self._populate_effective_permissions(db, sub_agents, user_id)

    async def _populate_effective_permissions(self, db: AsyncSession, sub_agents: list[SubAgent], user_id: str) -> None:
        """Compute and set effective_permission for a list of sub-agents.

        Uses a single batch query for group permissions, then resolves per agent:
        - Owner → "owner"
        - Group write/manager role with write resource permission → "write"
        - Public, group read, or embed-activated (ADR-0006) → "read"
        - A resource grant: maintainer or owner → "write", viewer → "read"

        Mutates sub_agents in place.
        """
        if not sub_agents:
            return

        # Fast path: set owner permission
        sub_agent_ids = []
        for sa in sub_agents:
            if sa.owner_user_id == user_id:
                sa.effective_permission = "owner"
            else:
                sub_agent_ids.append(sa.id)

        if not sub_agent_ids:
            return

        # Batch query: get group permissions for all non-owned sub-agents
        query = text("""
            SELECT sap.sub_agent_id, sap.permissions, ugm.group_role
            FROM sub_agent_permissions sap
            JOIN user_group_members ugm ON sap.user_group_id = ugm.user_group_id
            WHERE sap.sub_agent_id = ANY(:sub_agent_ids)
              AND ugm.user_id = :user_id
        """)
        result = await db.execute(query, {"sub_agent_ids": sub_agent_ids, "user_id": user_id})

        # Build a map of sub_agent_id → highest permission
        write_agents: set[int] = set()
        read_agents: set[int] = set()
        for row in result.fetchall():
            sa_id, resource_permissions, group_role = row[0], row[1], row[2]
            if "write" in resource_permissions and check_action_allowed(group_role, "sub_agents", "write"):
                write_agents.add(sa_id)
            if "read" in resource_permissions and check_action_allowed(group_role, "sub_agents", "read"):
                read_agents.add(sa_id)

        # A resource grant (ADR-0019) counts as check_user_permission counts it: maintainer and
        # owner write, viewer reads. The higher of group access and grant wins.
        granted = (
            await granted_roles_for_user(db, user_id, ResourceType.SUB_AGENT, [str(i) for i in sub_agent_ids])
            if await grants_count_for(db, user_id)
            else {}
        )
        for sa_id_text, role in granted.items():
            if ROLE_RANK[role] >= ROLE_RANK[GrantRole.MAINTAINER]:
                write_agents.add(int(sa_id_text))
            else:
                read_agents.add(int(sa_id_text))

        # Assign effective permission (highest wins)
        for sa in sub_agents:
            if sa.effective_permission:
                continue  # Already set (owner)
            if sa.id in write_agents:
                sa.effective_permission = "write"
            elif sa.id in read_agents or sa.is_public or sa.activated_by == ActivationSource.EMBED:
                sa.effective_permission = "read"

    def _row_to_sub_agent_with_version(self, row: Any) -> SubAgent:
        """Convert a database row (with joined version info) to a SubAgent model."""
        owner = SubAgentOwner(
            id=row["owner_user_id"],
            name=f"{row['first_name']} {row['last_name']}",
            email=row["owner_email"],
        )

        # Build config_version if version data is present
        config_version = None
        if row.get("cv_id") is not None:
            config_version = SubAgentConfigVersion(
                id=row["cv_id"],
                sub_agent_id=row["id"],  # sa.id from sub_agents table (equals cv.sub_agent_id)
                version=row["cv_version"],
                version_hash=row.get("cv_version_hash"),
                release_number=row.get("cv_release_number"),
                description=row["cv_description"],
                model=row["cv_model"],
                model_tier=row.get("cv_model_tier"),
                system_prompt=row.get("cv_system_prompt"),
                enable_thinking=row.get("cv_enable_thinking"),
                thinking_level=row.get("cv_thinking_level"),
                agent_url=row.get("cv_agent_url"),
                mcp_tools=row.get("cv_mcp_tools", []),
                foundry_hostname=row.get("cv_foundry_hostname"),
                foundry_client_id=row.get("cv_foundry_client_id"),
                foundry_client_secret_ref=row.get("cv_foundry_client_secret_ref"),
                foundry_client_secret_ssmkey=row.get("cv_foundry_client_secret_ssmkey"),
                foundry_ontology_rid=row.get("cv_foundry_ontology_rid"),
                foundry_query_api_name=row.get("cv_foundry_query_api_name"),
                foundry_scopes=row.get("cv_foundry_scopes"),
                foundry_version=row.get("cv_foundry_version"),
                pricing_config=row.get("cv_pricing_config"),
                skills=row.get("cv_skills", []),
                sandbox_enabled=row.get("cv_sandbox_enabled", False),
                change_summary=row["cv_change_summary"],
                status=row["cv_status"],
                submitted_by_user_id=row.get("cv_submitted_by_user_id"),
                approved_by_user_id=row["cv_approved_by_user_id"],
                approved_at=row["cv_approved_at"],
                rejection_reason=row["cv_rejection_reason"],
                deleted_at=row.get("cv_deleted_at"),
                created_at=row["cv_created_at"],
            )

        return SubAgent(
            id=row["id"],
            name=row["name"],
            owner_user_id=row["owner_user_id"],
            owner=owner,
            owner_status=row.get("owner_status", "active"),
            type=row["type"],
            system_role=row.get("system_role"),
            current_version=row["current_version"],
            default_version=row.get("default_version"),
            config_version=config_version,
            is_public=row.get("is_public", False),
            is_activated=row.get("is_activated", False),
            activated_by=row.get("activated_by"),
            activated_by_groups=row.get("activated_by_groups", []),
            deleted_at=row.get("deleted_at"),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def _row_to_config_version(self, row: Any) -> SubAgentConfigVersionRaw:
        """Convert a database row to a SubAgentConfigVersionRaw model.

        Returns a raw version with typed SkillRefs from JSONB.
        Callers batch-resolve skills and call .to_resolved() to produce
        a SubAgentConfigVersion with complete SkillDefinition objects.
        """
        return SubAgentConfigVersionRaw(
            id=row["id"],
            sub_agent_id=row["sub_agent_id"],
            version=row["version"],
            version_hash=row.get("version_hash"),
            release_number=row.get("release_number"),
            description=row["description"],
            model=row["model"],
            model_tier=row.get("model_tier"),
            system_prompt=row.get("system_prompt"),
            agent_url=row.get("agent_url"),
            mcp_tools=row.get("mcp_tools", []),
            foundry_hostname=row.get("foundry_hostname"),
            foundry_client_id=row.get("foundry_client_id"),
            foundry_client_secret_ref=row.get("foundry_client_secret_ref"),
            foundry_client_secret_ssmkey=row.get("foundry_client_secret_ssmkey"),
            foundry_ontology_rid=row.get("foundry_ontology_rid"),
            foundry_query_api_name=row.get("foundry_query_api_name"),
            foundry_scopes=row.get("foundry_scopes"),
            foundry_version=row.get("foundry_version"),
            pricing_config=row.get("pricing_config"),
            skill_refs=row.get("skills", []),
            sandbox_enabled=row.get("sandbox_enabled", False),
            enable_thinking=row.get("enable_thinking", False),
            thinking_level=row.get("thinking_level", "low"),
            change_summary=row["change_summary"],
            status=row["status"],
            submitted_by_user_id=row.get("submitted_by_user_id"),
            approved_by_user_id=row["approved_by_user_id"],
            approved_at=row["approved_at"],
            rejection_reason=row["rejection_reason"],
            deleted_at=row.get("deleted_at"),
            created_at=row["created_at"],
        )

    async def activate_sub_agent(
        self,
        db: AsyncSession,
        sub_agent_id: int,
        actor: User,
        is_admin: bool = False,
    ) -> bool:
        """Activate a sub-agent for a user.

        User must have read permission on the sub-agent (owner, public, or group member with read).
        Sub-agent must be approved (default_version must be set).

        Returns:
            True if activated successfully, False if already activated

        Raises:
            PermissionError: If user doesn't have read permission
            ValueError: If sub-agent is not approved
        """
        # Check if sub-agent exists and is approved
        sub_agent = await self.get_sub_agent_by_id(db, sub_agent_id)
        if not sub_agent:
            raise ValueError("Sub-agent not found")

        if sub_agent.default_version is None:
            raise ValueError("Sub-agent must be approved before activation")

        # Check if user has read permission (unless admin)
        if not is_admin:
            has_read = await self.check_user_permission(db, sub_agent_id, actor.id, "read", sub_agent=sub_agent)
            if not has_read:
                raise PermissionError("You don't have read permission for this sub-agent")

        # Check if already activated
        check_query = text("""
            SELECT 1 FROM user_sub_agent_activations
            WHERE user_id = :user_id AND sub_agent_id = :sub_agent_id
        """)
        result = await db.execute(check_query, {"user_id": actor.id, "sub_agent_id": sub_agent_id})
        if result.scalar_one_or_none():
            return False  # Already activated

        # Insert activation record with automatic audit
        await self.repo.bulk_activate_sub_agent(db=db, actor=actor, user_ids=[actor.id], sub_agent_id=sub_agent_id)
        await db.commit()
        return True

    async def deactivate_sub_agent(
        self,
        db: AsyncSession,
        sub_agent_id: int,
        actor: User,
    ) -> bool:
        """Deactivate a sub-agent for a user.

        Returns:
            True if deactivated successfully, False if not activated
        """
        # Check if activated first
        check_query = text("""
            SELECT 1 FROM user_sub_agent_activations
            WHERE user_id = :user_id AND sub_agent_id = :sub_agent_id
        """)
        result = await db.execute(check_query, {"user_id": actor.id, "sub_agent_id": sub_agent_id})
        if not result.scalar_one_or_none():
            return False  # Not activated

        # Delete activation record with automatic audit
        await self.repo.bulk_deactivate_sub_agent(db=db, actor=actor, user_ids=[actor.id], sub_agent_id=sub_agent_id)
        await db.commit()
        return True

    async def get_agents_with_group_permissions(
        self,
        db: AsyncSession,
        agent_ids: list[int],
        group_id: int,
    ) -> list[dict[str, Any]]:
        """
        Get sub-agents with their approval status and group permissions.

        This read method encapsulates the complex join logic for validating
        agents in the context of a specific group.

        Args:
            db: Database session
            agent_ids: List of sub-agent IDs to fetch
            group_id: Group ID to check permissions for

        Returns:
            List of dicts with keys: id, name, status, has_permission
        """
        if not agent_ids:
            return []

        query = text("""
            SELECT 
                sa.id, 
                sa.name, 
                COALESCE(cv_default.status, cv_current.status, 'draft') as status,
                (sap.sub_agent_id IS NOT NULL) as has_permission
            FROM sub_agents sa
            LEFT JOIN sub_agent_config_versions cv_default
                ON sa.id = cv_default.sub_agent_id AND sa.default_version = cv_default.version
            LEFT JOIN sub_agent_config_versions cv_current
                ON sa.id = cv_current.sub_agent_id AND sa.current_version = cv_current.version
            LEFT JOIN sub_agent_permissions sap 
                ON sa.id = sap.sub_agent_id AND sap.user_group_id = :group_id
            WHERE sa.id = ANY(:ids)
            AND sa.deleted_at IS NULL
        """)

        try:
            result = await db.execute(
                query,
                {"group_id": group_id, "ids": agent_ids},
            )
            rows = result.mappings().all()

            return [
                {
                    "id": row["id"],
                    "name": row["name"],
                    "status": row["status"],
                    "has_permission": row["has_permission"],
                }
                for row in rows
            ]
        except Exception as e:
            logger.error(f"Failed to get agents with group permissions: {e}")
            raise

    async def get_agent_names(
        self,
        db: AsyncSession,
        agent_ids: list[int],
    ) -> dict[int, str]:
        """
        Get agent names by IDs.

        Args:
            db: Database session
            agent_ids: List of sub-agent IDs

        Returns:
            Dict mapping agent_id to name
        """
        if not agent_ids:
            return {}

        query = text("SELECT id, name FROM sub_agents WHERE id = ANY(:ids) AND deleted_at IS NULL")

        try:
            result = await db.execute(query, {"ids": agent_ids})
            return {row[0]: row[1] for row in result.fetchall()}
        except Exception as e:
            logger.error(f"Failed to get agent names: {e}")
            raise

    async def validate_agents_for_group(
        self,
        db: AsyncSession,
        agent_ids: list[int],
        group_id: int,
    ) -> None:
        """
        Validate that agents exist and group has permissions.

        This encapsulates all sub-agent validation logic for group operations.
        Note: Approval status is NOT validated - non-approved agents can be set
        as defaults, but will only activate once approved.

        Args:
            db: Database session
            agent_ids: List of sub-agent IDs to validate
            group_id: Group ID to check permissions for

        Raises:
            ValueError: If validation fails with specific error message
        """
        if not agent_ids:
            return

        # Get agents with their status and permissions using repository read method
        agents = await self.get_agents_with_group_permissions(db, agent_ids, group_id)

        # Check if all requested agents were found
        if len(agents) != len(agent_ids):
            found_ids = {agent["id"] for agent in agents}
            missing = set(agent_ids) - found_ids
            raise ValueError(f"Sub-agents not found: {missing}")

        # Validate each agent has permissions (approval status no longer checked)
        for agent in agents:
            if not agent["has_permission"]:
                raise ValueError(
                    f"Group does not have permission to sub-agent '{agent['name']}'. Add permissions first."
                )

        logger.info(f"Validated {len(agent_ids)} agents for group {group_id}")
