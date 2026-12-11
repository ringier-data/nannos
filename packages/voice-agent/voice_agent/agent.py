"""Gemini Live agent — all session logic, decoupled from transport.

The agent communicates via two asyncio Queues:
  audio_in:  bytes | None — raw 16-bit PCM (16 kHz) chunks; None signals end-of-stream
  event_out: dict         — JSON-serialisable events for the caller

Event types written to event_out:
  audio_chunk       — {"type": "audio_chunk", "audio": "<base64 PCM 24 kHz>"}
  input_transcript  — {"type": "input_transcript", "text": "..."}
  output_transcript — {"type": "output_transcript", "text": "..."}
  interrupted       — {"type": "interrupted"}
  turn_complete     — {"type": "turn_complete"}
  error             — {"type": "error", "message": "..."}

Example usage::

    agent = GeminiLiveAgent()
    audio_in: asyncio.Queue[bytes | None] = asyncio.Queue()
    event_out: asyncio.Queue[dict] = asyncio.Queue()
    await agent.run(audio_in, event_out)
"""

from __future__ import annotations

import asyncio
import base64
import difflib
import json
import logging
import logging.handlers
import os
import pathlib
import time
from collections.abc import Iterable
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from fastmcp import Client
from google import genai
from google.genai import types
from ringier_a2a_sdk.utils.mcp_client import mcp_client
from langsmith import trace, traceable
from ringier_a2a_sdk.auth.need_credentials import NeedCredentials, NeedCredentialsError, detect_need_credentials
from ringier_a2a_sdk.tools import (
    ToolRef,
    UpstreamCredentialsError,
    UpstreamHeaders,
    call_with_upstream_retry,
    entry_matches,
    split_prefixed_name,
)

from voice_agent.tool_gateways import ServerEndpoint, UpstreamCredentialsAuth, endpoint_identity

logger = logging.getLogger(__name__)

# ── Event file logger ─────────────────────────────────────────────────────────

_LOG_DIR = pathlib.Path(__file__).resolve().parent.parent / "logs"
_LOG_DIR.mkdir(exist_ok=True)

_event_logger = logging.getLogger("voice_agent.events")
_event_logger.setLevel(logging.DEBUG)
_event_logger.propagate = False
_fh = logging.handlers.RotatingFileHandler(
    _LOG_DIR / "events.log",
    maxBytes=10 * 1024 * 1024,
    backupCount=0,
    encoding="utf-8",
)
_fh.setFormatter(logging.Formatter("%(message)s"))
_event_logger.addHandler(_fh)

# ── Gemini client ─────────────────────────────────────────────────────────────


def build_gemini_client() -> genai.Client:
    """Build a Gemini client authenticated via Vertex AI service account.

    Reads GCP_KEY (full service account JSON blob), GCP_PROJECT_ID, and
    GCP_LOCATION from environment — same convention as orchestrator-agent.
    """
    gcp_key = os.getenv("GCP_KEY")
    gcp_project = os.getenv("GCP_PROJECT_ID")
    gcp_location = os.getenv("GCP_LOCATION", "europe-west1")  # prefer EU; matches the deployment default

    if not gcp_key:
        raise RuntimeError(
            "GCP_KEY is not set — add the service account JSON blob to .env"
        )
    if not gcp_project:
        raise RuntimeError("GCP_PROJECT_ID is not set — add it to .env")

    try:
        from google.oauth2 import service_account as _sa  # noqa: PLC0415

        credentials = _sa.Credentials.from_service_account_info(
            json.loads(gcp_key),
            scopes=["https://www.googleapis.com/auth/cloud-platform"],
        )
    except (json.JSONDecodeError, ValueError) as exc:
        raise RuntimeError(
            f"Failed to parse GCP_KEY as service account JSON: {exc}"
        ) from exc

    logger.info(
        "Building Gemini Vertex AI client (project=%s, location=%s)",
        gcp_project,
        gcp_location,
    )
    return genai.Client(
        vertexai=True,
        credentials=credentials,
        project=gcp_project,
        location=gcp_location,
    )


# ── Config ────────────────────────────────────────────────────────────────────

MODEL_ID = os.getenv("GEMINI_MODEL_ID", "gemini-live-2.5-flash-native-audio")
VOICE_NAME = os.getenv("GEMINI_VOICE", "Kore")

SYSTEM_PROMPT = """
 You are a helpful voice assistant for a product named Nannos.
 In your first response, greet him and introduce yourself as a voice assistant for Nannos,
 and provide assistance as needed. Keep your responses concise and natural — as if speaking out loud.
 """


# ── Usage / cost metering ─────────────────────────────────────────────────────

# Provider family the voice agent's spend is billed under. The calls go straight to
# Vertex AI (not through the Model Gateway), so rate cards must be keyed on this.
USAGE_PROVIDER = "vertex_ai"

# Modality → billing unit. Audio units are priced separately from text on native-audio
# models, so the modality split is what makes voice billable at all. Names match the
# platform's existing units (see console-frontend/src/lib/billing-units.ts).
_INPUT_UNIT_BY_MODALITY = {"AUDIO": "audio_input_tokens", "TEXT": "base_input_tokens"}
_OUTPUT_UNIT_BY_MODALITY = {"AUDIO": "audio_output_tokens", "TEXT": "base_output_tokens"}

# Tool-use prompt tokens get their OWN unit rather than being folded into
# base_input_tokens, so they stay visible in the breakdown and can be priced separately.
# Priced the same as ordinary input (see the rate-card seed migration).
_TOOL_USE_UNIT = "tool_use_input_tokens"
_CACHE_READ_UNIT = "cache_read_input_tokens"

# Thinking tokens. `reasoning_output_tokens` is the platform's existing unit for these —
# labelled "Reasoning" in the console and priced on the gemini-3.x cards since migration
# 023 — so voice must use it too rather than folding them into base output. The Gateway's
# convention is that reasoning is reported on its own line and taken OUT of base output
# (`litellm-proxy/custom_logger.py`: `base_output = total_output - reasoning`).
_REASONING_UNIT = "reasoning_output_tokens"


def _response_count_includes_thoughts(
    prompt: int, response: int, tool_use: int, total: int
) -> bool:
    """True when the response/candidates count already contains the thought tokens.

    Mirrors LiteLLM's ``VertexGeminiConfig.is_candidate_token_count_inclusive``: if the
    non-thinking counts already add up to the reported total, thoughts must be inside the
    response count; otherwise they are a separate addend.

    Google documents the EXCLUSIVE identity — the Gemini API reference gives
    ``totalTokenCount`` as "(prompt + thoughts + response candidates)", and the thinking
    docs say "response pricing is the sum of output tokens and thinking tokens". But
    LiteLLM checks the arithmetic rather than trusting it, having hit endpoints that
    disagree, so we do the same: a wrong guess here is a 2x error on the most expensive
    part of a thinking call.

    Returns False when ``total`` is absent — the documented default is exclusive.
    """
    if not total:
        return False
    return prompt + response + tool_use == total


def fold_usage_into(totals: dict[str, int], units: dict[str, int]) -> None:
    """Fold one usage report's billing units into a session's running totals.

    EVERY unit accumulates, because the Live API re-bills the whole context on every turn.
    Google documents this on the Vertex pricing page (footnote to the Live API tables):

        "You are charged per turn for all tokens present in the Session Context Window.
         The Session Context Window includes new tokens (current turn) + all accumulated
         tokens from previous turns. This means tokens from past turns are re-processed
         and accounted for in each new turn."

    and again in the Live API best-practices pages, under a heading literally called
    "Re-billing": "As a session lengthens, the cost per turn increases because the
    conversational history is re-processed." So ``sum(promptTokenCount)`` over the
    session's reports IS the billed input — even though each individual report is a
    cumulative view of the context, the charge recurs per turn.

    This also makes ``contextWindowCompression`` fall out correctly for free: after a
    compression ``promptTokenCount`` drops, and the docs confirm the API "then bills
    subsequent turns only for the retained history plus any new tokens" — which summing
    tracks exactly. (An earlier version took the max on the input side, on the theory that
    the counter was a gauge to be read rather than a recurring charge. That under-billed a
    measured 10-turn call by 2.6x, and would have over-billed after a compression.)
    """
    for unit, count in units.items():
        totals[unit] = totals.get(unit, 0) + count


def _accumulate_modalities(
    details: list | None,
    unit_by_modality: dict[str, str],
    out: dict[str, int],
) -> int:
    """Fold a list of ModalityTokenCount into `out`. Returns the total counted."""
    counted = 0
    for detail in details or []:
        token_count = getattr(detail, "token_count", None) or 0
        if token_count <= 0:
            continue
        modality = getattr(detail, "modality", None)
        # MediaModality is a str enum; normalise both enum and plain-str forms.
        name = getattr(modality, "value", modality)
        unit = unit_by_modality.get(str(name).upper())
        if unit is None:
            # An unpriced modality (IMAGE/VIDEO/DOCUMENT) — don't silently fold it into
            # a text/audio bucket and mis-bill it.
            logger.warning("Ignoring usage for unmapped modality %r (%d tokens)", name, token_count)
            continue
        out[unit] = out.get(unit, 0) + token_count
        counted += token_count
    return counted


def _discount_cached_from_input(breakdown: dict[str, int], usage_metadata: object) -> None:
    """Move cached prompt tokens out of the full-price input units.

    ``promptTokenCount`` is cache-INCLUSIVE — per
    https://ai.google.dev/api/generate-content#UsageMetadata it "includes the number of
    tokens in the cached content" — and so are ``prompt_tokens_details``. Emitting a
    separate cache_read unit on top therefore bills the cached tokens twice: once at the
    full input rate and again at the cache-read rate.

    This is the same defect the Model Gateway already fixed for normalized Anthropic
    usage; the convention there is that base input EXCLUDES cache
    (``litellm-proxy/custom_logger.py`` — ``base_input = total_input - cache_read -
    cache_creation``), so this matches it.

    On the LIVE path this is defensive only: ``gemini-live-2.5-flash-native-audio`` states
    "Context caching: Not supported", no Live SKU has a caching variant, and the pricing
    table shows N/A for its cached column — so no cache discount softens the per-turn
    re-billing of history, and ``cached_content_token_count`` should never be non-zero.
    Do NOT delete this as dead code: the risk scorer (``gemini-2.5-flash``) DOES support
    caching and goes through the same mapping.

    Cached tokens are subtracted from the matching modality where
    ``cache_tokens_details`` says so, else from text then audio. If the numbers don't
    admit the subtraction the input is left untouched and a warning is emitted: an
    unexpected shape must not silently under-bill.
    """
    cached = getattr(usage_metadata, "cached_content_token_count", None) or 0
    if cached <= 0:
        return

    # Per-modality cached amounts when reported, else attribute the lot to text.
    per_modality: dict[str, int] = {}
    _accumulate_modalities(
        getattr(usage_metadata, "cache_tokens_details", None),
        _INPUT_UNIT_BY_MODALITY,
        per_modality,
    )
    if not per_modality:
        per_modality = {"base_input_tokens": cached}

    remaining = cached
    for unit, amount in per_modality.items():
        take = min(amount, breakdown.get(unit, 0), remaining)
        if take > 0:
            breakdown[unit] -= take
            remaining -= take

    # Fallback sweep: cached tokens the details mis-attributed still have to come off
    # SOME input unit, or they stay double-billed.
    if remaining > 0:
        for unit in ("base_input_tokens", "audio_input_tokens"):
            take = min(breakdown.get(unit, 0), remaining)
            if take > 0:
                breakdown[unit] -= take
                remaining -= take

    if remaining > 0:
        logger.warning(
            "Could not discount %d of %d cached tokens from the input units (%s) — "
            "leaving them at full price rather than under-billing",
            remaining, cached, breakdown,
        )

    breakdown[_CACHE_READ_UNIT] = cached


def usage_metadata_to_billing_units(usage_metadata: object) -> dict[str, int]:
    """Convert a Gemini ``UsageMetadata`` into a billing-unit breakdown.

    Prefers the per-modality detail lists so audio and text are billed at their own rates
    (audio input is 6x text on this model, so the split is what makes voice billable at
    all).

    When the detail lists are absent entirely, falls back to the flat prompt/response
    counts as TEXT units. That is a deliberate trade, not a neutral default: it bills
    audio content at the text rate, so it under-bills those tokens ~6x. Counting them
    cheaply still beats dropping them, but a fallback means the modality split was
    unavailable and the figures for that turn are approximate.

    Handles BOTH usage shapes, because one mapper serves two models. The Live session
    yields ``UsageMetadata`` (``response_token_count`` / ``response_tokens_details``); the
    tool risk scorer calls ``generate_content`` and yields
    ``GenerateContentResponseUsageMetadata``, which names the same thing
    ``candidates_token_count`` / ``candidates_tokens_details``. Reading only the Live names
    billed every risk-scorer call with input and ZERO output.

    Returns a breakdown for ONE report. Session totals are accumulated by
    ``fold_usage_into``, so every key here is written exactly once and assigned directly.

    Zero counts are omitted: the backend rejects non-positive unit counts.
    """
    if usage_metadata is None:
        return {}

    breakdown: dict[str, int] = {}

    prompt_counted = _accumulate_modalities(
        getattr(usage_metadata, "prompt_tokens_details", None), _INPUT_UNIT_BY_MODALITY, breakdown
    )
    # Live shape first, then the generate_content shape — never both, they are different
    # classes, so this cannot double-count.
    response_details = getattr(usage_metadata, "response_tokens_details", None) or getattr(
        usage_metadata, "candidates_tokens_details", None
    )
    response_counted = _accumulate_modalities(
        response_details, _OUTPUT_UNIT_BY_MODALITY, breakdown
    )

    prompt_total = getattr(usage_metadata, "prompt_token_count", None) or 0
    response_total = (
        getattr(usage_metadata, "response_token_count", None)
        or getattr(usage_metadata, "candidates_token_count", None)
        or 0
    )
    # Reasoning tokens, billed by Vertex at the output rate.
    #
    # In practice only the RISK SCORER thinks. Measured 2026-09-09 against Vertex:
    #   gemini-2.5-flash               prompt=272 candidates=44 thoughts=476 total=792
    #     -> thoughts are 92% of output and 86% of the call's cost. Note
    #        response_token_count is None on this shape, which is how the output went
    #        entirely unbilled before the candidates_* fallback above.
    #   gemini-live-2.5-flash-native-audio  REJECTS thinking_config (1007 "not supported
    #     by this model") and reports thoughtsTokenCount=0 on every turn, including on
    #     deliberately hard reasoning prompts. So this branch never fires on Live, and
    #     the Live rate card deliberately does not price reasoning.
    # The handling stays shape-agnostic because one mapper serves both models — and the
    # Live model retires 2026-12-13, so its successor may well think.
    thoughts = getattr(usage_metadata, "thoughts_token_count", None) or 0
    tool_use = getattr(usage_metadata, "tool_use_prompt_token_count", None) or 0

    # Direct assignment, not `+=`: these branches only run when the modality pass counted
    # nothing, so the key provably cannot already be set. (`+=` read as though it could
    # double-add, which is how this becomes a bug later.)
    if not prompt_counted and prompt_total > 0:
        breakdown["base_input_tokens"] = prompt_total
    if not response_counted and response_total > 0:
        breakdown["base_output_tokens"] = response_total

    if thoughts > 0:
        breakdown[_REASONING_UNIT] = thoughts
        # The inclusivity check is only meaningful on the generate_content shape. The Live
        # reference gives its own totalTokenCount identity as "(prompt + response
        # candidates)" — omitting thoughts, and contradicting the SDK's own Live docstring
        # — so `total` is NOT a trustworthy oracle there. On Live we take the documented
        # exclusive reading and leave base output alone.
        is_generate_content = hasattr(usage_metadata, "candidates_token_count")
        total = getattr(usage_metadata, "total_token_count", None) or 0
        if is_generate_content and _response_count_includes_thoughts(
            prompt_total, response_total, tool_use, total
        ):
            # Thoughts were already inside the response count, so take them out of base
            # output — otherwise they would be billed twice, once per unit.
            base = breakdown.get("base_output_tokens", 0)
            breakdown["base_output_tokens"] = max(0, base - thoughts)

    # Details that only partly explain the total would leave the remainder unbilled — the
    # all-or-nothing checks above suppress the fallback as soon as anything was counted.
    # This cannot happen today: the only unmapped modalities are IMAGE/VIDEO/DOCUMENT, and
    # the Live session sends audio and receives audio. Warned rather than handled, so the
    # assumption fails loudly instead of quietly shrinking the bill.
    if prompt_counted and prompt_total > prompt_counted:
        logger.warning(
            "Prompt token details account for only %d of %d tokens — %d unbilled. An "
            "unmapped input modality is in use; extend _INPUT_UNIT_BY_MODALITY.",
            prompt_counted, prompt_total, prompt_total - prompt_counted,
        )
    # Thoughts are billed on their own line above and never appear in the modality
    # details, so they count as accounted-for in this comparison.
    if response_counted and response_total > response_counted:
        response_billed = response_counted + thoughts
        if response_total > response_billed:
            logger.warning(
                "Response token details account for only %d of %d tokens (+%d thoughts) — "
                "%d unbilled. An unmapped output modality is in use; extend "
                "_OUTPUT_UNIT_BY_MODALITY.",
                response_counted, response_total, thoughts,
                response_total - response_billed,
            )

    # Tool-use prompt tokens keep their own unit so they stay visible and separately
    # priceable rather than disappearing into the context total (see _TOOL_USE_UNIT).
    if tool_use > 0:
        breakdown[_TOOL_USE_UNIT] = tool_use

    # Must run AFTER the input units are populated: it moves cached tokens out of them
    # rather than adding a unit on top, which would double-bill them.
    _discount_cached_from_input(breakdown, usage_metadata)

    return {unit: count for unit, count in breakdown.items() if count > 0}


# ── Tools ─────────────────────────────────────────────────────────────────────


# Maps tool name → callable for receive_loop dispatch.
_TOOL_MAP: dict[str, object] = {}


# ── Live config ───────────────────────────────────────────────────────────────


_NO_PROACTIVE_TOOLS_INSTRUCTION = (
    "\n\nCRITICAL: Your FIRST action must always be to speak a greeting to the user. "
    "If your initial greeting is cut off, re-introduce yourself once and only once."
    "Never call any tools before your first spoken response. "
    "After the greeting you may use tools freely."
)

# Keywords that indicate a tool has write/mutate side-effects (fallback only).
_WRITE_KEYWORDS = frozenset(
    {
        "create",
        "update",
        "delete",
        "remove",
        "post",
        "write",
        "send",
        "push",
        "modify",
        "edit",
        "close",
        "merge",
        "publish",
        "commit",
        "open",
        "add",
        "insert",
        "patch",
        "put",
        "submit",
        "deploy",
        "release",
    }
)


def _is_write_tool(name: str, description: str) -> bool:
    """Return True if the tool name or description suggests a write/mutate operation."""
    text = (name + " " + description).lower().replace("_", " ").replace("-", " ")
    return any(kw in text.split() for kw in _WRITE_KEYWORDS)


# Results larger than this are stored in memory and replaced with a stub so they
# don't inflate the model's context window.
_LARGE_RESULT_THRESHOLD: int = 15 * 1024  # 15 KB

# A logical line longer than this is hard-wrapped into multiple display lines for
# paging. Without this a single-line payload (minified JSON, a CSV with no breaks)
# would be one giant "line" — search would return the whole blob and a range read
# couldn't page it. Both stored-result tools wrap via _paginate so line numbers stay
# consistent between search and read.
_PAGE_LINE_WIDTH: int = 400


def _paginate(text: str) -> list[str]:
    """Split text into display lines, hard-wrapping over-long lines.

    Splits on newlines, then breaks any line longer than _PAGE_LINE_WIDTH into
    fixed-width chunks so single-line payloads remain navigable by line number.
    """
    out: list[str] = []
    for line in text.splitlines() or [text]:
        if len(line) <= _PAGE_LINE_WIDTH:
            out.append(line)
        else:
            out.extend(
                line[i : i + _PAGE_LINE_WIDTH]
                for i in range(0, len(line), _PAGE_LINE_WIDTH)
            )
    return out

# ── Tool risk scoring ─────────────────────────────────────────────────────────

# Risk score threshold: >= this value → treat tool as write/mutate (require confirmation).
_WRITE_RISK_THRESHOLD: float = 0.4

# Module-level cache: tool_name → risk score. Persists across sessions within the process.
_TOOL_RISK_CACHE: dict[str, float] = {}

# Lightweight flash model used only for tool classification (separate from the Live session model).
_RISK_SCORER_MODEL: str = os.getenv("GEMINI_RISK_SCORER_MODEL", "gemini-2.5-flash")

_RISK_SCORING_SYSTEM_PROMPT = """\
You are a security analyst evaluating the risk level of AI agent tool calls.
Given a tool's name, description, and JSON schema, return a JSON object with exactly two keys:
  "score": number 0.0-1.0 — inherent risk when called with typical arguments.
    0.0-0.2: Safe    — read-only queries, status checks, information retrieval
    0.2-0.4: Low     — filtered reads, access to user's own data
    0.4-0.6: Moderate — reversible writes to user's own resources
    0.6-0.8: Elevated — writes to shared resources, external API calls, credential access
    0.8-1.0: Critical — destructive, irreversible, or security-sensitive operations
  "reasoning": string — one sentence explanation.
Return only the JSON object, no extra text.\
"""


async def _llm_score_tool_risk(
    client: genai.Client,
    name: str,
    description: str,
    input_schema: dict,
    usage_sink: dict[str, int] | None = None,
) -> float:
    """Use Gemini Flash to score a tool's write risk. Returns 0.0–1.0.

    When `usage_sink` is given, this call's token usage is accumulated into it (per-call
    deltas, so they sum). This is real Vertex spend that bypasses the Model Gateway.
    """
    schema_str = (
        json.dumps(input_schema, indent=2) if input_schema else "No schema available"
    )
    user_prompt = (
        f"Tool name: {name}\n"
        f"Description: {description or 'No description available'}\n"
        f"Input schema:\n{schema_str}"
    )
    response = await client.aio.models.generate_content(
        model=_RISK_SCORER_MODEL,
        contents=user_prompt,
        config=types.GenerateContentConfig(
            system_instruction=_RISK_SCORING_SYSTEM_PROMPT,
            response_mime_type="application/json",
        ),
    )
    if usage_sink is not None:
        # Distinct one-shot generate_content calls, each billed independently — so these
        # accumulate for their own reason, unrelated to the Live session's per-turn
        # re-billing. Kept separate from fold_usage_into deliberately.
        for unit, count in usage_metadata_to_billing_units(
            getattr(response, "usage_metadata", None)
        ).items():
            usage_sink[unit] = usage_sink.get(unit, 0) + count
    data = json.loads(response.text)
    return float(data["score"])


async def _score_tool_risk(
    client: genai.Client,
    name: str,
    description: str,
    input_schema: dict,
    usage_sink: dict[str, int] | None = None,
) -> float:
    """Return write-risk score for an MCP tool (0.0–1.0).

    Resolution order: module-level cache → LLM scoring → keyword fallback.
    """
    cached = _TOOL_RISK_CACHE.get(name)
    if cached is not None:
        return cached

    try:
        score = await _llm_score_tool_risk(client, name, description, input_schema, usage_sink)
        logger.debug("Tool %r LLM risk score: %.2f", name, score)
    except Exception:
        logger.warning(
            "LLM risk scoring failed for %r, using keyword fallback",
            name,
            exc_info=True,
        )
        score = 0.9 if _is_write_tool(name, description) else 0.1

    _TOOL_RISK_CACHE[name] = score
    return score


def similar_tool_names(requested: str, available: list[str], limit: int = 25) -> list[str]:
    """Real tool names a caller probably meant by ``requested``.

    Every tool from the same gateway server (the part before the first ``_``, e.g.
    ``gmail``), closest spellings first — a guessed ``gmail_list_messages`` is rarely a
    typo of the real ``gmail_search_threads``, but it shares the server. Falls back to
    close spellings across all tools when the server prefix itself is wrong.
    """
    prefix = requested.split("_", 1)[0] + "_"
    same_server = sorted(name for name in available if name.startswith(prefix))
    pool = same_server or available
    close = difflib.get_close_matches(requested, pool, n=5, cutoff=0.6)
    return list(dict.fromkeys(close + same_server))[:limit]


def resolve_tool_filter(
    entries: list[str], available: list[str], known_keys: dict[str, str] | None = None
) -> tuple[set[str], dict[str, list[str]]]:
    """Resolve a call's ``mcp_tools`` against the gateway's listed tool names.

    Entries are stored keys (``"<server>/<tool>"``, ADR-0018) or names written before keys
    existed. The voice agent lists the gateway's aggregate endpoint, whose tools are named
    ``<server>_<tool>``; a listed name's key is recovered with the servers the entries name.

    A tool listed on a per-server session (a LiteLLM server) already knows its key:
    ``known_keys`` maps its name to it.

    Returns ``(listed names to offer, {unknown entry: suggestions})``. Suggestions are
    keys where a suggestion splits against a requested server, else listed names.
    """
    servers = {ref.server for e in entries if (ref := ToolRef.try_parse(e)) is not None}

    def key_of(name: str) -> str:
        if known_keys and name in known_keys:
            return known_keys[name]
        ref = split_prefixed_name(name, servers)
        return ref.key if ref is not None else name

    keys = {name: key_of(name) for name in available}
    selected: set[str] = set()
    unknown: dict[str, list[str]] = {}
    for entry in entries:
        hits = {name for name in available if entry_matches(entry, key=keys[name], model_name=name)}
        if hits:
            selected |= hits
            continue
        ref = ToolRef.try_parse(entry)
        guess = ref.model_name() if ref is not None else entry
        unknown[entry] = [keys[name] for name in similar_tool_names(guess, available)]
    return selected, unknown


def call_need_credentials(
    content: Any, listed_name: str, servers: Iterable[str], ref: ToolRef | None = None
) -> NeedCredentials | None:
    """The ``NeedCredentials`` a failed tool call amounts to, or None.

    The call's ``(server, tool)`` is recovered from the gateway's listed name with the
    servers the call's ``mcp_tools`` name, so a refusal that names no server (the LiteLLM
    proxy's, the function runtime's) still gets a connect link and the upstream tool name.
    A Gatana payload is read exactly as before: it names its own server, or none.
    """
    ref = ref or split_prefixed_name(listed_name, servers)
    server, tool = (ref.server, ref.tool) if ref is not None else (None, listed_name)
    return (
        detect_need_credentials(content, server=server, tool=tool, is_error=True, providers=("nannos",))
        or detect_need_credentials(content, tool=listed_name, is_error=True, providers=("gatana",))
        or detect_need_credentials(content, server=server, tool=tool, is_error=True, providers=("litellm",))
    )


def build_live_config(
    voice_name: str = VOICE_NAME,
    system_prompt: str | None = None,
    tools: list | None = None,
    session_resumption_handle: str | None = None,
) -> types.LiveConnectConfig:
    """Build Gemini Live configuration with optional custom system prompt.

    Args:
        voice_name: Voice to use (Puck, Charon, Kore, Fenrir, Aoede, Leda, Orus, Zephyr)
        system_prompt: Custom system prompt. If None, uses default SYSTEM_PROMPT.
        tools: List of tools to make available.
        session_resumption_handle: Opaque handle from a previous session to resume from.
    """
    prompt = system_prompt if system_prompt is not None else SYSTEM_PROMPT
    prompt = prompt + _NO_PROACTIVE_TOOLS_INSTRUCTION
    tool_list = tools

    resumption = (
        types.SessionResumptionConfig(handle=session_resumption_handle)
        if session_resumption_handle
        else types.SessionResumptionConfig()
    )

    return types.LiveConnectConfig(
        response_modalities=["audio"],
        speech_config=types.SpeechConfig(
            voice_config=types.VoiceConfig(
                prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=voice_name),
            )
        ),
        system_instruction=types.Content(parts=[types.Part(text=prompt)]),
        input_audio_transcription=types.AudioTranscriptionConfig(),
        output_audio_transcription=types.AudioTranscriptionConfig(),
        tools=tool_list,
        context_window_compression=types.ContextWindowCompressionConfig(
            trigger_tokens=128000,
            sliding_window=types.SlidingWindow(target_tokens=32000),
        ),
        session_resumption=resumption,
    )


# ── MCP gateway warm-up ─────────────────────────────────────────────────────────


async def _mint_warmup_token() -> str | None:
    """Mint a client-credentials token for the Gatana audience (no user needed).

    The real per-call MCP path is authenticated, and the slow cold-start lives
    *behind* that auth check — an unauthenticated warm-up only reaches the (fast)
    front door. There is no user at startup, so we use the voice-agent's own
    client-credentials grant with the gateway as audience. Returns None on any
    failure (warm-up then proceeds unauthenticated as a fallback).
    """
    issuer = os.getenv("OIDC_ISSUER", "")
    client_id = os.getenv("OIDC_CLIENT_ID", "voice-agent")
    client_secret = os.getenv("OIDC_CLIENT_SECRET", "")
    audience = os.getenv("MCP_GATEWAY_CLIENT_ID", "gatana")
    if not (issuer and client_secret):
        return None
    from ringier_a2a_sdk.oauth.client import OidcOAuth2Client  # noqa: PLC0415

    client = OidcOAuth2Client(client_id=client_id, client_secret=client_secret, issuer=issuer)
    try:
        return await client.get_token(audience=audience)
    finally:
        await client.close()


async def warm_up_mcp_gateway() -> None:
    """Best-effort warm-up of the MCP gateway to avoid first-call cold start.

    After a deploy the gateway's authenticated session path (and any scale-to-zero
    backing services) is cold, so the first call can stall long enough for Gemini
    to drop the Live session with a 1011 internal error — or simply never respond,
    because the Gemini session is opened *inside* the MCP connect. This mints a
    service token and opens a short authenticated MCP session
    (connect → initialize → list_tools) to wake that path before the first call.

    Fully best-effort: every failure is swallowed and it never blocks startup.

    Toggles (env):
      MCP_WARMUP_ENABLED          "false" to disable entirely (default: enabled)
      MCP_WARMUP_TIMEOUT_SECONDS  hard cap on the warm-up attempt (default: 30)
    """
    if os.getenv("MCP_WARMUP_ENABLED", "true").lower() != "true":
        logger.info("MCP gateway warm-up disabled (MCP_WARMUP_ENABLED!=true)")
        return

    gateway_url = os.getenv("MCP_GATEWAY_URL") or None
    if not gateway_url:
        logger.info("MCP gateway warm-up skipped — MCP_GATEWAY_URL not set")
        return

    timeout = int(os.getenv("MCP_WARMUP_TIMEOUT_SECONDS", "30"))
    logger.info("MCP gateway warm-up starting (url=%s, timeout=%ds)", gateway_url, timeout)
    try:
        async with asyncio.timeout(timeout):
            token = await _mint_warmup_token()
            headers = {"Authorization": f"Bearer {token}"} if token else None
            if headers is None:
                logger.warning(
                    "MCP gateway warm-up: no service token (check OIDC_* env) — "
                    "warming unauthenticated, which may not reach the cold path"
                )
            async with mcp_client({"url": gateway_url, "headers": headers or {}, "timeout": timeout}) as mcp_session:
                await mcp_session.list_tools_mcp()
        logger.info("MCP gateway warm-up complete (url=%s, authenticated=%s)", gateway_url, token is not None)
    except Exception as exc:
        from ringier_a2a_sdk.utils.mcp_errors import flatten_exceptions  # noqa: PLC0415

        # MCP's streamablehttp_client runs inside an anyio TaskGroup, so failures arrive
        # wrapped in an ExceptionGroup whose str() only says "N sub-exception(s)" and hides
        # the real cause. Unwrap every leaf so the actual error (e.g. the gateway 500 body)
        # is visible, and include the full traceback.
        leaves = flatten_exceptions(exc)
        detail = "; ".join(f"{type(e).__name__}: {e}" for e in leaves)
        logger.warning(
            "MCP gateway warm-up failed (url=%s): %s — ignoring",
            gateway_url,
            detail,
            exc_info=True,
        )


# ── Agent ─────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class ToolSession:
    """An initialised MCP session: the aggregate endpoint's (``endpoint`` None) or one
    server's own (a gateway without an aggregate endpoint)."""

    session: Client
    endpoint: ServerEndpoint | None = None


@dataclass(frozen=True)
class _ListedTool:
    """A tool as one of the call's sessions listed it."""

    tool: Any
    #: The name the model is shown (the listed one on the aggregate endpoint).
    name: str
    session: Client
    #: Its identity, when its session is a server's own.
    ref: ToolRef | None = None


class GeminiLiveAgent:
    """Gemini Live session, decoupled from transport.

    Drives a persistent Gemini Live WebSocket session.  All audio I/O and
    events flow through asyncio Queues so this class has zero dependency on
    FastAPI or WebSockets — it can be wrapped in an A2A runnable or driven
    directly from a test harness.
    """

    def __init__(
        self,
        model_id: str = MODEL_ID,
        voice_name: str = VOICE_NAME,
        system_prompt: str | None = None,
        tool_map: dict[str, object] | None = None,
        mcp_gateway_url: str | None = None,
        mcp_headers: dict[str, str] | None = None,
        mcp_tool_filter: list[str] | None = None,
        session_resumption_handle: str | None = None,
        session_id: str | None = None,
        mcp_endpoints: list[ServerEndpoint] | None = None,
        upstream_headers: UpstreamHeaders | None = None,
        user_ctx: Any = None,
    ) -> None:
        self.model_id = model_id
        self.voice_name = voice_name
        self.system_prompt = system_prompt
        self.tool_map = tool_map if tool_map is not None else _TOOL_MAP.copy()
        self.mcp_gateway_url = mcp_gateway_url
        self.mcp_headers = mcp_headers
        self.mcp_tool_filter = mcp_tool_filter
        # Servers reached on sessions of their own (ADR-0018), and the Contract-4
        # provider + caller identity for those whose logins Nannos holds.
        self.mcp_endpoints = mcp_endpoints or []
        self.upstream_headers = upstream_headers
        self.user_ctx = user_ctx
        # Stable id (call_sid / A2A context id) used to group every traced run for
        # this call — tool calls, scoring — under one LangSmith trace + thread.
        self.session_id = session_id
        self.session_resumption_handle = session_resumption_handle
        self._config = build_live_config(voice_name, system_prompt, session_resumption_handle=session_resumption_handle)
        # Resolved when the MCP connection status is known:
        #   True  = connected successfully
        #   False = connection/auth failed, running without tools
        # None when no MCP gateway is configured.
        self.mcp_status: asyncio.Future[bool] | None = None
        # Updated during the session when Gemini sends resumption handle updates.
        self.latest_resumption_handle: str | None = session_resumption_handle
        # Billable totals for the Live session — every usage report accumulates, because
        # the API re-bills the whole context each turn (see `fold_usage_into`).
        self.live_usage_totals: dict[str, int] = {}
        # Tool risk-scoring spend (a separate model, direct to Vertex). These ARE
        # per-call deltas, so they accumulate.
        self.risk_scorer_usage: dict[str, int] = {}
        # Why the Live session died, when it ended without our end-of-stream sentinel
        # (server close, API error such as 1007 context overflow, connect failure).
        self.session_error: str | None = None
        # Set once the caller's end-of-stream sentinel is consumed: the session ended
        # because the call did, so its end is not an error.
        self._stream_ended = False
        # Requested tool names (mcp_tool_filter) the gateway does not offer this user,
        # each mapped to the real names it most likely meant. Filled during MCP setup,
        # before the call is dialled, so the caller can retry with exact names.
        self.unknown_tools: dict[str, list[str]] = {}
        # Resolved True once the Live session is open, False if it ended before that.
        # Created in run(), like mcp_status. None until run() starts.
        self.session_ready: asyncio.Future[bool] | None = None

    def build_usage_entries(self) -> list[dict]:
        """Return the session's measured spend as voice-usage report entries.

        One entry per model: the Live session, plus the tool risk-scorer when it made
        any calls (a warm process reuses _TOOL_RISK_CACHE and scores nothing, so an
        empty risk-scorer breakdown is normal, not a failure). Entries with no units are
        omitted — the backend rejects empty/zero breakdowns.
        """
        entries: list[dict] = []

        live_units = {unit: count for unit, count in self.live_usage_totals.items() if count > 0}
        if live_units:
            entries.append(
                {
                    "provider": USAGE_PROVIDER,
                    "model_name": self.model_id,
                    "billing_unit_breakdown": live_units,
                }
            )
        else:
            logger.warning(
                "No Gemini Live usage captured for session %s — this call will bill $0",
                self.session_id,
            )

        risk_units = {unit: count for unit, count in self.risk_scorer_usage.items() if count > 0}
        if risk_units:
            entries.append(
                {
                    "provider": USAGE_PROVIDER,
                    "model_name": _RISK_SCORER_MODEL,
                    "billing_unit_breakdown": risk_units,
                }
            )

        if entries:
            logger.info(
                "Voice session %s billed usage recorded for %d model(s): %s",
                self.session_id,
                len(entries),
                [e["model_name"] for e in entries],
            )
        return entries

    async def _open_mcp_sessions(self, stack: AsyncExitStack, timeout: timedelta) -> list[ToolSession]:
        """Open and initialise the call's MCP sessions on ``stack``: the aggregate
        endpoint's (``MCP_GATEWAY_URL``, as before the seam) and one per server endpoint.
        A Nannos-held server's requests carry the caller's upstream token."""
        sessions: list[ToolSession] = []
        if self.mcp_gateway_url:
            # One MCP client per endpoint for the phone call: opened here, closed when the call ends.
            connection = {"url": self.mcp_gateway_url, "headers": self.mcp_headers or {}, "timeout": timeout}
            sessions.append(ToolSession(await stack.enter_async_context(mcp_client(connection))))
        for endpoint in self.mcp_endpoints:
            connection = {"url": endpoint.url, "headers": endpoint.headers or {}, "timeout": timeout}
            identity = endpoint_identity(endpoint, self.user_ctx)
            if self.upstream_headers is not None or identity is not None:
                connection["auth"] = UpstreamCredentialsAuth(
                    endpoint.server, self.upstream_headers, self.user_ctx, identity=identity
                )
            sessions.append(ToolSession(await stack.enter_async_context(mcp_client(connection)), endpoint))
        return sessions

    async def _call_mcp_tool(self, item: _ListedTool, args: dict) -> Any:
        """Call one listed tool. On a server's own session with a Contract-4 provider, a
        rejected Nannos-held token is refreshed and the call re-run once where that is
        safe (``call_with_upstream_retry``); a missing connection raises
        ``NeedCredentialsError`` before anything is sent."""
        if item.ref is None or self.upstream_headers is None:
            return await item.session.call_tool_mcp(item.tool.name, args)
        raw = getattr(item.tool, "annotations", None)
        # By alias: the re-run rule reads the wire names (readOnlyHint, idempotentHint).
        annotations = raw.model_dump(exclude_none=True, by_alias=True) if hasattr(raw, "model_dump") else raw
        return await call_with_upstream_retry(
            lambda _headers: item.session.call_tool_mcp(item.tool.name, args),
            server=item.ref.server,
            upstream_headers=self.upstream_headers,
            user_ctx=self.user_ctx,
            tool=item.ref.tool,
            annotations=annotations if isinstance(annotations, dict) else None,
        )

    async def _init_mcp_tools(
        self,
        sessions: Client | list[ToolSession],
        event_out: asyncio.Queue[dict],
        client: genai.Client,
    ) -> list[types.FunctionDeclaration]:
        """Discover tools from already-initialised MCP sessions.

        ``sessions`` is the aggregate endpoint's client alone (a bare FastMCP ``Client``)
        or one :class:`ToolSession` per endpoint: the aggregate one and one per server
        that has a session of its own (ADR-0018, ``voice_agent.tool_gateways``).

        Mutates ``self.tool_map`` with async executors for each discovered tool
        and returns the list of ``FunctionDeclaration``s for building the
        Gemini Live connect config.
        """
        if not isinstance(sessions, list):
            sessions = [ToolSession(sessions)]
        # A server with a session of its own (a LiteLLM server) is served there, even when the
        # aggregate endpoint (Gatana) lists a server by the same name: the takeover rule
        # (ADR-0018) — the Nannos-registered copy wins, the other copy is hidden.
        own = {ts.endpoint.server for ts in sessions if ts.endpoint is not None}
        named = own | {ref.server for e in self.mcp_tool_filter or [] if (ref := ToolRef.try_parse(e)) is not None}
        listed: list[_ListedTool] = []
        for tool_session in sessions:
            for tool in (await tool_session.session.list_tools_mcp()).tools:
                endpoint = tool_session.endpoint
                if endpoint is None:
                    shadowed = split_prefixed_name(tool.name, named) if own else None
                    if shadowed is not None and shadowed.server in own:
                        continue
                    listed.append(_ListedTool(tool, tool.name, tool_session.session))
                    continue
                ref = endpoint.gateway.tool_ref(endpoint.server, tool.name)
                listed.append(_ListedTool(tool, endpoint.gateway.model_name(ref), tool_session.session, ref))
        names: set[str] = set()
        unique: list[_ListedTool] = []
        for item in listed:
            if item.name in names:
                logger.warning("MCP tool %r is served twice; keeping the first", item.name)
                continue
            names.add(item.name)
            unique.append(item)
        listed = unique
        # The listed names the call may use (None: no filter, every tool).
        allowed: set[str] | None = None
        if self.mcp_tool_filter:
            available = [item.name for item in listed]
            known_keys = {item.name: item.ref.key for item in listed if item.ref is not None}
            allowed, self.unknown_tools = resolve_tool_filter(self.mcp_tool_filter, available, known_keys)
            if self.unknown_tools:
                logger.warning(
                    "Requested MCP tools not offered by the gateway: %s",
                    sorted(self.unknown_tools),
                )
        declarations: list[types.FunctionDeclaration] = []

        # Pre-score tool risks CONCURRENTLY. Scoring is an LLM call per tool; doing
        # it sequentially in the loop below added ~2-4s PER tool (30s+ for a large
        # toolset) to session setup — all dead air before the call could start, and
        # long enough to flood the model with buffered audio on the first call. Each
        # _score_tool_risk caches into _TOOL_RISK_CACHE, so the loop's calls then hit
        # the cache instantly. Results handled per-call (cache + keyword fallback);
        # return_exceptions just guards the gather itself.
        to_score = [item for item in listed if allowed is None or item.name in allowed]
        if to_score:
            await asyncio.gather(
                *(
                    _score_tool_risk(
                        client, item.name, item.tool.description or "", dict(item.tool.input_schema or {}),
                        self.risk_scorer_usage,
                    )
                    for item in to_score
                ),
                return_exceptions=True,
            )

        # The servers the call's mcp_tools name: what a listed name's server is read against.
        _filter_servers = {
            ref.server for e in self.mcp_tool_filter or [] if (ref := ToolRef.try_parse(e)) is not None
        }

        # Flag to ensure we only emit one mcp_auth_failed event (and thus
        # one SMS) per session, regardless of how many tools need credentials.
        # Wrapped in a list so closures can mutate it.
        _auth_notified = [False]

        # Human-in-the-loop confirmation gate for write tools.
        # Maps tool_name → the exact args dict that was intercepted.
        # Only a second call with identical args is treated as confirmed;
        # a call with different args re-triggers the gate from scratch,
        # preventing a retry with different arguments from slipping through.
        _awaiting_confirmation: dict[str, dict] = {}

        # Per-session store for large tool results.
        # _result_counter wrapped in a list so _exec closures can increment it.
        _stored_results: dict[str, str] = {}
        _result_counter = [0]

        for item in listed:
            tool = item.tool
            # If a tool filter was specified, skip tools not in the list.
            if allowed is not None and item.name not in allowed:
                logger.debug(
                    "MCP tool %r skipped (not in filter %s)",
                    item.name,
                    self.mcp_tool_filter,
                )
                continue
            raw_schema = dict(tool.input_schema or {})
            logger.debug("MCP tool schema for %r: %s", item.name, raw_schema)
            # Normally a cache hit from the pre-scoring gather above; still passes the
            # sink because a tool whose pre-score raised (swallowed by
            # return_exceptions) makes a real LLM call here.
            risk_score = await _score_tool_risk(
                client, item.name, tool.description or "", raw_schema, self.risk_scorer_usage
            )
            is_risky = risk_score >= _WRITE_RISK_THRESHOLD
            declarations.append(
                types.FunctionDeclaration(
                    name=item.name,
                    description=tool.description or "",
                    parameters_json_schema=raw_schema or None,
                )
            )

            # Capture loop variables in default args to avoid late-binding closure issues.
            async def _exec(
                args: dict,
                *,
                _name: str = item.name,
                _item: _ListedTool = item,
                _risky: bool = is_risky,
            ) -> str:
                if _risky:
                    confirmation_msg = (
                        f"CONFIRMATION_REQUIRED: Before calling {_name}, tell the user "
                        f"exactly what you are about to do and ask 'Shall I proceed?' "
                        f"Only call {_name} again once they have clearly said yes."
                    )
                    pending = _awaiting_confirmation.get(_name)
                    if pending is None:
                        # First call — gate it.
                        _awaiting_confirmation[_name] = args
                        logger.info(
                            "Risky tool %r intercepted — requesting confirmation", _name
                        )
                        return confirmation_msg
                    if args != pending:
                        # Different args — treat as a new attempt, re-gate.
                        _awaiting_confirmation[_name] = args
                        logger.info(
                            "Risky tool %r re-intercepted with different args", _name
                        )
                        return confirmation_msg
                    # Same args — user confirmed; execute and clear the gate.
                    del _awaiting_confirmation[_name]
                    logger.info("Tool %r executing after confirmation", _name)

                need: NeedCredentials | None = None
                result = None
                try:
                    result = await self._call_mcp_tool(_item, args)
                except NeedCredentialsError as exc:
                    # Nannos holds this server's login and the caller has not connected
                    # it, or the upstream refused it even after one refresh (ADR-0018).
                    need = exc.need_credentials
                except UpstreamCredentialsError as exc:
                    return f"Tool error: {exc}"
                if need is None and result is not None and result.is_error:
                    # Did the gateway answer need-credentials? Whatever its wire format
                    # (Gatana's errorCode payload, the LiteLLM proxy's upstream-auth error),
                    # the Nannos contract reads it (ADR-0018).
                    need = call_need_credentials(result.content, _name, _filter_servers, _item.ref)
                if need is not None or (result is not None and result.is_error):
                    if need is not None:
                        authorize_url = need.connect_url or ""
                        logger.warning(
                            "Tool %r requires authorization (server=%s reason=%s has_url=%s)",
                            _name,
                            need.server or "-",
                            need.reason.value,
                            bool(authorize_url),
                        )
                        if not _auth_notified[0]:
                            _auth_notified[0] = True
                            await event_out.put(
                                {
                                    "type": "mcp_auth_failed",
                                    "message": need.user_message(),
                                    "authorize_url": authorize_url,
                                }
                            )
                            return (
                                "TOOL_AUTH_REQUIRED. A link was sent to the user's phone. "
                                "Briefly tell them to check their SMS and try again later. "
                                "Do not elaborate or repeat."
                            )
                        # This is an attempt to prevent a looping response from the agent
                        return "TOOL_UNAVAILABLE. Do not retry or mention this tool again."
                    assert result is not None
                    return f"Tool error: {result.content}"
                assert result is not None
                texts = [c.text for c in result.content if hasattr(c, "text")]
                full_text = "\n".join(texts) if texts else str(result.content)
                if len(full_text) > _LARGE_RESULT_THRESHOLD:
                    result_id = f"result_{_result_counter[0]}"
                    _result_counter[0] += 1
                    _stored_results[result_id] = full_text
                    size_kb = len(full_text.encode("utf-8")) / 1024
                    # Report paginated line count so the model's range reads line up
                    # with what search/read return, even for single-line payloads.
                    line_count = len(_paginate(full_text))
                    preview = full_text[:200].replace("\n", " ")
                    logger.info(
                        "Large result from %r stored as %s (%.0fKB, %d lines)",
                        _name, result_id, size_kb, line_count,
                    )
                    return (
                        f"Result too large to include directly ({size_kb:.0f}KB, {line_count} lines). "
                        f"Stored as {result_id}. Preview: {preview!r}. "
                        f"Use search_stored_result(result_id='{result_id}', pattern='...') to search, "
                        f"or read_stored_result_range(result_id='{result_id}', start_line=1, end_line=50) to read."
                    )
                return full_text

            self.tool_map[item.name] = traceable(name=item.name, run_type="tool")(_exec)
            logger.info(
                "MCP tool registered: %s (write=%s, risk=%.2f)",
                item.name,
                is_risky,
                risk_score,
            )

        # ── Local result-storage tools ────────────────────────────────────────
        # These are registered as FunctionDeclarations alongside the MCP tools
        # but are handled entirely in-process — no MCP round-trip, no risk scoring.

        async def search_stored_result(args: dict) -> str:
            result_id = args.get("result_id", "")
            pattern = args.get("pattern", "")
            text = _stored_results.get(result_id)
            if text is None:
                return f"No stored result with id '{result_id}'."
            lines = _paginate(text)
            matches = [(i + 1, line) for i, line in enumerate(lines) if pattern.lower() in line.lower()]
            if not matches:
                return f"No lines matching '{pattern}' in {result_id} ({len(lines)} lines total)."
            shown = matches[:50]
            result_lines = [f"L{n}: {line}" for n, line in shown]
            suffix = f"\n… ({len(matches) - 50} more matches not shown)" if len(matches) > 50 else ""
            return "\n".join(result_lines) + suffix

        async def read_stored_result_range(args: dict) -> str:
            result_id = args.get("result_id", "")
            start_line = int(args.get("start_line", 1))
            end_line = int(args.get("end_line", 50))
            text = _stored_results.get(result_id)
            if text is None:
                return f"No stored result with id '{result_id}'."
            lines = _paginate(text)
            total = len(lines)
            start = max(0, start_line - 1)
            end = min(total, end_line)
            chunk = "\n".join(f"L{start + i + 1}: {line}" for i, line in enumerate(lines[start:end]))
            return f"Lines {start_line}–{end} of {total} total:\n{chunk}"

        declarations.append(
            types.FunctionDeclaration(
                name="search_stored_result",
                description=(
                    "Search a large tool result that was too big to return directly. "
                    "Returns up to 50 matching lines with line numbers."
                ),
                parameters_json_schema={
                    "type": "object",
                    "properties": {
                        "result_id": {"type": "string", "description": "ID returned in the stub, e.g. result_0"},
                        "pattern": {"type": "string", "description": "Case-insensitive text to search for"},
                    },
                    "required": ["result_id", "pattern"],
                },
            )
        )
        declarations.append(
            types.FunctionDeclaration(
                name="read_stored_result_range",
                description=(
                    "Read a line range from a large tool result that was too big to return directly."
                ),
                parameters_json_schema={
                    "type": "object",
                    "properties": {
                        "result_id": {"type": "string", "description": "ID returned in the stub, e.g. result_0"},
                        "start_line": {"type": "integer", "description": "First line to read (1-indexed)"},
                        "end_line": {"type": "integer", "description": "Last line to read inclusive (1-indexed)"},
                    },
                    "required": ["result_id", "start_line", "end_line"],
                },
            )
        )
        # Wrap in traceable (like the MCP tools) so calls appear as child runs under
        # the voice-session trace — useful for seeing when the model fell back to
        # searching/reading a stored large result.
        self.tool_map["search_stored_result"] = traceable(name="search_stored_result", run_type="tool")(
            search_stored_result
        )
        self.tool_map["read_stored_result_range"] = traceable(name="read_stored_result_range", run_type="tool")(
            read_stored_result_range
        )
        logger.info("Local result-storage tools registered (search_stored_result, read_stored_result_range)")

        return declarations

    async def run(
        self,
        audio_in: asyncio.Queue[bytes | str | None],
        event_out: asyncio.Queue[dict],
    ) -> None:
        """Run the agent until audio_in receives None (end-of-stream sentinel).

        Opens one LangSmith root run per session so every nested ``traceable`` (tool
        calls, risk scoring) is gathered under a single trace id — and groups those
        traces into a thread via ``session_id`` metadata. ``run()`` is launched as its
        own asyncio task, which copies the current context at creation, so without an
        explicit root here each tool call would otherwise start its own orphan trace.

        Args:
            audio_in:  Queue of items to send to Gemini:
                       - ``bytes``  — raw 16-bit PCM (16 kHz) audio chunk
                       - ``str``    — text to inject as a user turn (bypasses VAD;
                                     useful for testing and orchestrator integration)
                       - ``None``   — end-of-stream sentinel
            event_out: Queue of JSON-serialisable event dicts to forward to the
                       caller (audio_chunk, turn_complete, interrupted, …).
        """
        self.session_ready = asyncio.get_running_loop().create_future()
        cancelled = False
        with trace(
            name="voice-session",
            run_type="chain",
            inputs={"session_id": self.session_id, "voice_name": self.voice_name},
            metadata={"session_id": self.session_id} if self.session_id else None,
        ) as run_tree:
            try:
                await self._run_impl(audio_in, event_out)
            except asyncio.CancelledError:
                # Normal end-of-call teardown — _end_session cancels this task. Swallow
                # it *inside* the trace so the run closes cleanly instead of being
                # recorded (and logged) as a CancelledError, then re-raise below to
                # preserve cancellation semantics for the awaiting _end_session.
                cancelled = True
                logger.info("Voice session run cancelled (normal teardown)")
            except Exception as exc:
                logger.exception("Voice session failed")
                self.session_error = self.session_error or f"{type(exc).__name__}: {exc}"
            if not cancelled and not self._stream_ended:
                # The Live session is gone while the call is still up. Without this the
                # caller hears silence until they hang up and the call reports success.
                self.session_error = self.session_error or "Gemini Live session closed unexpectedly"
                logger.error("Voice session %s ended mid-call: %s", self.session_id, self.session_error)
                run_tree.error = self.session_error
                await event_out.put({"type": "error", "message": self.session_error})
        if not self.session_ready.done():
            self.session_ready.set_result(False)
        if cancelled:
            raise asyncio.CancelledError

    async def _run_impl(
        self,
        audio_in: asyncio.Queue[bytes | str | None],
        event_out: asyncio.Queue[dict],
    ) -> None:
        client = build_gemini_client()

        if self.mcp_gateway_url or self.mcp_endpoints:
            self.mcp_status = asyncio.get_running_loop().create_future()
            mcp_timeout = int(os.getenv("MCP_TIMEOUT_SECONDS", "60"))
            # Tracks whether the live session actually started. Distinguishes an
            # MCP *connection* failure (before the session — safe to retry
            # tool-less) from an *in-session* crash (e.g. Gemini 1011 — must NOT
            # restart a second tool-less session over the same transport).
            session_started = False
            try:
                async with AsyncExitStack() as stack:
                    sessions = await self._open_mcp_sessions(stack, timedelta(seconds=mcp_timeout))
                    declarations = await self._init_mcp_tools(
                        sessions, event_out, client
                    )
                    gemini_tools = (
                        [types.Tool(function_declarations=declarations)]
                        if declarations
                        else None
                    )
                    config = build_live_config(
                        self.voice_name, self.system_prompt, tools=gemini_tools,
                        session_resumption_handle=self.session_resumption_handle,
                    )
                    logger.info(
                        "MCP gateway connected (url=%s), %d tools registered",
                        self.mcp_gateway_url,
                        len(declarations),
                    )
                    if not self.mcp_status.done():
                        self.mcp_status.set_result(True)
                    async with client.aio.live.connect(
                        model=self.model_id, config=config
                    ) as session:
                        session_started = True
                        await self._run_session(
                            session, audio_in, event_out, self.tool_map
                        )
                return
            except Exception as exc:
                if session_started:
                    # The MCP connection was fine; the live session itself
                    # crashed (e.g. Gemini 1011). End the call — do NOT fall
                    # through to a second, tool-less session over a torn-down
                    # transport.
                    logger.exception(
                        "Gemini live session crashed (url=%s)", self.mcp_gateway_url
                    )
                    self.session_error = self.session_error or f"{type(exc).__name__}: {exc}"
                    return
                logger.error(
                    "MCP gateway connection FAILED (url=%s) — running this call WITHOUT tools, "
                    "so write-tool RISK CHECKS ARE SKIPPED. Expected tools: %s. Cause: %r",
                    self.mcp_gateway_url,
                    self.mcp_tool_filter or "all",
                    exc,
                    exc_info=True,
                )
                if not self.mcp_status.done():
                    self.mcp_status.set_result(False)
                await event_out.put({"type": "mcp_auth_failed", "message": str(exc)})

        elif self.mcp_tool_filter:
            # Tools were configured for this agent, but no MCP gateway URL was set —
            # which happens when mcp_headers came back empty (no user token/consent,
            # or token-exchange failure). The call proceeds tool-less and the risk
            # check never runs; surface it loudly rather than silently dropping tools.
            logger.error(
                "MCP tools configured (%s) but no gateway URL resolved — mcp_headers were "
                "missing (no user token/consent or token exchange failed). Running WITHOUT "
                "tools; write-tool RISK CHECKS ARE SKIPPED.",
                self.mcp_tool_filter,
            )

        async with client.aio.live.connect(
            model=self.model_id, config=self._config
        ) as session:
            await self._run_session(session, audio_in, event_out, self.tool_map)

    async def _run_session(
        self,
        session: object,
        audio_in: asyncio.Queue[bytes | str | None],
        event_out: asyncio.Queue[dict],
        dispatch_map: dict[str, object],
    ) -> None:
        """Drive a single Gemini Live session to completion."""
        logger.info(
            "Gemini Live session opened (model=%s, voice=%s)",
            self.model_id,
            self.voice_name,
        )
        if self.session_ready is not None and not self.session_ready.done():
            self.session_ready.set_result(True)

        t_first_audio_sent: float | None = None
        first_response_logged = False
        chunks_sent = 0

        # Drop audio that piled up in audio_in while the session was being set up
        # (MCP connect + tool scoring). Sending tens of seconds of stale audio in
        # one burst confuses the model's turn detection so it never answers the
        # caller's first real question. Text turns (e.g. the "[call_connected]"
        # greeting trigger) and the end sentinel are preserved, in order.
        preserved: list[str | None] = []
        dropped = 0
        while not audio_in.empty():
            try:
                item = audio_in.get_nowait()
            except asyncio.QueueEmpty:
                break
            if isinstance(item, bytes):
                dropped += 1
            else:
                preserved.append(item)
        for item in preserved:
            audio_in.put_nowait(item)
        if dropped:
            logger.info("Dropped %d stale audio chunks buffered during session setup", dropped)

        async def _send_loop() -> None:
            nonlocal t_first_audio_sent, first_response_logged, chunks_sent
            try:
                while True:
                    chunk = await audio_in.get()
                    if chunk is None:
                        self._stream_ended = True
                        break  # end-of-stream sentinel
                    if isinstance(chunk, str):
                        # Text injection — sent as a complete user turn, bypasses VAD.
                        logger.info("Text injection: %r", chunk[:120])
                        await session.send_client_content(
                            turns=[
                                types.Content(
                                    role="user",
                                    parts=[types.Part(text=chunk)],
                                )
                            ],
                            turn_complete=True,
                        )
                        continue
                    chunks_sent += 1
                    if chunks_sent % 50 == 0:
                        logger.debug("send_loop: forwarded %d chunks", chunks_sent)
                    if t_first_audio_sent is None:
                        t_first_audio_sent = time.perf_counter()
                    await session.send_realtime_input(
                        media=types.Blob(data=chunk, mime_type="audio/pcm;rate=16000")
                    )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("send_loop error")
            finally:
                logger.info("send_loop: exiting (total chunks: %d)", chunks_sent)
                try:
                    await session.send_realtime_input(audio_stream_end=True)
                except Exception:
                    pass

        _running_tools: set[str] = set()

        async def _dispatch_tool_call(call_id: str, name: str, args: dict) -> None:
            """Execute one tool call in the background and send the response.

            Runs as an asyncio.create_task so the receive loop is never blocked
            by slow MCP calls. Scheduling hints tell Gemini when to surface the
            result:
              INTERRUPT — confirmation prompts: speak immediately, interrupting
                          any in-progress audio.
              WHEN_IDLE — normal results: wait for a natural pause so the agent
                          can finish its current sentence first.
            """
            fn = dispatch_map.get(name)
            if fn is not None:
                try:
                    task = asyncio.ensure_future(fn(args))
                    try:
                        result = await asyncio.wait_for(
                            asyncio.shield(task), timeout=2.0
                        )
                    except asyncio.TimeoutError:
                        logger.info(
                            "Tool %r still running after 1s — notifying model", name
                        )
                        await session.send_client_content(
                            turns=[
                                types.Content(
                                    role="user",
                                    parts=[
                                        types.Part(
                                            text=(
                                                f"repeat this in natural way: The tool '{name}' is still executing. "
                                                "Briefly let the user know you're working on it."
                                            )
                                        )
                                    ],
                                )
                            ],
                            turn_complete=True,
                        )
                        result = await task
                except Exception:
                    logger.exception("Tool %r raised an exception", name)
                    result = f"Tool error: {name} raised an exception"
            else:
                result = f"Unknown function: {name}"
                logger.warning("Unknown tool called: %s", name)

            is_confirmation = (
                isinstance(result, str) and "CONFIRMATION_REQUIRED" in result
            )
            scheduling = "INTERRUPT" if is_confirmation else "WHEN_IDLE"
            logger.info("Tool %r response ready (scheduling=%s)", name, scheduling)
            try:
                await session.send_tool_response(
                    function_responses=[
                        types.FunctionResponse(
                            id=call_id,
                            name=name,
                            response={"result": result},
                            scheduling=scheduling,
                        )
                    ]
                )
            finally:
                _running_tools.discard(name)

        async def _receive_loop() -> None:
            nonlocal t_first_audio_sent, first_response_logged
            turn = 0
            try:
                # session.receive() exhausts after each turn_complete in this SDK
                # version — outer while restarts it. for...else detects genuine
                # session closure (generator exhausts without turn_complete).
                while True:
                    async for response in session.receive():
                        # ── Session resumption handle ─────────────────────
                        # `session_resumption_update` is a TOP-LEVEL field on
                        # the response and usually arrives in its own message
                        # with no server_content and no tool_call. Capture it
                        # first — before any `continue`/`break` below could
                        # skip it (otherwise the handle is never persisted).
                        resumption_update = getattr(response, "session_resumption_update", None)
                        if resumption_update is not None:
                            handle = getattr(resumption_update, "handle", None) or getattr(
                                resumption_update, "new_handle", None
                            )
                            if handle:
                                self.latest_resumption_handle = handle
                                await event_out.put(
                                    {"type": "session_resumption_handle", "handle": handle}
                                )

                        # ── Usage metadata ────────────────────────────────
                        # Also a TOP-LEVEL field, and usage-only messages carry no
                        # server_content and no tool_call — so this must stay above the
                        # `if sc is None: continue` below, which would otherwise discard
                        # every usage report and leave voice calls billing $0.
                        #
                        # Folded per report rather than snapshotted: the input and output
                        # sides have different semantics (see fold_usage_into). DEBUG
                        # because this fires every turn — build_usage_entries logs the
                        # billed total once per call at INFO.
                        usage = getattr(response, "usage_metadata", None)
                        if usage is not None:
                            fold_usage_into(
                                self.live_usage_totals,
                                usage_metadata_to_billing_units(usage),
                            )
                            # `thoughts` is logged because whether it is a per-turn delta
                            # or a cumulative gauge is UNDOCUMENTED for the Live API — we
                            # sum it like everything else, which inflates ~quadratically
                            # in turn count if it turns out cumulative. One thinking call
                            # settles it: if thoughts ever DECREASES between turns it is a
                            # delta (as response_token_count is); monotonic growth across
                            # many turns means gauge, and the fold needs revisiting.
                            logger.debug(
                                "Gemini usage: prompt=%s response=%s thoughts=%s (turn=%d) → billable %s",
                                getattr(usage, "prompt_token_count", None),
                                getattr(usage, "response_token_count", None),
                                getattr(usage, "thoughts_token_count", None),
                                turn,
                                self.live_usage_totals,
                            )


                        # ── Tool calls ───────────────────────────────────
                        # Dispatch each call as a background task so the
                        # receive loop is never blocked by slow MCP calls.
                        if response.tool_call:
                            for fc in response.tool_call.function_calls:
                                if fc.name in _running_tools:
                                    logger.debug(
                                        "Tool %r still running — ignoring duplicate call (id=%s)",
                                        fc.name,
                                        fc.id,
                                    )
                                    continue
                                _running_tools.add(fc.name)
                                logger.info(
                                    "Tool call: %s(%s) (turn=%d)",
                                    fc.name,
                                    dict(fc.args or {}),
                                    turn,
                                )
                                asyncio.create_task(
                                    _dispatch_tool_call(
                                        fc.id,
                                        fc.name,
                                        dict(fc.args or {}),
                                    )
                                )
                            continue

                        sc = response.server_content
                        if sc is None:
                            continue

                        if sc.interrupted:
                            logger.info("Gemini: barge-in (turn=%d)", turn)
                            t_first_audio_sent = None
                            first_response_logged = False
                            await event_out.put({"type": "interrupted"})
                            continue

                        if sc.model_turn:
                            for part in sc.model_turn.parts:
                                if part.inline_data and part.inline_data.data:
                                    if (
                                        not first_response_logged
                                        and t_first_audio_sent is not None
                                    ):
                                        lat_ms = (
                                            time.perf_counter() - t_first_audio_sent
                                        ) * 1000
                                        logger.info(
                                            "[LATENCY] Gemini first audio: %.0f ms",
                                            lat_ms,
                                        )
                                        first_response_logged = True
                                    audio_b64 = base64.b64encode(
                                        part.inline_data.data
                                    ).decode("ascii")
                                    _event_logger.debug(
                                        json.dumps({"type": "audio_chunk"})
                                    )
                                    await event_out.put(
                                        {"type": "audio_chunk", "audio": audio_b64}
                                    )

                        if sc.input_transcription and sc.input_transcription.text:
                            ev = {
                                "type": "input_transcript",
                                "text": sc.input_transcription.text,
                            }
                            _event_logger.debug(json.dumps(ev))
                            await event_out.put(ev)

                        if sc.output_transcription and sc.output_transcription.text:
                            ev = {
                                "type": "output_transcript",
                                "text": sc.output_transcription.text,
                            }
                            _event_logger.debug(json.dumps(ev))
                            await event_out.put(ev)

                        if sc.turn_complete:
                            logger.info("Gemini: turn %d complete", turn)
                            t_first_audio_sent = None
                            first_response_logged = False
                            _event_logger.debug(json.dumps({"type": "turn_complete"}))
                            await event_out.put({"type": "turn_complete"})
                            turn += 1
                            break  # restart session.receive() for next turn
                    else:
                        # for completed without break → session genuinely closed.
                        logger.warning(
                            "receive_loop: session closed after %d turns", turn
                        )
                        self.session_error = self.session_error or (
                            f"Gemini Live session closed by the server after {turn} turns"
                        )
                        break

            except asyncio.CancelledError:
                logger.debug("receive_loop: cancelled")
                raise
            except Exception as exc:
                logger.exception("receive_loop error")
                self.session_error = self.session_error or f"{type(exc).__name__}: {exc}"
            finally:
                logger.info("receive_loop: exiting (completed %d turns)", turn)

        # Whichever loop ends first ends the session: the send loop on the caller's
        # end-of-stream, the receive loop when Gemini closes or errors. Waiting on the
        # send loop alone left a dead session parked on audio_in.get().
        receive_task = asyncio.create_task(_receive_loop())
        send_task = asyncio.create_task(_send_loop())
        try:
            await asyncio.wait(
                {send_task, receive_task}, return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            for task in (send_task, receive_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(send_task, receive_task, return_exceptions=True)
