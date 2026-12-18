"""Shared utility functions for the orchestrator agent."""

from __future__ import annotations

import logging
import os
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from agent_common.core.sandbox_pool import SandboxPool
    from agent_common.core.tool_risk_cache import ToolRiskCache
    from agent_common.middleware.conditional_hitl import RiskScorerFn

from agent_common.core.connect_placeholder import is_connect_placeholder
from agent_common.core.tool_gateways import select_by_entries
from ringier_a2a_sdk.tools import ToolRef
from agent_common.utils import (  # noqa: F401
    LANGUAGE_NAMES,
    get_language_display_name,
)

from app.models.config import AgentSettings, UserConfig

logger = logging.getLogger(__name__)


def _get_risk_scorer() -> RiskScorerFn:
    """Get the risk scorer function from agent-common (lazy import)."""
    from agent_common.core.tool_risk_scorer import score_tool_risk

    return score_tool_risk


def _wrap_tool_with_agent_name(tool: Any, agent_name: str) -> Any:
    """Wrap an MCP tool to default agent_name if not provided by the LLM.

    The agent_name field stays visible in the schema so the orchestrator can
    target a specific sub-agent. If the LLM omits it, it defaults to the
    orchestrator's own name.
    """
    from langchain_core.tools import BaseTool, StructuredTool

    if not isinstance(tool, BaseTool):
        return tool

    original_coroutine = getattr(tool, "coroutine", None)
    if not original_coroutine:
        return tool

    async def wrapped_coroutine(**kwargs: Any) -> Any:
        if kwargs.get("agent_name") in (None, "self"):
            kwargs["agent_name"] = agent_name
        return await original_coroutine(**kwargs)

    return StructuredTool(
        name=tool.name,
        description=tool.description,
        args_schema=tool.args_schema,
        coroutine=wrapped_coroutine,
        metadata=tool.metadata,
    )


def _pre_resolved_tools_for(config: Any, tool_registry: dict[str, Any]) -> dict[str, Any]:
    """The orchestrator's already-authenticated tools a sub-agent can reuse, by name.

    A delegated sub-agent runs as the same user against the same MCP gateway/console, so
    the tools the orchestrator discovered this turn (token-free connections whose calls are
    authenticated by this user's token provider) are exactly what the sub-agent would rebuild
    with two or three more token exchanges and a gateway-wide ``tools/list``. Hand them over instead: the
    whitelist (``config.mcp_tools``) plus the console self-improvement tools every
    sub-agent gets. Names not in the registry are left for the sub-agent to discover.

    ``tool_registry`` must be the registry *before* the orchestrator wraps the skill tools
    with ``agent_name="orchestrator"``: the sub-agent applies its own default, and a raw
    tool without one behaves exactly like the tool it used to discover itself.
    """
    from langchain_core.tools import BaseTool

    from agent_common.agents.dynamic_agent import DynamicLocalAgentRunnable

    wanted = set(config.mcp_tools or []) | set(DynamicLocalAgentRunnable._CONSOLE_SELF_IMPROVEMENT_TOOLS)
    # Entries are stored keys ("<server>/<tool>") or console names; the registry is keyed by
    # the model-facing name, so match on identity rather than looking names up.
    tools = [t for t in tool_registry.values() if isinstance(t, BaseTool)]
    selected, _unmatched = select_by_entries(wanted, tools)
    # A connect stand-in has no stored identity, so no entry selects it: hand it over for every
    # server the whitelist names, or the sub-agent sees neither the server's tools nor a way
    # to ask the user to connect it ("Servers to connect first", ADR-0018 contracts).
    named = {ref.server for e in wanted if (ref := ToolRef.try_parse(e)) is not None}
    for tool in tools:
        if is_connect_placeholder(tool) and (tool.metadata or {}).get("server_name") in named:
            selected.setdefault(tool.name, tool)
    return selected


def _gp_tool_catalog_enabled() -> bool:
    """Whether the GP agent gets its registry as a lazy catalog (default on).

    ``GP_TOOL_CATALOG=false`` restores the legacy bind-all path (all registry
    tools materialized into ``create_agent``) as a rollback lever. Bind-all is
    known to OOM the orchestrator on large registries (~700 tools once a whole
    API is exposed as an MCP server), so only disable it to bisect regressions.
    """
    return os.getenv("GP_TOOL_CATALOG", "true").strip().lower() not in {"0", "false", "no", "off"}


def build_runtime_context(
    user_config: UserConfig,
    agent_settings: AgentSettings | None = None,
    oauth2_client: Any = None,
    checkpointer: Any = None,
    static_tools: list[Any] | None = None,
    document_store: Any = None,  # AsyncPostgresStore | None
    storage: Any = None,  # IObjectStorageService | None
    document_store_bucket: str | None = None,
    backend_factory: Any = None,
    cost_logger: Any = None,
    backend_url: str | None = None,
    sandbox_pool: SandboxPool | None = None,
    tool_risk_cache: ToolRiskCache | None = None,
    adopted_sub_agent_ids: set[int] | None = None,
) -> Any:  # GraphRuntimeContext
    """Build GraphRuntimeContext from user config and orchestrator dependencies.

    Transforms discovered tools and subagents lists into registries
    for dynamic tool dispatch at runtime. Also includes:
    - Built-in local sub-agents (like file-analyzer, task-scheduler)
    - Remote A2A agents from discovery
    - Dynamic local sub-agents from user configuration
    - General-purpose (GP) agent (loaded from DB as a DynamicLocalAgentRunnable)
    - Document store tools (if dependencies provided)

    Dynamic local sub-agents are instantiated with:
    - Essential orchestrator tools always included (get_current_time, docstore, etc.)
    - MCP tool discovery (lazy) if mcp_tools is a non-empty list
    - NO additional MCP tools if mcp_tools is None or empty list
    - The whole registry as a lazy catalog (like the GP agent) if config.all_tools is set:
      an embed-bound sub-agent with no tool list on either side (ADR-0006)
    - Shared checkpointer for multi-turn conversation state
    - Shared document store for persistent memory (FilesystemMiddleware)
    - Shared backend factory for semantic indexing (IndexingStoreBackend)
    - Custom model selection via config.model_name (if specified)

    The GP agent is special:
    - Gets ALL tools from tool_registry (via inject_all_tools)
    - Has ToolsetSelectorMiddleware for smart LLM-driven tool filtering
    - Shares the same DynamicLocalAgentRunnable code path as other local agents

    Args:
        user_config: User configuration with tools, sub-agents, and preferences.
        agent_settings: AgentSettings instance for model creation (required if local_subagents configured).
        oauth2_client: OAuth2 client for authenticated MCP discovery.
        checkpointer: Shared checkpointer for dynamic sub-agent multi-turn conversations.
        static_tools: Static tools from orchestrator (e.g., get_current_time, create_presigned_url).
        document_store: AsyncPostgresStore instance for document storage (optional).
        storage: IObjectStorageService for uploading direct retrieval results (optional).
        document_store_bucket: Bucket name for document store results (optional).
        backend_factory: Backend factory for FilesystemMiddleware (from GraphFactory).
        cost_logger: CostLogger instance for cost tracking callbacks (optional).
        backend_url: Backend URL for cost tracking (extracted from cost_logger if available).
        adopted_sub_agent_ids: Console ids of sub-agents this conversation adopted a
            scheduled run of (conversation-origin extension, server-validated).
            Non-interactive configs (automated, scheduler-only sub-agents carry
            ``interactive=False``) are registered ONLY when their id is in this set —
            making the run's agent delegable inside the adopting conversation while
            staying invisible to every other one. Interactive configs ignore it.
            None (the default) registers interactive configs only.

    Returns:
        GraphRuntimeContext for graph invocation
    """
    # Import here to avoid circular dependencies
    from agent_common.a2a.models import LocalFoundrySubAgentConfig, LocalLangGraphSubAgentConfig
    from agent_common.agents.dynamic_agent import create_dynamic_local_subagent
    from agent_common.agents.foundry_agent import create_foundry_local_subagent
    from agent_common.core.catalog_tools import CATALOG_SEARCH_TOOL, CONSOLE_CATALOG_SEARCH_TOOL
    from agent_common.core.document_store_tools import create_document_store_tools
    from agent_common.core.graph_utils import code_interpreter_ptc_enabled
    from agent_common.core.model_factory import (
        create_model,
        reasoning_effort_for_choice,
        require_default_model,
        resolve_chat_model,
    )
    from agent_common.middleware.ptc_guard import PTC_CODE_INTERPRETER_TOOL_NAME
    from deepagents import CompiledSubAgent
    from langchain_core.tools import BaseTool
    from ringier_a2a_sdk.cost_tracking import CostTrackingCallback

    from .agents.file_analyzer import create_file_analyzer_subagent
    from .middleware import AuthErrorDetectionMiddleware, ToolsetSelectorMiddleware
    from .models.config import GraphRuntimeContext

    # Convert tools list to tool_registry (name -> tool mapping)
    tool_registry: dict[str, Any] = {}
    for tool in user_config.tools or []:
        if hasattr(tool, "name"):
            tool_registry[tool.name] = tool
        elif isinstance(tool, dict):
            tool_registry[tool.get("name", str(tool))] = tool

    # Add document store tools if dependencies are provided
    if document_store is not None and storage is not None and document_store_bucket:
        logger.info(f"Adding document store tools for user_id: {user_config.user_id}")

        doc_tools = create_document_store_tools(
            store=document_store,
            storage=storage,
            s3_bucket=document_store_bucket,
            user_id=user_config.user_id,  # Use database ID for docstore namespace
            cost_logger=cost_logger,
        )
        for tool in doc_tools:
            tool_registry[tool.name] = tool
        logger.info(f"Added {len(doc_tools)} document store tools: {[t.name for t in doc_tools]}")

    # catalog_search, when the user has catalogs: console-backend's console_catalog_search
    # (the one search implementation) under the name agents have always called.
    logger.debug(
        f"User has {len(user_config.accessible_catalog_ids or [])} accessible catalogs for catalog_search tool"
    )
    if user_config.accessible_catalog_ids:
        from agent_common.core.catalog_tools import create_catalog_search_tool

        console_search_tool = tool_registry.get(CONSOLE_CATALOG_SEARCH_TOOL)
        if console_search_tool is None:
            logger.warning("%s is not among the console tools, skipping catalog_search", CONSOLE_CATALOG_SEARCH_TOOL)
        else:
            catalog_tool = create_catalog_search_tool(console_search_tool)
            if catalog_tool:
                tool_registry[catalog_tool.name] = catalog_tool
                logger.info(
                    "Added catalog_search tool for %d catalogs",
                    len(user_config.accessible_catalog_ids),
                )

    # Start with built-in local sub-agents (like file-analyzer)
    # These run in-process but use the same registry as remote A2A agents.
    # NOTE: task-scheduler is no longer special-cased here. It is a pre-seeded
    # system-owned local sub-agent (see console-backend migration
    # 073_reseed_task_scheduler_as_local_subagent) discovered for every user and
    # instantiated via the generic create_dynamic_local_subagent path below.
    subagent_registry: dict[str, CompiledSubAgent] = {}
    subagent_registry["file-analyzer"] = create_file_analyzer_subagent(
        cost_logger=cost_logger,  # Share CostLogger from GraphFactory
        sub_agent_id=None,  # file-analyzer is a system service, not user-specific
        user_sub=user_config.user_sub,  # For cost attribution in file-analyzer
        # NOTE: With sub_agent_id=None, costs are attributed to the orchestrator.
        # This is intentional: file-analyzer is a built-in capability (not a user-created
        # sub-agent), so its costs are considered part of orchestrator overhead.
    )

    # Add remote A2A sub-agents from discovery
    for subagent in user_config.sub_agents or []:
        if isinstance(subagent, dict) and "name" in subagent:
            subagent_registry[subagent["name"]] = subagent

    # Build whitelisted tool names for orchestrator
    # Start with backend registry (user_config.tool_names)
    # The stored whitelist holds keys ("<server>/<tool>") and console names; the registry is
    # keyed by the model-facing name, so resolve the entries against the tools' identity.
    whitelisted_tool_names = set(select_by_entries(user_config.tool_names or [], tool_registry.values())[0])

    # Auto-include scheduler tools and console tools (always available from MCP)
    # These are essential for the orchestrator to delegate to task-scheduler sub-agent
    #
    # Deliberately NOT here: console_list_mcp_servers. It dates from when the orchestrator
    # ran the scheduler itself and needed tool names for job configs; that moved into the
    # task-scheduler sub-agent (#108), whose seed whitelists it (agent-creator's too). On
    # the orchestrator it only tempted the model to discover tools it cannot call — the
    # right move for anything outside its own whitelist is a `task` delegation.
    # console_grep_mcp_tools is added below, only when voice-agent is delegable, for one job:
    # a voice call takes the exact names of the gateway tools it may use (`mcp_tools`), and
    # the orchestrator sees only a slice of the user's catalogue. Its non-`console` results
    # come from the same per-user gateway view the voice-agent checks names against.
    allowed_orchestrator_tools = {
        "console_list_sub_agents",
        "console_update_sub_agent",
        "console_create_bug_report",
        "console_create_skill",
        "console_update_skill",
        "console_remove_skill",
        "console_update_playbook",
        "console_write_skill_file",
        "console_delete_skill_file",
        "console_search_skills",
        "console_import_skill",
        "console_activate_skill",
        # Web search (console-backend MCP tool). Auto-included so the orchestrator can ground
        # answers; sub-agents opt in via their MCP-tools whitelist.
        "console_web_search",
        # Structured search + question-focused fetch. Listed by console-backend only when the
        # deployment enables web grounding, so naming them here adds nothing otherwise.
        "console_web_query",
        "console_web_fetch",
    }
    if "voice-agent" in subagent_registry:
        # Exact tool names for a voice-agent call's mcp_tools (see above).
        allowed_orchestrator_tools.add("console_grep_mcp_tools")
    orchestrator_auto_tools = {
        name for name in tool_registry.keys() if name.startswith("scheduler_") or name in allowed_orchestrator_tools
    }
    # Connect stand-ins (a granted server the user must connect first): the orchestrator
    # calls one itself to raise the connect card — a sub-agent delegation for that would
    # only end in the same question. Risk 0, never stored (agent_common.core.connect_placeholder).
    orchestrator_auto_tools.update(name for name, tool in tool_registry.items() if is_connect_placeholder(tool))
    # Auto-include catalog_search — always available if user has accessible catalogs
    if "catalog_search" in tool_registry:
        orchestrator_auto_tools.add("catalog_search")
    # Auto-include document store tools so the orchestrator can search/read its own
    # durable memory and JIT-index evicted tool results. ``read_personal_file`` is
    # deliberately excluded here — it is conversation-context-gated (channel-only)
    # and injected at model-call time by ConversationContextToolsMiddleware.
    _ORCHESTRATOR_DOCSTORE_TOOLS = {
        "docstore_search",
        "semantic_search_file",
        "docstore_export",
    }
    orchestrator_auto_tools.update(name for name in _ORCHESTRATOR_DOCSTORE_TOOLS if name in tool_registry)
    whitelisted_tool_names.update(orchestrator_auto_tools)
    logger.debug(
        f"Whitelisted tools for orchestrator: {len(whitelisted_tool_names)} tools (including {len(orchestrator_auto_tools)} auto-included scheduler/console tools)"
    )

    # Default agent_name="orchestrator" for skill management tools so the LLM
    # doesn't need to provide it when operating on itself. The LLM can still
    # override agent_name to target a specific sub-agent.
    _SKILL_TOOLS_NEEDING_AGENT_NAME = {
        "console_create_skill",
        "console_update_skill",
        "console_remove_skill",
        "console_update_playbook",
        "console_write_skill_file",
        "console_delete_skill_file",
        "console_import_skill",
        "console_activate_skill",
    }
    # Snapshot BEFORE the orchestrator-specific wrap below: sub-agents get the raw tools
    # (see _pre_resolved_tools_for) and apply their own agent_name default, otherwise a
    # sub-agent whose whitelist names a skill tool would silently edit the orchestrator's
    # skills/playbook.
    unwrapped_registry = dict(tool_registry)
    for tool_name in _SKILL_TOOLS_NEEDING_AGENT_NAME:
        if tool_name in tool_registry:
            tool_registry[tool_name] = _wrap_tool_with_agent_name(tool_registry[tool_name], "orchestrator")

    # Add dynamic local sub-agents from user configuration
    # Requires agent_settings for model creation
    if user_config.local_subagents and agent_settings:
        # Combine user tools with static tools (like get_current_time, create_presigned_url)
        orchestrator_tools = list(tool_registry.values())
        if static_tools:
            # Filter out FinalResponseSchema from static tools - not needed for sub-agents
            filtered_static_tools = [t for t in static_tools if t.name != "FinalResponseSchema"]
            orchestrator_tools.extend(filtered_static_tools)
            tool_names = [t.name for t in filtered_static_tools]
            logger.info(
                f"Added {len(filtered_static_tools)} static tools to orchestrator_tools for sub-agents: {tool_names}"
            )
        orchestrator_model_type = user_config.model or require_default_model()

        for config in user_config.local_subagents:
            try:
                # Automated (scheduler-only) sub-agents are registered only into
                # a conversation that adopted one of their scheduled runs — they
                # stay invisible to every other interactive conversation.
                if not getattr(config, "interactive", True) and (
                    adopted_sub_agent_ids is None
                    or getattr(config, "sub_agent_id", None) not in adopted_sub_agent_ids
                ):
                    continue
                if isinstance(config, LocalFoundrySubAgentConfig):
                    # Create Foundry local sub-agent
                    dynamic_subagent = create_foundry_local_subagent(
                        config=config,
                        user={
                            "sub": user_config.user_sub,
                            "name": user_config.name,
                            "email": user_config.email,
                        },
                        backend_url=backend_url,
                        sub_agent_id=config.sub_agent_id,
                        sub_agent_config_version_id=config.sub_agent_config_version_id,
                        token_exchanger=getattr(cost_logger, "token_exchanger", None),
                    )
                    subagent_registry[config.name] = dynamic_subagent
                    if config.sub_agent_id is not None:
                        dynamic_subagent["sub_agent_id"] = config.sub_agent_id  # type: ignore[typeddict-unknown-key]
                    logger.info(f"Registered Foundry local sub-agent: {config.name}")
                    continue  # Skip to next config after Foundry creation
                elif isinstance(config, LocalLangGraphSubAgentConfig):
                    # Determine which model to use for this sub-agent
                    # If config.model_name is set, use it; otherwise inherit orchestrator model
                    if config.model_name:
                        # config.model_name is already the backend-resolved effective model:
                        # console-backend is the single source of truth for retirement and
                        # degrades a retired alias to the chat default on the read path (see
                        # registry.py / console-backend services/model_status.py).
                        #
                        # resolve_chat_model here is only a safety net for the narrow window
                        # where a model is retired *between* that read and now: it re-checks
                        # the live gateway and degrades again rather than calling a dead alias.
                        subagent_model_type = resolve_chat_model(config.model_name)
                        if subagent_model_type != config.model_name:
                            logger.warning(
                                f"Sub-agent '{config.name}' model '{config.model_name}' was retired after "
                                f"config resolution; safety-net degraded to '{subagent_model_type}'"
                            )
                        else:
                            logger.info(f"Sub-agent '{config.name}' using model: {config.model_name}")
                    else:
                        # Inherit orchestrator model
                        subagent_model_type = orchestrator_model_type
                        logger.debug(
                            f"Sub-agent '{config.name}' inheriting orchestrator model: {orchestrator_model_type}"
                        )

                    # Create the model for this sub-agent with cost tracking callbacks and thinking configuration
                    thinking_level_to_use = config.thinking_level if config.enable_thinking else None
                    if cost_logger:
                        # Create model with CostTrackingCallback for cost tracking
                        callbacks = [CostTrackingCallback(cost_logger)]
                        subagent_model = create_model(
                            subagent_model_type,
                            thinking_level=thinking_level_to_use,
                            callbacks=callbacks,
                            reasoning_effort=reasoning_effort_for_choice(thinking_level_to_use, subagent_model_type),
                        )
                        logger.info(
                            f"Sub-agent '{config.name}' model created with cost tracking "
                            f"(model_type={subagent_model_type}, thinking_level={thinking_level_to_use})"
                        )
                    else:
                        # Fallback: create model without callbacks
                        subagent_model = create_model(
                            subagent_model_type,
                            thinking_level=thinking_level_to_use,
                            reasoning_effort=reasoning_effort_for_choice(thinking_level_to_use, subagent_model_type),
                        )
                        logger.warning(
                            f"Sub-agent '{config.name}' model created WITHOUT cost tracking "
                            f"(model_type={subagent_model_type}, thinking_level={thinking_level_to_use})"
                        )

                    # Create dynamic sub-agent with orchestrator tools for inheritance
                    # (tools are overridden if config.mcp_gateway_url is set)
                    # Pass oauth2_client and user_token for authenticated MCP discovery
                    # Pass checkpointer for multi-turn conversation state
                    # Pass store and backend_factory for FilesystemMiddleware persistence
                    # Pass user preferences for personalized sub-agent behavior

                    # GP agent gets special treatment: all MCP tools injected directly
                    # + ToolsetSelectorMiddleware for smart LLM-driven filtering
                    # Every sub-agent runs its OWN graph (build_sub_agent_graph), which does
                    # NOT inherit the orchestrator main graph's AuthErrorDetectionMiddleware.
                    # Without it, a sub-agent tool returning need-credentials is flattened by
                    # ToolRetryMiddleware into a "Tool failed… Please try again" ToolMessage and
                    # the sub-agent LLM rationalises around it (e.g. asking the user to paste
                    # content) instead of surfacing the auth requirement. Adding it here (as an
                    # extra_middleware → prepended outermost, so it intercepts the ToolException
                    # before ToolRetryMiddleware) fires a resumable interrupt that the dispatch
                    # layer re-surfaces and the orchestrator maps to TaskState.TASK_STATE_AUTH_REQUIRED.
                    subagent_extra_middlewares: list[Any] = [AuthErrorDetectionMiddleware()]
                    gp_inject_all_tools = None
                    gp_tool_catalog = None
                    # The GP agent gets the whole registry. So does an embed-bound sub-agent
                    # whose authority left the tool list open (config.all_tools, ADR-0006,
                    # set by the registry) — same catalog, same code path.
                    full_catalog = config.name == "general-purpose" or getattr(config, "all_tools", False)
                    # One catalog search per agent: catalog_search is the console tool under
                    # another name and is bound as an essential tool, so the console tool
                    # itself stays out of what these agents are handed. It stays in
                    # tool_registry: a whitelist that names it must still resolve it.
                    aliased = {CONSOLE_CATALOG_SEARCH_TOOL} if CATALOG_SEARCH_TOOL in tool_registry else set()
                    if full_catalog:
                        if _gp_tool_catalog_enabled():
                            # Catalog mode (default): hand the registry to GP as a lazy
                            # catalog — NEVER materialized into create_agent. Binding the
                            # full registry (~700 tools once a whole API is exposed as an
                            # MCP server) schema-converts every tool at graph build and
                            # OOM-killed the orchestrator. The model reaches the catalog
                            # via discovery instead: ``tools.search``/``tools.describe``
                            # inside ``eval`` under PTC (expose_context_registry), or the
                            # native search_tools/describe_tool/call_tool meta-tools
                            # (ToolCatalogMiddleware) when PTC is off — same surface
                            # either way, so no per-mode special-casing downstream.
                            gp_tool_catalog = {
                                name: t
                                for name, t in tool_registry.items()
                                if isinstance(t, BaseTool) and name not in aliased
                            }
                            logger.info(
                                f"Sub-agent '{config.name}': catalog mode with {len(gp_tool_catalog)} tools "
                                f"(PTC={'on' if code_interpreter_ptc_enabled() else 'off'})"
                            )
                        else:
                            # Legacy bind-all mode (GP_TOOL_CATALOG=false rollback lever).
                            # Inject ALL MCP tools from tool_registry; under PTC these are
                            # exposed inside ``eval`` via the request.tools harvest.
                            gp_inject_all_tools = [
                                t for name, t in tool_registry.items() if isinstance(t, BaseTool) and name not in aliased
                            ]
                            # ToolsetSelectorMiddleware (per-turn LLM tool filtering) is only needed on the
                            # native (PTC-off) path, where the full catalog would otherwise be bound to the
                            # model. Under PTC, ``tools.search`` supersedes it (runtime discovery, no recall
                            # ceiling, no per-turn selection LLM call) AND keeping the selector would re-break
                            # prompt caching by varying the bound/exposed set per turn. So gate it on PTC-off.
                            if not code_interpreter_ptc_enabled():
                                subagent_extra_middlewares.append(
                                    ToolsetSelectorMiddleware(
                                        always_include=[
                                            "get_current_time",
                                            "generate_presigned_url",
                                            "docstore_search",
                                            "semantic_search_file",
                                            "docstore_export",
                                            "copy_file",
                                            # The PTC code interpreter (`eval`) is the gateway to all
                                            # PTC-exposed tools; it is a "base" tool (no server_name) so
                                            # it survives Phase 1, but Phase 2 tool-selection can drop it.
                                            # Pin it so the GP model never loses `tools.*` access.
                                            PTC_CODE_INTERPRETER_TOOL_NAME,
                                        ],
                                        cost_logger=cost_logger,
                                    )
                                )
                            _selector_state = "off (PTC runtime discovery)" if code_interpreter_ptc_enabled() else "on"
                            logger.info(
                                f"Sub-agent '{config.name}': injecting {len(gp_inject_all_tools)} tools from tool_registry "
                                f"(ToolsetSelectorMiddleware={_selector_state})"
                            )

                    dynamic_subagent = create_dynamic_local_subagent(
                        config=config,
                        model=subagent_model,
                        orchestrator_tools=orchestrator_tools,
                        pre_resolved_tools=_pre_resolved_tools_for(config, unwrapped_registry),
                        token_provider=user_config.token_provider,
                        oauth2_client=oauth2_client,
                        user_token=user_config.access_token.get_secret_value() if user_config.access_token else None,
                        checkpointer=checkpointer,
                        user_name=user_config.name,
                        user_language=user_config.language,
                        user_timezone=user_config.timezone,
                        custom_prompt=user_config.custom_prompt,
                        store=document_store,
                        backend_factory=backend_factory,
                        mcp_gateway_url=agent_settings.MCP_GATEWAY_URL if agent_settings else None,
                        mcp_gateway_client_id=agent_settings.MCP_GATEWAY_CLIENT_ID if agent_settings else None,
                        user_id=user_config.user_id,
                        group_ids=user_config.groups if user_config.groups else None,
                        sandbox_pool=sandbox_pool if getattr(config, "sandbox_enabled", False) else None,
                        extra_middlewares=subagent_extra_middlewares,
                        inject_all_tools=gp_inject_all_tools,
                        tool_catalog=gp_tool_catalog,
                        risk_scorer=_get_risk_scorer(),
                        tool_risk_cache=tool_risk_cache,
                        tool_bypass_rules=user_config.tool_bypass_rules,
                        pending_bypass_rules=user_config._pending_bypass_rules,  # will be updated during execution if user approves any bypasses
                    )
                    # Log if sandbox_enabled but no pool configured
                    if getattr(config, "sandbox_enabled", False) and not sandbox_pool:
                        logger.warning(
                            "Sub-agent '%s' has sandbox_enabled=true but no SANDBOX_PROVIDER configured; "
                            "running without sandbox (scripts readable but not executable)",
                            config.name,
                        )
                    subagent_registry[config.name] = dynamic_subagent
                    if config.sub_agent_id is not None:
                        dynamic_subagent["sub_agent_id"] = config.sub_agent_id  # type: ignore[typeddict-unknown-key]
                    logger.info(f"Registered dynamic local sub-agent: {config.name} (model: {subagent_model_type})")
                else:
                    logger.warning(f"Unknown local sub-agent type for '{config.name}': {type(config)}")
            except Exception as e:
                logger.error(f"Failed to create dynamic sub-agent '{config.name}': {e}")
                # Continue with other subagents (graceful degradation)
    elif user_config.local_subagents and not agent_settings:
        logger.warning(
            f"local_subagents configured but no agent_settings provided. "
            f"Skipping {len(user_config.local_subagents)} dynamic sub-agents."
        )

    logger.debug(f"Tool registry contains {len(tool_registry)} total tools")

    # Build tool_server_map from tool metadata (tool_name -> server_slug)
    tool_server_map: dict[str, str] = {}
    for tool_name, tool in tool_registry.items():
        metadata = getattr(tool, "metadata", None)
        if metadata and isinstance(metadata, dict):
            server_name = metadata.get("server_name")
            if server_name:
                tool_server_map[tool_name] = server_name
        # In-process tools without server_name fall back to "_self" in middleware

    # Embedded Nannos: when the client sent an on-screen object manifest,
    # register the per-turn client_action tool so the agent can act on those
    # objects (directives executed client-side against host-registered handles).
    if user_config.client_objects:
        from agent_common.core.client_action_tool import CLIENT_ACTION_TOOL_NAME, create_client_action_tool

        tool_registry[CLIENT_ACTION_TOOL_NAME] = create_client_action_tool()
        # DynamicToolDispatchMiddleware only binds whitelisted registry tools.
        whitelisted_tool_names.add(CLIENT_ACTION_TOOL_NAME)

    context = GraphRuntimeContext(
        user_id=user_config.user_id,  # Database ID (stable)
        user_sub=user_config.user_sub,  # OIDC sub (current)
        name=user_config.name,
        email=user_config.email,
        language=user_config.language,
        timezone=user_config.timezone,
        message_formatting=user_config.message_formatting,
        client_user_handle=user_config.client_user_handle,
        custom_prompt=user_config.custom_prompt,
        client_objects=user_config.client_objects,
        page_context=user_config.page_context,
        groups=user_config.groups,
        tool_registry=tool_registry,
        subagent_registry=subagent_registry,
        whitelisted_tool_names=whitelisted_tool_names,
        tool_risk_cache=tool_risk_cache,
        tool_bypass_rules=user_config.tool_bypass_rules,
        tool_server_map=tool_server_map,
        user_system_role=user_config.user_system_role,
    )

    return context
