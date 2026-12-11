"""Authentication Error Detection Middleware for deterministic auth error handling.

This middleware detects authentication errors from tool responses and uses
LangGraph's interrupt mechanism to pause execution in a resumable state.

Key Features:
- Detects ``need-credentials`` through the Nannos contract
  (``ringier_a2a_sdk.auth.need_credentials``, ADR-0018): each provider adapter
  (the Gatana ``errorCode`` payload, the LiteLLM proxy's upstream-auth error,
  a Nannos ``NeedCredentials``) turns its own wire format into one model, and
  this middleware reads only that. Deliberately does NOT scan for free-text
  auth phrasing ("401 unauthorized", "access denied", etc.): that's ambiguous
  against arbitrary tool payload data and is left for the LLM to interpret,
  same as A2A 401s.
- Uses interrupt() to pause graph execution when auth is required
- Supports resumable execution after authentication completion

Middleware Stack Position:
    This middleware sits INNER to ``DynamicToolDispatchMiddleware`` (see
    ``graph_factory._create_middleware_stack``).  The middleware list uses
    LangChain's convention for ``wrap_*`` hooks: **first in list = outermost**.
    Because ``DynamicToolDispatchMiddleware`` is first, it short-circuits the
    ``task`` tool for A2A sub-agent dispatch *before* this middleware ever sees
    the call.  As a result, A2A 401 errors are NOT intercepted here — they are
    returned as ToolMessages and handled by the LLM naturally.

    Additionally, response-schema tools (``FinalResponseSchema``,
    ``SubAgentResponseSchema``) are explicitly skipped to avoid false-positive
    interrupts when the LLM merely *reports* an upstream auth error.

Limitations — ``interrupt()`` and ToolNode's error handling:
    When ``interrupt()`` raises ``GraphBubbleUp`` from inside a middleware
    ``awrap_tool_call``, ToolNode's ``_arun_one`` catches it via a broad
    ``except Exception`` and converts it to an error ToolMessage.  This means
    interrupt-based auth detection only works reliably for tools executed through
    the standard ``_execute_tool_async`` path (where ``GraphBubbleUp`` is
    re-raised), **not** when the exception escapes the middleware wrapper.

Integration:
    ```python
    agent = create_deep_agent(
        model=model,
        tools=tools,
        subagents=subagents,
        middleware=[
            DynamicToolDispatchMiddleware(),  # [0] outermost
            ...
            AuthErrorDetectionMiddleware(),   # [5] inner
            ToolRetryMiddleware(),            # [6] inner
            ...
        ],
        checkpointer=MemorySaver()  # Required for interrupt/resume
    )
    ```
"""

import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any, Dict

from a2a.types import TaskState
from langchain.agents.middleware.types import AgentMiddleware, AgentState
from langchain.tools.tool_node import ToolCallRequest
from langchain_core.messages import ToolMessage
from langgraph.types import Command
from langgraph.typing import ContextT
from ringier_a2a_sdk.auth.need_credentials import (
    GATANA_ERROR_CODE,
    NeedCredentials,
    NeedCredentialsError,
    content_to_text,
    detect_need_credentials,
)
from ringier_a2a_sdk.tools import ToolRef
from typing_extensions import NotRequired

from agent_common.core.hitl_resume import (
    NO_WORKAROUND_CLAUSE,
    NOT_MISSING_CLAUSE,
    authorization_verdict,
    classify_reply,
    name_or_nothing,
    pending_authorization_answer,
)
from agent_common.core.turn_stops import DECLINED_AUTH_LEAD
from agent_common.core.connect_placeholder import placeholder_name

logger = logging.getLogger(__name__)

# "Run the call again": what a resumed auth interrupt returns when the user said
# the authorization is done. A sentinel rather than a bare retry inside
# `_after_auth_interrupt`, so the retry goes back through the SAME detection loop
# in `awrap_tool_call` and a still-unauthorized call asks once more.
_RETRY = object()

# The adapters, in the order tried. A Nannos envelope and a LiteLLM refusal are
# completed with the call's server and upstream tool (Contract 2); the Gatana payload
# names its own server (or deliberately none), so it is never completed with a slug
# resolved here: that would change what Gatana mode shows.
_NANNOS_PROVIDERS = ("nannos",)
_GATANA_PROVIDERS = ("gatana",)
_SERVER_NEEDING_PROVIDERS = ("litellm",)



def _shown_tool(tool: str, server: Any) -> str:
    """The tool the card names. A connect stand-in is not a tool the user knows: the card
    names the server (its display name, ``service``) and no tool."""
    if isinstance(server, str) and server and tool == placeholder_name(server):
        return ""
    return tool

class AuthErrorState(AgentState):
    """Extended agent state with authentication error tracking.

    Tracks authentication requirements for any tool that has encountered
    an auth error, enabling the orchestrator to properly handle auth flows.
    """

    auth_errors: NotRequired[Dict[str, Dict[str, Any]]]
    """Tracking data for authentication errors. Format: 
    {
        "tool_name": {
            "requires_auth": bool,
            "auth_url": str,
            "auth_message": str,
            "error_code": str,
            "timestamp": float
        }
    }
    """


class AuthErrorDetectionMiddleware(AgentMiddleware[AuthErrorState, ContextT]):
    """Middleware for deterministic authentication error detection using LangGraph interrupts.

    How it works:
    1. awrap_tool_call: Intercept tool executions (excluding response-schema tools)
    2. Tool executes via ``handler(request)`` and returns ToolMessage
    3. _detect_auth_error: Check response content for auth error patterns
    4. If auth error found: Call ``interrupt()`` with auth requirement data
    5. Graph execution pauses and surfaces the interrupt value to the client
    6. Client handles authentication and resumes with ``Command.resume()``

    Skipped Tools:
    - ``FinalResponseSchema`` / ``SubAgentResponseSchema``: These carry the LLM's
      message to the user, not an external-service response.  Scanning their content
      caused false-positive interrupts when the LLM reported an upstream 401.

    Visibility Limitation:
    - ``DynamicToolDispatchMiddleware`` is outermost in the middleware stack and
      short-circuits the ``task`` tool for A2A dispatch.  This middleware (inner)
      therefore never sees ``task`` tool calls — A2A auth errors propagate back
      as normal ToolMessages and are handled by the LLM.

    ``interrupt()`` Caveat:
    - When ``interrupt()`` is called from a middleware ``awrap_tool_call``,
      ``GraphBubbleUp`` can be caught by ToolNode's ``_arun_one`` broad
      ``except Exception`` and silently converted to an error ToolMessage.
      The interrupt only propagates correctly when raised inside
      ``_execute_tool_async`` where ``GraphBubbleUp`` is explicitly re-raised.

    Supported Auth Error Formats:
    - JSON: {"errorCode": "need-credentials", "authorizeUrl": "...", "message": "..."}
      (whole-content or embedded in ToolRetryMiddleware's wrapped exception text).
      This is the only format detected here — deliberately structured-only, since
      free-text auth phrasing is ambiguous against arbitrary tool payload data and
      is left for the LLM to interpret (see "Key Features" above).

    Interrupt Value Format::

        {
            "task_state": TaskState.TASK_STATE_AUTH_REQUIRED,
            "tool": "tool_name",
            "message": "Authentication required message",
            "auth_url": "https://oauth.example.com/authorize",
            "error_code": "need-credentials",
            "timestamp": 1234567890.123
        }

    This value is interpreted by the agent_executor to set TaskState.TASK_STATE_AUTH_REQUIRED.
    """

    state_schema = AuthErrorState

    def __init__(self):
        """Initialize the authentication error detection middleware."""
        super().__init__()

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
    ) -> ToolMessage | Command:
        """Detect authentication errors and use interrupt() to pause execution.

        This async wrap-style hook intercepts ALL tool calls to check for auth errors:
        1. Execute the tool via handler, catching auth exceptions
        2. If the result (or a ToolException) carries an auth error: call interrupt()
        3. On resume, act on the answer — retry the call, or hand the model a refusal
        4. A retry goes through the SAME detection, so a still-missing credential
           asks again as a card instead of reaching the model as prose

        For A2A sub-agents (task tool), also checks a2a_metadata for requires_auth flag
        and state=auth_required, providing a structured way to detect auth requirements.

        NOTE: We catch exceptions here to call interrupt() before ToolRetryMiddleware
        converts them to ToolMessages, ensuring immediate interruption.
        """
        from langgraph.types import interrupt

        tool_name = request.tool_call.get("name", "")
        logger.info(
            f"[AUTH MIDDLEWARE awrap_tool_call] Intercepting async {tool_name} tool for auth error detection (BEFORE retry middleware)"
        )

        # # Skip response schema tools — they carry the LLM's message to the user,
        # # not an actual external-service response.  Scanning their content causes
        # # false-positive interrupts when the LLM merely *reports* a 401 it already
        # # handled (e.g. "I encountered a 401 Unauthorized error…").
        RESPONSE_TOOLS = {"FinalResponseSchema", "SubAgentResponseSchema"}
        if tool_name in RESPONSE_TOOLS:
            return await handler(request)

        # A refusal that arrived while this tool was waiting on authorization has to
        # be honored BEFORE the tool runs. Below, the answer is only read where the
        # call fails a second time — so once the user has completed the login in
        # their browser the retry succeeds, and their "no" is read by no one.
        veto = self._refusal_before_running(request, tool_name)
        if veto is not None:
            return veto

        # Extract subagent_type from tool call args (if this is a task tool)
        subagent_type = None
        if tool_name == "task":
            args = request.tool_call.get("args", {})
            subagent_type = args.get("subagent_type")

        # One pass = run the tool, look at what came back. An APPROVED resume comes
        # back HERE rather than calling the handler on its own: the detection lives
        # in this loop, so a retry that is still unauthorized raises the card again
        # instead of handing the model a `need-credentials` payload to read aloud —
        # the exact failure this middleware exists to remove.
        while True:
            result, auth_requirement = await self._call_and_detect(request, handler, tool_name, subagent_type)
            if auth_requirement is None:
                return result

            logger.info(f"[AUTH MIDDLEWARE] Interrupting graph for auth requirement: {tool_name}")

            # Pause the graph and surface the auth requirement to the client.
            # On the FIRST pass this raises; on a resume it RETURNS the client's
            # answer, and `_after_auth_interrupt` acts on it — asking for a retry,
            # or handing the model a refusal — rather than falling through with
            # the stale auth error in hand.
            #       TODO: could we though hit the edge case where another interrupt will collect the Command
            #             which was meant to be catched here?
            resume = interrupt(auth_requirement)
            outcome = await self._after_auth_interrupt(resume, request, tool_name, auth_requirement)
            if outcome is _RETRY:
                continue
            return outcome

    async def _call_and_detect(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
        tool_name: str,
        subagent_type: str | None,
    ) -> tuple[ToolMessage | Command | None, Dict[str, Any] | None]:
        """Run the tool once: ``(result, None)``, or ``(None, auth_requirement)``.

        The single place a tool result — plain, wrapped in a ``Command``, or raised
        as a ``ToolException`` — is examined for an auth error, so the first call
        and every resumed retry are checked identically.
        """
        from langchain_core.tools import ToolException

        try:
            result = await handler(request)
        except (ToolException, NeedCredentialsError) as e:
            # Auth-related ToolExceptions become an interrupt before
            # ToolRetryMiddleware can turn them into a ToolMessage.
            logger.info(f"[AUTH MIDDLEWARE] Caught {type(e).__name__} from {tool_name}")
            ref = self._tool_ref_of(request)
            auth_metadata = self._detect_auth_error(
                e,
                is_error=True,
                server=self._server_of(request, tool_name),
                tool=ref.tool if ref is not None else None,
            )
            if auth_metadata:
                logger.info(f"[AUTH MIDDLEWARE] ToolException carries an auth requirement: {tool_name}")
                return None, self._auth_requirement(auth_metadata, request, tool_name)
            # Not an auth error, let the exception propagate normally
            raise

        logger.debug(f"[AUTH MIDDLEWARE awrap_tool_call] Tool executed successfully: {tool_name}")

        # The ToolMessage to inspect: returned directly, or carried in a Command's
        # state update (the shape the deep-agent tools use).
        message: ToolMessage | None = None
        if isinstance(result, ToolMessage):
            message = result
        elif isinstance(result, Command):
            update = getattr(result, "update", None) or {}
            messages = update.get("messages") if isinstance(update, dict) else None
            if messages and isinstance(messages[-1], ToolMessage):
                message = messages[-1]
        if message is None:
            return result, None

        # First check A2A metadata (for task tool), then fall back to
        # content-based detection.
        additional_kwargs = getattr(message, "additional_kwargs", {})
        auth_metadata = self._check_a2a_auth_metadata(
            additional_kwargs.get("a2a_metadata"), subagent_type or tool_name
        ) or self._detect_auth_error(
            message.content,
            is_error=getattr(message, "status", None) == "error",
            server=self._server_of(request, tool_name),
            tool=ref.tool if (ref := self._tool_ref_of(request)) is not None else None,
        )
        if not auth_metadata:
            return result, None
        return None, self._auth_requirement(auth_metadata, request, tool_name)

    @staticmethod
    def _auth_requirement(
        auth_metadata: Dict[str, Any], request: ToolCallRequest, tool_name: str
    ) -> Dict[str, Any]:
        """The interrupt value describing what needs authorizing."""
        return {
            "task_state": TaskState.TASK_STATE_AUTH_REQUIRED,
            # The INNER tool when the sandbox stamped one: a `need-credentials`
            # raised by an MCP call inside `eval` is reported against `eval`, and
            # naming that tells both the user and the model the wrong thing.
            "tool": _shown_tool(auth_metadata.get("tool") or tool_name, auth_metadata.get("server")),
            "service": auth_metadata.get("service") or "",
            "subagent": auth_metadata.get("subagent"),  # May be None for non-A2A tools
            "message": auth_metadata.get("auth_message", "Authentication required"),
            "auth_url": auth_metadata.get("auth_url", ""),
            "error_code": auth_metadata.get("error_code", "need-credentials"),
            # WHICH call is blocked. The executor echoes it back on the answer, so
            # a "no" settles the call it was asked about and not its parallel
            # siblings; it also rides out as the auth payload's correlation id.
            "tool_call_id": request.tool_call.get("id", ""),
            "timestamp": time.time(),
        }

    def _refusal_before_running(self, request: ToolCallRequest, tool_name: str) -> ToolMessage | None:
        """The user's refusal of a pending authorization, honored before the tool runs.

        The answer to an auth prompt is otherwise read where the tool fails a
        SECOND time — and once the user has completed the login in their browser
        the retry SUCCEEDS, so that point is never reached: "No way I'll authorize
        this!" was read by nobody and the profile was fetched anyway.

        The answer is self-identifying (``{"authorization": {...}}``), so it can be
        found wherever it sits among the task's resume values — it is rarely the one
        the next ``interrupt()`` consumes, since a settled tool-approval replays
        first. Words never reach here: the executor classifies them into this shape
        while the pending interrupt's kind is still known
        (``_classify_authorization_reply``).

        Scoped to the call it was asked about. Every tool call in a ToolNode shares
        the task's resume log, so an unscoped "no" refused the model's OTHER
        parallel calls too: authorization declined for `github_get_me` also
        returned "the user DECLINED..." for the `web_search` beside it, which was
        never blocked on anything. The answer carries the ``tool_call_id`` of the
        blocked call (stamped into the interrupt value by ``_auth_requirement``,
        echoed back by the executor), so only that call is vetoed. An answer with
        no id — an in-flight checkpoint from before the stamping — is honored as
        before rather than dropped.

        Returns the refusal to hand the model, or ``None`` to let the call proceed.
        Nothing is consumed either way.
        """
        answer = pending_authorization_answer()
        if answer is None:
            return None
        verdict, message = self._resume_decision(answer)
        if verdict != "declined":
            return None
        settled_call_id = str((answer.get("authorization") or {}).get("tool_call_id") or "")
        if settled_call_id and settled_call_id != str(request.tool_call.get("id") or ""):
            logger.info(
                f"[AUTH MIDDLEWARE] Refusal was for call {settled_call_id}, not {tool_name}; letting it run"
            )
            return None
        logger.info(f"[AUTH MIDDLEWARE] Refusal read BEFORE running {tool_name}; not executing it")
        return self._refusal_message(request, tool_name, message, None)

    @staticmethod
    def _resume_decision(resume: Any) -> tuple[str, str]:
        """What the client's resume value meant: ``approved``/``declined``/``unclear``.

        A client that negotiated the in-task-auth extension resumes with
        ``{"authorization": {"decision": ..., "message": ...}}`` and there is
        nothing to interpret. Anything else is the user's own words — typed into
        the composer while the turn was parked — and is deliberately reported as
        ``unclear`` rather than guessed at here.
        """
        verdict, message = authorization_verdict(resume)
        if verdict is not None:
            return verdict, message
        return "unclear", resume if isinstance(resume, str) else message

    async def _after_auth_interrupt(
        self,
        resume: Any,
        request: ToolCallRequest,
        tool_name: str,
        auth_requirement: Dict[str, Any] | None = None,
    ) -> ToolMessage | Command | object:
        """Turn a resumed auth interrupt back into a tool result, or ask for a retry.

        The graph resumes INSIDE the tool call that was blocked, holding the auth
        error it already got. Returning that error unchanged — what this used to
        do — hands the model a payload whose text says "visit this URL", and the
        model dutifully relays it as prose. That is why a second attempt never
        produced a card: the interrupt had been consumed, and nothing ever asked
        again.

        So the resume is acted on instead:

        - **approved** — ``_RETRY``, so the caller runs the tool again now that the
          credential should exist. The retry goes back through the detection loop,
          which is what makes a still-unauthorized call interrupt a SECOND time —
          the prompt comes back as a card instead of turning into a paragraph.
          Calling the handler here instead would skip the detection entirely and
          hand the raw `need-credentials` payload straight to the model.
        - **declined** — hand the model a refusal, explicitly telling it not to
          retry, so it digests the "no" instead of pushing the link again.
        - **unclear** — the user typed something instead of clicking. A small
          fast-LLM classifier reads it first ("ok, done" -> approved, "no, those
          scopes are too wide" -> declined); only a clear verdict is acted on.
          When it cannot tell, the words and the two options are handed to the
          model, which is about to run anyway. Re-calling the tool re-enters the
          branch above, so a genuine "done" still ends in a retry.
        """
        subject_tool = str((auth_requirement or {}).get("tool") or "") or tool_name
        verdict, message = self._resume_decision(resume)
        if verdict == "unclear" and message.strip():
            # No structured answer: the client never negotiated the in-task-auth
            # extension, or the user just kept typing. A keyword match cannot tell
            # "ok, done" from "no, those scopes are too wide", so a small fast-LLM
            # classifier reads it — and only a clear verdict is acted on (None
            # keeps the old behaviour of handing the words to the model).
            intent = await classify_reply(
                message,
                [],
                question=(
                    f"The assistant asked the user to authorize `{subject_tool}` "
                    "(a one-time login in their browser) before it could run. "
                    "Read their reply as: approve = the authorization is done / go ahead and retry now; "
                    "reject = they refuse to authorize it."
                ),
            )
            if intent == "approve":
                verdict = "approved"
            elif intent == "reject":
                verdict = "declined"
        logger.info(f"[AUTH MIDDLEWARE] Resumed auth interrupt for {tool_name}: {verdict}")

        if verdict == "approved":
            return _RETRY

        if verdict == "declined":
            return self._refusal_message(request, tool_name, message, auth_requirement)

        reply = message.strip() or "(no reply)"
        content = (
            f"The authorization required by {self._subject(tool_name, auth_requirement)} is still "
            f"pending. They replied: {reply}\n"
            f"{NOT_MISSING_CLAUSE}\n"
            "If that means they completed it, call the tool again now — it will "
            "ask once more if it is still unauthorized. If it means they refuse, "
            "do not retry and do not repeat the authorization link: say what you "
            f"cannot do without it. {NO_WORKAROUND_CLAUSE}"
        )
        return ToolMessage(content=content, tool_call_id=request.tool_call.get("id", ""), name=tool_name)

    @staticmethod
    def _subject(tool_name: str, auth_requirement: Dict[str, Any] | None) -> str:
        """What to call the thing being authorized, in a sentence the model reads.

        NEVER sandbox plumbing. A `need-credentials` raised by an MCP call made in
        the sandbox is reported against `eval`, and "the user declined to authorize
        eval" is what made the agent conclude the real tool did not exist and
        answer "github_get_me is not available in the current environment".
        """
        inner = str((auth_requirement or {}).get("tool") or "") or tool_name
        named = name_or_nothing(inner) or name_or_nothing(tool_name)
        service = name_or_nothing((auth_requirement or {}).get("service"))
        if service and named:
            return f"{service} (`{named}`)"
        if service:
            return service
        if named:
            return f"`{named}`"
        return "the call that needed it"

    def _refusal_message(
        self,
        request: ToolCallRequest,
        tool_name: str,
        message: str,
        auth_requirement: Dict[str, Any] | None,
    ) -> ToolMessage:
        """The refusal handed to the model — identical whichever path read the "no"."""
        reason = f" They said: {message}" if message.strip() else ""
        content = (
            f"{DECLINED_AUTH_LEAD} "
            f"{self._subject(tool_name, auth_requirement)}.{reason} "
            f"{NOT_MISSING_CLAUSE} "
            "Do not retry the call and do not send the authorization link again. "
            "Tell them they skipped the authorization and say plainly what you "
            f"cannot do without it. {NO_WORKAROUND_CLAUSE}"
        )
        return ToolMessage(content=content, tool_call_id=request.tool_call.get("id", ""), name=tool_name)

    def _check_a2a_auth_metadata(
        self, a2a_metadata: Dict[str, Any] | None, subagent_name: str
    ) -> Dict[str, Any] | None:
        """Check A2A metadata for authentication requirements.

        This method specifically checks A2A protocol metadata (from task tool calls)
        for requires_auth flag and auth_required state. This provides a structured
        way to detect auth requirements from A2A sub-agents.

        Args:
            a2a_metadata: The A2A metadata dict from additional_kwargs, or None
            subagent_name: Name of the subagent (extracted from tool call args) or tool name as fallback

        Returns:
            Auth error metadata dict if auth required, None otherwise.
        """
        if not a2a_metadata:
            return None

        requires_auth = a2a_metadata.get("requires_auth", False)
        state_str = a2a_metadata.get("state", "").lower()

        # Check if A2A metadata indicates auth requirement
        if requires_auth or "auth_required" in state_str:
            # Get artifacts for checking auth URLs and extracting subagent name if needed
            artifacts = a2a_metadata.get("artifacts", [])

            # Use the subagent_name passed in (from tool call args)
            # Only fall back to extracting from artifacts if not provided
            if not subagent_name or subagent_name == "task":
                if artifacts and isinstance(artifacts, list) and len(artifacts) > 0:
                    # Try to extract subagent name from artifacts if available
                    first_artifact = artifacts[0]
                    if isinstance(first_artifact, dict) and "subagent" in first_artifact:
                        subagent_name = first_artifact["subagent"]

            # Check artifacts for auth URLs
            auth_url = ""
            auth_message = f"Authentication required for {subagent_name}"
            if artifacts:
                for artifact in artifacts:
                    if isinstance(artifact, dict):
                        if "auth_url" in artifact:
                            auth_url = artifact["auth_url"]
                        if "message" in artifact:
                            auth_message = artifact["message"]

            logger.info(f"[AUTH MIDDLEWARE] Detected A2A auth requirement from metadata: {subagent_name}")
            logger.info(f"[AUTH MIDDLEWARE] requires_auth={requires_auth}, state={state_str}")

            return {
                "auth_url": auth_url,
                "auth_message": auth_message,
                "error_code": "a2a-auth-required",
                "subagent": subagent_name,
            }

        return None

    @staticmethod
    def _content_to_text(content: Any) -> str:
        """Normalise tool-message content to a single string (see ``content_to_text``)."""
        return content_to_text(content)

    @staticmethod
    def _tool_ref_of(request: ToolCallRequest) -> ToolRef | None:
        """The ``(server, tool)`` identity MCP discovery stamps on a gateway tool."""
        metadata = getattr(getattr(request, "tool", None), "metadata", None)
        if isinstance(metadata, dict) and isinstance(metadata.get("tool_ref"), str):
            return ToolRef.try_parse(metadata["tool_ref"])
        return None

    @classmethod
    def _server_of(cls, request: ToolCallRequest, tool_name: str) -> str | None:
        """The MCP server slug behind the call, when the request can tell.

        Needed only by adapters whose error names no server (LiteLLM), to build the
        connect link and to name the ``service`` a parked run is released by. The
        tool's ``ToolRef`` first; then the same sources, in the same order, as the PTC
        guard's resolution: the run context's ``tool_server_map``, then the slug MCP
        discovery stamps on the tool's metadata.
        """
        ref = cls._tool_ref_of(request)
        if ref is not None:
            return ref.server
        context = getattr(getattr(request, "runtime", None), "context", None)
        server_map = getattr(context, "tool_server_map", None)
        if isinstance(server_map, dict) and isinstance(server_map.get(tool_name), str):
            return server_map[tool_name] or None
        metadata = getattr(getattr(request, "tool", None), "metadata", None)
        if isinstance(metadata, dict) and isinstance(metadata.get("server_name"), str):
            return metadata["server_name"] or None
        return None

    @staticmethod
    def _need_credentials(
        content: Any, *, is_error: bool = False, server: str | None = None, tool: str | None = None
    ) -> NeedCredentials | None:
        """The ``NeedCredentials`` a tool result or error amounts to, or None.

        ``server`` / ``tool`` (the call's slug and upstream tool name) complete a Nannos
        envelope or a LiteLLM refusal that leaves them out. A Gatana payload is never
        completed: it names its own server (or deliberately none), and filling it would
        change what Gatana mode shows.
        """
        return (
            detect_need_credentials(
                content, is_error=is_error, server=server, tool=tool, providers=_NANNOS_PROVIDERS
            )
            or detect_need_credentials(content, is_error=is_error, providers=_GATANA_PROVIDERS)
            or detect_need_credentials(
                content, is_error=is_error, server=server, tool=tool, providers=_SERVER_NEEDING_PROVIDERS
            )
        )

    def _detect_auth_error(
        self, content: Any, *, is_error: bool = False, server: str | None = None, tool: str | None = None
    ) -> dict[str, Any] | None:
        """Detect a ``need-credentials`` answer in a tool result, deterministically.

        The wire formats are the provider adapters' business
        (``ringier_a2a_sdk.auth.need_credentials``); this reads the resulting
        ``NeedCredentials`` and keeps the auth metadata shape the interrupt value is
        built from, so every downstream consumer — the A2A ``auth_requirement``, the
        chat clients' cards, ADR-0009 parking — sees exactly what it saw before.

        The Gatana payload is found whole or embedded in a larger text
        (``ToolRetryMiddleware`` wraps the original ``ToolException`` as ``"Tool 'X'
        failed after N attempts with ToolException: {...}. Please try again."``),
        and on its ``errorCode`` FIELD only — business data merely mentioning
        "need-credentials" in prose does not match. Free-text auth phrasing
        ("access denied", "please authorize", …) is never scanned: it is ambiguous
        and left for the LLM, the same way A2A 401s and LLM-reported errors are.
        The LiteLLM proxy's upstream-auth error is prose too, so it is only believed
        on a result already known to be an error (``is_error``).

        Returns auth error metadata dict if auth error detected, None otherwise.
        """
        found = self._need_credentials(content, is_error=is_error, server=server, tool=tool)
        if found is None:
            return None
        logger.info(
            "[AUTH MIDDLEWARE] Detected need-credentials: server=%s reason=%s holder=%s has_url=%s",
            found.server or "-",
            found.reason.value,
            found.holder,
            bool(found.connect_url),
        )
        return {
            "auth_url": found.connect_url or "",
            "auth_message": found.user_message(),
            "error_code": GATANA_ERROR_CODE,
            # Stamped by the PTC guard where the inner tool is still known
            # (ptc_guard.annotate_need_credentials). Absent for a tool that
            # failed outside the sandbox, where the outer name IS the truth.
            "tool": found.tool or "",
            # What the card names: the server's display name when the holder sent one.
            "service": found.display_name or found.server or "",
            "server": found.server or "",
        }
