import asyncio
import logging
import os
import uuid
from typing import Any, Literal

from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.tasks import TaskUpdater
from a2a.helpers import (
    new_task_from_user_message,
    new_text_message,
)
from a2a.types import (
    InternalError,
    InvalidParamsError,
    Message,
    Part,
    Task,
    TaskState,
    TaskStatus,
    TaskStatusUpdateEvent,
)
from agent_common.a2a.authentication import AuthPayload
from agent_common.a2a.base import LocalA2ARunnable
from agent_common.a2a.client_runnable import A2AClientRunnable
from agent_common.a2a.threads import local_sub_agent_thread_id
from agent_common.a2a.models import LocalLangGraphSubAgentConfig
from agent_common.core.client_action_tool import describe_client_objects
from agent_common.core.hitl_resume import (
    KIND_AUTH,
    NOT_APPROVED_CLAUSE,
    classify_reply,
    interrupt_kind,
    name_or_nothing,
    reject_decisions,
    structural_decisions,
)
from agent_common.core.message_formatting import normalize_message_formatting
from agent_common.models.base import ModelType, ThinkingLevel
from pydantic import SecretStr
from ringier_a2a_sdk.tools import current_entitlement_version
from ringier_a2a_sdk.cost_tracking.logger import set_request_access_token
from ringier_a2a_sdk.utils.mcp_client import mcp_run
from ringier_a2a_sdk.server.executor import (
    MAX_STEERING_QUEUE_DEPTH,
    MAX_STEERING_REINVOCATIONS,
    ActiveStreamInfo,
    get_stream_coordinator,
)

from app.models.responses import AgentStreamResponse

from ..models.config import AgentSettings, UserConfig
from .a2a_extensions import (
    ACTIVITY_LOG_EXTENSION,
    CLIENT_ACTION_EXTENSION,
    FEEDBACK_REQUEST_EXTENSION,
    HITL_DECISION_EXTENSION,
    HUMAN_IN_THE_LOOP_EXTENSION,
    IN_TASK_AUTH_EXTENSION,
    INTERMEDIATE_OUTPUT_EXTENSION,
    WORK_PLAN_EXTENSION,
    new_activity_log_message,
    new_auth_required_message,
    new_client_action_message,
    new_client_action_request_message,
    new_feedback_request_message,
    new_hitl_decision_message,
    new_hitl_interrupt_message,
    new_work_plan_message,
)

# from google.adk.sessions import InMemorySessionService
from ..handlers import StreamHandler
from .agent import OrchestratorDeepAgent
from .budget_guard import get_budget_guard
from .discovery import DiscoveryReport
from .discovery_cache import (
    cache_key,
    get_discovery_cache,
    get_embedded_runnable_cache,
    get_user_cache,
    resolve_user_stamps,
)
from .interrupt_owner import foreign_interrupt_message, interrupt_owner
from .registry import RegistryService, User
from .turn_state import TurnState, count_tool_messages
from .steering_state import (
    get_all_active_subagent_dispatches,
    get_orchestrator_pending_messages,
    get_steering_queue,
    register_steering_queue,
    remove_steering_queue,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


def _metadata_keys(metadata: Any) -> list[str] | None:
    """A request's metadata for a log line: its keys, never the values (form content)."""
    if metadata is None:
        return None
    try:
        return sorted(str(k) for k in metadata.keys())  # noqa: SIM118 — a protobuf Struct, not only a dict
    except AttributeError:
        return [f"<{type(metadata).__name__}>"]

# How long a PARTIAL discovery (a source could not be listed) is cached: well under the
# default full TTL (AGENT_DISCOVERY_CACHE_TTL, 60 s), and never past it (the cache clamps).
PARTIAL_DISCOVERY_TTL_S = 15.0

# The reply to a click on a card that no longer waits for an answer.
STALE_DECISION_MESSAGE = (
    "That request was already answered or replaced, so this click did nothing and nothing was run. "
    "If a newer request is waiting, answer that one."
)

# An authorization answer whose verdict this build cannot read, delivered where a
# tool APPROVAL was the pending question. Neither yes nor no, so the call must not
# run — and the model has to be told, or it assumes the call succeeded.
_UNREADABLE_AUTHORIZATION_MESSAGE = (
    "The user's answer to the authorization prompt could not be read as an approval "
    "of this call, so it was NOT executed. Ask for it again if it is still needed. " + NOT_APPROVED_CLAUSE
)

# Bounded re-entries to recover from an "eager completion" where the model sets
# include_subagent_output=true but never actually delegated (no `task` call).
MAX_DELEGATION_REINVOCATIONS = int(os.getenv("MAX_DELEGATION_REINVOCATIONS", "1"))

# Corrective nudge fed back into the graph on such a re-entry.
_DELEGATION_NUDGE = (
    "Your previous response set include_subagent_output=true but you did not call the `task` tool, "
    "so no sub-agent was actually invoked and there is no sub-agent output to include. "
    "Do not finalize yet. Call the `task` tool now to delegate the work to the appropriate sub-agent, "
    "then base your final response on the sub-agent's result."
)


class OrchestratorDeepAgentExecutor(AgentExecutor):
    """OrchestratorDeepAgent Executor Example."""

    def __init__(self, cost_logger=None):
        # Read orchestrator thinking configuration from environment
        self.agent = OrchestratorDeepAgent(cost_logger=cost_logger)
        self.registry_service = RegistryService()
        self.registry_service.set_console_tokens(self.agent.console_tokens)

    async def _get_user_from_registry(
        self, sub: str, access_token: str | None = None, sub_agent_config_hash: str | None = None
    ) -> User:
        """Fetch user from registry using the provided sub.

        Args:
            sub: The user's sub (OIDC subject identifier)
            access_token: The user's access token for authenticated API calls
            sub_agent_config_hash: Optional config hash for console testing mode

        Returns:
            User object with all user-specific data

        Raises:
            ServerError: If user is not found in registry
        """
        user = await self.registry_service.get_user(
            sub, access_token=access_token, sub_agent_config_hash=sub_agent_config_hash
        )
        if not user:
            logger.error(f"[REGISTRY] User with sub {sub} not found in registry")
            raise InvalidParamsError()
        return user

    @staticmethod
    def _extract_hitl_decisions(context: RequestContext) -> dict | None:
        """Extract HITL decisions from the incoming A2A message DataPart.

        Clients send decisions as a DataPart with {"decisions": [...]}.

        Returns:
            A dict like ``{"decisions": [{"type": "approve"}]}``, or ``None`` when
            the client sent no such DataPart. ``None`` is NOT a rejection: the user
            may simply have typed "approve it" instead of clicking the card, and
            those words are the answer. Fabricating a reject here (what this used
            to do) discarded them before anything could read them, so a typed
            approval came back to the user as "the call was rejected". The safe
            default now lives one step further down, in ``decisions_from_resume``,
            which rejects whenever the words cannot be read as a clear yes.
        """
        data = OrchestratorDeepAgentExecutor._decisions_part(context)
        if data is None:
            logger.info("[HITL] No data part with decisions: the user's own words are the answer")
        return data

    @staticmethod
    def _decisions_part(context: RequestContext) -> dict | None:
        """The ``{"decisions": [...]}`` DataPart of the incoming message, if it has one."""
        from google.protobuf.json_format import MessageToDict

        if context.message and context.message.parts:
            for part in context.message.parts:
                if part.WhichOneof("content") == "data":
                    data = MessageToDict(part.data)
                    if isinstance(data, dict) and "decisions" in data:
                        return data
        return None

    @staticmethod
    def _extract_authorization_decision(context: RequestContext) -> dict | None:
        """The client's answer to an ``auth-required`` prompt, when it sent one.

        Clients that negotiated the in-task-auth extension answer with a DataPart
        ``{"authorization": {"decision": "approved"|"declined", "message": "..."}}``
        — the same shape convention as ``decisions``, one level up because an
        authorization is a single yes/no about the task, not a list of per-call
        verdicts.

        Returns None when the client said nothing structured. That is NOT a
        rejection: the user may simply have typed a sentence, which the model
        node is left to interpret (see AuthErrorDetectionMiddleware).
        """
        from google.protobuf.json_format import MessageToDict

        if context.message and context.message.parts:
            for part in context.message.parts:
                if part.WhichOneof("content") != "data":
                    continue
                data = MessageToDict(part.data)
                decision = data.get("authorization") if isinstance(data, dict) else None
                if isinstance(decision, dict) and decision.get("decision"):
                    return decision
        return None

    @staticmethod
    def _action_request_call_id(action_request: Any) -> Any:
        """Extract the stable per-call id an action_request carries, if any.

        Attached as top-level ``args._call_id`` by the outbound HITL builders (PTC
        ``_build_ptc_hitl_request`` and ConditionalHumanInTheLoopMiddleware) for EVERY
        interrupted call — static guard, risk-scored, or PTC eval. Returns ``None`` for
        action_requests that predate / don't carry it.
        """
        if not isinstance(action_request, dict):
            return None
        return (action_request.get("args") or {}).get("_call_id")

    @staticmethod
    async def _classify_authorization_reply(interrupts: Any, query: Any) -> dict | None:
        """Read words typed at an authorization prompt as an explicit answer.

        The pending interrupt's KIND is known here and nowhere further down, which
        is what makes this the right place: a client that never negotiated the
        in-task-auth extension answers "No way I'll authorize this!" as plain text,
        and everything downstream then has to guess whether those words were even
        about the authorization.

        Turning them into the structured answer here means the sub-agent receives a
        real decision — which its middleware can act on BEFORE running the tool.
        That matters: once the user has completed the login in their browser the
        retry SUCCEEDS, so a refusal that is only read on the failure path is read
        by nobody and the call goes through anyway.

        Returns the authorization dict, or None to hand the words down unchanged.
        """
        if not isinstance(query, str) or not query.strip():
            return None
        auth_tools = [
            str((getattr(intr, "value", intr) or {}).get("tool") or "")
            for intr in interrupts
            if interrupt_kind(getattr(intr, "value", intr)) == KIND_AUTH
        ]
        if not auth_tools:
            return None
        named = name_or_nothing(auth_tools[0])
        subject = f"`{named}`" if named else "a tool"
        intent = await classify_reply(
            query,
            [],
            question=(
                f"The assistant asked the user to authorize {subject} (a one-time login in their "
                "browser) before it could run. Read their reply as: approve = the authorization is "
                "done / go ahead and retry; reject = they refuse to authorize it."
            ),
        )
        if intent == "approve":
            return {"decision": "approved", "message": query}
        if intent == "reject":
            return {"decision": "declined", "message": query}
        return None

    @classmethod
    def _decisions_for_interrupt(cls, action_requests: list, hitl_decisions: list, decisions_by_id: dict) -> list:
        """Resolve the decision list for ONE interrupt, aligned to its action_requests.

        - By id (new clients): when the client sent id-keyed decisions, align each
          action_request to its own decision by ``call_id``. Robust to client ordering,
          to model replay reordering, and to a flat by-id list spanning multiple
          co-pending interrupts. Any call whose decision is missing (stale/absent
          ``call_id``) defaults to a safe reject — the returned list is therefore always
          exactly ``len(action_requests)`` long, so a partial payload can never crash the
          downstream count check nor silently auto-approve an unanswered call.
        - Blanket (legacy clients): a single decision is replicated to the
          action_request count. Anything else passes through unchanged.
        """
        n = len(action_requests)
        if n > 0 and decisions_by_id:
            call_ids = [cls._action_request_call_id(ar) for ar in action_requests]
            return [decisions_by_id.get(cid, {"type": "reject"}) for cid in call_ids]
        if len(hitl_decisions) == 1 and n > 1:
            return hitl_decisions * n
        return hitl_decisions

    @staticmethod
    async def _refuse_foreign_interrupt(state: Any, user_id: str, updater: TaskUpdater, task: Any) -> bool:
        """Answer, and report True, when *user_id* writes into someone else's pending interrupt.

        A pending interrupt belongs to the speaker whose turn raised it. In a
        channel conversation anyone can write next, and reading their message (or
        button click) as the answer would let them approve another speaker's call
        and resume it under their own token. The graph is left untouched, so the
        interrupt stays pending for its speaker.
        """
        if not getattr(state, "interrupts", None):
            return False
        owner = interrupt_owner(state)
        if owner is None or owner.user_id == user_id:
            return False
        logger.info(
            f"[INTERRUPT-OWNER] user_id={user_id} wrote while an interrupt raised by "
            f"user_id={owner.user_id} is pending on context {task.context_id}; refused"
        )
        await updater.update_status(
            TaskState.TASK_STATE_COMPLETED,
            new_text_message(foreign_interrupt_message(owner.user_name), context_id=task.context_id, task_id=task.id),
        )
        return True

    @classmethod
    async def _refuse_stale_decision(
        cls, state: Any, context: RequestContext, updater: TaskUpdater, task: Any
    ) -> bool:
        """Answer, and report True, when a clicked decision has no pending call to answer.

        A chat card keeps its buttons after the user answered it in words, or after a
        newer card replaced it. A click on it arrives with no text: with nothing
        pending it ran as an empty turn ("your message was empty"), and against a
        newer card its unmatched call id silently rejected that card. The graph is
        left untouched, so a newer pending card stays answerable.
        """
        extracted = cls._decisions_part(context)
        authorization = cls._extract_authorization_decision(context)
        if extracted is None and authorization is None:
            return False
        interrupts = getattr(state, "interrupts", None) or ()
        if not interrupts and extracted is None:
            # A sign-in answer for a REMOTE sub-agent: its auth-required ends the turn
            # without an orchestrator interrupt, and the message's text asks to retry.
            return False
        if interrupts:
            decisions = [d for d in (extracted or {}).get("decisions", []) if isinstance(d, dict)]
            ids = {d["id"] for d in decisions if d.get("id")}
            if not ids:
                return False  # a blanket decision answers whatever is pending
            pending: set[Any] = set()
            for intr in interrupts:
                value = getattr(intr, "value", intr)
                if isinstance(value, dict) and "action_requests" in value:
                    pending.update(cls._action_request_call_id(ar) for ar in value.get("action_requests") or [])
                elif isinstance(value, dict) and "client_action_request" in value:
                    # The browser's result to a client action (read the page, fill a form):
                    # matched by request id, and a result still resolves without one.
                    if any("client_action_result" in d for d in decisions):
                        return False
                    pending.add((value.get("client_action_request") or {}).get("id"))
                else:
                    return False  # an authorization prompt or another question: no id to compare
            if ids & pending:
                return False
        logger.info(f"[HITL] A decision arrived for no pending call on context {task.context_id}; nothing was run")
        await updater.update_status(
            TaskState.TASK_STATE_COMPLETED,
            new_text_message(STALE_DECISION_MESSAGE, context_id=task.context_id, task_id=task.id),
        )
        return True

    @classmethod
    def _build_interrupt_resume_map(
        cls,
        interrupts: Any,
        hitl_decisions: list | None,
        query: Any,
        authorization: dict | None = None,
    ) -> dict[str, Any]:
        """Build an interrupt-id-keyed resume map for ``Command(resume=...)``.

        LangGraph >=1.2 requires an id-keyed map whenever more than one interrupt is
        pending (e.g. two parallel ``task`` dispatches that each surfaced a sub-agent
        HITL) — a bare ``Command(resume=value)`` raises RuntimeError in that case.
        ``Interrupt.id`` is the xxh3 namespace hash the runtime matches the map against
        (``types.Interrupt.from_ns`` <-> ``pregel/_algo._scratchpad``), so keying by
        ``intr.id`` is correct for 1 *or* N pending interrupts.

        Decisions are aligned to each interrupt's ``action_requests`` by per-call id
        when the client sends them (one decision per call), else the single blanket
        decision is replicated. A flat by-id decision list is self-routing across both
        levels of multiplicity — interrupts (by ``intr.id``) and action_requests within
        an interrupt (by ``call_id``). Non-HITL interrupts (auth, etc.) resume with the
        raw ``query``.
        """
        decisions_by_id = {d["id"]: d for d in (hitl_decisions or []) if isinstance(d, dict) and "id" in d}
        resume_map: dict[str, Any] = {}
        for intr in interrupts:
            intr_value = getattr(intr, "value", intr)
            if isinstance(intr_value, dict) and "action_requests" in intr_value:
                action_requests = intr_value.get("action_requests", [])
                if hitl_decisions is None and not authorization:
                    # The user typed instead of clicking ("approve it", "no, stop").
                    # Their words ARE the answer: hand them to the reader, which
                    # classifies them and rejects unless they clearly mean yes
                    # (agent_common.core.hitl_resume). Turning them into a reject
                    # here answered a typed approval with "the call was rejected".
                    resume_map[intr.id] = query
                    logger.info(f"Resuming HITL interrupt {intr.id} with the user's reply (no decision sent)")
                    continue
                per = cls._decisions_for_interrupt(action_requests, hitl_decisions or [], decisions_by_id)
                if authorization and not decisions_by_id:
                    # The client answered an AUTHORIZATION prompt while this approval
                    # was the pending question (the agent re-ran the blocked tool and
                    # its guard asked again). Reject it explicitly, with the reason —
                    # the synthetic blanket reject `_extract_hitl_decisions` falls back
                    # to is safe but tells the model nothing it can act on.
                    translated = structural_decisions({"authorization": authorization}, action_requests)
                    if not translated and not per:
                        # A verdict this build does not recognize reads as neither
                        # approved nor declined, and `{"decisions": []}` against N
                        # pending calls kills the turn in the HITL middleware's count
                        # check ("Number of decisions (0) does not match"). An
                        # explicit rejection carrying the user's words is the same
                        # fail-safe `main` had, and the model can act on it.
                        translated = reject_decisions(
                            action_requests,
                            _UNREADABLE_AUTHORIZATION_MESSAGE
                            + (f" They said: {authorization.get('message')}" if authorization.get("message") else ""),
                        )
                    if translated:
                        per = translated
                resume_map[intr.id] = {"decisions": per}
                tool_names = [ar.get("name") for ar in action_requests if isinstance(ar, dict)]
                logger.info(f"Resuming HITL interrupt {intr.id} for tools {tool_names} with {len(per)} decision(s)")
            elif isinstance(intr_value, dict) and "client_action_request" in intr_value:
                # Client-action round trip: resume the paused client_action tool
                # with the browser's result, matched by the request id the SDK
                # echoed on its decision. A resume WITHOUT a result (the user
                # typed a message while the turn was parked, or the request id
                # got lost) hands the tool an explicit no-result so it reports
                # honestly instead of assuming success.
                request = intr_value.get("client_action_request") or {}
                decision = decisions_by_id.get(request.get("id"))
                if not isinstance(decision, dict) or "client_action_result" not in decision:
                    # Id-less fallback: a single result-bearing decision still resolves.
                    # `hitl_decisions` is None whenever the client sent no decisions
                    # DataPart at all — the user typed a message while the round trip
                    # was parked, which is precisely the case this fallback is for.
                    decision = next(
                        (d for d in (hitl_decisions or []) if isinstance(d, dict) and "client_action_result" in d),
                        None,
                    )
                result = decision.get("client_action_result") if isinstance(decision, dict) else None
                resume_map[intr.id] = result if isinstance(result, dict) else {"ok": False, "reason": "no-result"}
                logger.info(
                    f"Resuming client-action interrupt {intr.id} "
                    f"({'with result' if isinstance(result, dict) else 'WITHOUT result'})"
                )
            elif isinstance(intr_value, dict) and intr_value.get("task_state") == TaskState.TASK_STATE_AUTH_REQUIRED:
                # In-task authorization. A client that negotiated the extension
                # answers explicitly, and the middleware acts on it without
                # guessing: approved → retry the tool, declined → tell the agent
                # so it stops pushing the URL. Without a structured answer the
                # user's own words are handed through, and the model node reads
                # them (there is nothing better placed to judge "ok done" against
                # "no, those scopes are too wide").
                if authorization:
                    # Stamp WHICH call the answer settles. The client only sends a
                    # verdict; the interrupt knows the blocked call, and without
                    # that id the middleware's pre-run veto applies a "no" to every
                    # parallel tool call in the node, not just the one that asked.
                    settled = dict(authorization)
                    for key in ("tool", "tool_call_id"):
                        if intr_value.get(key) and not settled.get(key):
                            settled[key] = intr_value[key]
                    resume_map[intr.id] = {"authorization": settled}
                    logger.info(
                        f"Resuming auth interrupt {intr.id} with an explicit "
                        f"'{settled.get('decision')}' decision for call "
                        f"{settled.get('tool_call_id') or '(unknown)'}"
                    )
                else:
                    resume_map[intr.id] = query
                    logger.info(f"Resuming auth interrupt {intr.id} with the user's reply (no decision sent)")
            else:
                resume_map[intr.id] = query
                logger.info(f"Resuming non-HITL interrupt {intr.id}")
        return resume_map

    async def _build_user_config(
        self,
        user: User,
        user_sub: str,
        user_token: str,
        user_name: str,
        user_email: str,
        user_groups: list[str],
        model_choice: ModelType | None,
        message_formatting: Literal["markdown", "slack", "google-chat", "plain"],
        client_user_handle: str | None,
        sub_agent_config_hash: str | None,
        enable_thinking: bool | None = None,
        thinking_level: str | None = None,
        client_objects: list | None = None,
        page_context: dict | None = None,
        entitlement_version: str | None = None,
        settings_version: str | None = None,
    ) -> UserConfig:
        """Build complete UserConfig with all data and discovered capabilities.

        Args:
            user: User object from registry
            user_sub: OIDC subject from JWT
            user_token: User access token
            user_name: User's full name
            user_email: User's email
            user_groups: User's group memberships
            model_choice: Optional model preference
            message_formatting: Message formatting style
            client_user_handle: Optional client user handle for @-mentions (Slack: <@U123>, Google Chat: <users/123>)
            sub_agent_config_hash: Optional console mode config hash
            preferred_model: Optional preferred model from registry
            enable_thinking: Optional thinking configuration from client
            thinking_level: Optional thinking level from client
            entitlement_version: Per-user entitlement stamp fetched this turn (cache key input)
            settings_version: Per-user settings stamp fetched this turn (embedded-runnable cache key input)

        Returns:
            UserConfig: Fully initialized with static data and discovered tools/agents
        """
        # Build base UserConfig with static data from registry and request context
        user_config = UserConfig(
            user_sub=user_sub,  # OIDC sub from JWT
            user_id=user.id,  # Stable database ID from registry
            access_token=SecretStr(user_token),
            name=user_name,
            email=user_email,
            groups=user_groups,  # Pass groups for authorization
            model=model_choice,
            message_formatting=message_formatting,
            client_user_handle=client_user_handle,
            sub_agent_config_hash=sub_agent_config_hash,
            entitlement_version=entitlement_version,
            settings_version=settings_version,
            language=user.language,
            timezone=user.timezone,
            custom_prompt=user.custom_prompt,
            local_subagents=user.local_subagents,
            agent_metadata=user.agent_metadata,
            tool_names=user.tool_names,
            accessible_catalog_ids=user.catalog_ids or None,
            enable_thinking=enable_thinking,
            thinking_level=thinking_level,
            user_system_role=user.system_role,
            tool_bypass_rules=user.tool_bypass_rules,
            client_objects=client_objects,
            page_context=page_context,
        )

        # Discover capabilities (tools and sub-agents), memoized per-user to avoid
        # re-running the ~3s discovery (gatana token exchange + fetch servers + per-server
        # list_tools) on every turn. Keyed by the entitlement-determining inputs (incl. the
        # per-turn entitlement version) so any entitlement change invalidates automatically;
        # entries are bounded by the token expiry.
        cache = get_discovery_cache(AgentSettings.AGENT_DISCOVERY_CACHE_TTL)
        dkey = cache_key(
            user_sub=user_config.user_sub,
            groups=user_config.groups,
            sub_agent_config_hash=user_config.sub_agent_config_hash,
            policy_version=AgentSettings.ENTITLEMENT_POLICY_VERSION,
            entitlement_version=user_config.entitlement_version,
        )
        cached = cache.get(dkey)
        user_token_value = user_config.access_token.get_secret_value()
        if cached is not None:
            tools, sub_agents, token_provider = cached
            # The provider mints this user's MCP bearers at call time; hand it the token the
            # user presented *this* turn so exchanges never run against a rotated-out one.
            if token_provider is not None:
                token_provider.update_subject_token(user_token_value)
            logger.info(
                "[DISCOVERY-CACHE] hit for user_sub=%s (%d tools, %d sub-agents) — skipping discovery",
                user_config.user_sub,
                len(tools),
                len(sub_agents),
            )
        else:
            logger.debug(f"[DISCOVERY-CACHE] miss; discovering capabilities for user_sub: {user_config.user_sub}")
            report = DiscoveryReport()
            sub_agents = await self.agent.agent_discovery_service.register_agents(
                agent_metadata=user_config.agent_metadata or {},
                token=user_config.access_token.get_secret_value(),
                report=report,
            )
            # Discover ALL tools (without whitelist)
            # The whitelist will be applied later in build_runtime_context for orchestrator binding
            # Server info is stored in tool.metadata["server_name"] by build_lazy_tools
            discovery = self.agent.tool_discovery_service
            token_provider = discovery.make_token_provider(user_token_value) if discovery.oauth2_client else None
            tools = await discovery.discover_tools(
                user_token_value,
                white_list=None,  # Don't filter here - GP agent needs access to all tools
                token_provider=token_provider,
                report=report,
            )
            # A partial result is cached only briefly: long enough that a source which
            # keeps failing (a dead server, a dev stack without the gateway) does not
            # cost a full discovery on every turn, short enough that one timeout does not
            # hide tools for the whole TTL.
            cache.put(
                dkey,
                (tools, sub_agents, token_provider),
                user_token_value,
                ttl_seconds=None if report.complete else PARTIAL_DISCOVERY_TTL_S,
            )
            if report.complete:
                logger.info(
                    "[DISCOVERY-CACHE] miss → discovered %d tools, %d sub-agents for user_sub=%s",
                    len(tools),
                    len(sub_agents),
                    user_config.user_sub,
                )
            else:
                logger.warning(
                    "[DISCOVERY-CACHE] miss → partial discovery (%s): %d tools for user_sub=%s, cached %ss",
                    "; ".join(report.reasons),
                    len(tools),
                    user_config.user_sub,
                    PARTIAL_DISCOVERY_TTL_S,
                )
        logger.debug(f"Discovered {len(sub_agents)} sub-agents: {[agent['name'] for agent in sub_agents]}")
        logger.debug(f"Discovered {len(tools)} total tools (cached or fresh)")

        # Update user_config with discovered data
        user_config.tools = tools
        user_config.sub_agents = sub_agents
        user_config.token_provider = token_provider

        logger.debug(f"Built complete UserConfig with {len(user_config.sub_agents)} sub-agents")

        return user_config

    @mcp_run  # one MCP client per server for this turn, sub-agents included
    async def execute(
        self,
        context: RequestContext,
        event_queue: EventQueue,
    ) -> None:
        """Execute the agent task, handling both new requests and resumption from interrupts.

        This method implements the resumption mechanism for LangGraph interrupts:

        1. For new requests: Execute the agent normally using agent.stream()
        2. For resumption: Detect auth completion patterns in the user message
        3. If resuming: Use Command(resume=query) to resume from interrupt
        4. The graph resumes from where interrupt() was called

        The resumption happens when:
        - The graph has pending interrupts
        - The user message contains auth completion patterns
        - The Command(resume=value) is streamed to the graph

        This allows seamless continuation after authentication without losing context.

        Authentication:
        - User identity is validated by OidcAuthMiddleware before this method is called
        - Only authenticated users with valid OIDC tokens can reach this point
        - User info is available in request.state.user (set by middleware) but not directly
          accessible here since A2A SDK abstracts the request layer
        """
        # Note: Authentication is enforced at the middleware layer
        # All requests reaching this method have already been authenticated
        logger.debug("Executing request from authenticated user")

        error = self._validate_request(context)
        if error:
            raise InvalidParamsError()

        query = context.get_user_input()
        task = context.current_task
        logger.debug(f"Starting execution for query: {query}")
        logger.debug(f"Current task: {task}")
        if not task:
            task = new_task_from_user_message(context.message)  # type: ignore
            await event_queue.enqueue_event(task)
        updater = TaskUpdater(event_queue, task.id, task.context_id)

        context_id = task.context_id

        # Extract caller identity early for steering authorization
        caller_sub: str | None = None
        if context.call_context and hasattr(context.call_context, "state"):
            caller_sub = context.call_context.state.get("user_sub")

        # Attribute this request's gateway LLM calls so the proxy CostLogger can bill them.
        # The orchestrator's own (top-level) model calls reach the gateway via
        # the attribution http client, which stamps these ContextVars onto
        # x-litellm-spend-logs-metadata at send time. Without this they arrive with no
        # user_sub and the proxy drops them. (Sub-agents set their own via
        # create_runnable_config.) ContextVars propagate to the graph's async tasks.
        # The installation (tenant) the calling bot stamped on its A2A message metadata — equal to
        # the botName the bot registered its delivery channels under. Threaded into attribution so
        # console MCP tools (console_list_delivery_channels) can scope channels to this caller.
        caller_installation: str | None = None
        if context.message and context.message.metadata and isinstance(context.message.metadata, dict):
            installation = context.message.metadata.get("installation")
            if isinstance(installation, str) and installation:
                caller_installation = installation

        if caller_sub or caller_installation:
            from ringier_a2a_sdk.cost_tracking.attribution import set_attribution

            set_attribution(user_sub=caller_sub, conversation_id=context_id, installation=caller_installation)
        # Extract caller's channel ID from message metadata (for multi-user conversations)
        caller_channel_id: str | None = None
        if context.message and context.message.metadata and isinstance(context.message.metadata, dict):
            caller_channel_id = context.message.metadata.get("slackChannelId") or context.message.metadata.get(
                "googleChatSpaceId"
            )

        # --- Continuous Interaction Turn: register this turn, or route to the active one ---
        # try_register atomically claims the turn for this context_id, or returns the
        # already-active stream so we steer into it instead of starting a second execution.
        # Going through the StreamCoordinator (not the registry dict directly) keeps this
        # executor covered when a cross-replica coordinator is installed via
        # set_stream_coordinator, and closes the old check-then-register gap between two
        # separate lock acquisitions.
        stream_info = ActiveStreamInfo(context_id=context_id, task_id=task.id, owner_sub=caller_sub)
        active = await get_stream_coordinator().try_register(stream_info)
        if active is not None:
            # Verify the caller belongs to this conversation.
            # Channel (Slack): check caller's channel matches the stream's assistant_id.
            # Personal: check caller's user_sub matches the stream owner.
            # If scope is not yet set (race: stream just registered), allow through.
            if active.scope == "channel":
                if active.assistant_id and caller_channel_id != active.assistant_id:
                    logger.warning(
                        f"[STEERING] Rejected steering for context_id={context_id}: "
                        f"caller channel_id does not match stream assistant_id"
                    )
                    raise InvalidParamsError()
            elif active.scope == "personal":
                if active.owner_sub and caller_sub != active.owner_sub:
                    logger.warning(
                        f"[STEERING] Rejected steering for context_id={context_id}: "
                        f"caller_sub={caller_sub} does not match stream owner"
                    )
                    raise InvalidParamsError()
            if active.message_queue.qsize() >= MAX_STEERING_QUEUE_DEPTH:
                logger.warning(
                    f"[STEERING] Queue full for context_id={context_id} "
                    f"(depth={active.message_queue.qsize()}), rejecting"
                )
                raise InvalidParamsError()
            logger.info(
                f"[STEERING] Active stream found for context_id={context_id}, "
                f"queuing message for running orchestrator (queue depth: {active.message_queue.qsize() + 1})"
            )
            active.message_queue.put_nowait(context.message)
            # Also put into orchestrator-local queue (read by SteeringMiddleware)
            steering_queue = get_steering_queue(context_id)
            if steering_queue is not None:
                steering_queue.put_nowait(context.message)
            # Acknowledge-only: emit a status-update (NOT a raw Task object)
            # so the SSE response has at least one event, then return.
            # Using TaskStatusUpdateEvent avoids the "Task is already set"
            # error on the client's ClientTaskManager when the event queue
            # is a tapped child that also receives parent events.
            await event_queue.enqueue_event(
                TaskStatusUpdateEvent(
                    task_id=task.id,
                    context_id=task.context_id,
                    status=TaskStatus(
                        state=task.status.state,
                        message=task.status.message,
                    ),
                )
            )
            return

        # Turn claimed — set up the orchestrator-local steering queue and proceed.
        orch_queue: asyncio.Queue[Message] = asyncio.Queue()
        register_steering_queue(context_id, orch_queue)

        # ZERO-TRUST: Extract verified user_sub and token from call_context (set by RequestContextBuilder)
        if context.call_context and hasattr(context.call_context, "state"):
            try:
                user_sub = context.call_context.state["user_sub"]  # OIDC subject from JWT
                user_token = context.call_context.state["user_token"]
                user_name = context.call_context.state["user_name"]
                user_email = context.call_context.state["user_email"]
                user_groups = context.call_context.state.get("user_groups", [])
                # Optional: console mode sub-agent config hash for isolated testing
                sub_agent_config_hash = context.call_context.state.get("sub_agent_config_hash")
            except KeyError as e:
                logger.error(f"[ZERO-TRUST] Missing expected user context key: {e}")
                raise InvalidParamsError() from e
        else:
            logger.error("[ZERO-TRUST] No user_token found in call_context - authentication may have failed")
            raise InvalidParamsError()

        # Set the access token for cost tracking (ContextVar)
        set_request_access_token(user_token)
        logger.info(f"[ZERO-TRUST] Using verified user_sub for graph retrieval: {user_sub}")
        if sub_agent_config_hash:
            logger.info(f"[CONSOLE] Console mode enabled for sub-agent config hash: {sub_agent_config_hash}")

        # One cheap call per turn: the user's entitlement and settings stamps. The entitlement
        # stamp goes into every per-user cache key below, so a changed entitlement (activated
        # sub-agent, whitelist, role, group default, gateway server access, ...) makes the
        # stale entries unreachable on this turn — on every replica, with no push-based
        # invalidation. The settings stamp keys the caches whose value bakes in the user's
        # preferences (model, language, custom prompt): the user record and the embedded
        # runnable. Discovery does not depend on them and keys on the entitlement stamp only. Awaited
        # inline: the only awaits it could overlap (turn registration) are in-memory, and an
        # inline call has no lifetime to manage across the raise paths above.
        stamps = resolve_user_stamps(user_sub, await self.registry_service.get_user_stamps(user_token))
        entitlement_version = stamps.entitlement if stamps else None
        # The tool-gateway caches each user's listing per stamp (ADR-0018 Amendment 11): its
        # requests in this turn name it, so a server connected since the last turn is listed.
        current_entitlement_version.set(entitlement_version)

        # Fetch user from registry to get stable database ID (user.id). Memoized per-user
        # (keyed incl. groups + entitlement and settings stamps + policy_version) to avoid the
        # ~1s of console-backend calls on every turn; entry bounded by the user token's expiry.
        ucache = get_user_cache(AgentSettings.AGENT_DISCOVERY_CACHE_TTL)
        ukey = cache_key(
            user_sub=user_sub,
            groups=user_groups,
            sub_agent_config_hash=sub_agent_config_hash,
            policy_version=AgentSettings.ENTITLEMENT_POLICY_VERSION,
            entitlement_version=entitlement_version,
            settings_version=stamps.settings if stamps else None,
        )
        user = ucache.get(ukey)
        if user is not None:
            logger.info(f"[USER-CACHE] hit for user_sub={user_sub}, database_id={user.id}")
        else:
            user = await self._get_user_from_registry(
                user_sub,
                access_token=user_token,
                sub_agent_config_hash=sub_agent_config_hash,
            )
            ucache.put(ukey, user, user_token)
            logger.info(f"[REGISTRY] Retrieved user from registry: database_id={user.id}, sub={user.sub}")

        # Extract metadata from both message-level and params-level (message takes priority)
        # Keys only: the metadata carries the page's client objects with their form values.
        logger.info(f"[EXECUTOR] Params-level metadata keys: {_metadata_keys(context.metadata)}")
        logger.info(
            f"[EXECUTOR] Message-level metadata keys: {_metadata_keys(context.message.metadata if context.message else None)}"
        )
        message_metadata = context.message.metadata if context.message and context.message.metadata else {}
        params_metadata = context.metadata or {}

        # Merge metadata with message-level taking priority
        request_metadata = {**params_metadata, **message_metadata}

        model_choice = user.preferred_model or request_metadata.get("model")
        # Embedded Nannos: per-turn manifest of on-screen ontology objects the
        # embedding client registered ({type, id, scope, label?, fields?}).
        # Message.metadata is a protobuf Struct, so the value arrives as a
        # ListValue wrapper — unwrap it to plain python before use.
        raw_client_objects = request_metadata.get("clientObjects")
        client_objects: list | None = None
        if raw_client_objects is not None:
            if hasattr(raw_client_objects, "DESCRIPTOR"):
                from google.protobuf.json_format import MessageToDict

                converted = MessageToDict(raw_client_objects)
                if isinstance(converted, list) and converted:
                    client_objects = converted
            elif isinstance(raw_client_objects, list) and raw_client_objects:
                client_objects = raw_client_objects
        if client_objects:
            logger.info(f"[CLIENT-OBJECTS] Manifest received: {describe_client_objects(client_objects)}")

        # Embedded Nannos: the page the user is CURRENTLY on ({key, label?,
        # description?, data?}), published by the host on navigation and sent
        # with every turn. Same protobuf-Struct unwrap caveat as the manifest.
        raw_page_context = request_metadata.get("pageContext")
        page_context: dict | None = None
        if raw_page_context is not None:
            if hasattr(raw_page_context, "DESCRIPTOR"):
                from google.protobuf.json_format import MessageToDict

                converted_page = MessageToDict(raw_page_context)
                if isinstance(converted_page, dict) and converted_page:
                    page_context = converted_page
            elif isinstance(raw_page_context, dict) and raw_page_context:
                page_context = raw_page_context
        if page_context:
            logger.info(f"[PAGE-CONTEXT] Current page received: {page_context.get('key')!r}")

        # Embedded Nannos (execute-only, ADR-0004): the console-backend maps the
        # embedding app-id → a scoped domain sub-agent and passes its id here. When
        # present we run THAT sub-agent as the top-level graph — bypassing the routing
        # orchestrator turn — via the same interactive executor loop below.
        # Numbers arrive through the protobuf Struct as floats, so coerce defensively.
        embedded_sub_agent_id: int | None = None
        _raw_embedded_id = request_metadata.get("executeOnlySubAgentId") or request_metadata.get("subAgentId")
        if _raw_embedded_id is not None:
            try:
                embedded_sub_agent_id = int(float(_raw_embedded_id))
            except (TypeError, ValueError):
                logger.warning(f"[EMBEDDED] Ignoring non-numeric execute-only sub-agent id: {_raw_embedded_id!r}")

        enable_thinking = user.enable_thinking or request_metadata.get("enableThinking") in ("true", "1", "yes")
        thinking_level = user.thinking_level or request_metadata.get("thinkingLevel") if enable_thinking else None
        logger.debug(
            f"[THINKING CONFIG] model_choice={model_choice}, enable_thinking={enable_thinking}, thinking_level={thinking_level}"
        )

        # No models configured on the gateway → guide the admin instead of failing deep
        # in the graph with an opaque provider error. Only fire when the gateway was
        # reached and genuinely returned nothing — a transient/cold-start fetch failure
        # leaves the cache empty too, and must NOT be reported as "no model configured".
        try:
            from agent_common.core.model_factory import models_known_empty

            no_models_configured = models_known_empty()
        except Exception as e:  # don't block on a transient gateway hiccup
            logger.debug(f"Gateway model availability check failed ({e}); proceeding")
            no_models_configured = False
        if no_models_configured:
            await updater.update_status(
                TaskState.TASK_STATE_FAILED,
                new_text_message(
                    "No language model is configured yet. An administrator needs to register at "
                    "least one model in the Console (Admin → Model Gateway) before I can respond.",
                    context_id=task.context_id,
                    task_id=task.id,
                ),
            )
            return

        # Check budget guard before processing request
        budget_guard = get_budget_guard()
        if budget_guard and budget_guard.enabled and budget_guard.is_locked:
            status = budget_guard.get_status()
            if status.locked_by_error:
                # Fail-closed because spend couldn't be verified (transient IdP/network/backend
                # blip), NOT a real overspend. Don't misdirect the user to an administrator — the
                # guard fast-retries and typically clears within seconds.
                logger.warning(
                    f"Request rejected: budget status could not be verified ({status.lock_reason}). "
                    f"Fail-closed until the next successful poll."
                )
                budget_message = (
                    "Service temporarily unavailable: I couldn't verify the spending budget just "
                    "now. This is usually a brief hiccup — please try again in a moment."
                )
            else:
                logger.warning(
                    f"Request rejected due to budget lock. "
                    f"Spend: ${status.spend_usd}/${status.limit_usd} ({status.usage_percentage:.1f}%)."
                )
                budget_message = (
                    "Service temporarily unavailable: the monthly spending budget has been exceeded. "
                    "Please contact an administrator to increase the budget or wait until next month."
                )
            await updater.update_status(
                TaskState.TASK_STATE_FAILED,
                new_text_message(budget_message, context_id=task.context_id, task_id=task.id),
            )
            return

        user_config = None
        try:
            # Extract client user handle - support both Slack and Google Chat
            # Client may send 'slackUserId' (camelCase) or 'slack_user_id' (snake_case)
            slack_user_id = request_metadata.get("slackUserId")
            slack_channel_id = request_metadata.get("slackChannelId")  # for filesystem namespace isolation

            # Google Chat metadata
            google_chat_user_id = request_metadata.get("googleChatUserId")
            google_chat_space_id = request_metadata.get("googleChatSpaceId")

            # Determine channel_id from either Slack or Google Chat
            channel_id = slack_channel_id or google_chat_space_id

            # Update stream info with scope and assistant_id now that we have them
            # Slack: Public channels (which start with C) or private channels/group DMs (which start with G), a 1:1 direct message channel ID always starts with a D (e.g., D12345678).
            # Google-chat: in the google-chat client we set a spaceId just whenever source != direct_message.
            if (slack_channel_id and not slack_channel_id.startswith("D")) or google_chat_space_id:
                stream_info.scope = "channel"
                stream_info.assistant_id = channel_id
            else:
                stream_info.scope = "personal"
                # Use database ID (not OIDC sub) to match docstore tools
                stream_info.assistant_id = str(user.id)

            if slack_user_id:
                client_user_handle = f"<@{slack_user_id}>"
            elif google_chat_user_id:
                client_user_handle = f"<{google_chat_user_id}>"
            else:
                client_user_handle = None

            # Extract message formatting - support both naming conventions.
            # Normalized through agent-common so an unknown or oddly-typed value degrades
            # to Markdown here exactly as it does on the scheduled path.
            message_formatting = normalize_message_formatting(
                request_metadata.get("messageFormatting") or request_metadata.get("message_formatting")
            )

            # Build complete UserConfig with all data and discovered capabilities
            user_config = await self._build_user_config(
                user=user,
                user_sub=user_sub,
                user_token=user_token,
                user_name=user_name,
                user_email=user_email,
                user_groups=user_groups,
                model_choice=model_choice,
                message_formatting=message_formatting,
                client_user_handle=client_user_handle,
                sub_agent_config_hash=sub_agent_config_hash,
                enable_thinking=enable_thinking,
                thinking_level=thinking_level,
                client_objects=client_objects,
                page_context=page_context,
                entitlement_version=entitlement_version,
                settings_version=stamps.settings if stamps else None,
            )

            # Extract message parts for multimodal support (text + files)
            message_parts = context.message.parts if context.message else []

            # Check if we need to resume from an interrupt
            # Get or create graph for this user's configuration
            # ZERO-TRUST: Pass verified user_sub and user_token from call_context
            if user_config.enable_thinking is False:
                thinking_level = None
            elif user_config.enable_thinking is True and not user_config.thinking_level:
                thinking_level = "low"  # Default to low if enabled but not specified
            elif user_config.enable_thinking is True and user_config.thinking_level:
                thinking_level = user_config.thinking_level
            elif user_config.enable_thinking is None:
                thinking_level = self.agent._default_thinking_level

            # Normalize to a plain string. thinking_level may be a ThinkingLevel enum
            # (str-Enum) here, and it gets stored in config["metadata"] below, which
            # LangGraph persists into the checkpoint. Serializing the enum triggers a
            # "Deserializing unregistered type ... ThinkingLevel" warning from the
            # msgpack serde on read-back. The plain value works identically downstream
            # (the model factory maps it to reasoning_effort) and keeps the graph cache
            # key consistent across resolution paths.
            if isinstance(thinking_level, ThinkingLevel):
                thinking_level = thinking_level.value

            model_type = user_config.model if user_config.model else self.agent._default_model_type

            # Embedded execute-only: build the scoped sub-agent and use ITS graph as
            # the top-level graph, instead of the routing orchestrator graph. The rest
            # of the loop (resume detection, streaming, extensions) is generic over the
            # graph + the stream source selected at the astream call below.
            embedded_runnable = None
            embedded_target: LocalLangGraphSubAgentConfig | None = None
            if embedded_sub_agent_id is not None:
                embedded_target = next(
                    (
                        c
                        for c in (user_config.local_subagents or [])
                        if isinstance(c, LocalLangGraphSubAgentConfig) and c.sub_agent_id == embedded_sub_agent_id
                    ),
                    None,
                )
                if embedded_target is None:
                    logger.error(
                        f"[EMBEDDED] Requested execute-only sub-agent id={embedded_sub_agent_id} "
                        f"is not among the user's {len(user_config.local_subagents or [])} local sub-agent(s)"
                    )
                    await updater.update_status(
                        TaskState.TASK_STATE_FAILED,
                        new_text_message(
                            "This assistant isn't available for your account.",
                            context_id=task.context_id,
                            task_id=task.id,
                        ),
                    )
                    return
                # Reuse the built runnable across turns: _ensure_agent() re-runs the
                # OAuth exchange + MCP gateway list_tools + graph compilation, which is
                # seconds of time-to-first-token per message. Keyed like the discovery
                # cache (entitlements incl. the per-turn entitlement version + sub-agent
                # config hash) plus the settings stamp, because the runnable's system prompt
                # and default model come from the user's preferences, and the target id;
                # entries are token-bounded. The per-turn
                # <client_objects> manifest is NOT baked in — ClientObjectsMiddleware reads
                # it from config metadata per invocation.
                ecache = get_embedded_runnable_cache(AgentSettings.AGENT_DISCOVERY_CACHE_TTL)
                ekey = (
                    cache_key(
                        user_sub=user_config.user_sub,
                        groups=user_config.groups,
                        sub_agent_config_hash=user_config.sub_agent_config_hash,
                        policy_version=AgentSettings.ENTITLEMENT_POLICY_VERSION,
                        entitlement_version=user_config.entitlement_version,
                        settings_version=user_config.settings_version,
                    )
                    + f":{embedded_sub_agent_id}"
                )
                embedded_runnable = ecache.get(ekey)
                if embedded_runnable is None:
                    # Mark as the embedded entrypoint and isolate to just this agent —
                    # execute-only means no routing and no peer sub-agents. Two distinct
                    # flags, deliberately: ``embedded_entrypoint`` says this agent IS the
                    # top-level graph and so owns talking to the user (notify_user), while
                    # ``client_action_enabled`` says it may drive on-screen objects
                    # (client_action + <client_objects>). Both are true for an embed today;
                    # a future user-facing surface without on-screen objects would set only
                    # the first. Copy first: the config instance is shared by reference with
                    # the per-user cache, so an in-place mutation would leak the
                    # embedded-only flags into subsequent non-embedded turns for this user.
                    embedded_target = embedded_target.model_copy(
                        update={"embedded_entrypoint": True, "client_action_enabled": True}
                    )
                    user_config.local_subagents = [embedded_target]
                    runtime_context = self.agent.build_runtime_context(
                        user_config, sandbox_pool=self.agent.sandbox_pool
                    )
                    compiled = (runtime_context.subagent_registry or {}).get(embedded_target.name)
                    embedded_runnable = compiled.get("runnable") if compiled else None
                    if embedded_runnable is None:
                        logger.error(f"[EMBEDDED] Sub-agent '{embedded_target.name}' failed to build")
                        await updater.update_status(
                            TaskState.TASK_STATE_FAILED,
                            new_text_message(
                                "This assistant couldn't be started. Please try again.",
                                context_id=task.context_id,
                                task_id=task.id,
                            ),
                        )
                        return
                    await embedded_runnable._ensure_agent()
                    if embedded_runnable._agent is None:
                        # Sandbox sub-agents build their graph per-invocation (no cached
                        # ._agent); execute-only embedded doesn't support that path yet.
                        logger.error(f"[EMBEDDED] Sub-agent '{embedded_target.name}' has no cached graph (sandbox?)")
                        await updater.update_status(
                            TaskState.TASK_STATE_FAILED,
                            new_text_message(
                                "This assistant isn't configured for embedded use.",
                                context_id=task.context_id,
                                task_id=task.id,
                            ),
                        )
                        return
                    # Only a fully-built runnable (graph compiled, tools discovered) is
                    # cached, so a hit can use ._agent directly.
                    ecache.put(ekey, embedded_runnable, user_config.access_token.get_secret_value())
                    logger.info(
                        f"[EMBEDDED] Built sub-agent '{embedded_target.name}' "
                        f"(id={embedded_sub_agent_id}) execute-only (cached for reuse)"
                    )
                else:
                    logger.info(
                        f"[EMBEDDED] Reusing cached sub-agent runnable '{embedded_runnable.name}' "
                        f"(id={embedded_sub_agent_id}) execute-only"
                    )
                graph = embedded_runnable._agent
            else:
                graph = await self.agent.get_or_create_graph(
                    model_type=model_type,
                    thinking_level=thinking_level,
                )

            # NOTE: we decide to use channel_id as part of the filesystem namespace since if one has access to the
            # channel, she should have access to all files shared in that channel.
            # This is a design decision based on Slack's permission model.
            # Create config for graph execution with interrupt support
            # CRITICAL: Include __pregel_checkpointer to prevent LangGraph from misinterpreting checkpoint_ns as subgraph
            # Embedded execute-only runs the sub-agent as a standalone pregel root
            # (its _astream_impl forces checkpoint_ns=""); resume aget_state below must
            # match, and the thread is namespaced per sub-agent. The orchestrator path
            # keeps its own thread + __pregel_checkpointer for subgraph isolation.
            if embedded_runnable is not None:
                configurable = {
                    "thread_id": local_sub_agent_thread_id(task.context_id, embedded_runnable.name),
                    "checkpoint_ns": "",
                }
            else:
                configurable = {
                    "thread_id": task.context_id,
                    "__pregel_checkpointer": graph.checkpointer,  # Required for proper checkpoint isolation
                }
            config = {
                "configurable": configurable,
                "metadata": {
                    "assistant_id": stream_info.assistant_id,
                    "user_id": user.id,  # Stable database ID (not OIDC sub)
                    "conversation_id": task.context_id,  # For conversation-scoped tool result storage
                    "group_id": user_groups[0] if user_groups else None,  # Primary group for filesystem namespace
                    "group_ids": user_groups or None,  # All groups for playbook aggregation
                    "user_name": user_name,
                    "slack_thread_ts": request_metadata.get("slackThreadTs"),
                    "google_chat_thread_id": request_metadata.get("googleChatThreadId"),
                    "scope": stream_info.scope,
                    "model_type": model_type,
                    "thinking_level": thinking_level,
                },
                "tags": [
                    f"user_sub:{user_sub}",  # Keep OIDC sub in tags for tracing
                    f"user_id:{user.id}",  # Add database ID tag
                    f"conversation:{task.context_id}",
                ],
            }
            # ClientObjectsMiddleware reads the on-screen manifest AND the
            # current page from config metadata.
            if embedded_runnable is not None and client_objects:
                config["metadata"]["client_objects"] = client_objects
            if embedded_runnable is not None and page_context:
                config["metadata"]["page_context"] = page_context

            current_state = await graph.aget_state(config)  # type: ignore

            if await self._refuse_foreign_interrupt(current_state, user.id, updater, task):
                return
            if await self._refuse_stale_decision(current_state, context, updater, task):
                return

            # Check if the graph is currently interrupted and this might be a resume request
            resume_value = None  # Initialize resume_value
            if hasattr(current_state, "interrupts") and current_state.interrupts:
                # LangGraph >=1.2 requires an interrupt-id-keyed resume map whenever
                # more than one interrupt is pending (e.g. two parallel `task`
                # dispatches that each surfaced a sub-agent HITL). A bare
                # Command(resume=value) raises RuntimeError in that case
                # (pregel/_loop.py: "you must specify the interrupt id when resuming").
                # Interrupt.id IS the xxh3 namespace hash the runtime matches against
                # (types.Interrupt.from_ns <-> pregel/_algo._scratchpad), so keying by
                # intr.id is correct for 1 *or* N pending interrupts.
                #
                # NOTE: this applies the same blanket decision to every co-pending
                # interrupt (matching today's single approve/reject UI). Per-interrupt
                # decisions would require the client to key decisions by interrupt id.
                # Clients send decisions as a DataPart (structured JSON, no XML).
                extracted = self._extract_hitl_decisions(context)
                hitl_decisions = extracted.get("decisions", []) if extracted is not None else None
                authorization = self._extract_authorization_decision(context)
                if authorization is None and extracted is None:
                    # Nothing structured at all: if an authorization prompt is what
                    # is pending, the user's words ARE the answer to it — read them
                    # here, where that is still knowable.
                    authorization = await self._classify_authorization_reply(current_state.interrupts, query)
                resume_value = self._build_interrupt_resume_map(
                    current_state.interrupts, hitl_decisions, query, authorization
                )

            if resume_value is None:
                logger.info("Normal execution (not resuming from interrupt)")

            # Extension activation: client must send X-A2A-Extensions header to enable
            # extensions. No header = extensions disabled (per A2A spec).
            requested_extensions: set[str] | None = None
            if context.call_context and hasattr(context.call_context, "requested_extensions"):
                requested_extensions = context.call_context.requested_extensions
            if requested_extensions is not None:
                logger.info(f"[EXTENSIONS] Client requested extensions: {requested_extensions}")
            else:
                logger.info("[EXTENSIONS] No extensions requested (header absent)")

            # emit a started status update as part of activity log
            if requested_extensions is not None and ACTIVITY_LOG_EXTENSION in requested_extensions:
                logger.debug("Agent execution started. Emitting initial activity log message.")
                await updater.update_status(
                    TaskState.TASK_STATE_WORKING,
                    new_activity_log_message(
                        "Agent execution started.",
                        task.context_id,
                        task.id,
                    ),
                )
                logger.debug("Initial activity log message emitted.")

            # Stable artifact ID for streaming content chunks (A2A artifact-append pattern)
            steering_reinvocations = 0
            delegation_reinvocations = 0

            while True:
                streaming_artifact_id = str(uuid.uuid4())
                first_chunk_sent = False  # Track if we've sent the initial MAIN artifact chunk
                first_intermediate_chunk_sent = False  # Track if we've sent the initial INTERMEDIATE artifact chunk
                # The MAIN artifact text itself. A char count is enough to tell whether
                # a `completed` turn already delivered its answer (the answer IS what
                # streamed), but an interrupt's terminal message can be a different,
                # shorter text — so the single-source check compares content there.
                streamed_text = ""
                deferred_terminal_item = None
                # Per-round carrier: the agent populates this from its single
                # end-of-stream aget_state, so the phantom / feedback / terminal
                # checks below reuse it instead of re-reading the checkpoint
                # (~1.5–5s each). Must be a per-round local — agent/executor are
                # shared singletons.
                turn_state = TurnState()

                if embedded_runnable is not None:
                    stream_source = self.agent.stream_subagent(
                        embedded_runnable,
                        message_parts,
                        config=config,
                        context_id=task.context_id,
                        resume=resume_value,
                        turn_state=turn_state,
                    )
                else:
                    stream_source = self.agent.stream(
                        message_parts, user_config, config=config, resume=resume_value, turn_state=turn_state
                    )

                async for item in stream_source:
                    # Buffer the terminal completed item so we can check for unconsumed
                    # steering messages before emitting it to the SSE stream.
                    # Other terminal states are emitted immediately.
                    if item.state == TaskState.TASK_STATE_COMPLETED:
                        deferred_terminal_item = item
                        continue

                    metadata = item.metadata or {}
                    # is_final for in-loop items is only consumed by plain WORKING status
                    # items (960/969), which carry metadata=None — so the two branches are
                    # identical. activity_log / work_plan / streaming_chunk items return
                    # before then, and interrupt items don't read it. So is_final is
                    # immaterial here; use a constant and skip the per-item checkpoint read.
                    # (Validated via the shadow phase: see git history.)
                    is_final = True
                    if metadata.get("streaming_chunk"):
                        # Track MAIN-artifact bytes only (intermediate sub-agent thoughts
                        # go to a separate "-thought" artifact and aren't part of the
                        # main response stream the client renders).
                        if not metadata.get("intermediate_output") and item.content:
                            streamed_text += item.content

                    # Pass per-artifact first_chunk_sent flags and update after each chunk
                    first_chunk_sent, first_intermediate_chunk_sent = await self._handle_stream_item(
                        item,
                        updater,
                        task,
                        is_final=is_final,
                        streaming_artifact_id=streaming_artifact_id,
                        first_chunk_sent=first_chunk_sent,
                        first_intermediate_chunk_sent=first_intermediate_chunk_sent,
                        active_extensions=requested_extensions,
                        streamed_text=streamed_text,
                    )

                # Check for steering messages that arrived after the last abefore_model
                if (
                    deferred_terminal_item is not None
                    and deferred_terminal_item.state == TaskState.TASK_STATE_COMPLETED
                    and steering_reinvocations < MAX_STEERING_REINVOCATIONS
                ):
                    unconsumed = get_orchestrator_pending_messages(context_id)
                    if unconsumed:
                        # Build new message parts from the unconsumed steering messages
                        new_parts: list[Part] = []
                        for msg in unconsumed:
                            if msg.parts:
                                new_parts.extend(msg.parts)

                        if new_parts:
                            steering_reinvocations += 1
                            message_parts = new_parts
                            resume_value = None  # Not resuming — fresh turn
                            logger.info(
                                f"[STEERING] Re-invoking orchestrator with {len(unconsumed)} late steering "
                                f"message(s) (reinvocation {steering_reinvocations}/{MAX_STEERING_REINVOCATIONS})"
                            )
                            continue  # Loop back for another stream round

                # Phantom-delegation guard: the model claimed completion with
                # include_subagent_output=true but never actually delegated (no
                # `task` ToolMessage this turn), which yields an empty response.
                # Re-enter once with a corrective nudge so it performs the
                # delegation instead of surfacing nothing.
                if (
                    deferred_terminal_item is not None
                    and deferred_terminal_item.state == TaskState.TASK_STATE_COMPLETED
                    and delegation_reinvocations < MAX_DELEGATION_REINVOCATIONS
                ):
                    # Reuse the state the agent already read at end-of-stream (carrier),
                    # instead of re-reading the checkpoint here (~1.5–5s).
                    phantom_values = turn_state.final_values or {}
                    if StreamHandler.is_phantom_subagent_completion(phantom_values):
                        delegation_reinvocations += 1
                        message_parts = [Part(text=_DELEGATION_NUDGE)]
                        resume_value = None  # fresh corrective turn, not a resume
                        logger.warning(
                            "[DELEGATION] include_subagent_output=true but no sub-agent ran this turn — "
                            "re-entering to force delegation (%d/%d)",
                            delegation_reinvocations,
                            MAX_DELEGATION_REINVOCATIONS,
                        )
                        continue  # Loop back for another stream round

                # Emit feedback request for complex tasks before terminal event
                if (
                    deferred_terminal_item is not None
                    and deferred_terminal_item.state
                    in (TaskState.TASK_STATE_COMPLETED, TaskState.TASK_STATE_FAILED, TaskState.TASK_STATE_CANCELED)
                    and requested_extensions is not None
                    and FEEDBACK_REQUEST_EXTENSION in requested_extensions
                ):
                    force_feedback = request_metadata.get("forceFeedbackRequest") in (True, "true", "1")
                    feedback_threshold = int(os.environ.get("FEEDBACK_RECURSION_THRESHOLD", "40"))
                    try:
                        # Reuse the agent's end-of-stream state (carrier) instead of re-reading.
                        msgs = (turn_state.final_values or {}).get("messages", [])
                        tool_msg_count = count_tool_messages(turn_state.final_values or {})
                        if force_feedback or tool_msg_count > feedback_threshold:
                            # Extract sub-agent IDs from activity-log metadata
                            # Prefer integer sub_agent_id; fall back to agent_name for built-in agents
                            sub_agents_set: set[str] = set()
                            for m in msgs:
                                meta = getattr(m, "additional_kwargs", {}).get("a2a_metadata", {})
                                if meta.get("sub_agent_id") is not None:
                                    sub_agents_set.add(str(meta["sub_agent_id"]))
                                elif meta.get("agent_name"):
                                    sub_agents_set.add(meta["agent_name"])
                            sub_agents = list(sub_agents_set)
                            await updater.update_status(
                                TaskState.TASK_STATE_WORKING,
                                new_feedback_request_message(
                                    context_id=task.context_id,
                                    task_id=task.id,
                                    sub_agents_involved=sub_agents,
                                ),
                            )
                            logger.info(
                                f"[FEEDBACK] Emitted feedback request (tool_msgs={tool_msg_count}, "
                                f"threshold={feedback_threshold}, sub_agents={sub_agents})"
                            )
                    except Exception:
                        logger.debug("[FEEDBACK] Could not emit feedback request", exc_info=True)

                # Emit the deferred terminal event
                if deferred_terminal_item is not None:
                    metadata = deferred_terminal_item.metadata or {}
                    if metadata.get("streaming_chunk"):
                        is_final = True
                    else:
                        # Reuse the agent's end-of-stream interrupts (carrier) instead of
                        # re-reading. This preserves the "contradictory completed non-final"
                        # guard (1099): a COMPLETED item is treated as final unless the
                        # captured state shows pending interrupts.
                        is_final = not turn_state.has_interrupts
                    first_chunk_sent, first_intermediate_chunk_sent = await self._handle_stream_item(
                        deferred_terminal_item,
                        updater,
                        task,
                        is_final=is_final,
                        streaming_artifact_id=streaming_artifact_id,
                        first_chunk_sent=first_chunk_sent,
                        first_intermediate_chunk_sent=first_intermediate_chunk_sent,
                        active_extensions=requested_extensions,
                        streamed_text=streamed_text,
                    )
                break  # Done — no re-invocation needed
        except asyncio.CancelledError:
            logger.info(f"Orchestrator execution cancelled for context_id={context_id}")
            try:
                await asyncio.shield(
                    updater.update_status(
                        TaskState.TASK_STATE_CANCELED,
                        new_text_message("Agent execution was cancelled.", context_id=task.context_id, task_id=task.id),
                    )
                )
            except (asyncio.CancelledError, Exception):
                pass  # Best-effort: queue may already be closed
            raise
        except Exception as e:
            logger.error(f"An error occurred while streaming the response: {e.__class__.__name__}: {e}", exc_info=True)
            raise InternalError() from e
        finally:
            # Persist any bypass rules that were approved during this turn.
            # Best-effort: failures are logged but don't affect the response.
            if user_config is not None:
                pending_bypass = getattr(user_config, "_pending_bypass_rules", None)
                if pending_bypass:
                    try:
                        await self.registry_service.persist_bypass_rules(
                            access_token=user_token,
                            pending_rules=pending_bypass,
                        )
                    except Exception:
                        logger.warning("Failed to persist bypass rules", exc_info=True)

            # Log unconsumed steering messages before cleanup. Count via qsize() —
            # get_orchestrator_pending_messages would DRAIN the queue just to count it.
            # These messages were already acknowledged to their sender but nothing
            # replays them once the queue is removed below, so this is a message drop
            # and must be logged as one.
            remaining_queue = get_steering_queue(context_id)
            unconsumed_count = remaining_queue.qsize() if remaining_queue is not None else 0
            if unconsumed_count:
                logger.error(
                    f"[STEERING] Dropping {unconsumed_count} unconsumed steering message(s) "
                    f"for context_id={context_id}: they arrived after the post-completion "
                    f"re-invocation check and the stream has ended. The sender was already "
                    f"acked; the user must resend."
                )
            # Deregister active stream and clean up orchestrator steering queue
            await get_stream_coordinator().release(context_id)
            remove_steering_queue(context_id)

    async def _handle_stream_item(
        self,
        item: AgentStreamResponse,
        updater: TaskUpdater,
        task: Task,
        is_final: bool,
        streaming_artifact_id: str = "",
        first_chunk_sent: bool = False,
        first_intermediate_chunk_sent: bool = False,
        active_extensions: set[str] | None = None,
        streamed_text: str = "",
    ) -> tuple[bool, bool]:
        """Handle a stream item from the agent and update the task accordingly.

        Streaming chunks (metadata.streaming_chunk=True) are emitted as
        TaskArtifactUpdateEvents. The FIRST chunk for a given artifact_id must
        be a create (append=False) so the A2A SDK registers the artifact;
        subsequent chunks use append=True. Main content and intermediate
        (sub-agent thought) chunks use separate artifact IDs and are therefore
        tracked independently.
        Status updates and terminal events use TaskStatusUpdateEvents.

        Args:
            item: The stream response item
            updater: Task updater for sending events
            task: Current task
            is_final: Whether this is the final state
            streaming_artifact_id: Stable artifact ID for streaming chunks
            first_chunk_sent: Whether the first main-artifact chunk has been sent
            first_intermediate_chunk_sent: Whether the first intermediate-artifact chunk has been sent

        Returns:
            Updated (first_chunk_sent, first_intermediate_chunk_sent) tuple
        """
        # item is an AgentStreamResponse object
        state = item.state
        content = item.content
        metadata = item.metadata or {}

        # Extension activation: helper to check if an extension should be emitted.
        # None means no header was sent → all extensions disabled (per A2A spec).
        def _ext_active(uri: str) -> bool:
            return active_extensions is not None and uri in active_extensions

        # --- Activity log items (tool calls, delegations) → status-update with extension ---
        # Must be handled BEFORE streaming_chunk check.
        if metadata.get("activity_log"):
            if not _ext_active(ACTIVITY_LOG_EXTENSION):
                return first_chunk_sent, first_intermediate_chunk_sent  # Client didn't request this extension
            source = metadata.get("source")
            # "note" marks a mid-turn note the agent wrote for the user (notify_user);
            # ordinary tool/delegation lines carry no kind.
            kind = metadata.get("kind")
            logger.info(f"[ACTIVITY_LOG] Emitting status update: source={source}, kind={kind}, content: {content[:50]}")
            await updater.update_status(
                TaskState.TASK_STATE_WORKING,
                new_activity_log_message(
                    content,
                    task.context_id,
                    task.id,
                    source=source,
                    kind=kind,
                ),
            )
            return first_chunk_sent, first_intermediate_chunk_sent  # Don't modify flags

        # --- Work plan items (todo snapshots) → status-update with DataPart extension ---
        if metadata.get("work_plan"):
            if not _ext_active(WORK_PLAN_EXTENSION):
                return first_chunk_sent, first_intermediate_chunk_sent  # Client didn't request this extension
            todos = metadata.get("todos", [])
            logger.info(f"[WORK_PLAN] Emitting work plan with {len(todos)} todos")
            await updater.update_status(
                TaskState.TASK_STATE_WORKING,
                new_work_plan_message(
                    todos,
                    task.context_id,
                    task.id,
                ),
            )
            return first_chunk_sent, first_intermediate_chunk_sent  # Don't modify flags

        # --- Client-action directives (Embedded Nannos) → status-update with DataPart extension ---
        if metadata.get("client_action"):
            if not _ext_active(CLIENT_ACTION_EXTENSION):
                return first_chunk_sent, first_intermediate_chunk_sent  # Client didn't request this extension
            directive = metadata["client_action"]
            logger.info(f"[CLIENT_ACTION] Emitting directive: {directive}")
            await updater.update_status(
                TaskState.TASK_STATE_WORKING,
                new_client_action_message(
                    directive,
                    task.context_id,
                    task.id,
                ),
            )
            return first_chunk_sent, first_intermediate_chunk_sent  # Don't modify flags

        # --- Typed answer to an approval, as the server read it → status-update with DataPart ---
        if metadata.get("hitl_decision"):
            if not _ext_active(HITL_DECISION_EXTENSION):
                return first_chunk_sent, first_intermediate_chunk_sent  # Client didn't request this extension
            await updater.update_status(
                TaskState.TASK_STATE_WORKING,
                new_hitl_decision_message(metadata["hitl_decision"], task.context_id, task.id),
            )
            return first_chunk_sent, first_intermediate_chunk_sent  # Don't modify flags

        # --- Streaming content chunks → artifact-append ---
        # NOTE: Using proper A2A artifact-append protocol
        # Known limitation: The A2A client library may buffer artifact-update events
        # until the next status-update event arrives (SSE buffering in the Python client)
        # Streaming chunks will appear with slight delay until next natural status update
        # (which happens frequently during LLM token streaming)
        if state == TaskState.TASK_STATE_WORKING and metadata.get("streaming_chunk"):
            # Intermediate-output chunks (sub-agent thoughts, orchestrator reasoning) go into
            # a SEPARATE artifact stream so they don't mix with the main response artifact.
            # Main response chunks use streaming_artifact_id; thoughts use a "-thought" suffix.
            # This also ensures first_chunk_sent correctly reflects MAIN CONTENT only, so that
            # include_subagent_output=True can still produce a non-streaming final response.
            is_intermediate = bool(metadata.get("intermediate_output"))
            if is_intermediate:
                effective_artifact_id = streaming_artifact_id + "-thought"
            else:
                effective_artifact_id = streaming_artifact_id

            # A2A protocol: first chunk for an artifact_id MUST be a create
            # (append=False) so the SDK registers the artifact; subsequent
            # chunks may append (append=True). Sending append=True for the
            # very first chunk causes the A2A layer to drop the bytes with:
            #   "Received append=True for nonexistent artifact index ... Ignoring chunk."
            # Track main and intermediate artifact creation independently because
            # they use distinct artifact IDs.
            if is_intermediate:
                append = first_intermediate_chunk_sent
            else:
                append = first_chunk_sent

            # Determine artifact extensions for intermediate output (sub-agent thoughts)
            artifact_extensions = [INTERMEDIATE_OUTPUT_EXTENSION] if is_intermediate else None
            # If intermediate output extension isn't active, suppress entirely (don't leak reasoning to clients)
            if artifact_extensions and not _ext_active(INTERMEDIATE_OUTPUT_EXTENSION):
                return first_chunk_sent, first_intermediate_chunk_sent

            logger.info(
                f"[STREAMING] Calling add_artifact: len={len(content)}, append={append}, artifact_id={effective_artifact_id}"
            )
            # Keep agent_name in artifact metadata for attribution
            artifact_metadata = {}
            if metadata.get("agent_name"):
                artifact_metadata["agent_name"] = metadata["agent_name"]
            await updater.add_artifact(
                [Part(text=content)],
                artifact_id=effective_artifact_id,
                append=append,
                last_chunk=False,
                metadata=artifact_metadata or {},
                extensions=artifact_extensions,
            )
            logger.info("[STREAMING] Artifact chunk enqueued")
            # Intermediate-output chunks are supplementary (sub-agent thinking).
            # They must NOT claim first_chunk_sent (main) — the main response comes later
            # either as regular orchestrator streaming tokens or via include_subagent_output.
            # If we set first_chunk_sent=True here the executor would skip emitting the
            # include_subagent_output content and the final answer would never reach the user.
            if is_intermediate:
                return first_chunk_sent, True  # Mark intermediate artifact created
            return True, first_intermediate_chunk_sent  # Mark main artifact created

        # Handle different A2A task states
        if state == TaskState.TASK_STATE_WORKING and not is_final:
            # Status update or intermediate progress
            logger.info(f"Emitting status update: {content}")
            await updater.update_status(
                TaskState.TASK_STATE_WORKING,
                new_text_message(content, context_id=task.context_id, task_id=task.id),
                metadata=metadata or None,
            )

        elif state == TaskState.TASK_STATE_WORKING and is_final:
            # Working state with no pending interrupts - still working
            await updater.update_status(
                TaskState.TASK_STATE_WORKING,
                new_text_message(content, context_id=task.context_id, task_id=task.id),
                metadata=metadata or None,
            )

        elif state == TaskState.TASK_STATE_FAILED:
            # Handle failure state (terminal state - stream will close)
            await updater.update_status(
                TaskState.TASK_STATE_FAILED,
                new_text_message(content, context_id=task.context_id, task_id=task.id),
            )

        elif state == TaskState.TASK_STATE_INPUT_REQUIRED:
            # User input required - leave task in input_required state
            action_requests = item.action_requests
            client_action_request = getattr(item, "client_action_request", None)
            if client_action_request and _ext_active(CLIENT_ACTION_EXTENSION):
                # Client-action round trip: the tool paused awaiting the browser's
                # result. Same stream-sealing rule as HITL — a turn that streamed
                # tokens before pausing must not leave the artifact open.
                if first_chunk_sent:
                    await updater.add_artifact(
                        [Part(text="")],
                        artifact_id=streaming_artifact_id,
                        append=True,
                        last_chunk=True,
                        metadata={},
                    )
                await updater.update_status(
                    TaskState.TASK_STATE_INPUT_REQUIRED,
                    new_client_action_request_message(
                        client_action_request,
                        context_id=task.context_id,
                        task_id=task.id,
                    ),
                )
            elif action_requests and _ext_active(HUMAN_IN_THE_LOOP_EXTENSION):
                # Structured HITL interrupt via extension — any A2A client can respond
                # review_configs are provided by the ConditionalHumanInTheLoopMiddleware
                review_configs = item.review_configs or [
                    {"action_name": ar.get("name", ""), "allowed_decisions": ["approve", "reject"]}
                    for ar in action_requests
                ]
                msg = new_hitl_interrupt_message(
                    description=content,
                    action_requests=action_requests,
                    review_configs=review_configs,
                    context_id=task.context_id,
                    task_id=task.id,
                )
                # Close any open streaming artifact before emitting the structured
                # HITL status. A turn that streamed orchestrator tokens before
                # hitting a guarded tool would otherwise leave the artifact stream
                # permanently open on the client. NOTE: unlike the plain-text
                # branches below, we do NOT set final_answer_source here — HITL is
                # intentionally not routed through the artifact text-fallback
                # (clients need the structured message); we only seal the stream.
                if first_chunk_sent:
                    await updater.add_artifact(
                        [Part(text="")],
                        artifact_id=streaming_artifact_id,
                        append=True,
                        last_chunk=True,
                        metadata={},
                    )
                await updater.update_status(
                    TaskState.TASK_STATE_INPUT_REQUIRED,
                    msg,
                )
            else:
                # Generic input_required (no HITL extension or not subscribed).
                #
                # CONTRACT FOR CLIENTS: Mirror the `completed` path — the answer
                # is delivered EXACTLY ONCE. If the orchestrator streamed the whole
                # answer as token chunks this turn, the artifact is closed cleanly
                # and the terminal status is BARE (state only). Otherwise the status
                # carries the authoritative FinalResponseSchema.message, tagged
                # `final_answer_source: "fallback"` when a partial prefix streamed
                # too, so clients can dedupe against what they already rendered.
                final_answer = content if content else "Additional input is required to continue."
                msg = new_text_message(final_answer, context_id=task.context_id, task_id=task.id)
                if item.interrupt_reason:
                    msg.metadata = {"interrupt_reason": item.interrupt_reason}
                await self._close_streaming_artifact_and_respond(
                    updater,
                    TaskState.TASK_STATE_INPUT_REQUIRED,
                    msg,
                    streaming_artifact_id=streaming_artifact_id,
                    first_chunk_sent=first_chunk_sent,
                    streamed_text=streamed_text,
                    final_message_len=len(final_answer),
                    base_metadata=metadata,
                )

        elif state == TaskState.TASK_STATE_AUTH_REQUIRED:
            # Authentication required - leave task in auth_required state.
            #
            # CONTRACT FOR CLIENTS: Mirror the `completed` path — the answer is
            # delivered EXACTLY ONCE. A fully streamed answer closes its artifact
            # and ends on a BARE terminal status; otherwise the status carries the
            # authoritative FinalResponseSchema.message, tagged
            # `final_answer_source: "fallback"` when a partial prefix streamed too.
            #
            # The text is the gateway's own words, addressed to the AGENT ("You
            # must tell the end-user to…"), so a client that renders its own copy
            # needs the facts as data. `auth_url` / `tool` are already on the
            # item's metadata (AgentStreamResponse.auth_required) — they simply
            # never crossed the wire, leaving clients to scrape a URL out of the
            # prose. With the extension negotiated they ride a DataPart instead;
            # without it the message is exactly what it always was.
            final_answer = content if content else "Authentication is required to continue."
            auth_message = new_text_message(final_answer, context_id=task.context_id, task_id=task.id)
            if _ext_active(IN_TASK_AUTH_EXTENSION):
                tool_name = metadata.get("tool") or ""
                auth_payload = AuthPayload.for_service(
                    # The middleware knows which TOOL asked; the service behind it
                    # is a different fact, and only the producer can name it. It
                    # stays EMPTY when unknown rather than falling back to the
                    # tool: a `need-credentials` raised inside the sandbox is
                    # reported against `eval`, and "Authorization needed for eval"
                    # is worse than not naming anything at all.
                    service=metadata.get("service") or "",
                    resource=tool_name,
                    auth_url=metadata.get("auth_url") or "",
                    description=metadata.get("message") or "",
                    correlation_id=metadata.get("tool_call_id") or "",
                ).client_payload()
                auth_message = new_auth_required_message(
                    final_answer,
                    auth_payload,
                    context_id=task.context_id,
                    task_id=task.id,
                )
            await self._close_streaming_artifact_and_respond(
                updater,
                TaskState.TASK_STATE_AUTH_REQUIRED,
                auth_message,
                streaming_artifact_id=streaming_artifact_id,
                first_chunk_sent=first_chunk_sent,
                streamed_text=streamed_text,
                final_message_len=len(final_answer),
                base_metadata=metadata,
            )

        elif state == TaskState.TASK_STATE_COMPLETED and is_final:
            # Task completed successfully.
            #
            # CONTRACT FOR CLIENTS: The terminal `completed` status ALWAYS carries the
            # authoritative final answer in its message body — UNLESS the whole
            # answer already streamed as artifact chunks, in which case the status
            # is bare and the artifact is the answer. When the status does carry
            # text alongside a streamed prefix it is tagged
            # `final_answer_source: "fallback"`, and clients should treat it as the
            # source of truth (dedupe / replace) rather than appending it.
            final_answer = content if content else "Task completed successfully"
            # Streamed and non-streamed completions converge here: the helper
            # closes the streaming artifact (only when token chunks were streamed
            # this turn) and emits the terminal `completed` status carrying the
            # authoritative final answer, tagged `final_answer_source: "fallback"`
            # when it duplicates already-streamed artifact text.
            await self._close_streaming_artifact_and_respond(
                updater,
                TaskState.TASK_STATE_COMPLETED,
                new_text_message(final_answer, context_id=task.context_id, task_id=task.id),
                streaming_artifact_id=streaming_artifact_id,
                first_chunk_sent=first_chunk_sent,
                streamed_text=streamed_text,
                final_message_len=len(final_answer),
                base_metadata=metadata,
            )

        elif state == TaskState.TASK_STATE_COMPLETED and not is_final:
            logger.info(f"Contradictory completed non-final state, treating as input_required: {content}")
            # User input required - leave task in input_required state
            await updater.update_status(
                TaskState.TASK_STATE_INPUT_REQUIRED,
                new_text_message(content, context_id=task.context_id, task_id=task.id),
            )
        else:
            # Unknown state - log warning and treat as completed
            logger.warning(f"Unknown task state: {state}, treating as completed")
            await updater.add_artifact(
                [Part(text=content)],
                name="orchestrator_result",
            )
            await updater.complete()

        # Return flags unchanged for non-streaming paths
        return first_chunk_sent, first_intermediate_chunk_sent

    async def _close_streaming_artifact_and_respond(
        self,
        updater: TaskUpdater,
        state: TaskState,
        msg: Message,
        *,
        streaming_artifact_id: str,
        first_chunk_sent: bool,
        streamed_text: str,
        final_message_len: int,
        base_metadata: dict | None,
    ) -> None:
        """Seal an open streaming artifact (if any) and emit a terminal status update.

        Shared by the ``input_required``, ``auth_required`` and ``completed``
        branches. The artifact (if one was streamed) is closed with a final empty
        chunk, then the terminal status is emitted.

        SINGLE-SOURCE EMISSION: when the full answer was streamed as artifact
        chunks, the streamed artifact *is* the answer — re-sending it in the
        terminal ``status.message`` would duplicate it for every consumer (web
        render + persistence, slack, google-chat). So in that case emit a BARE
        terminal status (state only) and let clients use the streamed artifact.
        This holds for every state routed through here, ``input_required`` and
        ``auth_required`` included: how a turn ENDS says nothing about whether its
        answer was already delivered.

        The terminal message stays authoritative only when the answer was NOT
        fully streamed:
        - answers assembled at the terminal (e.g. ``include_subagent_output``,
          where nothing — or only a partial prefix — was streamed to the main
          artifact). A streamed partial prefix is tagged ``final_answer_source``
          so consumers can still dedupe it;
        - interrupts that never streamed a token (the message is all there is).

        Structured HITL prompts do NOT come through here — they carry
        action_requests / review_configs that clients need, and their branch emits
        the message directly.
        """
        # Applies to EVERY terminal state, not only `completed`. An interrupt turn
        # streams its answer exactly the same way, so gating this on `completed`
        # alone meant an `input_required` / `auth_required` turn always re-sent the
        # whole answer: the console stored it twice, and a reloaded conversation
        # showed one answer as two bubbles.
        #
        # The extra content check is what makes that safe. For `completed` the
        # terminal message IS the streamed answer, so the char count settles it.
        # An interrupt's message may be a DIFFERENT, shorter text — an auth prompt
        # ("Please sign in to Jira to continue.") after a long streamed answer —
        # and a length check alone would call that already-delivered and drop a
        # prompt the client has to render. So compare the text itself there.
        terminal_text = "".join(part.text for part in msg.parts if part.WhichOneof("content") == "text").strip()
        answer_fully_streamed = (
            first_chunk_sent
            and final_message_len > 0
            and len(streamed_text) >= final_message_len
            and (
                state == TaskState.TASK_STATE_COMPLETED
                or (bool(terminal_text) and streamed_text.strip().startswith(terminal_text))
            )
        )
        if first_chunk_sent:
            await updater.add_artifact(
                [Part(text="")],
                artifact_id=streaming_artifact_id,
                append=True,
                last_chunk=True,
                metadata={},
            )
            logger.info(
                "[STREAMING] Completion: artifact_id=%s streamed_chars=%d "
                "final_message_len=%d task_state=%s fully_streamed=%s",
                streaming_artifact_id,
                len(streamed_text),
                final_message_len,
                state,
                answer_fully_streamed,
            )
        if answer_fully_streamed:
            # Answer already delivered via the streamed artifact — emit a bare
            # terminal status (no message) so it isn't re-sent / re-persisted / re-rendered.
            bare_metadata = dict(base_metadata) if base_metadata else {}
            # The status is now the only frame left, so anything the dropped message
            # carried has to ride on it — e.g. `interrupt_reason` on a generic
            # input_required, which the client needs to explain why the turn paused.
            bare_metadata.update(dict(msg.metadata))
            await updater.update_status(state, None, metadata=bare_metadata or None)
        else:
            status_metadata = dict(base_metadata) if base_metadata else {}
            if first_chunk_sent:
                # Only a partial prefix was streamed (rare — e.g. a non-empty message
                # alongside include_subagent_output). Tag so consumers can dedupe it.
                status_metadata["final_answer_source"] = "fallback"
            await updater.update_status(state, msg, metadata=status_metadata or None)

    def _validate_request(self, context: RequestContext) -> bool:
        return False

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        """Handle task cancellation with sub-agent propagation.

        Propagates cancel to all active sub-agents (if any) via A2A tasks/cancel,
        then emits a canceled status event.  DefaultRequestHandler.on_cancel_task()
        subsequently cancels the producer_task asyncio.Task.
        """
        task_id = context.task_id or ""
        context_id = context.context_id or ""
        logger.info("Cancel requested for orchestrator task_id=%s context_id=%s", task_id, context_id)

        # Propagate cancel to all active sub-agents (best-effort, in parallel)
        dispatches = get_all_active_subagent_dispatches(context_id)
        if dispatches:
            cancel_coros = []
            for dispatch in dispatches:
                if dispatch.subagent_task_id and isinstance(dispatch.runnable, (A2AClientRunnable, LocalA2ARunnable)):
                    logger.info(
                        "Propagating cancel to sub-agent %s (task_id=%s)",
                        dispatch.subagent_name,
                        dispatch.subagent_task_id,
                    )
                    cancel_coros.append(dispatch.runnable.cancel_task(dispatch.subagent_task_id))
            if cancel_coros:
                results = await asyncio.gather(*cancel_coros, return_exceptions=True)
                for i, result in enumerate(results):
                    if isinstance(result, Exception):
                        logger.warning(
                            "Failed to propagate cancel to a sub-agent: %s",
                            result,
                        )

        await event_queue.enqueue_event(
            TaskStatusUpdateEvent(
                task_id=task_id,
                context_id=context_id,
                status=TaskStatus(
                    state=TaskState.TASK_STATE_CANCELED,
                    message=new_text_message("Agent execution was cancelled.", context_id=context_id, task_id=task_id),
                ),
            )
        )
