"""LLM-based tool risk scorer for Dynamic HITL.

Scores tools on first encounter using a cheap LLM (gemini-3-flash-preview),
then caches the result. The scorer is injected into the middleware and called
asynchronously during `aafter_model`.

Scoring flow:
1. Check in-memory ToolRiskCache
2. On miss: fetch from console-backend API
3. On API miss: invoke LLM for structured risk assessment
4. Persist result to API + update cache
5. Return computed risk score for the tool call args
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from datetime import datetime, timezone
from typing import Any

from langchain_core.tools import BaseTool
from langsmith import traceable
from pydantic import BaseModel, Field

from agent_common.core.client_action_tool import CLIENT_ACTION_TOOL_NAME
from agent_common.core.notify_user_tool import NOTIFY_USER_TOOL_NAME
from agent_common.core.load_skill_tool import LOAD_SKILL_TOOL_NAME
from agent_common.core.tool_gateways import risk_identity
from agent_common.core.tool_risk_cache import ParamRiskProfile, ToolRiskCache, ToolRiskEntry

logger = logging.getLogger(__name__)

# Upper bound on one classification (reasoning on, standard tier). Generous: a slow answer is
# fine — the approval hook keeps the turn alive — but a hung one must not hold the turn forever.
_SCORING_TIMEOUT_SECONDS = 180.0

# ---------------------------------------------------------------------------
# Pydantic models for structured LLM output
# ---------------------------------------------------------------------------


# NOTE: Every collection below is a LIST of objects with named fields, never a dict
# keyed by strings the model has to invent. That is load-bearing: it is the
# difference between per-argument risk matching working and silently not working.
#
# A `dict[str, X]` serializes to a JSON schema carrying `additionalProperties` and
# *no* `properties` at all -- an object with zero named fields, whose keys the model
# is expected to invent. Providers do not agree on what to do with that. Measured on
# `fs_delete_path` (params path / recursive / confirm):
#
#   * gpt-4o-2024-08-06 (Azure) under method="json_schema": 400, strict mode cannot
#     express an open map at all.
#   * gemini-3.1-pro-preview, gemini-3.5-flash, gemini-3.5-flash-lite (Vertex),
#     even under method="function_calling": HTTP 200, a well-formed tool call, a
#     correct `base_score`, a sensible `reasoning` -- and `risk_factors: {}`, on
#     every observed call. No error raised anywhere in the stack.
#   * Claude (Bedrock) and gpt-4o-2024-08-06 under function_calling: populated.
#
# The silent case is the dangerous one: an empty profile is persisted with a *real*
# schema hash, so unlike a hard failure it never self-corrects, and per-argument
# matching stays off for that tool permanently (#199 / #201).
#
# With these list shapes the Vertex aliases populate the map reliably (8/8 sampled
# on gemini-3.5-flash) on the same prompt and method.
#
# One alias still fails, and it is worth knowing it is not a schema problem:
# `deepseek-v4-pro` (azure_ai) populates roughly half the time, while `v3.2`
# (bedrock/eu-north-1/deepseek.v3.2 -- same model family) is 15/15 on the identical
# schema, prompt and method. Ruled out on the azure_ai route: truncation
# (finish_reason is `tool_calls`, 266 output tokens against a ~4096 budget, and an
# 8192 cap changes nothing), the schema shape, the field descriptions (five wording
# variants x3 calls showed no signal), and the gateway registration, which matches
# v3.2's. So it looks like that deployment, not DeepSeek, and the conclusion is to
# keep it away from the `chat:low` tier rather than to tune the prompt for it. See
# orchestrator-agent tests/integration/test_tool_risk_scoring.py.


class RiskyValueOutput(BaseModel):
    """One glob pattern and the risk that matching it implies."""

    pattern: str = Field(
        description="Glob pattern matched against the argument's value, e.g. 'DELETE*', '*DROP*', '/etc/*'.",
    )
    score: float = Field(
        description="Risk score (0.0-1.0) when the argument's value matches this pattern.",
    )


class ParamRiskOutput(BaseModel):
    """A single parameter's risk profile as returned by the LLM."""

    param_name: str = Field(
        description="The parameter's name, exactly as it appears in the tool's input schema.",
    )
    risky_values: list[RiskyValueOutput] = Field(
        default_factory=list,
        description="Value patterns for this parameter that indicate elevated risk.",
    )
    default_contribution: float = Field(
        default=0.0,
        description="Risk contribution when this param has a value that matches no pattern.",
    )


class ToolRiskOutput(BaseModel):
    """Structured LLM output for tool risk scoring."""

    # NOTE: No ge/le constraints here. Pydantic would emit them as JSON-schema
    # `minimum`/`maximum`, which Bedrock's structured-output schema rejects
    # ("For 'number' type, properties maximum, minimum are not supported").
    # The valid range is documented in the description and clamped after the call.
    base_score: float = Field(
        description="Inherent risk of this tool when no risky arg patterns match. "
        "Must be between 0.0 and 1.0. "
        "0.0 = completely safe (read-only info retrieval), "
        "0.3 = low risk (data reads with filters), "
        "0.5 = moderate (writes to user's own data), "
        "0.7 = elevated (writes to shared resources), "
        "1.0 = critical (destructive, irreversible, or security-sensitive operations).",
    )
    risk_factors: list[ParamRiskOutput] = Field(
        default_factory=list,
        description="Parameters that control the risk level of this tool. "
        "Only include params whose values meaningfully change the risk "
        "(e.g., 'action', 'method', 'file_path', 'query'). "
        "Do NOT include payload/content params (e.g., 'body', 'data', 'content').",
    )
    reasoning: str = Field(
        description="Brief explanation of why this tool has the given risk level.",
    )


# ---------------------------------------------------------------------------
# Schema hashing
# ---------------------------------------------------------------------------


def compute_schema_hash(tool: BaseTool) -> str:
    """Compute a stable SHA-256 hash of a tool's input schema."""
    schema: dict[str, Any] = tool.get_input_schema().model_json_schema()
    # Sort keys for deterministic hashing
    schema_str: str = json.dumps(schema, sort_keys=True)
    return hashlib.sha256(schema_str.encode()).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Main scorer function (injected into middleware)
# ---------------------------------------------------------------------------


@traceable(name="tool-risk-score", run_type="tool")
async def score_tool_risk(
    tool_name: str,
    args: dict[str, Any],
    *,
    tool: BaseTool | None = None,
    cache: ToolRiskCache | None = None,
    server_slug: str = "_self",
) -> tuple[float, ToolRiskEntry | None]:
    """Score a tool call's risk level.

    Returns (risk_score, entry) where entry is the full ToolRiskEntry
    (used by the middleware for allowed_actions and matched_pattern).

    Args:
        tool_name: Name of the tool being called.
        args: The tool call arguments.
        tool: The BaseTool instance (for description + schema). If None the call is NOT
            classified at all — see the guard below: a name-only deterministic score is
            returned and nothing is cached or persisted.
        cache: The shared ToolRiskCache instance.
        server_slug: MCP server slug (e.g. 'console', 'github'). '_self' for in-process tools.

    Returns:
        Tuple of (risk_score, entry). Entry is None only if scoring completely fails.
    """
    # Embedded Nannos: the client_action tool is the SINGLE HITL path for on-screen
    # actions (the SDK no longer has its own approval card). Score it deterministically
    # by `kind` — never via the LLM/cache. No kind saves by itself (an ``apply`` only
    # fills the on-screen form); an ``invoke`` of an action the host marked
    # ``requiresApproval`` is lifted to a click-only card by conditional_hitl.
    # notify_user only writes one sentence onto the user's own screen: it touches no
    # backend, returns no data to the model, and cannot be made risky by its args.
    # Score it deterministically at 0 so an approval card can never appear in front of
    # a progress note — and so the LLM scorer is never paid for it.
    # load_skill is the same shape of exception: it only returns text the agent was
    # already configured with (its own SKILL.md) and touches nothing.
    if tool_name in (NOTIFY_USER_TOOL_NAME, LOAD_SKILL_TOOL_NAME):
        now = datetime.now(timezone.utc)
        return 0.0, ToolRiskEntry(
            base_score=0.0,
            risk_factors={},
            allowed_actions=["approve", "reject"],
            schema_hash="",
            updated_at=now,
            last_accessed_at=now,
        )

    if tool_name == CLIENT_ACTION_TOOL_NAME:
        kind = (args or {}).get("kind")
        score = _CLIENT_ACTION_KIND_SCORES.get(kind, _CLIENT_ACTION_DEFAULT_SCORE)
        now = datetime.now(timezone.utc)
        entry = ToolRiskEntry(
            base_score=score,
            risk_factors={},
            allowed_actions=["approve", "reject"],
            schema_hash="",
            updated_at=now,
            last_accessed_at=now,
        )
        return score, entry

    if cache is None:
        # No cache available — deterministic fallback
        return _deterministic_fallback(tool_name), None

    # Compute schema hash
    current_hash = compute_schema_hash(tool) if tool is not None else ""

    # Scores are stored per tool IDENTITY, not per model-facing name: for a gateway tool
    # that is its (server, tool) pair (ADR-0018). The name shown to the model still drives
    # the classification prompt and the destructive floor below.
    risk_name, risk_server = risk_identity(tool_name, server_slug, tool)

    # 1. Check in-memory cache
    entry = cache.get(risk_name, risk_server, current_hash)
    if entry is not None:
        score = entry.match_args(args)
        # The floor must hold on the HIT path too: the incident entry
        # (`alloy-riad_delete_campaign_by_id` at 0.75) is already persisted with an
        # unchanged schema hash, so it never reaches the LLM branch below where
        # the floor was first applied. Flooring the returned score (not the entry)
        # keeps the stored estimate intact for diagnostics.
        floor = _destructive_floor(tool_name)
        if floor > score:
            logger.info(
                "Flooring destructive tool '%s' cached risk %.2f -> %.2f", tool_name, score, floor
            )
            score = floor
        return score, entry

    # 2. Cache miss — try API (implemented by caller injecting api_client into cache)
    # The cache's refresh loop handles bulk loading. For individual misses during
    # scoring, we do an inline LLM call (step 3).

    if tool is None:
        # 2b. Nothing to classify. The lookup above still ran — a hand-seeded static
        # guard carries `schema_hash = ''` and must be honoured whether or not the
        # instance is fetchable — but there is no description and no input schema to
        # reason about, so the classification below would degenerate to
        # "No description available / No schema available". `risk_factors` then comes
        # back `{}`: a profile asserting "this tool has no risk-bearing parameters",
        # derived from a tool nobody looked at, and it used to be cached AND persisted
        # with an empty `schema_hash` — indistinguishable in the catalogue from a
        # profile derived from a real schema. Every camelCase name a model guessed
        # natively left such a row behind (see migration 089).
        #
        # The call is still gated: this is the same name-based fallback the LLM branch
        # itself falls back to on failure. It is only never classified and never stored.
        #
        # The destructive floor must be applied here too. `_deterministic_fallback`
        # tests its safe prefixes FIRST, so `read_and_remove_file` scores 0.3 on the
        # name alone — under the gate. Before this guard existed such a name reached
        # the LLM branch, where the floor caught it; without the max() the guard would
        # turn a would-be approval card into a silent auto-execute.
        score = max(_deterministic_fallback(tool_name), _destructive_floor(tool_name))
        logger.info(
            "Tool '%s' (%s) could not be fetched; scoring it %.2f from its name alone, "
            "without classifying or persisting it",
            tool_name,
            server_slug,
            score,
        )
        return score, None

    # 3. LLM scoring — one classification per tool, however many calls miss at once
    try:
        entry = await _classify_once(tool_name, tool, cache, (risk_name, risk_server), current_hash)
        score = entry.match_args(args)
        return score, entry
    except Exception:
        logger.exception("LLM risk scoring failed for tool '%s', using deterministic fallback", tool_name)
        fallback_score = _deterministic_fallback(tool_name)
        return fallback_score, None


# Classifications in flight, by (cache, tool, server, schema hash). Calls of one new tool that
# miss together — a step's parallel calls, or an `eval` program's — share one classification:
# N independent ones would pay N times, and could fall on both sides of the threshold for calls
# that differ only in args. Shared by every scoring path (approval hook and PTC guard alike).
_inflight: dict[tuple[int, str, str, str], asyncio.Task[ToolRiskEntry]] = {}


async def _classify_once(
    tool_name: str, tool: BaseTool, cache: ToolRiskCache, identity: tuple[str, str], current_hash: str
) -> ToolRiskEntry:
    key = (id(cache), *identity, current_hash)
    task = _inflight.get(key)
    if task is None or task.get_loop() is not asyncio.get_running_loop():
        # Runs in the context of the call that started it, so a classification shared by
        # several turns is billed and traced to that first turn.
        task = asyncio.ensure_future(_classify_and_cache(tool_name, tool, cache, identity, current_hash))
        _inflight[key] = task

        def _done(t: asyncio.Task[ToolRiskEntry]) -> None:
            if _inflight.get(key) is t:
                del _inflight[key]
            # Every waiter may be gone (their turns stopped): a failure is theirs to log, and
            # unretrieved it would surface as asyncio's "Task exception was never retrieved".
            if not t.cancelled():
                t.exception()

        task.add_done_callback(_done)
    # Shielded: one waiter's turn being cancelled must not cancel the others' classification.
    return await asyncio.shield(task)


async def _classify_and_cache(
    tool_name: str, tool: BaseTool, cache: ToolRiskCache, identity: tuple[str, str], current_hash: str
) -> ToolRiskEntry:
    """Classify ``tool`` (shown to the LLM as ``tool_name``) and store it under ``identity``."""
    description = tool.description or ""
    input_schema: dict[str, Any] = tool.get_input_schema().model_json_schema()

    entry = await _score_tool_via_llm(tool_name, description, input_schema)
    entry.schema_hash = current_hash

    # Safety floor: an LLM under-rating must never drop a clearly irreversible /
    # destructive operation below the HITL approval gate. Observed in practice:
    # `alloy-riad_delete_campaign_by_id` was LLM-scored 0.75 (< 0.80 threshold)
    # and deleted a campaign without asking. Floor destructive verbs so they
    # always require approval regardless of the model's estimate.
    floor = _destructive_floor(tool_name)
    if floor > entry.base_score:
        logger.info(
            "Flooring destructive tool '%s' risk %.2f -> %.2f (LLM under-rated)",
            tool_name,
            entry.base_score,
            floor,
        )
        entry.base_score = floor

    # Update cache immediately
    cache.put(*identity, entry)

    # Write-through to database (fire-and-forget)
    cache.persist_entry(*identity, entry)
    return entry


# ---------------------------------------------------------------------------
# LLM scoring implementation
# ---------------------------------------------------------------------------

_SCORING_SYSTEM_PROMPT = """\
You are a security analyst evaluating the risk level of AI agent tool calls.

Given a tool's name, description, and parameter schema, assess:
1. The BASE risk level (when called with typical/safe arguments)
2. Which parameters are CONTROL parameters that can change the risk level
3. For each control parameter, what VALUE PATTERNS indicate elevated risk

Risk scale:
- 0.0-0.2: Safe — read-only queries, information retrieval, status checks
- 0.2-0.4: Low — filtered reads, user's own data access
- 0.4-0.6: Moderate — writes to user's own resources, reversible changes
- 0.6-0.8: Elevated — writes to shared resources, credential access, external calls
- 0.8-1.0: Critical — destructive ops, irreversible deletes, security-sensitive, code execution

For risk_factors, use glob patterns:
- `*` matches any characters
- `?` matches a single character
- `[abc]` matches character set

Return risk_factors as a LIST with one entry per control parameter. Name every
control parameter you find — an empty list means the tool has no parameter whose
value changes its risk, which is rare for anything that writes or deletes.

  "risk_factors": [
    {"param_name": "method", "risky_values": [
        {"pattern": "DELETE*", "score": 0.9}, {"pattern": "PUT*", "score": 0.6}]},
    {"param_name": "file_path", "risky_values": [
        {"pattern": "/etc/*", "score": 0.9}, {"pattern": "*.exe", "score": 0.8}]},
    {"param_name": "query", "risky_values": [
        {"pattern": "*DROP*", "score": 0.95}, {"pattern": "*DELETE*", "score": 0.9}]}
  ]

Do NOT include content/payload parameters (body, data, message) as risk factors —
only parameters whose VALUES determine HOW risky the operation is.\
"""


@traceable(name="llm-tool-risk-classification", run_type="llm")
async def _score_tool_via_llm(
    tool_name: str,
    description: str,
    input_schema: dict[str, Any],
) -> ToolRiskEntry:
    """Call LLM to classify a tool's risk profile.

    The classification decides whether a call runs without asking, so it runs on the fleet's
    standard chat tier with reasoning on — deliberately not the cheap ``chat:low`` tier. It
    used to take that tier with no effort at all, which inherited whatever the provider
    defaults to: thinking off on some, and on a model that reasons by default (Mistral Large 4)
    tens of seconds of unasked-for thinking per tool. The cost is paid once per tool per
    process, typically: the result is cached and persisted, keyed on the tool's schema, and
    other replicas pick it up on their next cache refresh. The wait sits in front of the
    approval card, which ConditionalHumanInTheLoopMiddleware keeps alive and explains.
    Returns a ToolRiskEntry ready for caching.
    """
    from agent_common.a2a.structured_response import select_response_format
    from agent_common.core.model_factory import create_model, require_default_model
    from agent_common.models.base import ThinkingLevel

    model_type = require_default_model()
    model = create_model(model_type, thinking_level=ThinkingLevel.medium, streaming=False)
    # method="function_calling", not the langchain-openai>=0.3 default of "json_schema",
    # which routes through OpenAI's *strict* validator: it requires every object to
    # declare additionalProperties: false and to list every property in `required`,
    # neither of which pydantic emits here. Tool calling is also what the rest of this
    # stack already speaks -- the gateway normalizes every provider (Bedrock included)
    # into OpenAI-shape tool_calls (see a2a.structured_response.select_response_format,
    # which picks ToolStrategy for the same reason).
    #
    # This keyword alone is NOT what makes risk scoring work across the fleet; the
    # list shape of ToolRiskOutput is (see the note above its definition). Under
    # function calling with the old open-map schema, Vertex and Azure AI still
    # returned an empty risk_factors, silently.
    #
    # Forcing the tool is NOT always allowed with reasoning on: Anthropic and Bedrock reject a
    # forced tool_choice next to thinking. select_response_format is the harness's one answer to
    # "may this alias be forced with thinking on" (the main graph and sub-agents ask it too).
    # Where it may not, the schema is bound as an ordinary tool the model is asked to call.
    _, unforced = select_response_format(model_type, ToolRiskOutput, thinking_enabled=True)
    if unforced:
        from langchain_core.output_parsers.openai_tools import PydanticToolsParser

        structured_model = model.bind_tools([ToolRiskOutput], tool_choice="auto") | PydanticToolsParser(
            tools=[ToolRiskOutput], first_tool_only=True
        )
    else:
        structured_model = model.with_structured_output(ToolRiskOutput, method="function_calling")

    # Build user prompt with tool details
    schema_str = json.dumps(input_schema, indent=2) if input_schema else "No schema available"
    user_prompt = (
        f"Tool name: {tool_name}\n"
        f"Description: {description or 'No description available'}\n"
        f"Input schema:\n```json\n{schema_str}\n```\n\n"
        f"Assess the risk level of this tool, and answer by calling the {ToolRiskOutput.__name__} tool."
    )

    # Side-channel call (not through the agent middleware stack): attribute the
    # gateway spend from the run config's tags, like GatewayAttributionMiddleware.
    from agent_common.middleware.gateway_attribution_middleware import run_config_attribution_scope

    # Bounded: the approval hook keeps the turn's stream alive while this runs, so nothing
    # else would stop a hung call. A timeout is a scoring failure, which score_tool_risk turns
    # into the name-based fallback score (nothing cached), never into "no guard".
    with run_config_attribution_scope():
        result: ToolRiskOutput | None = await asyncio.wait_for(
            structured_model.ainvoke(
                [
                    {"role": "system", "content": _SCORING_SYSTEM_PROMPT},
                    {"role": "user", "content": user_prompt},
                ]
            ),
            timeout=_SCORING_TIMEOUT_SECONDS,
        )
    if result is None:  # unforced, and the model answered without calling the tool
        raise ValueError(f"model did not call {ToolRiskOutput.__name__} for tool {tool_name!r}")

    # Convert LLM output to ToolRiskEntry. The wire format is a list of named
    # parameters (see ToolRiskOutput); the cache is keyed by param name, so fold it
    # back into a dict here. A factor with no param_name has told us nothing
    # matchable, and an empty pattern would compile to a glob matching everything --
    # skip both rather than persist a profile that misfires at execution time.
    risk_factors: dict[str, ParamRiskProfile] = {}
    for profile in result.risk_factors:
        param_name = (profile.param_name or "").strip()
        if not param_name:
            logger.warning("Tool %s: LLM returned a risk factor with no param_name, skipping", tool_name)
            continue
        risk_factors[param_name] = ParamRiskProfile(
            risky_values={rv.pattern: rv.score for rv in profile.risky_values if rv.pattern},
            default_contribution=profile.default_contribution,
        )

    now = datetime.now(timezone.utc)
    entry = ToolRiskEntry(
        base_score=max(0.0, min(1.0, result.base_score)),
        risk_factors=risk_factors,
        allowed_actions=["approve", "edit", "reject"],  # Default; overridden by DB if exists
        schema_hash="",  # Set by caller
        updated_at=now,
        last_accessed_at=now,
    )
    entry.compile_patterns()
    return entry


# ---------------------------------------------------------------------------
# Deterministic fallback (when LLM is unavailable)
# ---------------------------------------------------------------------------


# Irreversible / data-loss verbs. A tool whose name contains one of these must
# never sit below the HITL gate on the strength of an LLM estimate alone. Kept
# narrow (only clearly-destructive verbs) so read-ish names containing "run"/"exec"
# aren't over-gated.
_HARD_DESTRUCTIVE_KEYWORDS: tuple[str, ...] = ("delete", "remove", "drop", "destroy")
_DESTRUCTIVE_FLOOR_SCORE = 0.9

# Deterministic risk per client_action `kind` (Embedded Nannos). No kind persists by
# itself: saving is an ``invoke`` of an action the host marked ``requiresApproval`` (a
# form's ``save``), which conditional_hitl raises to a card from the page's object list
# — it is the action, not the kind, that saves. ``apply`` only writes into the on-screen form — validated per field,
# marked as changed, saved by nobody — so it runs without a card, like typing would.
# Unknown/new kinds default to gating (fail safe).
_CLIENT_ACTION_KIND_SCORES: dict[str | None, float] = {
    "apply": 0.1,
    "highlight": 0.1,
    # Also with ``discard_changes``: it drops only the unsaved values the ASSISTANT
    # typed (never a saved record), and the tool contract lets the model set it only
    # after the browser refused the navigate AND the user said "discard" in words. A
    # card on top would ask the same question twice; the user's data is unaffected.
    "navigate": 0.1,
    # An unmarked action never persists — it opens a dialog, enters edit mode or starts
    # a check the user completes — so it gates like ``apply``. A marked one is lifted to
    # a card by conditional_hitl (see ``_invoke_requires_approval``).
    "invoke": 0.1,
    # Read-only by construction: the SDK answers from host-registered readers
    # through the same sanitizer as the page snapshot (deny list + caps).
    "read_current_page": 0.1,
}
_CLIENT_ACTION_DEFAULT_SCORE = 0.9  # unknown kind → gate (fail safe)


def _destructive_floor(tool_name: str) -> float:
    """Minimum base_score for a clearly-destructive tool (0.0 if it isn't one)."""
    tool_lower = tool_name.lower()
    if any(kw in tool_lower for kw in _HARD_DESTRUCTIVE_KEYWORDS):
        return _DESTRUCTIVE_FLOOR_SCORE
    return 0.0


def _deterministic_fallback(tool_name: str) -> float:
    """Return a conservative risk score based on tool name heuristics.

    Used when LLM scoring fails. Always errs on the side of caution (ask user).
    """
    # Known-safe prefixes (read-only operations)
    safe_prefixes: tuple[str, ...] = ("get_", "list_", "search_", "read_", "fetch_", "describe_")
    if tool_name.startswith(safe_prefixes):
        return 0.3

    # Known-dangerous keywords
    dangerous_keywords: tuple[str, ...] = ("delete", "remove", "drop", "destroy", "kill", "exec", "execute", "run")
    tool_lower = tool_name.lower()
    if any(kw in tool_lower for kw in dangerous_keywords):
        return 0.95

    # Write-ish keywords
    write_keywords: tuple[str, ...] = ("create", "update", "put", "post", "write", "send", "modify", "set")
    if any(kw in tool_lower for kw in write_keywords):
        return 0.6

    # Unknown — conservative default
    return 0.7
