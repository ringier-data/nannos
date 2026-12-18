"""Dynamic Local Agent - User-specific sub-agents with LangGraph execution.

This module provides a mechanism for dynamically provisioning user-specific
sub-agents that run in-process but communicate via the A2A protocol.

Unlike the file-analyzer (simple local agent) or remote A2A agents (network calls),
DynamicLocalAgentRunnable wraps a full LangGraph agent with:
- Custom system prompts (user-configurable)
- MCP tool discovery from the deployment's tool gateways (lazy-loaded on first invocation)
- Optional tool whitelist filtering (mcp_tools from config)
- Standard A2A state responses (completed, input_required, failed)
- Structured output for explicit task state determination (no guessing)

Architecture:
- Inherits from LocalA2ARunnable for A2A protocol compliance
- Lazily creates a LangGraph agent on first invocation
- Discovers tools through the tool-gateway seam (ADR-0018; ``ringier_a2a_sdk.tools``)
- If config.mcp_tools is a non-empty list (``"<server>/<tool>"`` keys and console tool
  names), filters discovered tools by that whitelist
- Otherwise (None or empty list), agent has NO MCP tools (only essential orchestrator tools)
- Uses structured output (SubAgentResponseSchema) for explicit task state

Use Case:
Users can configure personal sub-agents via console backend with custom prompts and optional
tool whitelists, enabling specialized assistants without deploying separate A2A services.
"""

from __future__ import annotations

import logging
import os
from collections.abc import AsyncIterable, Callable, Mapping
from typing import TYPE_CHECKING, Any, Dict, List, Optional, cast

from deepagents import CompiledSubAgent
from deepagents.backends import StateBackend
from deepagents.backends.composite import CompositeBackend
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessageChunk
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool
from langchain_core.utils.function_calling import convert_to_openai_tool
import httpx
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.errors import GraphInterrupt
from langgraph.graph.state import CompiledStateGraph
from langgraph.store.postgres.aio import AsyncPostgresStore
from ringier_a2a_sdk.oauth import OidcOAuth2Client
from ringier_a2a_sdk.tools import (
    CONSOLE_TOOL_PREFIXES,
    GatewayRegistry,
    NannosToolGateway,
    ToolGateway,
    ToolRef,
    UpstreamHeaders,
    entry_matches,
    exchange_scopes_for,
    is_tool_key,
    normalize_tool_entry,
)
from ringier_a2a_sdk.utils.mcp_errors import (
    format_mcp_error,
    is_mcp_transport_error,
    is_retryable_mcp_error,
    log_mcp_gateway_error,
)
from ringier_a2a_sdk.utils.mcp_client import StreamableHttpConnection, mcp_client
from ringier_a2a_sdk.utils.streaming import (
    StreamBuffer,
    StructuredResponseStreamer,
    extract_text_from_content,
)

from agent_common.a2a.base import LocalA2ARunnable, SubAgentInput
from agent_common.a2a.threads import local_sub_agent_thread_id, seal_dangling_tool_calls
from agent_common.a2a.models import LocalLangGraphSubAgentConfig
from agent_common.a2a.stream_events import (
    ActivityLogMeta,
    ArtifactUpdate,
    ClientActionMeta,
    HitlDecisionMeta,
    ErrorEvent,
    IntermediateOutputMeta,
    StreamEvent,
    TaskUpdate,
    WorkPlanMeta,
)
from agent_common.a2a.stream_utils import retrieve_final_state
from agent_common.a2a.structured_response import (
    A2A_PROTOCOL_ADDENDUM,
    StructuredResponseMixin,
    get_response_format,
)
from agent_common.backends.attachments_store import (
    build_attachments_backend_from_blocks,
    collect_attachment_blocks_from_messages,
    set_current_attachments_backend,
)
from agent_common.core.graph_utils import (
    build_sub_agent_graph,
    code_interpreter_ptc_enabled,
    denest_parent_pregel_context,
    isolate_parent_stream_context,
)
from agent_common.core.model_factory import get_model_input_capabilities
from agent_common.core.catalogue_ingest import console_mcp_url, fetch_catalogue
from agent_common.core.hitl_resume import HITL_DECISION_EVENT
from agent_common.core.notify_user_tool import NOTE_KIND, USER_NOTE_EVENT
from agent_common.core.stream_watchdog import watch_stream_with_resume
from agent_common.core.step_budget import (
    DEFAULT_SUB_AGENT_MAX_MODEL_CALLS,
    recursion_limit_for,
    resolve_max_model_calls,
)
from agent_common.core.token_provider import UserTokenProvider, bearer_auth
from agent_common.core.tool_catalog import TOOL_CATALOG_PROMPT_ADDENDUM, ToolCatalogMiddleware
from agent_common.core.tool_catalogue import make_lazy_tool
from ringier_a2a_sdk.auth.need_credentials import NeedCredentials
from agent_common.core.connect_placeholder import GATEWAY_METADATA_KEY, connect_placeholder_tool
from agent_common.core.tool_gateways import (
    default_gateways,
    default_upstream_headers,
    gateway_call,
    gateway_connection,
    listing_upstream_headers,
    select_by_entries,
)
from agent_common.middleware.conversation_context_tools_middleware import ContextGatedTool
from agent_common.utils import get_language_display_name

# Tools that are only meaningful in specific conversation contexts. They are NOT
# carried in any static tool list; ConversationContextToolsMiddleware injects them
# only in the contexts listed here. See agent_common/core/CONTEXT.md (D4/D8).
_CONTEXT_GATED_TOOL_RULES: dict[str, frozenset[str]] = {
    "read_personal_file": frozenset({"channel"}),
}

if TYPE_CHECKING:
    from agent_common.backends.attachments_store import AttachmentsStoreBackend
    from agent_common.core.sandbox_pool import SandboxPool
    from agent_common.core.tool_risk_cache import ToolRiskCache
    from agent_common.middleware.conditional_hitl import RiskScorerFn

logger = logging.getLogger(__name__)

# Sub-agent turn budget — prevents runaway loops when the model ignores tool
# errors and keeps retrying. Counted in **model calls**; the LangGraph
# `recursion_limit` is derived from the compiled graph at the bind site below
# (agent_common/core/step_budget.py), because the super-step cost of a model call
# is the middleware stack's per-call node count and changes whenever that stack
# does.
#
# The default is *not* a conversion of the 75 super-steps it replaces: the exchange
# rate is per-graph, so porting the old number by multiplication would bake in
# exactly the implied rate this is meant to remove. It is set above the
# orchestrator's because a sub-agent is where the tool loop actually runs —
# discovery, retries, several rounds against an MCP server — so it has no business
# being more constrained than the planner that delegates to it. See
# DEFAULT_SUB_AGENT_MAX_MODEL_CALLS, where the three budgets sit together.
#
# Binding at all also matters: langgraph propagates `recursion_limit` into a
# child graph that does not set its own, so without the `with_config` below every
# sub-agent would inherit the orchestrator's.
#: Timeout for one stateless ``tools/list`` POST. Generous: a cold gateway can take
#: seconds to answer, and falling back to an SDK session is slower than waiting.
_CATALOGUE_LIST_TIMEOUT_S = 30.0

SUB_AGENT_MAX_MODEL_CALLS_ENV = "SUB_AGENT_MAX_MODEL_CALLS_PER_TURN"
_SUB_AGENT_MAX_MODEL_CALLS = resolve_max_model_calls(
    SUB_AGENT_MAX_MODEL_CALLS_ENV, DEFAULT_SUB_AGENT_MAX_MODEL_CALLS
)

# Tool-name prefixes served by the console-backend MCP (FastAPI routes tagged
# ``MCP``): the ``console_*`` tools AND the ``scheduler_*`` scheduler tools.
# Everything else is a gateway tool. Single source of truth: ``ringier_a2a_sdk.tools``.
CONSOLE_BACKEND_TOOL_PREFIXES = CONSOLE_TOOL_PREFIXES
#: console-backend's catalog search (the one implementation) and its list of the user's
#: catalogs. The search is an essential tool of every agent the orchestrator hosts, when the
#: user has catalogs (an agent-runner run has it only through its whitelist).
CONSOLE_CATALOG_SEARCH_TOOL = "console_catalog_search"
CONSOLE_LIST_CATALOGS_TOOL = "console_list_catalogs"


def is_console_backend_tool(name: str) -> bool:
    """Return True if ``name`` is served by the console-backend MCP, not a gateway."""
    return name.startswith(CONSOLE_BACKEND_TOOL_PREFIXES)


class _TokenExchangeError(Exception):
    """Marks a failure from exchange_token() as a distinct type, not a string flag.

    _discover_mcp_tools must never degrade a failure exchanging the user's own
    token into the gateway's "temporarily unavailable" path (their credentials,
    not the gateway being down). Routing every exchange_token() call through
    _exchange_token_for (the only place that raises this) makes that invariant
    structural: a future third exchange call site that skips the helper is a
    visible bug (unclassified as auth), not a silently-forgotten flag.

    Always raised as ``raise _TokenExchangeError(...) from original_exc`` —
    callers recover the original via ``__cause__`` for logging/classification,
    then re-raise it bare (not ``from None``) so its own chain stays intact.
    """


class _DiscoveryTarget:
    """One connection a sub-agent lists, and the whitelist entries it can serve."""

    __slots__ = ("name", "gateway", "server", "entries")

    def __init__(self, name: str, gateway: ToolGateway | None, server: str | None, entries: set[str]) -> None:
        self.name = name  # connection name (key of the listing connections)
        self.gateway = gateway  # None: console-backend
        self.server = server  # None: the gateway's aggregate endpoint (legacy names)
        self.entries = entries


def _validate_tool_schema(tool: BaseTool) -> BaseTool:
    """Validate and fix MCP tool schema for OpenAI API compatibility.

    OpenAI requires that if a 'parameters' field is present, it must be a valid
    JSON Schema object with a 'properties' field (even if empty). MCP tools
    sometimes have missing or invalid parameters schemas.

    This validation is critical for streaming SSE responses. If a tool schema
    is invalid, OpenAI returns a 400 error before streaming begins, causing
    the A2A server to return JSON instead of SSE, which breaks A2A clients
    expecting text/event-stream responses.

    This function modifies the tool's args_schema to ensure it has a valid
    parameters structure. Tools without args_schema or with invalid schemas
    are fixed by creating a minimal valid schema.

    Args:
        tool: BaseTool instance from MCP discovery

    Returns:
        Same tool instance (modified in place to fix schema)
    """
    # Import create_model for schema creation
    from pydantic import create_model

    # Check if tool has args_schema
    if not hasattr(tool, "args_schema") or tool.args_schema is None:
        # Create an empty args_schema
        tool.args_schema = create_model(f"{tool.name}Args")
        logger.debug(f"Tool '{tool.name}' had no args_schema, created empty schema")
        return tool

    # Verify the schema by converting to OpenAI format
    tool_dict = convert_to_openai_tool(tool)
    function_dict = tool_dict.get("function", {})
    parameters = function_dict.get("parameters")

    # If parameters is missing, not a dict, or missing properties field, fix it
    if parameters is None or not isinstance(parameters, dict) or "properties" not in parameters:
        # Create an empty args_schema to fix the tool
        tool.args_schema = create_model(f"{tool.name}Args")
        logger.warning(
            f"Tool '{tool.name}' had invalid parameters schema (missing properties field). Fixed with empty schema."
        )

    return tool



def _connect_stand_in(entry: Any) -> bool:
    """Whether a listed tool is the tool-gateway service's connect stand-in (``_meta`` flag)."""
    from ringier_a2a_sdk.tools import CONNECT_FIRST_META_KEY

    meta = getattr(entry, "meta", None)
    return isinstance(meta, dict) and meta.get(CONNECT_FIRST_META_KEY) is True

class DynamicLocalAgentRunnable(StructuredResponseMixin, LocalA2ARunnable):
    """A dynamically configured local sub-agent with full LangGraph capabilities.

    This runnable wraps a LangGraph agent that is lazily created on first invocation.
    It supports:
    - Custom system prompts from user configuration
    - MCP tool discovery from Gatana gateway (lazy-loaded)
    - Optional tool whitelist filtering (config.mcp_tools)
    - Inheritance of orchestrator tools when no whitelist is specified
    - Standard A2A protocol responses (completed, input_required, failed)

    The agent is created lazily to:
    1. Defer MCP tool discovery until the agent is actually used
    2. Allow tool inheritance from orchestrator context at invocation time
    3. Avoid resource consumption for agents that may never be called

    Attributes:
        config: LocalLangGraphSubAgentConfig with name, description, system_prompt, mcp_tools
        model: The LangGraph model to use for the agent
        orchestrator_tools: Essential tools always included (get_current_time, docstore, etc.)
        _agent: Lazily-created LangGraph agent (cached after first creation)
        _discovered_tools: Tools discovered from Gatana MCP gateway (cached after discovery)
    """

    def __init__(
        self,
        config: LocalLangGraphSubAgentConfig,
        model: BaseChatModel,
        orchestrator_tools: Optional[List[BaseTool]] = None,
        oauth2_client: Optional[OidcOAuth2Client] = None,
        user_token: Optional[str] = None,
        checkpointer: Optional[BaseCheckpointSaver] = None,
        user_name: Optional[str] = None,
        user_language: Optional[str] = None,
        user_timezone: Optional[str] = None,
        custom_prompt: Optional[str] = None,
        sub_agent_id: Optional[int] = None,
        store: Optional[AsyncPostgresStore] = None,
        backend_factory: Optional[Any] = None,
        mcp_gateway_url: Optional[str] = None,
        mcp_gateway_client_id: Optional[str] = None,
        console_backend_client_id: Optional[str] = None,
        user_id: Optional[str] = None,
        group_ids: Optional[List[str]] = None,
        sandbox_pool: SandboxPool | None = None,
        extra_middlewares: Optional[List[Any]] = None,
        inject_all_tools: Optional[List[BaseTool]] = None,
        tool_catalog: Optional[dict[str, BaseTool]] = None,
        pre_resolved_tools: Optional[Mapping[str, BaseTool]] = None,
        token_provider: UserTokenProvider | None = None,
        risk_scorer: RiskScorerFn | None = None,
        tool_risk_cache: ToolRiskCache | None = None,
        tool_bypass_rules: dict[str, Any] | None = None,
        pending_bypass_rules: list[dict[str, Any]] | None = None,
        max_model_calls: int | None = None,
        gateways: GatewayRegistry | None = None,
        upstream_headers: UpstreamHeaders | None = None,
    ):
        """Initialize the dynamic local agent runnable.

        Args:
            config: Configuration with name, description, system_prompt, mcp_tools
            model: The LangGraph model to use for the agent
            orchestrator_tools: Essential tools always included (get_current_time, docstore, etc.)
            oauth2_client: OAuth2 client for token exchange (required for MCP tool discovery)
            user_token: User's access token for token exchange (required for MCP tool discovery)
            checkpointer: Shared checkpointer for multi-turn conversation state (e.g., PostgreSQLsaver)
            user_name: User's display name for personalization
            user_language: User's preferred language (ISO 639-1 code)
            user_timezone: User's timezone (IANA timezone name)
            custom_prompt: User's custom prompt addendum
            sub_agent_id: Optional sub_agent ID for tracking agent-created agents
            store: Shared AsyncPostgresStore for document storage (enables FilesystemMiddleware persistence)
            backend_factory: Factory function for creating CompositeBackend (for FilesystemMiddleware)
            mcp_gateway_url: Gatana gateway URL (defaults to MCP_GATEWAY_URL env var); used to
                build the default ``gateways`` when none are given
            mcp_gateway_client_id: Gatana audience (defaults to MCP_GATEWAY_CLIENT_ID env var)
            console_backend_client_id: Console backend OIDC client ID for token exchange (defaults to CONSOLE_BACKEND_CLIENT_ID env var)
            gateways: The deployment's tool gateways (ADR-0018). Default: built from
                ``mcp_gateway_url``/``mcp_gateway_client_id`` plus ``TOOL_GATEWAYS`` from the
                environment.
            upstream_headers: Contract-4 hook adding a user's upstream credential headers to
                each gateway tool call this agent discovers itself (default: the process-wide
                provider, none unless one was installed).
            user_id: User's stable database ID (for playbook loading)
            group_ids: User's group IDs for group playbook loading (all groups)
            extra_middlewares: Optional list of middleware instances to prepend to the standard stack.
            token_provider: Optional per-user UserTokenProvider; exchanges go through it and
                self-discovered tools mint their bearer per call instead of embedding one.
            pre_resolved_tools: Optional name -> tool map of already-authenticated MCP tools
                discovered by the orchestrator for this user; whitelisted names present here
                are reused without any token exchange or ``tools/list`` (missing ones are still
                discovered).
            inject_all_tools: Optional pre-discovered tools to use directly (bypasses MCP discovery).
                When set, these tools are used as the agent's MCP tools without gateway discovery.
            tool_catalog: Optional name -> BaseTool mapping (held by reference) of a large
                pre-discovered catalog exposed via lazy discovery instead of binding. Unlike
                ``inject_all_tools``, catalog tools are NEVER materialized into ``create_agent``
                (per-tool schema conversion over a huge catalog is what OOM-killed the
                orchestrator): under PTC they are exposed inside ``eval`` via the runtime
                context (``expose_context_registry``); without PTC the model reaches them
                through the native ``search_tools``/``describe_tool``/``call_tool`` meta-tools
                (``ToolCatalogMiddleware``). Takes precedence over ``inject_all_tools``.
            risk_scorer: Optional function to score tool calls for conditional HITL.
            tool_risk_cache: Optional cache for tool risk scores to optimize conditional HITL.
            max_model_calls: Model calls this agent may make in one turn, overriding
                SUB_AGENT_MAX_MODEL_CALLS_PER_TURN. A host whose turns are not
                interactive delegations sets its own: an unattended scheduled run gets a
                larger budget than a delegated one precisely because nothing notices it
                stopping a call short and nothing re-delegates it.
            tool_bypass_rules: Optional dict of tool bypass rules for conditional HITL.
            pending_bypass_rules: Optional list of bypass rules that are pending user approval during the current session.
                This object is a reference to UserConfig._pending_bypass_rules and is updated in-place when the user approves bypasses, allowing to collect
                approved bypass rules during execution and persist them after execution finishes.
        """
        self.config = config
        self.model = model
        self.orchestrator_tools = orchestrator_tools or []
        self.oauth2_client = oauth2_client
        self.user_token = user_token
        self.sub_agent_id = sub_agent_id or config.sub_agent_id
        # Exact running config version (for precise gateway cost-attribution). Only
        # LocalLangGraphSubAgentConfig carries it; guard for other config shapes.
        self.sub_agent_config_version_id = getattr(config, "sub_agent_config_version_id", None)
        self.checkpointer = checkpointer
        self.user_name = user_name
        self.user_language = user_language
        self.user_timezone = user_timezone
        self.custom_prompt = custom_prompt
        self.store = store
        self.backend_factory = backend_factory
        self.user_id = user_id
        self.group_ids = group_ids
        self.mcp_gateway_url = mcp_gateway_url or os.getenv("MCP_GATEWAY_URL", "")
        self.mcp_gateway_client_id = mcp_gateway_client_id or os.getenv("MCP_GATEWAY_CLIENT_ID", "gatana")
        # Built on first use: a misconfigured gateway list must fail discovery, not construction.
        self._gateways: GatewayRegistry | None = gateways
        self._upstream_headers: UpstreamHeaders | None = upstream_headers
        self.console_backend_client_id = console_backend_client_id or os.getenv(
            "CONSOLE_BACKEND_CLIENT_ID", "agent-console"
        )
        # An explicit MCP URL is used as given, except that console-backend's own mount path
        # ``/mcp`` gets its trailing slash: the bare path answers 307, which costs a round trip
        # per request and which the stateless listing does not follow.
        explicit = os.getenv("CONSOLE_BACKEND_MCP_URL", "")
        if explicit.endswith("/mcp"):
            explicit += "/"
        self.console_backend_mcp_url = explicit or console_mcp_url(os.getenv("CONSOLE_BACKEND_URL", ""))
        self.sandbox_pool = sandbox_pool
        self.max_model_calls = max_model_calls or _SUB_AGENT_MAX_MODEL_CALLS
        self.extra_middlewares = extra_middlewares
        # Embedded Nannos (ADR-0004): two independent capabilities of a scoped domain
        # agent, both off by default so ordinary/scheduled LOCAL sub-agents are
        # unaffected. Keep them apart — one is about the screen, the other about who
        # the agent is speaking to:
        #   client_action_enabled — may drive on-screen objects: the client_action tool
        #     and the <client_objects> manifest renderer.
        #   embedded_entrypoint   — IS the top-level graph for the turn, with no
        #     orchestrator in front of it, so it owns talking to the user: the
        #     notify_user tool and its prompt guidance.
        # The execute-only invocation sets both; a future user-facing surface with no
        # on-screen objects would set only the second.
        self.client_action_enabled = bool(getattr(config, "client_action_enabled", False))
        self.embedded_entrypoint = bool(getattr(config, "embedded_entrypoint", False))
        self.inject_all_tools = inject_all_tools
        self.tool_catalog = tool_catalog
        # Already-authenticated tools the embedding orchestrator discovered for this same
        # user (name -> tool). Whitelisted / self-improvement names found here are reused
        # as-is — same user, same audience, same token — so a delegation performs no token
        # exchange and no tools/list of its own; only names missing here are discovered.
        self.pre_resolved_tools: Mapping[str, BaseTool] = pre_resolved_tools or {}
        # The user's per-turn-refreshed provider of exchanged MCP bearers (from the embedding
        # orchestrator). When present, this runnable's own exchanges go through it and the
        # tools it discovers itself are built token-free with the provider in the auth slot,
        # exactly like the orchestrator's. Standalone (agent-runner) keeps exchanging directly.
        self.token_provider = token_provider
        self._mcp_auths: dict[str, Any] = {}  # per audience: a run keys its MCP client on the auth
        # Servers this user must connect first, found while listing: a connect stand-in each.
        self._to_connect: dict[str, NeedCredentials] = {}
        self._risk_scorer: RiskScorerFn | None = risk_scorer
        self._tool_risk_cache: ToolRiskCache | None = tool_risk_cache
        self._tool_bypass_rules: dict[str, Any] = tool_bypass_rules if tool_bypass_rules is not None else {}
        self._pending_bypass_rules: list[dict[str, Any]] = (
            pending_bypass_rules if pending_bypass_rules is not None else []
        )
        self._agent: CompiledStateGraph | None = None
        self._discovered_tools: Optional[List[BaseTool]] = None
        self._mcp_discovery_error: Optional[str] = None
        self._resolved_skills: dict = {}
        # Cached intermediate state for per-invocation sandbox graph rebuild
        self._cached_tools: list[BaseTool] | None = None
        self._cached_context_gated_tools: list[ContextGatedTool] = []
        self._cached_system_prompt: str | None = None
        self._cached_response_format: Any = None
        self._cached_hitl_guarded: dict[str, dict] | None = None
        self._cached_effective_backend_factory: Callable | None = None
        #: Cached stand-in graph for checkpoint reads when ``_agent`` is None
        #: (sandbox agents). See ``_graph_for_state``.
        self._state_graph: CompiledStateGraph | None = None

    @property
    def gateways(self) -> GatewayRegistry:
        if self._gateways is None:
            self._gateways = default_gateways(
                gatana_url=self.mcp_gateway_url, gatana_audience=self.mcp_gateway_client_id
            )
        return self._gateways

    @property
    def upstream_headers(self) -> UpstreamHeaders:
        return self._upstream_headers or default_upstream_headers()

    @property
    def name(self) -> str:
        """Return the agent name from configuration."""
        return self.config.name

    @property
    def description(self) -> str:
        """Return the agent description from configuration."""
        return self.config.description

    def get_supported_input_modes(self) -> List[str]:
        """Input modes supported by this dynamic agent.

        Resolution order:
        1. explicit `config.input_modes` (per-sub-agent override), else
        2. the model's `input_modes` from the gateway model_info (declared at model
           registration — the source of truth, incl. for dynamically-registered models), else
        3. text+image safety net.

        Returns:
            List of supported content types (e.g., ["text", "image"])
        """
        if self.config.input_modes:
            return self.config.input_modes
        model_type = self.get_model_type()
        if model_type:
            try:
                return get_model_input_capabilities(model_type)  # type: ignore[arg-type]
            except Exception:
                pass
        return ["text", "image"]

    def get_model_type(self) -> str | None:
        """Return the model type for provider-specific content transforms."""
        return self.config.model_name

    def get_checkpoint_ns(self, input_data: SubAgentInput) -> str:
        """Return checkpoint namespace for this dynamic agent."""
        return f"dynamic-{self.name}"

    def get_thread_id(self, context_id: str, input_data: SubAgentInput) -> str:
        """Build thread_id with dynamic prefix.

        Pattern: {context_id}::dynamic-{agent_name} — the repo-wide convention in
        ``agent_common.a2a.threads``, shared with agent-runner so a scheduled
        run's conversation is the same thread a later delegation continues.
        """
        return local_sub_agent_thread_id(context_id, self.name) if context_id else f"dynamic-{self.name}"

    def _graph_for_state(self) -> CompiledStateGraph:
        """A compiled graph able to read this agent's checkpoint thread.

        ``self._agent`` is None for sandbox agents (``_ensure_agent`` skips
        building it; the sandbox graph is built per invocation). Any compiled
        graph for this agent can read the thread's checkpoint, so a non-sandbox
        graph serves state reads.

        That stand-in is cached: the in-process executor probes for pending
        interrupts before EVERY message (``aget_pending_interrupts``), fresh
        delegations included, so building it per call would put a graph
        compilation on the critical path of every delegation to a sandbox agent.
        A state read touches no backend, which is what makes one instance
        reusable across invocations that each get their own sandboxed graph.
        """
        if self._agent is not None:
            return self._agent
        if self._state_graph is None:
            self._state_graph = self._build_graph(self._cached_effective_backend_factory or StateBackend())
        return self._state_graph

    async def aget_pending_interrupts(self, config: Dict[str, Any]) -> list:
        """The interrupts this agent's thread is parked on (see ``LocalA2ARunnable``).

        The graph runs as a standalone root, so a pause is suppressed into the
        checkpoint rather than raised; this is where the in-process executor
        learns that the next message is an answer, not new work.
        """
        await self._ensure_agent()
        standalone_config = {
            **config,
            "configurable": {**config.get("configurable", {}), "checkpoint_ns": ""},
        }
        state = await self._graph_for_state().aget_state(cast(RunnableConfig, standalone_config))
        return list(state.interrupts) if state and state.interrupts else []

    def get_checkpointer(self, input_data: SubAgentInput) -> Optional[Any]:
        """Return PostgreSQL checkpointer for this dynamic agent."""
        return self.checkpointer

    def get_sub_agent_identifier(self, input_data: SubAgentInput) -> str:
        """Return identifier for cost tracking.

        Uses sub_agent_id if available, otherwise falls back to dynamic-{name}.
        """
        if self.sub_agent_id:
            return str(self.sub_agent_id)
        return f"dynamic-{self.name}"

    def get_sub_agent_config_version_id(self, input_data: SubAgentInput) -> Optional[int]:
        """Return the running config-version id so gateway spend logs attribute to the
        exact version, not the agent's default version."""
        return self.sub_agent_config_version_id

    def _build_preferences_addendum(self) -> str:
        """Build the user preferences addendum for the system prompt.

        TODO: this could also be configured per sub-agent in the future.

        Uses the same logic as UserPreferencesMiddleware to ensure consistency
        between orchestrator and sub-agent behavior.

        Returns:
            Formatted string to append to the system prompt
        """
        preferences_parts: List[str] = []

        # Language preference
        if self.user_language:
            language_name = get_language_display_name(self.user_language)
            preferences_parts.append(
                f"<language>\n"
                f"Respond in {language_name} ({self.user_language}). "
                f"All responses, explanations, and communications should be in {language_name}. "
                f"Technical terms, code, tool names, and API calls should remain in their original form.\n"
                f"</language>"
            )

        # Timezone preference
        if self.user_timezone:
            preferences_parts.append(
                f"<timezone>\n"
                f"The user's timezone is {self.user_timezone}. "
                f"When using the get_current_time tool, pass timezone='{self.user_timezone}' to get times in their local timezone.\n"
                f"</timezone>"
            )

        # Custom prompt addendum from user settings
        if self.custom_prompt:
            preferences_parts.append(f"<custom_instructions>\n{self.custom_prompt}\n</custom_instructions>")

        if not preferences_parts:
            return ""

        addendum = "\n\n<user_preferences>\n" + "\n".join(preferences_parts) + "\n</user_preferences>"

        logger.debug(
            f"DynamicLocalAgentRunnable: Built preferences addendum for {self.name}: "
            f"language={self.user_language}, timezone={self.user_timezone}, "
            f"custom_prompt={'set' if self.custom_prompt else 'none'}"
        )

        return addendum

    async def _build_playbook_addendum(self) -> str:
        """Build the playbook addendum for the system prompt.

        Reads AGENTS.md from both group and personal scopes, plus builds
        a Skills System block listing all resolved skills (default + group + personal).

        Returns:
            Formatted string to append to the system prompt, or empty string if no playbooks
        """
        parts: List[str] = []
        group_content = personal_content = None
        if self.store and self.user_id:
            from agent_common.core.playbook_reader import PlaybookReaderService

            # Load AGENTS.md from group and personal scopes
            group_content, personal_content = await PlaybookReaderService(self.store).read_agents_md(
                user_id=self.user_id,
                agent_name=self.name,
                group_ids=self.group_ids,
            )

        if group_content:
            parts.append(f"<group_playbook>\n{group_content}\n</group_playbook>")

        if personal_content:
            parts.append(f"<personal_playbook>\n{personal_content}\n</personal_playbook>")

        if group_content and personal_content:
            parts.append(
                "<playbook_conflict_resolution>\n"
                "If the personal playbook contradicts the group playbook, follow the personal playbook.\n"
                "</playbook_conflict_resolution>"
            )

        # Skills System block (and the inlined skills, ADR-0012) from resolved skills.
        # Its two sections are markdown headings: a blank line keeps "## Inlined skills"
        # from reading as a continuation of the Available skills list.
        if self._resolved_skills:
            from agent_common.core.load_skill_tool import render_skills_prompt

            parts.append("\n\n".join(render_skills_prompt(self._resolved_skills)))

        if not parts:
            return ""

        return "\n\n" + "\n".join(parts)

    def _build_tool_availability_addendum(self) -> str:
        """Build the tool-availability warning for the system prompt.

        Set when _discover_mcp_tools degraded to zero tools rather than failing
        the turn (see its docstring) — without this, the agent just looks
        silently less capable, with no way to tell the user a gateway is down
        instead of the capability never having existed.

        Deliberately a fixed, parameter-free sentence rather than interpolating
        self._mcp_discovery_error: that text is gateway/exception-controlled
        (a prompt-injection surface at system-prompt privilege), can embed
        internal URLs the model would otherwise be told to relay to the user,
        and varies turn to turn during a flapping gateway — which would
        invalidate the prompt-cache prefix on every degraded turn. The detailed
        message is already logged server-side, in _discover_mcp_tools.

        Returns:
            Formatted string to append to the system prompt, or empty string
        """
        if not self._mcp_discovery_error:
            return ""
        return (
            "\n\n<tool_availability_warning>\n"
            "Some of your integration tools failed to load. "
            "If the user asks for something that would need those tools, tell them the "
            "integration is temporarily unavailable due to a backend error (don't guess, "
            "improvise, or silently refuse as if the capability never existed).\n"
            "</tool_availability_warning>"
        )

    def _build_self_improvement_addendum(self) -> str:
        """Build the self-improvement decision tree for the system prompt.

        Guides the agent on when and how to use skill/playbook tools based on
        its effective permission level and the outcome of conversations.

        Returns:
            Formatted string to append to the system prompt, or empty string
        """
        permission = self.config.effective_permission

        # Build scope guidance based on permission level
        if permission == "owner" or permission == "write":
            scope_guidance = (
                "You have **write** access to this agent's configuration.\n"
                "- Use scope='personal' for quick experiments or user-specific preferences.\n"
                "- Use scope='group' to share improvements with your team.\n"
                "- Skills are created in the registry and activated on your agent automatically."
            )
        elif permission == "read":
            scope_guidance = (
                "You have **read-only** access to this agent's default skills.\n"
                "- Use scope='personal' to save skills/playbooks for the current user only.\n"
                "- Use scope='group' to share improvements with the user's team."
            )
        else:
            scope_guidance = (
                "- Use scope='personal' to save skills/playbooks for the current user.\n"
                "- Use scope='group' to share with the user's team."
            )

        return (
            "\n\n<self_improvement>\n"
            "## Self-Improvement Protocol\n\n"
            "After completing a task, evaluate whether you learned something that should be preserved:\n\n"
            "**When to create a skill** (console_create_skill):\n"
            "- You discovered a multi-step procedure that worked well and could be reused\n"
            "- The user taught you a domain-specific workflow or pattern\n"
            "- You built a solution that required non-obvious steps worth documenting\n"
            "- Note: This creates the skill in the registry AND activates it on your agent\n\n"
            "**When to update a skill** (console_update_skill):\n"
            "- An existing skill's instructions were incomplete or incorrect\n"
            "- You found a better approach than what a skill currently describes\n"
            "- The user corrected your behavior on something a skill covers\n"
            "- Note: This updates the registry and self-updates your activation instantly\n\n"
            "**When to activate an existing skill** (console_activate_skill):\n"
            "- You found a skill in the registry (via console_search_skills) that should be active\n"
            "- A previously deactivated skill needs to be re-enabled\n\n"
            "**When to update the playbook** (console_update_playbook):\n"
            "- The user expressed a preference about how you should behave (tone, format, approach)\n"
            "- You learned a constraint or context that affects future interactions\n"
            "- The user corrected a behavioral pattern (not a skill procedure)\n\n"
            "**When NOT to self-improve**:\n"
            "- One-off tasks with no reusable pattern\n"
            "- The user explicitly said not to remember something\n"
            "- The interaction was routine with no new insights\n\n"
            "### CRITICAL: Act, Don't Just Acknowledge\n"
            'When the user gives you feedback like "improve", "do better next time", '
            '"remember this", or corrects your behavior:\n'
            "- **DO** immediately use console_update_playbook or console_create_skill to persist the learning\n"
            '- **DO NOT** merely say "next time I\'ll..." or "I\'ll remember that" — verbal promises are worthless\n'
            "- If you don't persist the improvement with a tool call, you WILL repeat the same mistake\n"
            "- Treat any behavioral correction as a signal to update your playbook NOW\n\n"
            "### Multi-File Skills\n"
            "Skills can include bundled files (scripts, configs, templates) alongside SKILL.md:\n"
            "- Use console_write_skill_file to add/update files in a skill folder.\n"
            "- Use console_delete_skill_file to remove files from a skill folder.\n"
            "- Files are available at /skills/{skill_name}/{file_path} in the sandbox.\n"
            "- Max 20 files per skill, max 256KB per file, max 3 directory levels.\n"
            "- Good candidates for bundled files: validation scripts, config templates, "
            "JSON schemas, example files.\n\n"
            f"### Scope Selection\n{scope_guidance}\n\n"
            "**Important**: Always use the console_* MCP tools for self-improvement.\n"
            "All self-improvement actions require user approval via HITL interrupt.\n"
            "</self_improvement>"
        )

    async def _exchange_token_for(self, target_client_id: str) -> str:
        """Exchange self.user_token for a token scoped to target_client_id.

        The only place that calls self.oauth2_client.exchange_token() during
        MCP discovery — see _TokenExchangeError for why that matters.
        """
        try:
            if self.token_provider is not None:
                return await self.token_provider.get(target_client_id)
            return await self.oauth2_client.exchange_token(
                subject_token=self.user_token,
                target_client_id=target_client_id,
                requested_scopes=["openid", "profile", "offline_access", *exchange_scopes_for(target_client_id)],
            )
        except Exception as e:
            raise _TokenExchangeError(f"Exchanging token for {target_client_id} failed") from e

    async def _discover_mcp_tools(self) -> List[BaseTool]:
        """Discover tools from MCP servers with authentication.

        Connects to (see ``_build_discovery_connections``):
        - the gateway serving each ``"<server>/<tool>"`` entry, on that server's endpoint
        - Console backend MCP (for console_/scheduler_ names, if any in whitelist)

        This is called lazily on first invocation if config.mcp_tools is set.
        Identifies the user the way the orchestrator's ToolDiscoveryService does (the
        gateway's ``auth_headers``: for Gatana an exchanged bearer).

        If config.mcp_tools is set, only those tools are returned (whitelist filtering).
        The discovered tools override orchestrator tools entirely when whitelist is specified.

        Implements retry logic with exponential backoff for transient errors (502, 503, 504),
        applied uniformly to MCP transport/gateway errors and to exchange_token()
        failures alike (a transient OIDC hiccup gets retried the same as a transient
        gateway one). Once non-retryable or retries are exhausted, the two failure
        classes diverge: a dead/misconfigured MCP transport/gateway (4xx, e.g. a
        disabled Gatana account) degrades gracefully to an empty tool list rather
        than failing the turn — it shouldn't crash embedded execute-only sub-agents
        that depend on this as their only tool source, mirroring
        ToolDiscoveryService.fetch_available_servers. A failure exchanging the
        user's own token is a different failure class (their credentials, not the
        gateway being down) and is NOT degraded — it propagates so the turn fails
        loudly, same as before this degrade path existed.

        Returns:
            List of discovered BaseTool instances (filtered by whitelist if specified),
            or an empty list if MCP transport/gateway discovery fails after retries.

        Raises:
            Exception: If exchanging the user's token fails (the original
                exception, not wrapped) — this is not a gateway/transport error.
        """
        import asyncio

        wanted = set(self.config.mcp_tools or [])

        # Reuse the orchestrator's already-authenticated tools for every entry it holds;
        # only the remainder needs a connection of our own.
        pre_resolved, mcp_tool_names = self._take_pre_resolved(wanted)
        if pre_resolved:
            logger.info(
                f"Reusing {len(pre_resolved)} MCP tools for {self.name} from the orchestrator "
                f"(no token exchange, no tools/list); {len(mcp_tool_names)}/{len(wanted)} entries still to discover"
            )
        if not mcp_tool_names:
            self._mcp_discovery_error = None
            return list(pre_resolved.values())

        logger.info(f"Discovering MCP tools for {self.name}: {sorted(mcp_tool_names)}")

        # Retry parameters
        max_retries = 3
        delay = 1.0

        for attempt in range(max_retries):
            try:
                connections, targets = await self._build_discovery_connections(mcp_tool_names)

                if not connections:
                    logger.warning(f"No MCP connections to establish for {self.name}")
                    return []

                tools = await self._resolve_catalogue_tools(connections, targets)
                logger.info(f"Filtered to {len(tools)} tools based on whitelist for {self.name}")

                # Validate tool schemas to prevent OpenAI API errors
                validated_tools = list(pre_resolved.values()) + [_validate_tool_schema(tool) for tool in tools]

                if attempt > 0:
                    logger.info(f"Successfully discovered MCP tools for {self.name} on attempt {attempt + 1}")
                # Only cleared on an actual successful resolution — not
                # unconditionally at the top of the method — so a call that
                # raises (auth failure, non-transport error) before reaching
                # here leaves a prior degrade's error in place. Otherwise the
                # _ensure_agent guard below would see a cleared error next to
                # still-cached degraded tools and wrongly treat that as
                # "resolved," permanently skipping the retry it's meant to allow.
                self._mcp_discovery_error = None
                return validated_tools

            except Exception as e:
                # A _TokenExchangeError wraps the real failure (from exchange_token
                # via _exchange_token_for) purely to route it through this one
                # except clause structurally — classify/log/retry on the
                # original cause, never the wrapper's own generic message.
                is_auth_exchange_error = isinstance(e, _TokenExchangeError)
                classify_target = e.__cause__ if is_auth_exchange_error else e

                # Check if this is a retryable error
                is_retryable = is_retryable_mcp_error(classify_target)

                if not is_retryable or attempt >= max_retries - 1:
                    if is_auth_exchange_error:
                        # Don't degrade — propagate the original cause (not the
                        # wrapper) so the turn fails loudly, same as before this
                        # degrade path existed for gateway/transport errors (see
                        # docstring). Bare raise, not "from None": preserves
                        # classify_target's own __cause__/__context__ chain intact.
                        logger.error(
                            f"Token exchange failed while discovering MCP tools for {self.name} "
                            f"(attempt {attempt + 1}): {classify_target}"
                        )
                        raise classify_target

                    if not is_mcp_transport_error(classify_target):
                        # Not a gateway/network failure at all — a bug in our own
                        # code (e.g. a tool-schema validation error) raised from
                        # inside this try block. Must not be silently reported to
                        # the user as "temporarily unavailable" forever; crash
                        # loudly like any other programming error.
                        logger.error(
                            f"Unexpected (non-MCP-transport) error discovering MCP tools for {self.name}: {e}"
                        )
                        raise

                    # Non-retryable error or exhausted retries — degrade gracefully
                    # instead of crashing the whole turn (see docstring).
                    error_msg = format_mcp_error(classify_target)
                    if is_retryable:
                        logger.error(
                            f"Failed to discover MCP tools for {self.name} after {attempt + 1} attempts: {error_msg}"
                        )
                    else:
                        logger.error(f"Non-retryable error discovering MCP tools for {self.name}: {classify_target}")
                    log_mcp_gateway_error(logger, classify_target, context=f"for {self.name} ")
                    # Recorded so _ensure_agent can warn the LLM (and, through it,
                    # the user) that some tools are missing — otherwise the agent
                    # just looks silently less capable with no way to explain why.
                    self._mcp_discovery_error = error_msg
                    return []

                # Retryable error - wait and retry
                logger.warning(
                    f"Transient error discovering MCP tools for {self.name} (attempt {attempt + 1}/{max_retries}): "
                    f"{classify_target}. Retrying in {delay:.1f}s..."
                )
                await asyncio.sleep(delay)
                delay *= 2  # Exponential backoff

        # Unreachable today (every branch above returns or raises on the last
        # attempt) — kept as an executable invariant rather than only a
        # comment, so a future change to the loop structure (e.g. a stray
        # `continue`) fails loudly instead of silently returning None into
        # _discovered_tools with _mcp_discovery_error left unset.
        raise AssertionError("unreachable: MCP discovery retry loop exited without returning or raising")

    # Tools that sub-agents always get from console-backend MCP for self-improvement
    _CONSOLE_SELF_IMPROVEMENT_TOOLS = frozenset(
        {
            "console_create_skill",
            "console_update_skill",
            "console_remove_skill",
            "console_activate_skill",
            "console_update_playbook",
            "console_write_skill_file",
            "console_delete_skill_file",
            "console_search_skills",
            "console_import_skill",
        }
    )

    def _take_pre_resolved(self, wanted: set[str]) -> tuple[dict[str, BaseTool], set[str]]:
        """Pick the wanted entries the orchestrator already resolved, as validated private copies.

        Entries are stored keys (``"<server>/<tool>"``) or console names; the orchestrator's
        tools are matched on their identity (``tool_ref``), not their model-facing name.
        Returns ``({model_name: tool}, entries left to discover)``.

        Copies (``model_copy``) because ``_validate_tool_schema`` may rewrite ``args_schema``
        in place and the originals are the orchestrator's live registry entries shared with
        every other consumer this turn.
        """
        candidates = [t for t in self.pre_resolved_tools.values() if isinstance(t, BaseTool)]
        selected, unmatched = select_by_entries(wanted, candidates)
        return {name: _validate_tool_schema(tool.model_copy()) for name, tool in selected.items()}, unmatched

    def _token_source(self) -> Callable[[str], Any] | None:
        """How this agent mints audience tokens for discovery, or ``None`` when it cannot."""
        if self.token_provider is not None or (self.oauth2_client and self.user_token):
            return self._exchange_token_for
        return None

    async def _build_discovery_connections(
        self, entries: set[str]
    ) -> tuple[dict[str, StreamableHttpConnection], list[_DiscoveryTarget]]:
        """The connections needed to resolve ``entries``, each with the entries it can serve.

        * console names (``console_*``, ``scheduler_*``) → console-backend's ``/mcp``;
        * keys (``"<server>/<tool>"``) → that server's endpoint on the gateway serving it;
        * any other name (written before the keys existed and not migrated) → the aggregate
          endpoint of the deployment's gateway, matched by name as before.

        The listing connections carry the user's identity for this request; the tools built
        from them mint it again per call (see ``_resolve_catalogue_tools``).
        """
        token_source = self._token_source()
        connections: dict[str, StreamableHttpConnection] = {}
        targets: list[_DiscoveryTarget] = []

        console_entries = {e for e in entries if not is_tool_key(e) and is_console_backend_tool(e)}
        keyed: dict[str, set[str]] = {}
        legacy: set[str] = set()
        for entry in entries - console_entries:
            ref = ToolRef.try_parse(entry)
            if ref is not None:
                keyed.setdefault(ref.server, set()).add(entry)
            else:
                legacy.add(entry)

        if console_entries and self.console_backend_mcp_url:
            console_headers: dict[str, str] = {}
            if self.oauth2_client and self.user_token:
                console_token = await self._exchange_token_for(self.console_backend_client_id)
                console_headers["Authorization"] = f"Bearer {console_token}"
            elif self.user_token:
                console_headers["Authorization"] = f"Bearer {self.user_token}"
            connections["console"] = StreamableHttpConnection(
                transport="streamable_http",
                url=self.console_backend_mcp_url,
                headers=console_headers if console_headers else None,
            )
            targets.append(_DiscoveryTarget("console", None, None, console_entries))
        elif console_entries:
            logger.warning(f"Console MCP tools requested for {self.name} but CONSOLE_BACKEND_URL not configured")

        if not keyed and not legacy:
            return connections, targets

        if token_source is None:
            logger.warning(
                f"No OAuth2 client or user token available for {self.name}. "
                f"MCP discovery may fail if authentication is required."
            )

        async def _listing_headers(gateway: ToolGateway, server: str | None) -> dict[str, str] | None:
            headers = dict(gateway.endpoint(server).headers)
            if token_source is not None:
                headers.update(await gateway.auth_headers(server, token_source))
            if self.token_provider is not None:
                # The user's upstream credential too, where the gateway needs it to list; on
                # the aggregate endpoint, one header per server of the user's (LiteLLM).
                servers = [server] if server is not None else []
                if server is None and token_source is not None and gateway.forwards_upstream_credentials:
                    servers = [s.slug for s in await gateway.list_servers(token_source)]
                headers.update(
                    await listing_upstream_headers(
                        servers, self.upstream_headers, self.token_provider, taken=headers, needs=self._to_connect
                    )
                )
            return headers or None

        registry = self.gateways
        unrouted: set[str] = set()
        listed_owner: dict[str, ToolGateway] | None = None
        for server, server_entries in sorted(keyed.items()):
            gateway = registry.gateway_for(server)
            if gateway is None and token_source is not None:
                # Several gateways that list their servers dynamically: ask them who serves it.
                if listed_owner is None:
                    listing = await registry.list_servers(token_source)
                    listed_owner = {slug: gw for slug, (gw, _srv) in listing.servers.items()}
                gateway = listed_owner.get(server)
            if gateway is None:
                unrouted |= server_entries
                continue
            name = f"{gateway.name}:{server}"
            connections[name] = StreamableHttpConnection(
                transport="streamable_http",
                url=gateway.endpoint(server).url,
                headers=await _listing_headers(gateway, server),
            )
            targets.append(_DiscoveryTarget(name, gateway, server, server_entries))

        if legacy:
            aggregate = registry.legacy_aggregate()
            if aggregate is None:
                unrouted |= legacy
            else:
                connections[aggregate.name] = StreamableHttpConnection(
                    transport="streamable_http",
                    url=aggregate.endpoint(None).url,
                    headers=await _listing_headers(aggregate, None),
                )
                targets.append(_DiscoveryTarget(aggregate.name, aggregate, None, legacy))

        if unrouted:
            logger.warning(f"No tool gateway serves {sorted(unrouted)} for {self.name}; skipping them")
        return connections, targets

    async def _resolve_catalogue_tools(
        self,
        connections: Mapping[str, Any],
        targets: list[_DiscoveryTarget],
    ) -> List[BaseTool]:
        """Resolve whitelist entries by listing this agent's own connection(s).

        Only entries the orchestrator did not already hand over (``pre_resolved_tools`` — the
        user's own discovered view) reach here. A ``tools/list`` is a per-user view: a gateway
        profile may hide tools of a server from one user and not another, so it is always
        made on this agent's connection with this user's identity and never served from
        another run's listing. Each page is flattened to bytes as it arrives (pydantic objects
        dropped) and every returned tool is a :class:`LazyMcpTool` bound to *this agent's*
        connection — token-free when a token provider is configured (a bearer is minted per
        request in the connection's auth slot, and a gateway call adds the rest of the user's
        identity and upstream credential per call), else carrying this agent's own exchanged
        token (standalone execution).
        """
        tools: list[BaseTool] = []
        provider = self.token_provider
        console_audience = self.console_backend_client_id or "agent-console"

        def bearer_auth_for(audience: str) -> Any:
            assert provider is not None
            # One per audience: a run keys its MCP client on the auth, so one client per server.
            return self._mcp_auths.setdefault(audience, bearer_auth(provider, audience))

        def _gateway_call(target: _DiscoveryTarget) -> Any:
            if target.gateway is None:  # console: the connection carries everything
                return None
            return gateway_call(
                target.gateway,
                target.server,
                provider.get if provider is not None else None,
                upstream_headers=self.upstream_headers,
                user_ctx=provider,
            )

        def _call_connection(target: _DiscoveryTarget, connection: Any) -> Any:
            """The connection tools keep: the listing one, minus the identity a provider re-mints."""
            if provider is None or not isinstance(connection, dict):
                return connection
            if target.gateway is None:
                headers = {k: v for k, v in (connection.get("headers") or {}).items() if k.lower() != "authorization"}
                return {**connection, "headers": headers, "auth": bearer_auth_for(console_audience)}
            return gateway_connection(
                target.gateway,
                target.server,
                bearer_auth_for=bearer_auth_for,
                upstream_headers=self.upstream_headers,
                user_ctx=provider,
            )

        # The listing goes through ``fetch_catalogue``, which tries a stateless tools/list
        # POST before opening an SDK session and remembers per URL whether that worked.
        # Both paths hit the same URL with the same identity, so the per-user view is
        # identical; the stateless one just skips the handshake and the pydantic parse.
        # It matters most on a cold start with nothing cached — a scheduled run is
        # entirely cold starts — which is why this is shared rather than living in the
        # service that noticed it first.
        async with httpx.AsyncClient(timeout=_CATALOGUE_LIST_TIMEOUT_S) as http_client:
            for target in targets:
                if target.server is not None and target.server in self._to_connect:
                    # The user must connect it first: one stand-in that asks them to, no listing.
                    server = target.server
                    tools.append(
                        connect_placeholder_tool(
                            server,
                            self._to_connect[server],
                            recheck=(lambda server=server: self.upstream_headers(server, provider))
                            if self.upstream_headers is not None
                            else None,
                        )
                    )
                    continue
                connection = connections[target.name]
                conn = connection if isinstance(connection, dict) else {}
                catalogue = await fetch_catalogue(
                    server_slug=target.server or target.name,
                    url=conn.get("url", ""),
                    headers=conn.get("headers"),
                    http_client=http_client if conn.get("url") else None,
                    session_factory=lambda connection=connection: mcp_client(connection),
                )
                call = _gateway_call(target)
                # One connection, so one auth, per server: a run's client is keyed on it.
                call_connection = _call_connection(target, connection)
                normalized = {normalize_tool_entry(e) for e in target.entries}
                for entry in catalogue.tools.values():
                    ref = (
                        target.gateway.tool_ref(target.server, entry.call_name)
                        if target.gateway is not None and target.server is not None
                        else None
                    )
                    if ref is not None and isinstance(target.gateway, NannosToolGateway) and _connect_stand_in(entry):
                        # The tool-gateway's connect stand-in for a server this whitelist names:
                        # kept whatever the entries say, and with no stored identity (Amendment 11).
                        ref = None
                    elif ref is not None:
                        if not any(entry_matches(e, key=ref.key, model_name=entry.name) for e in target.entries):
                            continue
                    elif entry.name not in normalized:
                        continue  # console / aggregate (legacy) targets match by name
                    tools.append(
                        make_lazy_tool(
                            entry,
                            server_name="console" if target.gateway is None else (target.server or target.name),
                            connection=call_connection,
                            tool_ref=ref,
                            gateway_call=call,
                            extra_metadata={GATEWAY_METADATA_KEY: target.gateway.name} if target.gateway is not None else None,
                        )
                    )
        wanted = sum(len(t.entries) for t in targets)
        logger.info("Resolved %d MCP tools for %d entries of %s via tools/list", len(tools), wanted, self.name)
        return tools

    def _wrap_with_agent_name(self, tool: BaseTool) -> BaseTool:
        """Wrap a tool to auto-inject agent_name, hiding it from the LLM schema.

        The sub-agent's name is injected automatically so the LLM doesn't
        need to guess or hallucinate it.
        """
        from langchain_core.tools import StructuredTool
        from pydantic import Field as PydanticField
        from pydantic import create_model

        original_coroutine = tool.coroutine
        agent_name = self.name
        auto_inject_fields = {"agent_name"}

        async def wrapped_coroutine(**kwargs):
            kwargs["agent_name"] = agent_name
            return await original_coroutine(**kwargs)

        # Build new schema without auto-injected fields.
        # MCP tools may have a Pydantic model class or a raw dict (JSON schema).
        new_schema = None
        original_schema = tool.args_schema
        if original_schema and isinstance(original_schema, type) and hasattr(original_schema, "model_fields"):
            # Pydantic model class — rebuild without auto-injected fields
            from pydantic_core import PydanticUndefined

            new_fields = {}
            for name, field_info in original_schema.model_fields.items():
                if name in auto_inject_fields:
                    continue
                default = field_info.default if field_info.default is not PydanticUndefined else ...
                new_fields[name] = (
                    field_info.annotation,
                    PydanticField(
                        default=default,
                        description=field_info.description,
                    ),
                )
            new_schema = create_model(f"{original_schema.__name__}Wrapped", **new_fields)
        elif isinstance(original_schema, dict):
            # Raw JSON schema dict — remove auto-injected fields from properties/required
            import copy

            new_schema = copy.deepcopy(original_schema)
            props = new_schema.get("properties", {})
            for field_name in auto_inject_fields:
                props.pop(field_name, None)
            required = new_schema.get("required", [])
            new_required = [r for r in required if r not in auto_inject_fields]
            if new_required != required:
                new_schema["required"] = new_required

        return StructuredTool(
            name=tool.name,
            description=tool.description,
            args_schema=new_schema,
            coroutine=wrapped_coroutine,
            metadata=tool.metadata,
        )

    async def _discover_console_self_improvement_tools(self) -> List[BaseTool]:
        """Discover self-improvement tools from console-backend MCP.

        Always called (independent of config.mcp_tools) so every sub-agent can
        create/update/remove skills and update playbooks via console-backend.

        Only returns the 4 self-improvement tools; other console_* tools are
        excluded (they come via the orchestrator's tool discovery instead).

        Returns:
            List of discovered self-improvement tools, or empty list on failure.
        """
        if not self.console_backend_mcp_url:
            logger.debug(f"No console backend MCP URL configured for {self.name}, skipping self-improvement tools")
            return []

        wanted = set(self._CONSOLE_SELF_IMPROVEMENT_TOOLS)
        pre_resolved, missing = self._take_pre_resolved(wanted)
        pre_wrapped = [self._wrap_with_agent_name(t) for t in pre_resolved.values()]
        if not missing:
            logger.info(
                f"Reusing {len(pre_wrapped)} console self-improvement tools for {self.name} from the orchestrator"
            )
            return pre_wrapped

        try:
            console_headers: dict[str, str] = {}
            if self.oauth2_client and self.user_token:
                console_token = await self._exchange_token_for(self.console_backend_client_id or "agent-console")
                console_headers["Authorization"] = f"Bearer {console_token}"
            elif self.user_token:
                console_headers["Authorization"] = f"Bearer {self.user_token}"

            connections: dict[str, Any] = {
                "console": StreamableHttpConnection(
                    transport="streamable_http",
                    url=self.console_backend_mcp_url,
                    headers=console_headers if console_headers else None,
                ),
            }
            tools = await self._resolve_catalogue_tools(
                connections, [_DiscoveryTarget("console", None, None, set(missing))]
            )
            validated = [_validate_tool_schema(t) for t in tools]

            # Wrap tools to auto-inject agent_name so the LLM doesn't need to provide it
            wrapped = pre_wrapped + [self._wrap_with_agent_name(t) for t in validated]
            logger.info(f"Discovered {len(wrapped)} console self-improvement tools for {self.name}")
            return wrapped

        except Exception as e:
            logger.warning(
                f"Failed to discover console self-improvement tools for {self.name}: {e}. "
                f"Self-improvement will not be available this session."
            )
            return []

    def _get_effective_tools(self) -> List[BaseTool]:
        """Get the effective tools for this agent.

        Logic:
        - If tool_catalog is set: bind ONLY essential orchestrator tools — the catalog
          stays out of the graph and is reached via discovery (PTC ``eval`` or the
          native catalog meta-tools added by ``ToolCatalogMiddleware``)
        - If inject_all_tools is set: use those directly + essential orchestrator tools
        - If mcp_tools is a non-empty list: use discovered tools + essential orchestrator tools
        - Otherwise (None or empty list): only essential orchestrator tools (NO MCP tools)

        Essential tools always included:
        - get_current_time: For temporal awareness
        - docstore_search: For semantic search over indexed documents
        - read_personal_file: For accessing personal workspace files
        - docstore_export: For exporting files to S3
        - create_presigned_url: For creating S3 presigned URLs
        - console_catalog_search: For searching the user's document catalogs (console-backend's
          tool; the orchestrator leaves it out of orchestrator_tools when the user has none)

        All tools are validated to ensure they have proper OpenAI schema format.

        Returns:
            List of tools to use for the agent
        """
        # Essential orchestrator tools (always included)
        essential_tool_names = [
            "get_current_time",
            "docstore_search",
            "semantic_search_file",
            "docstore_export",
            "create_presigned_url",
            CONSOLE_CATALOG_SEARCH_TOOL,
        ]
        essential_tools = [tool for tool in self.orchestrator_tools if tool.name in essential_tool_names]

        # Catalog mode: bind only the essential core. The catalog itself is never
        # passed to create_agent — schema-converting hundreds of MCP tools at graph
        # build is what OOM-killed the orchestrator. Catalog tools stay callable via
        # PTC ``eval`` (expose_context_registry) or, without PTC, via the
        # search_tools/describe_tool/call_tool meta-tools that
        # ToolCatalogMiddleware contributes in _build_graph.
        if self.tool_catalog is not None:
            logger.info(
                f"Catalog mode for '{self.name}': binding {len(essential_tools)} essential tools; "
                f"{len(self.tool_catalog)} catalog tools stay unbound (lazy discovery)"
            )
            return [_validate_tool_schema(tool) for tool in essential_tools]

        # If inject_all_tools is set, use those directly (pre-discovered by orchestrator)
        if self.inject_all_tools is not None:
            # Deduplicate: injected tools override essential tools with same name
            injected_names = {t.name for t in self.inject_all_tools}
            unique_essential = [t for t in essential_tools if t.name not in injected_names]
            logger.info(
                f"Using {len(self.inject_all_tools)} injected tools + "
                f"{len(unique_essential)} essential tools for '{self.name}'"
            )
            return list(self.inject_all_tools) + unique_essential

        # Check if config.mcp_tools is a non-empty list
        if self.config.mcp_tools and len(self.config.mcp_tools) > 0:
            # Non-empty list means use discovered tools + essential orchestrator tools
            essential_tool_names_found = [tool.name for tool in essential_tools]
            logger.info(
                f"Using MCP tools + essential orchestrator tools for '{self.name}': "
                f"{len(self._discovered_tools or [])} MCP tools + {len(essential_tools)} essential tools {essential_tool_names_found}"
            )
            return (self._discovered_tools or []) + essential_tools

        # mcp_tools is None or empty list - only essential tools (NO MCP tools)
        essential_tool_names_found = [tool.name for tool in essential_tools]
        logger.info(
            f"No MCP tools configured for '{self.name}' - using only essential orchestrator tools: "
            f"{len(essential_tools)} tools {essential_tool_names_found}"
        )
        return [_validate_tool_schema(tool) for tool in essential_tools]

    async def _ensure_agent(self) -> None:
        """Resolve tools, skills, prompt, and build the default graph (lazy, once).

        On first call:
        1. If inject_all_tools is set, use those directly (skip gateway discovery)
        2. Else if mcp_tools is set, discover tools from Gatana gateway with whitelist filtering
        3. Otherwise, use orchestrator tools (inheritance)
        4. Resolve skills from store (default + group + personal)
        5. Cache all intermediate state for _build_graph()
        6. Build self._agent ONLY if sandbox is not active (sandbox agents build
           a fresh graph per invocation in _astream_impl)

        After a call that resolved cleanly, this is a no-op (guarded by
        _cached_tools). A call that degraded (_mcp_discovery_error set) is
        NOT treated as resolved — the guard lets the next call retry
        discovery instead of permanently pinning this instance at zero MCP
        tools because of one transient gateway blip.
        """
        # Already resolved — skip, unless the last attempt degraded.
        if self._cached_tools is not None and self._mcp_discovery_error is None:
            return

        # Discover MCP tools if whitelist is configured AND no injected tools
        # (inject_all_tools bypasses gateway discovery entirely)
        if self.inject_all_tools is None:
            if self.config.mcp_tools and len(self.config.mcp_tools) > 0 and self._discovered_tools is None:
                self._discovered_tools = await self._discover_mcp_tools()
                if self._mcp_discovery_error:
                    # Degraded, not resolved — leave _discovered_tools unset (not
                    # cached as "[]", the same as a real empty whitelist match)
                    # so the next call's guard above re-triggers discovery instead
                    # of treating this instance as permanently tool-less.
                    # _get_effective_tools() below still sees `[]` for *this*
                    # call via `self._discovered_tools or []`.
                    self._discovered_tools = None

        tools = self._get_effective_tools()

        # Always discover console self-improvement MCP tools (independent of mcp_tools whitelist).
        # These tools (console_create_skill, console_update_skill, console_remove_skill,
        # console_update_playbook) are needed for all sub-agents to self-improve.
        if self.store and self.console_backend_mcp_url:
            console_tools = await self._discover_console_self_improvement_tools()
            if console_tools:
                # Avoid duplicates if tools were already discovered via mcp_tools whitelist
                existing_names = {t.name for t in tools}
                tools = tools + [t for t in console_tools if t.name not in existing_names]

        # Pre-resolve skills (default + group + personal) for the virtual filesystem.
        # Without a document store only the config's own skills resolve: an inlined skill
        # (ADR-0012) must still reach the prompt, as the #290 prompt text always did.
        if (self.store and self.user_id) or getattr(self.config, "skills", None):
            from agent_common.core.skills_resolver import resolve_skills_for_agent
            from agent_common.models.skill import ResolvedSkill
            from agent_common.models.skill import SkillDefinition as AgentSkillDef
            from agent_common.models.skill import SkillFile as AgentSkillFile

            def _to_skill_def(s) -> AgentSkillDef:
                if isinstance(s, AgentSkillDef):
                    return s
                if isinstance(s, dict):
                    files = [
                        AgentSkillFile(path=f["path"], content=f.get("content", ""), encoding=f.get("encoding"))
                        if isinstance(f, dict)
                        else f
                        for f in s.get("files", [])
                    ]
                    return AgentSkillDef(
                        name=s.get("name", ""),
                        description=s.get("description", ""),
                        body=s.get("body", ""),
                        files=files,
                        inline=bool(s.get("inline", False)),
                    )
                return AgentSkillDef(
                    name=s.name,
                    description=s.description,
                    body=s.body,
                    files=s.files,
                    inline=bool(getattr(s, "inline", False)),
                )

            default_skills = []
            if hasattr(self.config, "skills") and self.config.skills:
                default_skills = [_to_skill_def(s) for s in self.config.skills]
            if self.store and self.user_id:
                self._resolved_skills = await resolve_skills_for_agent(
                    store=self.store,
                    user_id=self.user_id,
                    agent_name=self.name,
                    group_ids=self.group_ids or [],
                    default_skills=default_skills,
                )
            else:
                self._resolved_skills = {
                    s.name: ResolvedSkill(
                        name=s.name,
                        description=s.description,
                        body=s.body,
                        scope="default",
                        files=s.files,
                        inline=s.inline,
                    )
                    for s in default_skills
                }

        logger.info(f"Creating LangGraph agent '{self.name}' with {len(tools)} tools")

        # Route conversation-context-gated tools (e.g. read_personal_file) to the
        # ConversationContextToolsMiddleware instead of binding them statically.
        # The instance is sourced from any available pool; the middleware injects
        # it only in the allowed conversation contexts.
        gated_pool = (
            list(self.orchestrator_tools)
            + list(self.inject_all_tools or [])
            + list((self.tool_catalog or {}).values())
            + list(self._discovered_tools or [])
        )
        seen_gated: set[str] = set()
        gated_tools: list[ContextGatedTool] = []
        for tool in gated_pool:
            if isinstance(tool, BaseTool) and tool.name in _CONTEXT_GATED_TOOL_RULES and tool.name not in seen_gated:
                seen_gated.add(tool.name)
                gated_tools.append(ContextGatedTool(tool, _CONTEXT_GATED_TOOL_RULES[tool.name]))
        self._cached_context_gated_tools = gated_tools
        # Ensure gated tools are not also statically bound (de-dup safety).
        if seen_gated:
            tools = [t for t in tools if not (isinstance(t, BaseTool) and t.name in seen_gated)]

        # Build system prompt with A2A protocol addendum and user preferences
        system_prompt = self.config.system_prompt + A2A_PROTOCOL_ADDENDUM
        preferences_addendum = self._build_preferences_addendum()
        if preferences_addendum:
            system_prompt += preferences_addendum
            logger.debug(f"Added user preferences addendum to {self.name} system prompt")

        # Load playbooks from persistent store (AGENTS.md auto-loaded, skills indexed)
        playbook_addendum = await self._build_playbook_addendum()
        if playbook_addendum:
            system_prompt += playbook_addendum
            logger.debug(f"Added playbook addendum to {self.name} system prompt")

        # Add self-improvement decision tree (guides agent on when/how to use skill tools)
        self_improvement_addendum = self._build_self_improvement_addendum()
        if self_improvement_addendum:
            system_prompt += self_improvement_addendum
            logger.debug(f"Added self-improvement addendum to {self.name} system prompt")

        # Catalog mode without PTC: tell the model how to reach the unbound catalog
        # (search_tools/describe_tool/call_tool). Under PTC the code-interpreter
        # middleware renders its own discovery instruction inside the eval prompt.
        if self.tool_catalog is not None and not code_interpreter_ptc_enabled():
            system_prompt += TOOL_CATALOG_PROMPT_ADDENDUM
            logger.debug(f"Added tool-catalog addendum to {self.name} system prompt")

        tool_availability_addendum = self._build_tool_availability_addendum()
        if tool_availability_addendum:
            system_prompt += tool_availability_addendum
            logger.debug(f"Added MCP tool-availability warning to {self.name} system prompt")

        # Embedded entrypoint: this agent faces the user with no orchestrator turn in
        # front of it, so it also owns the mid-turn narration. Gated on the same flag
        # that binds the tool below — instructing an agent to call a tool it does not
        # have would be worse than saying nothing. A sub-agent delegated via 'task' is
        # narrated by the orchestrator and gets neither.
        if self.embedded_entrypoint:
            from agent_common.core.notify_user_tool import NOTIFY_USER_PROMPT_ADDENDUM

            system_prompt += NOTIFY_USER_PROMPT_ADDENDUM
            logger.debug(f"Added notify_user guidance to {self.name} system prompt")

        # Get provider-specific response_format strategy (may mutate tools list for Bedrock/Anthropic+thinking)
        response_format = get_response_format(
            model_type=self.get_model_type(),
            tools=tools,
            thinking_enabled=bool(self.config.thinking_level),
        )

        # Build agent via the shared helper: handles backend factory selection
        # (injected vs. auto-created), middleware stack assembly, and graph creation.
        # HITL guards are now managed in the tool_risk_scores DB table and enforced
        # via dynamic risk scoring (base_score=1.0 entries always trigger interrupt).

        # Build the backend factory with resolved skills mounted at /skills/
        effective_backend_factory = self.backend_factory
        if not effective_backend_factory and self._resolved_skills:
            from agent_common.core.graph_utils import create_indexing_backend_factory

            effective_backend_factory = create_indexing_backend_factory(
                store=self.store,
                resolved_skills=self._resolved_skills,
            )
        elif effective_backend_factory and self._resolved_skills:
            # backend_factory already set (e.g., from orchestrator). Replace or add
            # /skills/ route with the sub-agent's own SkillsStoreBackend.
            from agent_common.backends.skills_store import SkillsStoreBackend as _SSB

            if isinstance(effective_backend_factory, CompositeBackend):
                routes = {**effective_backend_factory.routes, "/skills/": _SSB(self._resolved_skills)}
                effective_backend_factory = CompositeBackend(
                    default=effective_backend_factory.default,
                    routes=routes,
                )
            else:
                effective_backend_factory = CompositeBackend(
                    default=effective_backend_factory,
                    routes={"/skills/": _SSB(self._resolved_skills)},
                )

        # Skills: bind the native load_skill tool so a skill's SKILL.md lands in
        # context whole, in one call. Under PTC the filesystem read tools live only
        # inside eval, whose results are capped — a long skill would be paged.
        if self._resolved_skills:
            from agent_common.core.load_skill_tool import create_load_skill_tool

            tools = [*tools, create_load_skill_tool(self._resolved_skills)]

        # Embedded domain agent: add the on-screen client_action tool so it can
        # drive registered forms (apply/highlight/navigate). Gated so ordinary
        # sub-agents don't get an unused tool.
        if self.client_action_enabled:
            from agent_common.core.client_action_tool import create_client_action_tool

            tools = [*tools, create_client_action_tool()]

        # The embedded entrypoint talks to the user directly (no orchestrator turn in
        # front of it), so it needs its own way to say "understood, doing X" while it
        # works. Delegated sub-agents are narrated by the orchestrator's delegation
        # activity lines instead, and the orchestrator has its own notify_user. Keyed on
        # the entrypoint flag, NOT on client_action_enabled: a mid-turn note is
        # transport-agnostic and has nothing to do with driving on-screen objects.
        if self.embedded_entrypoint:
            from agent_common.core.notify_user_tool import create_notify_user_tool

            tools = [*tools, create_notify_user_tool()]

        # Cache intermediate state for _build_graph() (used by both paths)
        self._cached_tools = tools
        self._cached_system_prompt = system_prompt
        self._cached_response_format = response_format
        self._cached_hitl_guarded = None  # Static guards moved to DB (tool_risk_scores table)
        self._cached_effective_backend_factory = effective_backend_factory
        # Resolution can run again after a degraded MCP discovery; the state-read
        # stand-in is built from the factory above, so drop it when that changes.
        self._state_graph = None

        # Only build the default (non-sandbox) graph if sandbox is NOT active.
        # Sandbox-enabled agents build a fresh graph per invocation in _astream_impl()
        # with a sandboxed backend factory, so building one here would be wasteful.
        sandbox_active = getattr(self.config, "sandbox_enabled", False) and self.sandbox_pool is not None
        if not sandbox_active:
            self._agent = self._build_graph(effective_backend_factory)

    def _build_graph(
        self,
        backend_factory: Callable | None = None,
        extra_middlewares: list | None = None,
        extra_tools: list | None = None,
        sandbox_enabled: bool = False,
        sandbox_home: str | None = None,
    ) -> CompiledStateGraph:
        """Build a LangGraph agent from cached state with the given backend factory.

        Single code path for both sandbox and non-sandbox graphs, ensuring
        feature parity (same tools, prompt, middleware, response format).

        Args:
            backend_factory: Backend factory for FilesystemMiddleware.
                For non-sandbox: the indexing backend factory.
                For sandbox: a sandboxed factory wrapping the base factory.
            extra_middlewares: Optional list of additional AgentMiddleware instances
                to prepend to the standard middleware stack (e.g. SkillSandboxSyncMiddleware).
                Combined with self.extra_middlewares (instance-level comes first).
            extra_tools: Optional list of additional tools to include alongside
                the cached tools (e.g. copy_to_sandbox for sandbox-enabled agents).
            sandbox_enabled: When True, configures StoragePathsInstructionMiddleware
                with sandbox-aware instructions.
            sandbox_home: Sandbox home directory path (e.g. "/home/ubuntu").

        Returns:
            A compiled CompiledStateGraph
        """
        # Combine instance-level extra_middlewares with call-level ones
        combined_middlewares = list(self.extra_middlewares or []) + list(extra_middlewares or [])
        # Embedded domain agent: render <client_objects> (manifest read from the
        # RunnableConfig metadata) so it perceives on-screen objects + values.
        if self.client_action_enabled:
            from agent_common.middleware.client_objects_middleware import ClientObjectsMiddleware

            combined_middlewares.append(ClientObjectsMiddleware())

        # Catalog mode without PTC: contribute the native discovery surface
        # (search_tools/describe_tool) and the call_tool dispatch. Inserted with the
        # extra middlewares (outer to HITL/retry) so a rewritten call_tool request
        # reaches the inner chain under the real tool's name. Under PTC the catalog
        # is exposed inside ``eval`` instead (expose_context_registry below).
        exposed_catalog = self._exposed_catalog()
        if exposed_catalog is not None and not code_interpreter_ptc_enabled():
            combined_middlewares.append(ToolCatalogMiddleware(exposed_catalog))

        # Build tool_server_map from tool metadata for server slug resolution.
        # Include catalog tools: the PTC guard and HITL bypass rules resolve
        # per-server rules through this map, and catalog tools are no longer in
        # _cached_tools.
        tool_server_map: dict[str, str] = {}
        for tool in list(self._cached_tools or []) + list((exposed_catalog or {}).values()):
            metadata = getattr(tool, "metadata", None)
            if metadata and isinstance(metadata, dict):
                server_name = metadata.get("server_name")
                if server_name:
                    tool_server_map[tool.name] = server_name

        graph = build_sub_agent_graph(
            model=self.model,
            tools=self._cached_tools or [],
            system_prompt=self._cached_system_prompt or self.config.system_prompt,
            checkpointer=self.checkpointer,
            store=self.store,
            response_format=self._cached_response_format,
            backend_factory=backend_factory or None,
            hitl_guarded_tools=self._cached_hitl_guarded,
            extra_middlewares=combined_middlewares,
            extra_tools=extra_tools,
            sandbox_enabled=sandbox_enabled,
            sandbox_home=sandbox_home,
            risk_scorer=self._risk_scorer,
            tool_risk_cache=self._tool_risk_cache,
            tool_server_map=tool_server_map or None,
            context_gated_tools=self._cached_context_gated_tools or None,
            expose_context_registry=exposed_catalog is not None,
        )
        # Derived against *this* graph: the extra_middlewares assembled above vary
        # per sub-agent (HITL, tool catalog, PTC), so the super-steps a model call
        # costs is not a constant across sub-agents, let alone across releases.
        recursion_limit = recursion_limit_for(graph, self.max_model_calls)
        logger.debug(
            "Sub-agent '%s' graph bound to recursion_limit=%d (%d model calls per turn)",
            self.name,
            recursion_limit,
            self.max_model_calls,
        )
        return graph.with_config({"recursion_limit": recursion_limit})

    def _exposed_catalog(self) -> dict[str, BaseTool] | None:
        """The tool_catalog subset reachable via lazy discovery, or ``None``.

        Context-gated tools (``_CONTEXT_GATED_TOOL_RULES``) are excluded: they are
        injected per-conversation-context by ``ConversationContextToolsMiddleware``,
        and exposing them through the catalog (eval bridge / call_tool) would bypass
        that gate.
        """
        if self.tool_catalog is None:
            return None
        return {
            name: tool
            for name, tool in self.tool_catalog.items()
            if isinstance(tool, BaseTool) and name not in _CONTEXT_GATED_TOOL_RULES
        }

    def _build_attachments_backend(self, input_data: SubAgentInput) -> "AttachmentsStoreBackend | None":
        """Build an ephemeral attachments backend from the incoming message.

        Files attached to the conversation arrive as multi-modal content blocks
        (with a presigned ``url`` or inline ``base64``). They are already passed
        to the LLM as content, but to let skills/sandbox commands access them on
        disk we additionally expose them at ``/attachments/{filename}``.

        Returns ``None`` when the message carries no file attachments.
        """
        from agent_common.backends.attachments_store import build_attachments_backend_from_blocks

        try:
            raw_content = input_data.messages[-1].content
        except (AttributeError, IndexError, TypeError):
            return None

        backend = build_attachments_backend_from_blocks(raw_content)
        if backend is not None:
            logger.info("Mounting %d attachment(s) at /attachments/ for '%s'", len(backend._attachments), self.name)
        return backend

    @staticmethod
    def _derive_attachment_filename(
        block: dict, url: str | None, mime_type: str | None, idx: int, used_names: set[str]
    ) -> str:
        """Derive a stable, unique, flat filename for an attachment block."""
        from agent_common.backends.attachments_store import derive_attachment_filename

        return derive_attachment_filename(block, url, mime_type, idx, used_names)

    def _compose_backend_with_attachments(
        self,
        base_factory: Any,
        attachments_backend: "AttachmentsStoreBackend | None",
    ) -> Any:
        """Return a backend factory with the ``/attachments/`` route added.

        When there are no attachments, the base factory is returned unchanged.
        """
        if attachments_backend is None:
            return base_factory

        if isinstance(base_factory, CompositeBackend):
            routes = {**base_factory.routes, "/attachments/": attachments_backend}
            return CompositeBackend(default=base_factory.default, routes=routes)
        if base_factory is None:
            return CompositeBackend(default=StateBackend(), routes={"/attachments/": attachments_backend})
        return CompositeBackend(default=base_factory, routes={"/attachments/": attachments_backend})

    async def _astream_impl(self, input_data: SubAgentInput, config: Dict[str, Any]) -> AsyncIterable[StreamEvent]:
        """Stream dynamic agent execution with real-time status updates and content.

        Streams the internal LangGraph execution to provide progress visibility for:
        - MCP tool invocations
        - Multi-step reasoning
        - Long-running operations
        - Incremental content delivery via artifact_update events

        Args:
            input_data: Validated input with messages and tracking IDs
            config: Extended config with checkpoint isolation and cost tracking

        Yields:
            Status updates and content chunks matching middleware expectations:
            - {\"type\": \"task_update\", \"state\": \"working\", ...} for status/activity
            - {\"type\": \"artifact_update\", \"content\": \"...\"} for streaming content
            - Terminal result in final yield

        Raises:
            ValueError: If context_id missing from input
            GraphInterrupt: If user intervention needed
        """
        # For HITL resume: Command goes directly to the inner graph, skip message extraction
        from langgraph.types import Command as LGCommand

        _is_hitl_resume = isinstance(input_data, LGCommand)

        human_message = None
        if not _is_hitl_resume:
            # Prepare input with multi-modal support (handles content blocks)
            human_message = await self._prepare_human_message_input(input_data)
        context_id, task_id = (None, None) if _is_hitl_resume else self._extract_tracking_ids(input_data)

        # Sandbox lifecycle: acquire per-invocation, release in finally
        pooled_sandbox = None
        sandbox_active = getattr(self.config, "sandbox_enabled", False) and self.sandbox_pool is not None

        # Token for the per-turn attachments context registration (reset in finally).
        _attachments_token = None

        try:
            # Clear per-invocation caches on extra_middlewares (e.g. ToolsetSelectorMiddleware)
            for mw in self.extra_middlewares or []:
                if hasattr(mw, "clear_cache"):
                    mw.clear_cache()

            # Ensure tools/skills/prompt are resolved and default agent is built (lazy init)
            await self._ensure_agent()

            # Build the /attachments/ backend by merging the current message's blocks
            # with any blocks found in the last 20 checkpoint messages.
            # The current message is appended as the newest entry so its blocks win
            # on filename collisions while still preserving files from prior turns.
            # On HITL resume there is no fresh message — checkpoint only.
            base_backend_factory = self._cached_effective_backend_factory or StateBackend()
            # self._agent is None for sandbox agents (_ensure_agent skips building it;
            # the sandbox graph is built later per-invocation).  Any compiled graph for
            # this agent can read the thread's checkpoint, so we fall back to building
            # a temporary non-sandbox graph solely for the aget_state call.
            checkpoint_state = await self._graph_for_state().aget_state(cast(RunnableConfig, config))
            checkpoint_msgs = list(checkpoint_state.values.get("messages") or [])
            # A thread whose last turn died mid-tool (a scheduled run that
            # crashed, a pod restart) ends on an AIMessage with unanswered
            # tool_calls; appending the next human message to it sends
            # ``tool_use`` with no ``tool_result``, which providers reject. Seal
            # those calls in this turn's INPUT — the checkpoint itself is never
            # edited — so the history stays valid and the model is told the truth.
            history_seals = seal_dangling_tool_calls(checkpoint_msgs) if human_message is not None else []
            if history_seals:
                logger.info(
                    "Sealing %d unanswered tool call(s) left on '%s' by an earlier run",
                    len(history_seals),
                    self.name,
                )
            msgs_to_scan = checkpoint_msgs if human_message is None else checkpoint_msgs + [human_message]
            all_blocks = collect_attachment_blocks_from_messages(msgs_to_scan)
            attachments_backend = build_attachments_backend_from_blocks(all_blocks)
            if attachments_backend is not None:
                logger.info(
                    "Mounting %d attachment(s) at /attachments/ for '%s'",
                    len(attachments_backend._attachments),
                    self.name,
                )
            invocation_backend_factory = self._compose_backend_with_attachments(
                base_backend_factory, attachments_backend
            )

            # Register the attachments backend for this turn so tools that read
            # outside the FilesystemMiddleware backend (e.g. semantic_search_file)
            # can reach the attached files. Reset in the finally block.
            if attachments_backend is not None:
                _attachments_token = set_current_attachments_backend(attachments_backend)

            # If sandbox enabled, build a per-invocation graph with sandbox backend
            if sandbox_active:
                session_id = config.get("configurable", {}).get("thread_id", context_id or "unknown")
                pooled_sandbox = await self.sandbox_pool.acquire(session_id, self.name)

                # Build per-invocation sandboxed graph via shared _build_graph()
                from agent_common.core.graph_utils import create_sandboxed_backend_factory
                from agent_common.core.sandbox_tools import create_copy_to_sandbox_tool
                from agent_common.middleware.sandbox_path_hint import SandboxPathHintMiddleware

                sandbox_home = self.sandbox_pool.home or "/home/ubuntu"

                sandboxed_backend_factory = create_sandboxed_backend_factory(
                    sandbox_backend=pooled_sandbox.backend,
                    base_backend=invocation_backend_factory,
                )

                # Create copy_to_sandbox tool with access to virtual FS and sandbox
                copy_tool = create_copy_to_sandbox_tool(
                    composite_backend=invocation_backend_factory,
                    sandbox_backend=pooled_sandbox.backend,
                    sandbox_home=sandbox_home,
                )

                # Assemble sandbox-specific middlewares
                sandbox_middlewares: list = [
                    SandboxPathHintMiddleware(sandbox_home=sandbox_home),
                ]

                # Wire SkillSandboxSyncMiddleware if skills are available
                if self._cached_effective_backend_factory and isinstance(
                    self._cached_effective_backend_factory, CompositeBackend
                ):
                    skills_backend = self._cached_effective_backend_factory.routes.get("/skills/")
                    if skills_backend:
                        from agent_common.middleware.skill_sandbox_sync import SkillSandboxSyncMiddleware

                        sandbox_middlewares.append(
                            SkillSandboxSyncMiddleware(
                                sandbox_backend=pooled_sandbox.backend,
                                skills_backend=skills_backend,
                                skills_hash_ref={},
                                sandbox_home=sandbox_home,
                            )
                        )

                agent = self._build_graph(
                    sandboxed_backend_factory,
                    extra_middlewares=sandbox_middlewares,
                    extra_tools=[copy_tool],
                    sandbox_enabled=True,
                    sandbox_home=sandbox_home,
                )

                logger.info(
                    "Built sandboxed graph for '%s' (session=%s)",
                    self.name,
                    session_id[:8] if session_id else "?",
                )
            else:
                # Non-sandbox: rebuild the graph for this turn only when attachments
                # are present (to mount /attachments/); otherwise reuse cached agent.
                if attachments_backend is not None:
                    agent = self._build_graph(invocation_backend_factory)
                else:
                    agent = self._agent

            agent_input = input_data if human_message is None else {"messages": [*history_seals, human_message]}

            # CRITICAL: Dynamic agent graphs are standalone, not subgraphs.
            # checkpoint_ns must be "" for standalone graphs (same pattern as GPAgentRunnable).
            # Thread isolation is provided by unique thread_id="{context_id}::dynamic-{name}"
            # which the dispatch middleware sets correctly in the config it passes here.
            standalone_config = {
                **config,
                "metadata": {
                    **config.get("metadata", {}),
                    "agent_name": self.name,  # Ensure tools resolve to this agent's skills
                    "has_attachments": attachments_backend is not None,
                },
                "configurable": {
                    **config.get("configurable", {}),
                    "checkpoint_ns": "",  # Empty for standalone graph (not a subgraph)
                },
            }

            logger.debug(
                f"[COST TRACKING] Dynamic agent '{self.name}' streaming with tags: {standalone_config.get('tags', [])} "
                f"(thread_id={standalone_config.get('configurable', {}).get('thread_id')})"
            )

            # Shared streaming helpers
            response_streamer = StructuredResponseStreamer("SubAgentResponseSchema")
            stream_buffer = StreamBuffer()

            # Build a lightweight runtime context for the sub-agent graph.
            # This provides tool_bypass_rules so that ConditionalHITLMiddleware can
            # store and check bypass decisions within the same invocation.
            import types

            subagent_context = types.SimpleNamespace(
                tool_bypass_rules=self._tool_bypass_rules,
                tool_risk_cache=self._tool_risk_cache,
                _pending_bypass_rules=self._pending_bypass_rules,
                # Read by get_current_time when the model omits the timezone.
                timezone=self.user_timezone,
            )
            # Catalog mode: expose the catalog through the runtime context so the
            # PTC middleware (expose_context_registry=True) can route it into
            # ``eval`` — mirroring how the orchestrator's own graph reaches its
            # registry. Whitelist = the full exposed catalog: unlike the
            # orchestrator (which binds only console-enabled tools), the catalog
            # handed to this agent is already the intended exposure set.
            exposed_catalog = self._exposed_catalog()
            if exposed_catalog is not None:
                subagent_context.tool_registry = exposed_catalog
                subagent_context.whitelisted_tool_names = set(exposed_catalog)

            # Stream the agent with custom events and messages using v2 format
            # v2: every chunk is a StreamPart dict: {"type": ..., "ns": ..., "data": ...}
            #
            # The sub-agent graph is invoked from inside the orchestrator's Pregel
            # node, which leaks the parent's __pregel_task_id into our effective
            # config and would force the sub-agent's Pregel loop to is_nested=True.
            # In that mode a GraphInterrupt propagates as an exception instead of
            # being suppressed + saved to the checkpoint, and the resulting
            # checkpoint does NOT cleanly replay an interrupted tool node when the
            # orchestrator resumes via a standalone Command(resume) (the approved
            # call is lost and the model re-runs). denest_parent_pregel_context()
            # strips that key so the graph runs as a standalone root: interrupts are
            # suppressed + persisted and the post-stream aget_state check below
            # re-raises them. The contextvar must stay active for the whole
            # iteration, so the de-nesting wraps the astream generator itself.
            async def _denested_agent_astream(resuming: bool = False) -> AsyncIterable[Any]:
                # denest_parent_pregel_context: run as a standalone Pregel root.
                # isolate_parent_stream_context: drop the inherited
                # StreamMessagesHandler so this sub-agent's token/tool-call chunks
                # do not leak into the orchestrator's `messages` stream (where they
                # would surface unattributed, e.g. an unprefixed "Using eval…").
                #
                # *resuming* re-enters the checkpoint with no new input, which is what
                # the stall watchdog below needs to pick pending work back up.
                with denest_parent_pregel_context(), isolate_parent_stream_context():
                    async for _part in agent.astream(
                        None if resuming else agent_input,
                        config=standalone_config,
                        stream_mode=["custom", "messages"],
                        context=subagent_context,
                        version="v2",
                    ):
                        yield _part

            # A stalled model stream gets one automatic resume from the checkpoint
            # rather than failing the whole delegation — a cold-cache prompt ingestion
            # can outrun the first-token budget without anything being wrong. The
            # orchestrator's own graph has had this for a while; the sub-agent path did
            # not, which meant every delegated turn (and every scheduled run, once
            # agent-runner moved onto this class) was one slow first token away from a
            # hard failure. See ADR-0009's convergence consequences.
            async for part in watch_stream_with_resume(
                _denested_agent_astream,
                label=f"sub-agent:{self.name}",
            ):
                part_type = part["type"]

                # Capture tool calls and stream content from message chunks
                if part_type == "messages":
                    msg_chunk, _metadata = part["data"]
                    if not isinstance(msg_chunk, AIMessageChunk):
                        continue

                    # --- Structured response streaming ---
                    # Tool-call status emission is handled by ToolStatusMiddleware
                    # (emits via stream_writer with complete args).
                    if msg_chunk.tool_call_chunks:
                        for tc_chunk in msg_chunk.tool_call_chunks:
                            delta = response_streamer.feed(tc_chunk)
                            if delta:
                                stream_buffer.append(delta)
                                for chunk in stream_buffer.flush_ready():
                                    yield ArtifactUpdate(content=chunk)
                        continue

                    # --- Regular content streaming ---
                    if msg_chunk.content:
                        token_text, thinking_blocks = extract_text_from_content(msg_chunk.content)
                        for tb in thinking_blocks:
                            yield ArtifactUpdate(
                                content=tb["thinking"],
                                event_metadata=IntermediateOutputMeta(),
                            )
                        if token_text:
                            stream_buffer.append(token_text)
                            for chunk in stream_buffer.flush_ready():
                                yield ArtifactUpdate(content=chunk)
                    continue

                # --- Custom events from middleware (via stream_writer) ---
                if part_type == "custom":
                    event_data = part["data"]
                    if isinstance(event_data, tuple) and len(event_data) == 2:
                        event_type, payload = event_data
                        if isinstance(payload, dict):
                            if event_type == "todo_status" and "todos" in payload:
                                yield TaskUpdate(
                                    event_metadata=WorkPlanMeta(todos=payload["todos"]),
                                )
                                continue
                            # Embedded Nannos: the client_action tool emits an
                            # apply/highlight/navigate directive on the custom stream.
                            # Only present when client_action_enabled (embedded entrypoint);
                            # forward it so the execute-only adapter can surface it.
                            if event_type == "client_action" and payload.get("directive"):
                                yield TaskUpdate(
                                    event_metadata=ClientActionMeta(client_action=payload["directive"]),
                                )
                                continue
                            # How the user's TYPED answer to a pending approval was
                            # read (hitl_resume): forwarded so the client can settle
                            # the card to the real outcome instead of guessing.
                            if event_type == HITL_DECISION_EVENT and payload.get("decisions"):
                                yield TaskUpdate(
                                    event_metadata=HitlDecisionMeta(hitl_decision=payload["decisions"]),
                                )
                                continue
                            # Mid-turn note from the notify_user tool: the agent's own
                            # words for the user, carried on the activity-log channel
                            # with a kind marker so a client can style it apart from a
                            # mechanical tool line. The task stays WORKING.
                            if event_type == USER_NOTE_EVENT and payload.get("message"):
                                yield TaskUpdate(
                                    status_text=payload["message"],
                                    event_metadata=ActivityLogMeta(kind=NOTE_KIND),
                                )
                                continue
                            status = payload.get("status")
                            if status:
                                yield TaskUpdate(
                                    status_text=status,
                                    event_metadata=ActivityLogMeta(),
                                )
                    elif isinstance(event_data, dict):
                        status = event_data.get("status")
                        if status:
                            yield TaskUpdate(
                                status_text=status,
                                event_metadata=ActivityLogMeta(),
                            )

            # Flush remaining buffer
            remaining = stream_buffer.flush_all()
            if remaining:
                yield ArtifactUpdate(content=remaining)

            # Post-stream interrupt check: with is_nested=False (default for
            # standalone graphs), GraphInterrupt is suppressed inside the Pregel
            # loop and saved to the checkpoint.  We must inspect the post-stream
            # state to detect suppressed interrupts and re-raise them so the
            # orchestrator can surface them to the user.
            logger.info(
                "[DYNAMIC AGENT] Post-stream check: calling aget_state for '%s' (thread_id=%s, checkpoint_ns=%s)",
                self.name,
                standalone_config.get("configurable", {}).get("thread_id", "?"),
                standalone_config.get("configurable", {}).get("checkpoint_ns", "?"),
            )
            post_state = await agent.aget_state(standalone_config)
            logger.info(
                "[DYNAMIC AGENT] Post-stream aget_state result for '%s': has_state=%s, num_tasks=%d, interrupts=%s",
                self.name,
                post_state is not None,
                len(post_state.tasks) if post_state and post_state.tasks else 0,
                [i.value for i in post_state.interrupts] if post_state and post_state.interrupts else "[]",
            )
            if post_state and post_state.interrupts:
                logger.info(
                    "[DYNAMIC AGENT] Post-stream check found %d suppressed interrupt(s) "
                    "in '%s' — re-raising GraphInterrupt",
                    len(post_state.interrupts),
                    self.name,
                )
                raise GraphInterrupt(post_state.interrupts)

            # Retrieve final state (checkpointer saves it after each node)
            final_values = await retrieve_final_state(agent, standalone_config)
            result = self._translate_agent_result(final_values, context_id, task_id)

            # Yield terminal result
            # TODO: shall we enforce a state here?
            yield TaskUpdate(
                data=result,
            )

        except GraphInterrupt as gi:
            logger.info(f"[DYNAMIC AGENT] Graph interrupted during streaming in '{self.name}': {gi}")
            raise

        except Exception as e:
            logger.exception(f"Error streaming dynamic agent '{self.name}': {e}")

            # Check if this is an MCP discovery error
            error_msg = str(e)
            if "MCP" in error_msg or "tool" in error_msg.lower():
                error_result = self._build_error_response(
                    f"Failed to initialize agent tools: {e}",
                    context_id=context_id,
                    task_id=task_id,
                )
            else:
                error_result = self._build_error_response(
                    f"Agent execution error: {e}",
                    context_id=context_id,
                    task_id=task_id,
                )

            yield ErrorEvent(
                error=error_msg,
                data=error_result,
            )

        finally:
            # Release sandbox back to pool for warm reuse
            if pooled_sandbox is not None and self.sandbox_pool is not None:
                session_id = config.get("configurable", {}).get("thread_id", context_id or "unknown")
                await self.sandbox_pool.release(session_id, self.name)

            # Clear the per-turn attachments context registration.
            if _attachments_token is not None:
                from agent_common.backends.attachments_store import reset_current_attachments_backend

                reset_current_attachments_backend(_attachments_token)

    # _translate_agent_result and _build_response_from_schema are provided by StructuredResponseMixin


def create_dynamic_local_subagent(
    config: LocalLangGraphSubAgentConfig,
    model: BaseChatModel,
    orchestrator_tools: Optional[List[BaseTool]] = None,
    oauth2_client: Optional[OidcOAuth2Client] = None,
    user_token: Optional[str] = None,
    checkpointer: Optional[BaseCheckpointSaver] = None,
    user_name: Optional[str] = None,
    user_language: Optional[str] = None,
    user_timezone: Optional[str] = None,
    custom_prompt: Optional[str] = None,
    store: Optional[AsyncPostgresStore] = None,
    backend_factory: Optional[Any] = None,
    mcp_gateway_url: Optional[str] = None,
    mcp_gateway_client_id: Optional[str] = None,
    console_backend_client_id: Optional[str] = None,
    user_id: Optional[str] = None,
    group_ids: Optional[List[str]] = None,
    sandbox_pool: SandboxPool | None = None,
    extra_middlewares: Optional[List[Any]] = None,
    inject_all_tools: Optional[List[BaseTool]] = None,
    tool_catalog: Optional[dict[str, BaseTool]] = None,
    pre_resolved_tools: Optional[Mapping[str, BaseTool]] = None,
    token_provider: UserTokenProvider | None = None,
    risk_scorer: RiskScorerFn | None = None,
    tool_risk_cache: ToolRiskCache | None = None,
    tool_bypass_rules: dict[str, Any] | None = None,
    pending_bypass_rules: list[dict[str, Any]] | None = None,
) -> CompiledSubAgent:
    """Create a dynamic local sub-agent from configuration.

    Factory function that creates a CompiledSubAgent wrapping a DynamicLocalAgentRunnable.
    This can be registered in the orchestrator's subagent_registry for use with the task tool.

    Args:
        config: LocalLangGraphSubAgentConfig with name, description, system_prompt, mcp_tools
        model: The LangGraph model to use for the agent
        orchestrator_tools: Essential tools always included (get_current_time, docstore, etc.)
        oauth2_client: OAuth2 client for token exchange (required for MCP tool discovery)
        user_token: User's access token for token exchange (required for MCP tool discovery)
        checkpointer: Shared checkpointer for multi-turn conversation state (e.g., PostgreSQLSaver)
        user_name: User's display name for personalization
        user_language: User's preferred language (ISO 639-1 code)
        user_timezone: User's timezone (IANA timezone name)
        custom_prompt: User's custom prompt addendum
        store: Shared AsyncPostgresStore for document storage (enables FilesystemMiddleware persistence)
        backend_factory: Factory function for creating CompositeBackend (for FilesystemMiddleware)
        mcp_gateway_url: MCP gateway URL (defaults to MCP_GATEWAY_URL env var)
        mcp_gateway_client_id: MCP gateway client ID (defaults to MCP_GATEWAY_CLIENT_ID env var)
        console_backend_client_id: Console backend OIDC client ID for token exchange (defaults to CONSOLE_BACKEND_CLIENT_ID env var)
        user_id: User's stable database ID (for playbook loading)
        group_ids: User's group IDs for group playbook loading (all groups)
        extra_middlewares: Optional middleware instances to prepend to the standard stack.
        inject_all_tools: Optional pre-discovered tools (bypasses MCP discovery).
        tool_catalog: Optional name -> BaseTool mapping of a large pre-discovered catalog
            exposed via lazy discovery (PTC ``eval`` or native catalog meta-tools) instead
            of being bound into the graph. See ``DynamicLocalAgentRunnable``.
        tool_bypass_rules: User's persisted HITL bypass rules keyed by tool/server.
        pending_bypass_rules: Per-turn pending bypass rules list shared with executor persistence.

    Returns:
        CompiledSubAgent that can be registered with the orchestrator

    Example:
        config = LocalLangGraphSubAgentConfig(
            name="data-analyst",
            description="Analyzes data and generates insights",
            system_prompt="You are a data analysis expert...",
            mcp_tools=["query_database", "generate_chart"],  # Whitelist specific tools
        )
        subagent = create_dynamic_local_subagent(config, model, orchestrator_tools)
        subagent_registry["data-analyst"] = subagent
    """
    runnable = DynamicLocalAgentRunnable(
        config=config,
        model=model,
        orchestrator_tools=orchestrator_tools,
        oauth2_client=oauth2_client,
        user_token=user_token,
        checkpointer=checkpointer,
        user_name=user_name,
        user_language=user_language,
        user_timezone=user_timezone,
        custom_prompt=custom_prompt,
        sub_agent_id=config.sub_agent_id,
        store=store,
        backend_factory=backend_factory,
        mcp_gateway_url=mcp_gateway_url,
        mcp_gateway_client_id=mcp_gateway_client_id,
        console_backend_client_id=console_backend_client_id,
        user_id=user_id,
        group_ids=group_ids,
        sandbox_pool=sandbox_pool,
        extra_middlewares=extra_middlewares,
        inject_all_tools=inject_all_tools,
        tool_catalog=tool_catalog,
        pre_resolved_tools=pre_resolved_tools,
        token_provider=token_provider,
        risk_scorer=risk_scorer,
        tool_risk_cache=tool_risk_cache,
        tool_bypass_rules=tool_bypass_rules,
        pending_bypass_rules=pending_bypass_rules,
    )

    return CompiledSubAgent(
        name=config.name,
        description=config.description,
        runnable=runnable,  # type: ignore[arg-type]
    )
