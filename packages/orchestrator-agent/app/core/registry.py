"""Registry service for fetching approved sub-agents from the console backend."""

import asyncio
import logging
import os
from datetime import datetime
from typing import Any

import httpx
from agent_common.a2a.models import LocalFoundrySubAgentConfig, LocalLangGraphSubAgentConfig, LocalSubAgentConfig
from agent_common.core.console_token import ConsoleTokens
from agent_common.core.tool_catalogue import sanitize_tool_name
from agent_common.models.base import ThinkingLevel
from pydantic import BaseModel, Field, ValidationError, field_validator

from .discovery_cache import UserStamps
from .prompt_placeholders import resolve_prompt_placeholders

logger = logging.getLogger(__name__)

# A stored whitelist names tools as console-backend's raw ``tools/list`` did, which may
# differ from the name the catalogue exposes them under (see ``sanitize_tool_name``).
# Normalising the two models that carry a whitelist into this process — user settings and
# a sub-agent's config version — is what lets every consumer downstream (orchestrator
# binding, PTC exposure, sub-agent discovery) compare exposed names and nothing else.
# Assigning it in each model is what registers it: pydantic collects validators from the
# class namespace, so the attribute is never read by name but must exist.
_sanitize_whitelist = field_validator("mcp_tools")(lambda cls, v: [sanitize_tool_name(n) for n in v] if v else v)

# System prompt addendum for playground mode
PLAYGROUND_MODE_ADDENDUM = """

**PLAYGROUND MODE - SINGLE SUB-AGENT TESTING**
You are in playground testing mode. You MUST follow these rules strictly:
1. You have access to ONLY ONE sub-agent: "{subagent_name}"
2. You MUST delegate ALL user requests to this sub-agent
3. Do NOT attempt to handle requests yourself - always use the sub-agent
4. Do NOT use any other sub-agents or tools
5. If the sub-agent cannot handle a request, explain what the sub-agent's capabilities are

This mode is used for testing and validating sub-agent behavior in isolation.
"""


class UserSettings(BaseModel):
    """User settings model for user-editable preferences."""

    user_id: str
    language: str
    timezone: str
    custom_prompt: str | None = None
    mcp_tools: list[str]
    created_at: datetime
    updated_at: datetime
    preferred_model: str | None = None
    enable_thinking: bool | None = None
    thinking_level: ThinkingLevel | None = None
    tool_bypass_rules: dict[str, Any] = Field(default_factory=dict)

    _sanitize_mcp_tools = _sanitize_whitelist

    class Config:
        json_encoders = {datetime: lambda v: v.isoformat()}


class SubAgentConfigVersion(BaseModel):
    """Configuration version data embedded in SubAgent response."""

    id: int | None = None
    sub_agent_id: int | None = None
    version: int
    description: str | None = None  # Agent skill set description - crucial for orchestrator routing
    model: str | None = None  # LLM model to use (e.g., 'gpt-4', 'claude-3-opus')
    # Model lifecycle, resolved by console-backend (single source of truth): effective_model
    # is what to actually run on — equals `model` when registered, the chat default when
    # `model` has been retired. model_retired flags that a substitution happened (for logs).
    model_retired: bool = False
    effective_model: str | None = None
    enable_thinking: bool | None = None  # Enable extended thinking mode
    thinking_level: ThinkingLevel | None = None  # Thinking depth level

    # Configuration data: Local sub-agents use system_prompt, Remote sub-agents use agent_url
    system_prompt: str | None = None  # For local sub-agents: the system prompt
    agent_url: str | None = None  # For remote sub-agents: the URL of the agent
    mcp_tools: list[str] = []  # MCP tool names enabled for this version

    _sanitize_mcp_tools = _sanitize_whitelist

    # Foundry agent configuration
    foundry_hostname: str | None = None
    foundry_client_id: str | None = None
    foundry_client_secret_ssmkey: str | None = None
    foundry_ontology_rid: str | None = None
    foundry_query_api_name: str | None = None
    foundry_scopes: list[str] | None = None  # Stored as TEXT[] in database
    foundry_version: str | None = None

    # Standard skills and sandbox execution
    skills: list = Field(default_factory=list)
    sandbox_enabled: bool = False

    change_summary: str | None = None
    status: str
    approved_by_user_id: str | None = None  # References agent-console backend users.id (database PK)
    approved_at: datetime | None = None
    rejection_reason: str | None = None
    created_at: datetime


class SubAgent(BaseModel):
    """
    Sub-agent model matching the normalized backend response.

    Metadata (name, owner, type) comes from sub_agents table.
    Configuration data comes from the embedded config_version.
    """

    id: int
    name: str
    owner_user_id: str  # References agent-console backend users.id (database PK)
    type: str
    current_version: int = 1
    default_version: int | None = None
    config_version: SubAgentConfigVersion | None = None  # Embedded version data
    effective_permission: str | None = None  # User's effective permission (owner/write/read)
    # ADR-0006: present when a host application publishes this sub-agent's definition.
    # Read only for its presence here; the published block lives in console-backend.
    embed_binding: dict[str, Any] | None = None
    created_at: datetime
    updated_at: datetime


class RegistryConfig(BaseModel):
    """Configuration for the registry service."""

    console_backend_url: str = Field(default_factory=lambda: os.getenv("CONSOLE_BACKEND_URL", "http://localhost:5001"))


class User(BaseModel):
    """User model with sub-agents fetched from the registry.

    Note: This model is maintained for backward compatibility but now
    focuses on sub-agents rather than the deprecated DynamoDB-based approach.
    """

    id: str  # Database users.id (stable identifier)
    sub: str  # OIDC sub claim (current identity provider subject - can change with IDP)
    agent_metadata: dict[str, dict[str, Any]] = Field(
        default_factory=dict
    )  # Maps agent_url -> {sub_agent_id, name, description}
    tool_names: list[str] = Field(default_factory=list)  # MCP tool names enabled for orchestrator
    language: str = Field(default_factory=lambda: os.getenv("DEFAULT_LANGUAGE", "en"))  # User's preferred language
    timezone: str = Field(default_factory=lambda: os.getenv("DEFAULT_TIMEZONE", "UTC"))  # User's IANA timezone
    custom_prompt: str | None = None  # User's custom prompt addendum
    local_subagents: list[LocalSubAgentConfig] = Field(default_factory=list)  # Local sub-agents
    catalog_ids: list[str] = Field(default_factory=list)  # Accessible catalog IDs for catalog_search
    sub_agent_config_hash: str | None = None  # Playground mode: version hash for testing
    playground_subagent_name: str | None = None  # Playground mode: name for system prompt
    preferred_model: str | None = None  # User-level preferred model override
    enable_thinking: bool | None = None  # User-level thinking enable override
    thinking_level: ThinkingLevel | None = None  # User-level thinking level override
    system_role: str = "member"  # System role (member, approver, admin)
    tool_bypass_rules: dict[str, Any] = Field(default_factory=dict)  # HITL bypass rules


class RegistryService:
    """Service for fetching approved sub-agents from the console backend.

    This service calls the /api/v1/sub-agents endpoint to retrieve all approved
    sub-agents accessible to the user (owned + group-shared).

    The access token is passed in the Authorization header to authenticate
    the request and determine which sub-agents the user can access.
    """

    def __init__(self, config: RegistryConfig | None = None) -> None:
        """Initialize the registry service.

        Args:
            config: Optional configuration. If None, uses environment defaults.
        """
        self.config = config or RegistryConfig()
        self._client: httpx.AsyncClient | None = None
        # The user's token exchanged for the console's audience (set by the executor once the
        # agent's OAuth client exists); without it tokens are sent as they came (local dev).
        self._console_tokens: ConsoleTokens | None = None

    def set_console_tokens(self, console_tokens: ConsoleTokens) -> None:
        self._console_tokens = console_tokens

    async def _bearer(self, access_token: str) -> str:
        """The token to send console-backend: the user's, exchanged for its audience."""
        if self._console_tokens is None:
            return access_token
        return await self._console_tokens.get(access_token)

    async def _get_client(self) -> httpx.AsyncClient:
        """Get or create the HTTP client."""
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                base_url=self.config.console_backend_url,
                timeout=30.0,
            )
        return self._client

    async def close(self) -> None:
        """Close the HTTP client."""
        if self._client and not self._client.is_closed:
            await self._client.aclose()
            self._client = None

    async def get_sub_agents(
        self,
        client: httpx.AsyncClient,
        headers: dict[str, str],
        user_sub: str,
        sub_agent_config_hash: str | None,
    ) -> list[SubAgent]:
        """Fetch sub-agents from the backend.

        In playground mode, fetches a specific config version by hash.
        Otherwise, fetches all approved sub-agents with their default versions.
        """
        # Playground mode: fetch only the specific config version for testing
        if sub_agent_config_hash is not None:
            response = await client.get(
                f"/api/v1/sub-agents/configs/by-hash/{sub_agent_config_hash}",
                headers=headers,
            )
            if response.status_code == 401:
                logger.warning(f"Authentication failed for playground config hash {sub_agent_config_hash}")
                return []
            if response.status_code == 403:
                logger.warning(f"Access denied for playground config hash {sub_agent_config_hash}")
                return []
            if response.status_code == 404:
                logger.warning(f"Playground config hash {sub_agent_config_hash} not found")
                return []
            if response.status_code != 200:
                logger.error(
                    f"Failed to fetch playground config hash {sub_agent_config_hash}: "
                    f"status={response.status_code}, body={response.text}"
                )
                return []
            data = response.json()
            return [SubAgent.model_validate(data)] if data else []
        else:
            # Normal mode: fetch all approved sub-agents (those with default_version set)
            # Use the /activated endpoint which returns full skill content (body + files)
            response = await client.get(
                "/api/v1/sub-agents/activated",
                headers=headers,
            )

            if response.status_code == 401:
                logger.warning(f"Authentication failed for user {user_sub}, cannot fetch sub-agents")
                return []

            if response.status_code != 200:
                logger.error(
                    f"Failed to fetch sub-agents for user {user_sub}: "
                    f"status={response.status_code}, body={response.text}"
                )
                return []

            data = response.json()
            sub_agents = []
            for item in data.get("items", []):
                # Only include sub-agents that have an approved default version
                if item.get("default_version") is not None and item.get("config_version"):
                    sub_agents.append(SubAgent.model_validate(item))
            return sub_agents

    async def get_user(
        self, user_sub: str, access_token: str | None = None, sub_agent_config_hash: str | None = None
    ) -> User | None:
        """Retrieve approved sub-agents for a user from the console backend.

        Calls GET /api/v1/sub-agents?status=approved to fetch all approved
        sub-agents accessible to the user (owned + group-shared).

        When sub_agent_config_hash is provided, fetches only that specific
        config version for isolated testing (playground mode).

        Args:
            user_sub: The user's OIDC sub claim (subject identifier from identity provider)
            access_token: The user's access token for authentication
            sub_agent_config_hash: Optional config version hash for playground mode testing

        Returns:
            User object with populated agent_metadata and local_subagents, or None on error
        """
        if not access_token:
            logger.warning(f"No access token provided for user {user_sub}, returning empty user")
            return None

        try:
            client = await self._get_client()
            headers = {"Authorization": f"Bearer {await self._bearer(access_token)}"}

            # Fetch user various user-specific data concurrently
            sub_agents, settings, catalog_ids, user_role = await asyncio.gather(
                self.get_sub_agents(client, headers, user_sub, sub_agent_config_hash),
                self._fetch_user_settings(client, headers, user_sub),
                self._fetch_accessible_catalog_ids(client, headers, user_sub),
                self._fetch_user_role(client, headers, user_sub),
            )

            # Convert to User model format with settings
            user = self._to_user(user_sub, sub_agents, settings, catalog_ids)
            user.system_role = user_role

            # Add playground mode info if applicable
            if sub_agent_config_hash is not None and sub_agents:
                sub_agent = sub_agents[0]
                user.sub_agent_config_hash = sub_agent_config_hash
                user.playground_subagent_name = sub_agent.name

                # Add playground mode addendum to custom prompt
                playground_addendum = PLAYGROUND_MODE_ADDENDUM.format(subagent_name=sub_agent.name)
                base_custom_prompt = settings.custom_prompt or ""
                user.custom_prompt = base_custom_prompt + playground_addendum

                logger.info(
                    f"Playground mode: loaded sub-agent '{sub_agent.name}' "
                    f"(config hash: {sub_agent_config_hash}) for user {user_sub}"
                )

            return user

        except httpx.TimeoutException:
            logger.error(f"Timeout fetching sub-agents for user sub {user_sub}")
            return None
        except httpx.RequestError as e:
            logger.error(f"Request error fetching sub-agents for user sub {user_sub}: {e}")
            return None
        except Exception as e:
            logger.error(f"Unexpected error fetching sub-agents for user sub {user_sub}: {e}", exc_info=True)
            return None

    async def get_user_stamps(self, access_token: str | None) -> UserStamps | None:
        """Fetch the user's opaque entitlement and settings versions from the console backend.

        Called once per turn *before* the per-user cache lookups and folded into their keys
        (see ``discovery_cache``), so an entitlement or settings change is picked up on the
        next turn without any push-based invalidation. It sits on the time-to-first-token
        path, so the timeout is tight and it never raises: None means "unknown this turn" and
        the caller falls back to the last known stamps (a degraded console costs at most this
        budget).
        """
        if not access_token:
            return None
        try:
            client = await self._get_client()
            # One budget for the exchange and the read: a slow identity provider must not
            # stretch the turn's time to first token beyond it either.
            async with asyncio.timeout(2.0):
                response = await client.get(
                    "/api/v1/auth/me/entitlement-version",
                    headers={"Authorization": f"Bearer {await self._bearer(access_token)}"},
                )
            if response.status_code != 200:
                logger.warning(f"Failed to fetch entitlement version: status={response.status_code}")
                return None
            body = response.json()
            version = body.get("version")
            if not (isinstance(version, str) and version):
                return None
            settings_version = body.get("settings_version")
            return UserStamps(
                entitlement=version,
                settings=settings_version if isinstance(settings_version, str) and settings_version else None,
            )
        except Exception as e:
            logger.warning(f"Error fetching entitlement version: {e}")
            return None

    async def _fetch_accessible_catalog_ids(
        self, client: httpx.AsyncClient, headers: dict[str, str], user_sub: str
    ) -> list[str]:
        """Fetch IDs of catalogs the user can access."""
        try:
            response = await client.get("/api/v1/catalogs", headers=headers)
            if response.status_code != 200:
                logger.warning(f"Failed to fetch catalogs for user {user_sub}: status={response.status_code}")
                return []
            data = response.json()
            return [item["id"] for item in data.get("items", []) if item.get("id")]
        except Exception:
            logger.exception(f"Error fetching accessible catalogs for user {user_sub}")
            return []

    async def _fetch_user_settings(
        self, client: httpx.AsyncClient, headers: dict[str, str], user_sub: str
    ) -> UserSettings:
        """Fetch user settings from the console backend.

        Args:
            client: The HTTP client
            headers: Request headers with Authorization
            user_sub: The user's subject identifier for logging

        Returns:
            Dictionary with 'language', 'custom_prompt', and 'mcp_tools' keys, or defaults
        """

        response = await client.get("/api/v1/auth/me/settings", headers=headers)
        data = response.json()
        settings_data = data.get("data", {})
        return UserSettings.model_validate(settings_data)

    async def _fetch_user_role(self, client: httpx.AsyncClient, headers: dict[str, str], user_sub: str) -> str:
        """Fetch user's system role from /me endpoint.

        Returns:
            System role string (member, approver, admin). Defaults to 'member' on failure.
        """
        try:
            response = await client.get("/api/v1/auth/me", headers=headers)
            if response.status_code != 200:
                logger.warning(f"Failed to fetch user role for {user_sub}: status={response.status_code}")
                return "member"
            data = response.json()
            return data.get("role", "member")
        except Exception:
            logger.exception(f"Error fetching user role for {user_sub}")
            return "member"

    def _to_user(
        self,
        user_sub: str,
        sub_agents: list[SubAgent],
        settings: UserSettings,
        catalog_ids: list[str] | None = None,
    ) -> User:
        """Convert sub-agents from the backend response to User model format.

        Args:
            sub_agents: List of SubAgent objects from the backend
            settings: UserSettings object with 'language' and 'custom_prompt' attributes
            catalog_ids: List of accessible catalog IDs

        Returns:
            User object with agent_metadata, local_subagents, language, and custom_prompt
        """

        agent_metadata: dict[str, dict[str, Any]] = {}  # Maps agent_url -> {sub_agent_id, name, etc.}
        local_subagents: list[LocalSubAgentConfig] = []

        for sa in sub_agents:
            logger.debug(f"Processing sub-agent '{sa.name}' of type '{sa.type}' for user sub {user_sub}")
            if not sa.config_version:
                continue

            # One malformed sub-agent must not cost the user every other one. A bad
            # `name` (a space, a leading digit) fails LocalLangGraphSubAgentConfig here,
            # and before this guard the ValidationError escaped to get_user's blanket
            # `except Exception`, which returns None — the executor reads that as
            # "user not found" and every turn dies with InvalidParamsError. Skip the
            # offending agent, keep the user.
            try:
                cv = sa.config_version
                if sa.type == "remote":
                    # Remote A2A agents have agent_url at root level
                    agent_url = cv.agent_url
                    if agent_url:
                        # Store metadata for remote agents (sub_agent_id for cost tracking)
                        agent_metadata[agent_url] = {
                            "sub_agent_id": sa.id,
                            "name": sa.name,
                            "description": cv.description,
                        }
                elif sa.type in ("local", "automated"):
                    # Local agents have system_prompt and mcp_tools at root level.
                    # Automated agents share the exact config shape (agent-runner
                    # executes both through the same path) but are for system
                    # scheduling: they carry interactive=False and are registered
                    # into a conversation only when it adopted one of their
                    # scheduled runs (conversation-origin extension).
                    system_prompt = resolve_prompt_placeholders(cv.system_prompt or "")
                    mcp_tools = cv.mcp_tools or []
                    # ADR-0006: an embed-bound sub-agent whose authority published no tool
                    # list, and that has none set on the Nannos side, gets every tool the
                    # user has — the same lazy catalog as the general-purpose agent. Only
                    # "embedded AND empty": a plain sub-agent with an empty list still runs
                    # with the essential tools only.
                    all_tools = sa.embed_binding is not None and not mcp_tools

                    if sa.name and system_prompt:
                        # Run the backend-resolved effective model. When it differs from the
                        # configured model the alias was retired and console-backend degraded it
                        # to the chat default; log it so the substitution is visible.
                        effective_model = cv.effective_model or cv.model
                        if cv.model_retired and effective_model != cv.model:
                            logger.info(
                                f"Sub-agent '{sa.name}' model '{cv.model}' is retired; "
                                f"running on chat default '{effective_model}' (resolved by console-backend)"
                            )
                        local_subagents.append(
                            LocalLangGraphSubAgentConfig(
                                name=sa.name,
                                description=cv.description or f"Local agent: {sa.name}",
                                interactive=sa.type == "local",
                                system_prompt=system_prompt,
                                mcp_tools=mcp_tools if mcp_tools else None,
                                all_tools=all_tools,
                                model_name=effective_model,
                                enable_thinking=cv.enable_thinking,
                                thinking_level=cv.thinking_level,
                                sub_agent_id=sa.id,  # Include console backend ID for tracking
                                # The exact running config version, for precise cost attribution
                                # (falls back to backend default-version derivation when absent).
                                sub_agent_config_version_id=cv.id,
                                skills=cv.skills if cv.skills else [],
                                sandbox_enabled=cv.sandbox_enabled if cv.sandbox_enabled else False,
                                effective_permission=sa.effective_permission,
                            )
                        )
                        logger.debug(
                            f"Added local sub-agent '{local_subagents[-1].model_dump_json()}' for user sub {user_sub}"
                        )
                elif sa.type == "foundry":
                    # Foundry agents have foundry-specific configuration fields
                    if sa.name and cv.foundry_hostname and cv.foundry_query_api_name:
                        local_subagents.append(
                            LocalFoundrySubAgentConfig(
                                name=sa.name,
                                description=cv.description or f"Foundry agent: {sa.name}",
                                sub_agent_id=cv.sub_agent_id,  # Include console backend ID for tracking
                                # The exact running config version, for precise cost attribution
                                # (falls back to backend default-version derivation when absent).
                                sub_agent_config_version_id=cv.id,
                                hostname=cv.foundry_hostname,
                                client_id=cv.foundry_client_id or "",
                                client_secret_ref=cv.foundry_client_secret_ssmkey or "",
                                ontology_rid=cv.foundry_ontology_rid or "",
                                query_api_name=cv.foundry_query_api_name,
                                scopes=cv.foundry_scopes or [],
                                version=cv.foundry_version,
                            )
                        )
                        logger.debug(
                            f"Added Foundry local sub-agent '{local_subagents[-1].model_dump_json()}' for user sub {user_sub}"
                        )
            except ValidationError as e:
                logger.error(
                    f"Skipping sub-agent {sa.id} '{sa.name}' (type {sa.type}) for user sub "
                    f"{user_sub}: its stored config is not valid: {e}"
                )
        logger.debug(
            f"Converted sub-agents for user (sub={user_sub}): {len(agent_metadata)} remote, {len(local_subagents)} local"
        )

        return User(
            id=settings.user_id,
            sub=user_sub,
            agent_metadata=agent_metadata,  # Include metadata for remote agents
            tool_names=settings.mcp_tools,  # MCP tools from user settings
            local_subagents=local_subagents,
            catalog_ids=catalog_ids or [],
            language=settings.language,
            timezone=settings.timezone,
            custom_prompt=settings.custom_prompt,
            preferred_model=settings.preferred_model,
            enable_thinking=settings.enable_thinking,
            thinking_level=settings.thinking_level,
            tool_bypass_rules=settings.tool_bypass_rules,
        )

    async def persist_bypass_rules(
        self,
        access_token: str,
        pending_rules: list[dict[str, Any]],
    ) -> None:
        """Persist pending bypass rules to the console backend.

        Called after a turn completes when the HITL middleware recorded
        bypass approvals in _pending_bypass_rules.

        Args:
            access_token: User's access token for authenticated API call
            pending_rules: List of {"key": "tool::server", "rule": {...}} dicts
        """
        if not pending_rules:
            return

        client = await self._get_client()
        headers = {"Authorization": f"Bearer {await self._bearer(access_token)}"}

        for entry in pending_rules:
            key: str = entry["key"]
            rule: dict[str, Any] = entry["rule"]

            # Parse key into tool_name and server_slug
            parts = key.split("::", 1)
            tool_name = parts[0]
            server_slug = parts[1] if len(parts) > 1 else "_self"

            body: dict[str, Any] = {
                "tool_name": tool_name,
                "server_slug": server_slug,
            }

            if rule.get("bypass_all"):
                body["bypass_all"] = True
            elif rule.get("bypass_patterns"):
                body["bypass_patterns"] = rule["bypass_patterns"]
            else:
                body["bypass_all"] = True

            try:
                response = await client.put(
                    "/api/v1/auth/me/settings/tool-bypass",
                    json=body,
                    headers=headers,
                )
                if response.status_code != 200:
                    logger.warning(f"Failed to persist bypass rule for '{key}': status={response.status_code}")
            except Exception:
                logger.exception(f"Error persisting bypass rule for '{key}'")
