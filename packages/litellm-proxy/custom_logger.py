"""Proxy-side usage/cost capture for the Nannos Model Gateway.

On every successful LLM call the proxy sees the *native* provider usage — base /
cache_creation / cache_read / reasoning tokens and the real provider+model — before
OpenAI-format normalization. We map that to Nannos billing units (the same keys the
in-app CostTrackingCallback used, so existing Rate Cards match) and POST it to
console-backend's existing ingestion endpoint, carrying the attribution the app
forwarded as `spend_logs_metadata`.

Validated end-to-end against Bedrock: cache/cost fidelity and attribution round-trip.

Phase status:
  - Extraction + billing-unit mapping + per-event POST: implemented.
  - Service-to-service auth token (OIDC client-credentials via the shared
    OidcOAuth2Client, ``get_token(audience=...)``): TODO(phase-2) — currently uses
    CONSOLE_BACKEND_TOKEN if set.
"""

import asyncio
import json
import logging
import os
import sys

import httpx
from litellm.integrations.custom_logger import CustomLogger

logger = logging.getLogger("nannos.litellm.custom_logger")

# The SDK modules below are copied next to this file by the Dockerfile and imported by name.
# LiteLLM loads this file by path, which does not put its directory on sys.path, so the image
# sets PYTHONPATH=/etc/litellm — but a Kubernetes mutating webhook can replace the pod's
# PYTHONPATH (OpenTelemetry's Python auto-instrumentation sets it to its own directories), and
# the import then fails and the proxy does not start. Putting this file's own directory on the
# path makes the import independent of the environment.
_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

# The request shapes the harness sends and the capability flags the registration probe
# records on a deployment (nannos#318). One file, copied out of ringier-a2a-sdk by the
# Dockerfile (like the span filter), so the probe that writes the flags and the hook that
# reads them cannot drift. Unlike the span filter this is load-bearing — without it a
# recorded limitation could not be honoured — so a missing module fails the proxy at startup.
from nannos_model_capabilities import (  # noqa: E402
    THINKING_REPLAY,
    apply_thinking_off,
    capabilities_of,
    downgrade_forced_tool_choice,
    is_probe_request,
)

CONSOLE_BACKEND_URL = os.environ.get("CONSOLE_BACKEND_URL", "").rstrip("/")
# Shared service secret: the gateway-only ingestion route on
# console-backend accepts this bearer and trusts each record's user_sub.
GATEWAY_INGEST_TOKEN = os.environ.get("GATEWAY_INGEST_TOKEN", "")
_INGEST_PATH = "/api/v1/usage/gateway-batch-log"
_HTTP_TIMEOUT = 5.0
# Batching: records are enqueued (non-blocking) on the LLM hot path and flushed by a
# background worker over a single shared connection pool. Coalescing is natural — records
# that arrive while a batch is in flight ship together on the next flush.
_FLUSH_MAX_BATCH = 100  # ship at most this many records per POST
_MAX_BUFFER = 10_000  # hard cap so a console-backend outage can't grow memory unbounded
# Transient flush failures (5xx / timeout / connection) are retried with exponential
# backoff; a 4xx (bad token, malformed payload) is never retried — it won't fix itself and
# would wedge the single-worker queue behind a poison batch. Records that still can't be
# delivered are dead-lettered to the error log (the only billing sink is console-backend, so
# a local store would have to reach it too — logs are the backend-independent fallback).
_FLUSH_MAX_RETRIES = 3  # retry attempts after the first, for retryable failures
_FLUSH_BACKOFF_BASE = 0.5  # seconds, doubled per attempt: 0.5, 1.0, 2.0

# One process-wide client (a connection pool to console-backend) reused across all events,
# instead of building+tearing down a pool per LLM call. Bound to the proxy's event loop on
# first use.
_client: httpx.AsyncClient | None = None


def _get_client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=_HTTP_TIMEOUT)
    return _client


# --- Bedrock structured-output schema compatibility -------------------------------------
# Bedrock's Converse structured-output validator (outputConfig.format.schema) requires EVERY
# object node to carry an explicit `additionalProperties: false`. It rejects both the absent
# default and an object-valued `additionalProperties` with:
#   "output_config.format.schema: For 'object' type, 'additionalProperties: object' is not
#    supported. Please set 'additionalProperties' to false"
#
# The app's strict tool path (convert_to_openai_tool(strict=True)) already emits
# additionalProperties:false, so those calls succeed. But the native ProviderStrategy /
# AutoStrategy path (LangChain `with_structured_output` / `AutoStrategy(schema=...)`) sends a
# NON-strict `response_format` json_schema with no `additionalProperties` at all — which Bedrock
# 400s on. We normalize it here, at the provider boundary, so every structured-output path is
# fixed uniformly regardless of how the caller built the schema.
#
# Applied to ALL providers (not just Bedrock): the model alias hasn't been routed to a deployment
# at pre-call time, and the change is safe everywhere — OpenAI strict mode REQUIRES
# additionalProperties:false, OpenAI non-strict accepts it, and Gemini's responseSchema subset
# ignores/strips it. Every structured-output schema in this product is a closed Pydantic model
# (no open `dict[str, X]` maps), so forcing closed objects loses no expressible validation —
# and Bedrock/OpenAI-strict can't express open maps anyway.
_SCHEMA_CHILD_LISTS = ("anyOf", "allOf", "oneOf", "prefixItems")
_SCHEMA_CHILD_TABLES = ("$defs", "definitions")


def _force_additional_properties_false(node, _depth: int = 0) -> None:
    """Recursively set ``additionalProperties: false`` on every object node, in place.

    An "object node" is any schema dict declaring ``type: object`` or carrying
    ``properties``. A pre-existing boolean ``additionalProperties`` is preserved (the caller
    may have deliberately set ``true``); only a missing or object/non-bool value is forced to
    ``false`` — that is exactly the shape Bedrock rejects. ``_depth`` guards against
    pathologically deep / cyclic schemas.
    """
    if not isinstance(node, dict) or _depth > 64:
        return

    properties = node.get("properties")
    is_object = node.get("type") == "object" or isinstance(properties, dict)
    if is_object and not isinstance(node.get("additionalProperties"), bool):
        node["additionalProperties"] = False

    if isinstance(properties, dict):
        for sub in properties.values():
            _force_additional_properties_false(sub, _depth + 1)

    items = node.get("items")
    if isinstance(items, dict):
        _force_additional_properties_false(items, _depth + 1)
    elif isinstance(items, list):  # draft tuple-form items
        for sub in items:
            _force_additional_properties_false(sub, _depth + 1)

    for key in _SCHEMA_CHILD_LISTS:
        seq = node.get(key)
        if isinstance(seq, list):
            for sub in seq:
                _force_additional_properties_false(sub, _depth + 1)

    for key in _SCHEMA_CHILD_TABLES:
        table = node.get(key)
        if isinstance(table, dict):
            for sub in table.values():
                _force_additional_properties_false(sub, _depth + 1)


def _sanitize_response_format(data: dict) -> None:
    """Make a request's ``response_format`` json_schema Bedrock-safe, in place.

    No-op unless ``data`` carries a ``response_format`` of type ``json_schema`` with a dict
    schema. Tolerant of both shapes LiteLLM accepts: the schema under
    ``response_format.json_schema.schema`` (OpenAI) or directly under ``response_format.schema``.
    """
    response_format = data.get("response_format")
    if (
        not isinstance(response_format, dict)
        or response_format.get("type") != "json_schema"
    ):
        return
    json_schema = response_format.get("json_schema")
    schema = (
        json_schema.get("schema")
        if isinstance(json_schema, dict)
        else response_format.get("schema")
    )
    if isinstance(schema, dict):
        _force_additional_properties_false(schema)


# --- cache_control normalization at the resolved deployment (ADR-0014) ------------------
# The app attaches Anthropic-style `cache_control: {"type": "ephemeral"}` markers to every
# model's messages (ADR-0001: one ChatOpenAI client for all providers). On gemini-format
# models LiteLLM turns those markers into EXPLICIT Vertex context caching: it creates a
# `cachedContents` object before generateContent, so even a conversation's first call reports
# its whole prefix as cache-read. The cachedContents.create call bills full-price input tokens
# plus per-token-hour storage (default TTL ~1h) and emits no success event — that cost is
# invisible to this logger, so gemini conversations get under-billed. Gemini 2.5+ implicit
# caching already gives the read discount for free, and LiteLLM documents no way to disable
# the explicit path (docs/providers/gemini), so we strip the markers at the provider boundary.
# Implicit caching is best-effort, not guaranteed: measured ~50-60% hit rate across turns of a
# growing conversation prefix (2026-08-06) — partial cache-read coverage is expected, and at
# ~$1/M-tok/hour cachedContents storage the guaranteed explicit hits still cost more than they
# save for short conversations. Explicit caches are also immutable (no incremental write): any
# turn that changes the marked block re-writes the ENTIRE prefix at full price into a new cache
# object — unlike Anthropic, where a moved breakpoint writes only the delta. Trade-off details:
# README "Gemini cache_control stripping".
#
# This is an ALLOWLIST: markers are kept only for deployments that speak Anthropic's
# cache_control idiom, and stripped for everything else (ADR-0014). It used to be a denylist
# naming vertex_ai/gemini, which fails open — any provider not on the list received Anthropic
# markers, so a deployment on an OpenAI-format provider was already being sent a field it does
# not define, and a *fallback* onto one would tear the safety net at the moment it was needed.
# An allowlist fails the other way: an unlisted provider loses prompt caching (a measurable cost
# regression) rather than risking a rejected request.
#
# Keyed on (provider, model markers), not provider alone: Bedrock and Vertex each serve both
# Anthropic and non-Anthropic models, and only the Anthropic ones honour the markers. Bedrock
# geographic inference profiles prefix the id (`eu.anthropic.claude-…`), so markers are matched
# as substrings rather than prefixes. Runs in the post-routing deployment hook — provider
# identity doesn't exist pre-routing — and copies-on-write so a retry/fallback of the same
# request to another provider still sees the original markers.
_CACHE_CONTROL_KEEP_RULES: dict[str, tuple[str, ...]] = {
    # provider -> model-name markers to KEEP (empty tuple = every model of that provider)
    "anthropic": (),  # the direct Anthropic API serves only Anthropic models
    "bedrock": ("anthropic.", "claude"),
    "bedrock_converse": ("anthropic.", "claude"),
    "vertex_ai": ("claude",),  # Vertex also serves Gemini and Llama, which do not
}


# Model-name markers that say "this is an Anthropic model" regardless of provider. Used only to
# notice the ambiguous case below, never to decide policy.
_ANTHROPIC_MODEL_MARKERS = ("anthropic.", "claude")


def _speaks_anthropic_idiom(provider: str | None, model: str) -> bool:
    """Whether the resolved deployment understands Anthropic's message extensions."""
    return not _should_strip_cache_control(provider, model)


def _should_strip_cache_control(provider: str | None, model: str) -> bool:
    """True unless the resolved deployment speaks Anthropic's ``cache_control`` idiom.

    Unknown or undeterminable providers strip: losing a cache discount is recoverable and shows
    up in billing, while forwarding markers a provider rejects fails the call. That is a real
    trade though — an Anthropic model whose provider can't be derived (a bare model id with no
    prefix and no ``custom_llm_provider``, as a hand-written DB registration can produce) loses
    prompt caching at a 5-10x input-cost multiple with nothing else to signal it — so that exact
    case is logged rather than left silent.
    """
    keep_markers = _CACHE_CONTROL_KEEP_RULES.get(provider or "")
    if keep_markers is None:
        if any(marker in model for marker in _ANTHROPIC_MODEL_MARKERS):
            logger.warning(
                "[cache-control] stripping markers for '%s': provider could not be resolved "
                "(provider=%r) but the model looks Anthropic. Prompt caching is lost for this "
                "deployment — register it with an explicit provider prefix.",
                model,
                provider,
            )
        return True
    return bool(keep_markers) and not any(marker in model for marker in keep_markers)


def _apply_thinking_off(kwargs: dict) -> bool:
    """Make a `reasoning_effort: "none"` request take the shape the serving deployment's probe
    record says it accepts (nannos#318, #330); True when ``kwargs`` changed.

    Clients ask for thinking off with the effort alone; only here is the deployment known, so
    only here can its switch be added — an explicit `thinking` value, the measured floor where
    nothing turns thinking off, or neither. The decision is the record's alone
    (``apply_thinking_off``); nothing is guessed from the model's name. An unprobed deployment
    gets the effort alone: it has to be tested before the gateway knows more.

    Probe traffic (``is_probe_request``) is exempt — it sends each switch itself to learn
    which one the deployment takes, and rewriting it would make the probe measure this hook.
    """
    return apply_thinking_off(kwargs, capabilities_of(kwargs.get("model_info")))


def _apply_forced_tool_choice(kwargs: dict) -> bool:
    """Downgrade a forced `tool_choice` to `auto` on a deployment whose probe recorded that it
    rejects forcing (nannos#318); True when ``kwargs`` changed.

    LiteLLM does the same downgrade from its own model map (`supports_forced_tool_use`), but
    only for models the map lists — and the bundled map lags releases while the remote map
    fetch at startup is best-effort. The probe's record is the authority here: it was made
    against this deployment, and it is read on the attempt that actually serves the request.
    Unprobed deployments are left to LiteLLM.
    """
    return downgrade_forced_tool_choice(kwargs, capabilities_of(kwargs.get("model_info")))


def _rejects_thinking_replay(kwargs: dict) -> bool:
    """The probe saw this deployment refuse its own signed thinking block replayed with a
    tool result (nannos#318): the blocks are stripped per attempt, like on a non-Anthropic
    fallback, and the turn goes on without extended thinking rather than not at all. Stripping
    is enough because LiteLLM (with ``modify_params: true``, set in litellm-settings.yaml)
    drops the ``thinking`` parameter itself when no assistant turn carries blocks."""
    return capabilities_of(kwargs.get("model_info")).get(THINKING_REPLAY) is False


def _strip_cache_control_entries(items: list) -> list | None:
    """Return a copy of ``items`` (messages or tools) with every ``cache_control`` removed,
    or None if no marker was found.

    Markers appear at the entry level (messages and tool definitions) and on structured
    content parts (``content: [{"type": "text", ..., "cache_control": ...}]``). Copy-on-write:
    untouched entries are reused and the input is never mutated — the router hands each
    deployment attempt a shallow copy of the request, so mutating shared message dicts would
    leak the strip into a fallback attempt on a provider that wants its markers.
    """
    changed = False
    out = []
    for item in items:
        if not isinstance(item, dict):
            out.append(item)
            continue
        new_item = item
        if "cache_control" in item:
            new_item = {k: v for k, v in item.items() if k != "cache_control"}
        content = new_item.get("content")
        if isinstance(content, list) and any(
            isinstance(part, dict) and "cache_control" in part for part in content
        ):
            if new_item is item:
                new_item = dict(item)
            new_item["content"] = [
                {k: v for k, v in part.items() if k != "cache_control"}
                if isinstance(part, dict) and "cache_control" in part
                else part
                for part in content
            ]
        if new_item is not item:
            changed = True
        out.append(new_item)
    return out if changed else None


def _strip_thinking_blocks(messages: list) -> list | None:
    """Return a copy of ``messages`` with top-level ``thinking_blocks`` removed, or None if none.

    The app re-attaches each assistant turn's signed ``thinking_blocks`` as a TOP-LEVEL message
    field, keyed on the *requested alias*' provider (agent_common model_factory). Under failover
    the alias no longer names the serving provider, so an Anthropic-shaped request can reach a
    non-Anthropic deployment carrying a field it does not define — failing the very request the
    failover chain existed to save. Same copy-on-write discipline as the cache_control strip: the
    router hands each attempt a shallow copy, so the Anthropic attempt must keep its blocks.
    """
    changed = False
    out = []
    for message in messages:
        if isinstance(message, dict) and "thinking_blocks" in message:
            out.append({k: v for k, v in message.items() if k != "thinking_blocks"})
            changed = True
        else:
            out.append(message)
    return out if changed else None


def _as_dict(obj) -> dict:
    if obj is None:
        return {}
    for attr in ("model_dump", "dict"):
        fn = getattr(obj, attr, None)
        if callable(fn):
            try:
                return fn()
            except Exception:
                pass
    if isinstance(obj, dict):
        return obj
    return (
        {k: v for k, v in vars(obj).items() if not k.startswith("_")}
        if hasattr(obj, "__dict__")
        else {}
    )


def _billing_unit_breakdown(usage: dict) -> dict[str, int]:
    """Map usage → Nannos billing units (same keys as the in-app callback).

    Mirrors LiteLLM's own cost_calculator (`generic_cost_per_token` in
    litellm/litellm_core_utils/llm_cost_calc/utils.py): partition input into three priced
    buckets — full-price base, cache-read (discounted), cache-creation (premium) — that sum
    to the billed input. reasoning is included in completion_tokens.

    The token counts arrive in two shapes and we must handle both without double-counting:
      - LiteLLM-normalized (e.g. Anthropic via calculate_usage, Vertex, OpenAI): prompt_tokens
        is cache-INCLUSIVE (= base + cache_creation + cache_read), and cache_read/cache_creation
        are reported under prompt_tokens_details (often mirrored top-level too).
      - Native additive (Bedrock-style): cache_read_input_tokens / cache_creation_input_tokens
        are top-level only and NOT part of prompt_tokens, so prompt_tokens is already the base.

    Discriminator: the inclusive portions are exactly the ones reported under
    prompt_tokens_details; top-level-only cache tokens are additive and must NOT be subtracted.
    """
    prompt_details = usage.get("prompt_tokens_details") or {}
    completion_details = usage.get("completion_tokens_details") or {}

    total_input = usage.get("prompt_tokens") or usage.get("input_tokens") or 0
    total_output = usage.get("completion_tokens") or usage.get("output_tokens") or 0
    # Some providers (embeddings especially) report only `total_tokens` — no prompt/input split.
    # With neither an input field nor any output, the total IS the input, so bill it as real
    # tokens rather than falling through to the char estimate (or $0). Guarded on output being
    # absent so a chat call's total (= input + output) is never miscounted as input.
    if not total_input and not total_output:
        total_input = usage.get("total_tokens") or 0

    # cache_read / cache_creation for BILLING: prefer the top-level provider field, fall back
    # to the prompt_tokens_details mirror (LiteLLM-normalized sets both to the same value).
    inclusive_cache_read = prompt_details.get("cached_tokens") or 0
    inclusive_cache_creation = prompt_details.get("cache_creation_tokens") or 0
    cache_read = usage.get("cache_read_input_tokens") or inclusive_cache_read or 0
    cache_creation = (
        usage.get("cache_creation_input_tokens") or inclusive_cache_creation or 0
    )
    reasoning = completion_details.get("reasoning_tokens") or 0

    # Base (full-price) input: the prompt minus the inclusive (details-reported) cache portions.
    # Additive top-level-only cache tokens were never part of total_input, so they are not
    # subtracted. prompt_tokens_details.text_tokens is deliberately NOT used as the base: it is a
    # modality count, not the non-cache base. Vertex reports the whole prompt's text there,
    # cached part included, and leaves image/audio/video tokens out of it, so trusting it bills
    # an implicit cache hit twice and drops media input. Where text_tokens is the base (Anthropic
    # text, uncached text-only Gemini) it equals this difference anyway.
    base_input = total_input - inclusive_cache_read - inclusive_cache_creation
    if base_input < 0:  # defensive: never under-bill on an unexpected shape
        base_input = total_input

    breakdown: dict[str, int] = {}
    if base_input > 0:
        breakdown["base_input_tokens"] = base_input
    if cache_creation > 0:
        breakdown["cache_creation_input_tokens"] = cache_creation
    if cache_read > 0:
        breakdown["cache_read_input_tokens"] = cache_read

    base_output = total_output - (reasoning if reasoning else 0)
    if base_output > 0:
        breakdown["base_output_tokens"] = base_output
    if reasoning > 0:
        breakdown["reasoning_output_tokens"] = reasoning

    # Server-side web search (e.g. Gemini grounding): a token-only breakdown misses the per-query
    # search fee LiteLLM prices via model_info.search_context_cost_per_query. The provider reports
    # prompt_tokens_details.web_search_requests when a call grounded; LiteLLM bills ONE grounding
    # request per call regardless of how many underlying searches it ran, so we emit a single
    # `web_search` unit (priced on the rate card) — NOT the web_search_requests count, which would
    # over-bill. Verified against x-litellm-response-cost (1 × $0.014/query) on 2026-06-25.
    if prompt_details.get("web_search_requests"):
        breakdown["web_search"] = 1

    return {k: v for k, v in breakdown.items() if v > 0}


def _estimate_text_token_units(kwargs: dict) -> int:
    """Fallback ~4-chars/token estimate of an embedding request's text input length.

    Some embedding providers (notably Vertex/Gemini) report 0 tokens in usage, which would
    otherwise bill the call $0. When that happens we re-apply the pre-gateway in-app
    heuristic (~len(text) / 4) so text embeddings still carry a cost. Any non-empty text
    rounds UP to at least 1 token (ceil division), so a 1-3 char input isn't floored to 0 and
    billed $0. Image/data-URI parts are excluded — they're billed separately via
    `input_images`. Pre-tokenized input (lists of integer token ids) is counted directly —
    one id is one token — so it isn't billed $0.
    """
    raw = kwargs.get("input")
    if raw is None:
        return 0
    items = raw if isinstance(raw, list) else [raw]
    chars = 0
    token_ids = 0
    for item in items:
        parts = item if isinstance(item, list) else [item]
        for part in parts:
            if isinstance(part, bool):
                continue  # bool is an int subclass; never a token id
            if isinstance(part, str) and not part.startswith(("data:", "gs://")):
                chars += len(part)
            elif isinstance(part, int):
                token_ids += 1
    # Ceil division: any non-empty text bills at least 1 token (a 1-3 char input must not
    # floor to 0 and get billed $0).
    return -(-chars // 4) + token_ids


def _count_image_inputs(kwargs: dict) -> int:
    """Count image inputs in an embedding request.

    Multimodal (text+image) embeddings report 0 tokens on Vertex, so token-based
    billing misses them — we bill each binary part explicitly via the `input_images` unit.
    Binary parts arrive as data-URI / gs:// strings (possibly nested in fused-input lists)
    or as dicts.

    The accepted prefixes mirror the exclusion in _estimate_text_token_units exactly: any
    ``data:``/``gs://`` part the text estimator drops as non-text is billed here instead, so a
    non-image data URI (e.g. ``data:application/pdf``, ``data:text/...``) is never counted by
    neither and billed $0.
    """
    raw = kwargs.get("input")
    if raw is None:
        return 0
    items = raw if isinstance(raw, list) else [raw]
    count = 0
    for item in items:
        parts = item if isinstance(item, list) else [item]
        for part in parts:
            if isinstance(part, str) and part.startswith(("data:", "gs://")):
                count += 1
            elif isinstance(part, dict) and (
                "image" in part or part.get("type") == "image"
            ):
                count += 1
    return count


def _build_record(kwargs: dict, response_obj) -> dict | None:
    litellm_params = kwargs.get("litellm_params") or {}
    metadata = litellm_params.get("metadata") or {}
    attribution = metadata.get("spend_logs_metadata") or {}

    user_sub = attribution.get("user_sub")
    if not user_sub:
        # No attribution → can't bill it to anyone; skip (matches in-app callback).
        logger.info("[cost] no user_sub in spend_logs_metadata; skipping")
        return None

    # Rate cards key on the public alias (the model_group the caller requested), not the
    # resolved deployment id that kwargs["model"] holds after routing (e.g.
    # "bedrock/anthropic.claude-..."); using the deployment id risks a rate-card miss → $0.
    model_name = metadata.get("model_group") or kwargs.get("model")

    # Provider is required for system rate-card resolution; LiteLLM does not always populate
    # custom_llm_provider on passthrough/routed calls. Fall back to the provider prefix of the
    # resolved deployment id ("bedrock/anthropic.claude-..." → "bedrock") so the record stays
    # priceable instead of landing at $0 and silently under-counting budget spend.
    provider = kwargs.get("custom_llm_provider") or litellm_params.get(
        "custom_llm_provider"
    )
    if not provider:
        deployment_id = kwargs.get("model") or ""
        if "/" in deployment_id:
            provider = deployment_id.split("/", 1)[0]
    if not provider:
        logger.warning(
            "[cost] could not resolve provider for model=%s; cost may not resolve",
            model_name,
        )

    if kwargs.get("call_type") in _SEARCH_CALL_TYPES:
        # The unified search API (/v1/search/{tool}) has no token usage. Without this branch
        # the empty breakdown below drops every search, so search spend never reached the
        # usage records. One call is one provider request: a list query is joined (SearXNG)
        # or sent as one batched request (Perplexity bills it once), so the unit is the call,
        # priced per request on the search tool's rate card (model_group = search tool name).
        return {
            **_attribution_fields(user_sub, attribution),
            "provider": provider or litellm_params.get("search_provider"),
            "model_name": model_name,
            "billing_unit_breakdown": {"search_requests": 1},
        }

    usage = _as_dict(getattr(response_obj, "usage", None))
    breakdown = _billing_unit_breakdown(usage)
    # Multimodal embeddings report 0 tokens (Vertex), so bill images explicitly.
    images = _count_image_inputs(kwargs)
    if images:
        breakdown["input_images"] = breakdown.get("input_images", 0) + images
        # A fused embedding (gemini-embedding-2) does report its media tokens, inside
        # prompt_tokens and so inside the base. They are billed as input_images now: take them
        # out of the base so the same part is not billed twice.
        details = usage.get("prompt_tokens_details") or {}
        media = sum(details.get(k) or 0 for k in ("image_tokens", "video_tokens", "audio_tokens"))
        if media and breakdown.get("base_input_tokens"):
            rest = breakdown["base_input_tokens"] - media
            if rest > 0:
                breakdown["base_input_tokens"] = rest
            else:  # all media: let the text estimate below bill whatever text there was
                del breakdown["base_input_tokens"]
    # Embedding calls whose provider reported 0 text tokens (Vertex/Gemini): estimate text
    # tokens from input length so they aren't billed $0 (matches the `input_text_tokens`
    # rate-card unit). Only when no token-based input unit was already captured.
    if kwargs.get("input") is not None and "base_input_tokens" not in breakdown:
        estimated = _estimate_text_token_units(kwargs)
        if estimated:
            breakdown["input_text_tokens"] = (
                breakdown.get("input_text_tokens", 0) + estimated
            )
    if not breakdown:
        logger.warning("[cost] empty billing breakdown for model=%s", model_name)
        return None

    return {
        **_attribution_fields(user_sub, attribution),
        "provider": provider,
        "model_name": model_name,
        "billing_unit_breakdown": breakdown,
    }


_SEARCH_CALL_TYPES = frozenset({"search", "asearch"})


def _attribution_fields(user_sub: str, attribution: dict) -> dict:
    return {
        "user_sub": user_sub,
        "conversation_id": attribution.get("conversation_id"),
        "sub_agent_id": attribution.get("sub_agent_id"),
        "scheduled_job_id": attribution.get("scheduled_job_id"),
        "sub_agent_config_version_id": attribution.get("sub_agent_config_version_id"),
        "catalog_id": attribution.get("catalog_id"),
        # Which service's own work this was, when the ids above don't imply it (a console
        # utility call carries none). None → console-backend falls back to deriving it.
        "service": attribution.get("service"),
    }


_RETRYABLE_STATUS = frozenset(
    {408, 429}
)  # request-timeout / too-many-requests: transient


def _is_retryable(exc: Exception) -> bool:
    """Whether a flush failure is worth retrying. 5xx, plus the transient 4xx codes
    (408 Request Timeout, 429 Too Many Requests), and timeouts/connection/transport errors
    are transient and worth a retry. A non-transient 4xx (bad/expired token, malformed or
    rejected payload) will never succeed, so retrying it forever would wedge the single
    worker behind a poison batch. Unknown exception shapes are treated as non-retryable for
    the same reason."""
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        return code >= 500 or code in _RETRYABLE_STATUS
    if isinstance(exc, httpx.RequestError):  # timeout / connection / transport
        return True
    return False


# Fields safe to emit in the dead-letter log. user_sub (an OIDC subject) and conversation_id
# correlate to a person, so they are PII and are redacted. Allow-list (not deny-list) so a new
# attribution field added to _build_record never leaks by default — it must be opted in here.
# Consequence: a dead-lettered record is NOT billing-recoverable from the log (its billing
# target, user_sub, is gone). The line is an operational LOSS ALERT — which provider/model/agent
# dropped usage and how much — not a replay source.
# TODO(durability): put a managed queue (e.g. SQS) in front of console-backend so a backend
#   outage buffers usage durably and attributably instead of dead-lettering to a lossy log. Keep
#   the gateway a dumb HTTP producer (no cloud SDK) — the queue lives in deployment infra, so the
#   callback stays cloud-agnostic. Prereq: gateway-batch-log ingestion must be idempotent on a
#   per-record key, or queue redelivery (and any replay) double-bills.
_DEAD_LETTER_SAFE_KEYS = (
    "provider",
    "model_name",
    "billing_unit_breakdown",
    "service",
    "sub_agent_id",
    "scheduled_job_id",
    "sub_agent_config_version_id",
    "catalog_id",
)


# --- MCP tool-call content in the proxy's logs (ADR-0018 Amendment 3) ----------------------
# LiteLLM writes every MCP tool call to its spend log (LiteLLM_SpendLogs, the UI's Logs page)
# with the caller's key, server, tool, status, error class and timing — the audit trail Nannos
# relies on. It also stores the call's ARGUMENTS there: the tool-call metadata it builds before
# the call (proxy/mcp_server/operations.py, `_get_standard_logging_mcp_tool_call`) carries the
# live arguments dict, and the spend-log row copies that metadata verbatim
# (proxy/spend_tracking/spend_tracking_utils.py `clean_metadata["mcp_tool_call_metadata"]`).
# The RESULT is stored only with `store_prompts_in_spend_logs`, which Nannos never sets.
#
# So by default the logged copy of that metadata carries no arguments. An admin may switch a
# server's content logging on for a short debugging session (console-backend, audited, with an
# expiry); for such a server the logged copy carries the arguments and the result text, with
# PII and secrets masked. Only the LOGGED copy changes: the arguments the tool receives and the
# result the caller gets are untouched (a guardrail would mask those too, which is why this is
# not a guardrail).
#
# The two hooks, both on this callback:
#   * `async_pre_call_hook` with call_type "call_mcp_tool" runs inside LiteLLM's pre-call tool
#     check (mcp_server_manager.pre_call_tool_check → proxy_logging_obj.pre_call_hook), after
#     the metadata is set and before the call — so success AND failure rows see the scrubbed
#     copy. The metadata is replaced by a new dict, never edited in place: it shares the
#     arguments dict with the call itself.
#   * `async_post_mcp_tool_call_hook` runs after the call and before LiteLLM's success/failure
#     logging (operations.py, the post-call logging step), so a debug server's result text is on
#     the row. Returning None leaves the result the caller gets unchanged.
#
# Which servers are in a debug session comes from console-backend (the same service secret as
# the usage ingestion), cached for `_CONTENT_LOGGING_TTL` seconds. Each entry carries its own
# expiry, checked on every call, so a session ends on time even while console-backend is
# unreachable; a failed refresh keeps the last answer (fail closed for anything not in it).
_CONTENT_LOGGING_PATH = "/api/v1/tool-gateway/litellm/content-logging"
_CONTENT_LOGGING_TTL = 30.0
_CONTENT_LOGGING_TIMEOUT = 2.0
# Longest logged string (arguments or result text) in a debug session; the rest is cut.
_CONTENT_MAX_CHARS = 8_000
_CONTENT_MAX_DEPTH = 8
_CONTENT_OFF = "off"
_CONTENT_DEBUG = "debug_redacted"
_MASK = "[redacted]"
_NOT_LOGGED = "[not logged]"

# Keys whose values are secrets whatever they look like.
_SECRET_KEY_PARTS = ("password", "passwd", "secret", "token", "authorization", "api_key", "apikey", "cookie", "credential", "private_key")

# Our own patterns, so redaction never depends on LiteLLM internals; LiteLLM's content-filter
# pattern library and secret scrubber are added when present (the proxy image has them).
_OWN_PATTERNS = (
    r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b",  # e-mail
    r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b",  # JWT
    r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}",  # bearer credential
    r"\b756[.\s]?\d{4}[.\s]?\d{4}[.\s]?\d{2}\b",  # Swiss AHV/AVS number
    r"\b[A-Z]{2}\d{2}(?:\s?[A-Z0-9]{4}){2,7}(?:\s?[A-Z0-9]{1,4})?\b",  # IBAN
    r"\b(?:\d[ -]?){13,19}\b",  # payment card-like digit run
    r"(?<![\w])\+\d{1,3}[\s.-]?\(?\d{1,4}\)?(?:[\s.-]?\d{2,4}){2,4}\b",  # international phone
    r"(?<![\w.])0\d{2}[\s.-]?\d{3}[\s.-]?\d{2}[\s.-]?\d{2}\b",  # Swiss national phone
)
_LITELLM_PATTERNS = (
    "email", "us_phone", "us_ssn", "visa", "mastercard", "amex", "discover", "credit_card",
    "iban", "eu_iban_enhanced", "ipv4", "ipv6", "fr_phone", "eu_vat", "street_address",
    "aws_access_key", "aws_secret_key", "github_token", "slack_token", "generic_api_key",
    "openai_api_key", "anthropic_api_key", "gemini_api_key",
)


def _compiled_patterns() -> list:
    import re

    compiled = [re.compile(p) for p in _OWN_PATTERNS]
    try:
        from litellm.proxy.guardrails.guardrail_hooks.litellm_content_filter.patterns import (
            get_compiled_pattern,
        )
    except Exception:  # noqa: BLE001 - our own patterns still apply
        return compiled
    for name in _LITELLM_PATTERNS:
        try:
            compiled.append(get_compiled_pattern(name))
        except Exception:  # noqa: BLE001 - a pattern this LiteLLM version lacks
            continue
    return compiled


_PATTERNS: list | None = None


def _redact_text(value: str) -> str:
    """Mask PII and secrets in one logged string, then cut it to `_CONTENT_MAX_CHARS`."""
    global _PATTERNS
    if _PATTERNS is None:
        _PATTERNS = _compiled_patterns()
    out = value
    try:
        from litellm.litellm_core_utils.secret_redaction import redact_string

        out = redact_string(out)
    except Exception:  # noqa: BLE001 - our own patterns still apply
        pass
    for pattern in _PATTERNS:
        out = pattern.sub(_MASK, out)
    if len(out) > _CONTENT_MAX_CHARS:
        out = out[:_CONTENT_MAX_CHARS] + f"… [{len(out) - _CONTENT_MAX_CHARS} more characters]"
    return out


def _is_secret_key(key: object) -> bool:
    k = str(key).lower().replace("-", "_")
    return any(part in k for part in _SECRET_KEY_PARTS)


def redact_content(value: object, _depth: int = 0) -> object:
    """A redacted copy of logged content (arguments, result text). Never the input object."""
    if _depth >= _CONTENT_MAX_DEPTH:
        return _MASK
    if isinstance(value, str):
        return _redact_text(value)
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        # A number can be an account, card or phone number: mask it unless it is short.
        return value if len(str(value)) < 7 else _MASK
    if isinstance(value, dict):
        return {
            str(k): (_MASK if _is_secret_key(k) else redact_content(v, _depth + 1)) for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact_content(v, _depth + 1) for v in value]
    return _redact_text(str(value))


def mcp_server_of(metadata: dict) -> str | None:
    """The LiteLLM server name of a tool call, from its logged metadata."""
    namespaced = metadata.get("namespaced_tool_name")
    if isinstance(namespaced, str) and "/" in namespaced:
        return namespaced.split("/", 1)[0]
    name = metadata.get("mcp_server_name")
    return name if isinstance(name, str) and name else None


def logged_mcp_metadata(metadata: dict, debug_until: float | None) -> dict:
    """The tool-call metadata as it may be logged: a NEW dict (the original shares its
    arguments with the call). Off: no arguments. Debug: arguments with PII and secrets masked."""
    logged = dict(metadata)
    if debug_until is None:
        logged["arguments"] = {}
        logged["content_logging"] = _CONTENT_OFF
        return logged
    logged["arguments"] = redact_content(metadata.get("arguments") or {})
    logged["content_logging"] = _CONTENT_DEBUG
    logged["content_logging_until"] = _iso(debug_until)
    return logged


def _iso(ts: float) -> str:
    from datetime import datetime, timezone

    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def _result_text(response: object) -> list:
    """The text blocks of an MCP tool result (pydantic content blocks or dicts); other block
    kinds are named, never logged."""
    blocks = response if isinstance(response, (list, tuple)) else [response]
    texts: list = []
    for block in blocks:
        kind = getattr(block, "type", None) or (block.get("type") if isinstance(block, dict) else None)
        text = getattr(block, "text", None) if not isinstance(block, dict) else block.get("text")
        if kind == "text" and isinstance(text, str):
            texts.append(redact_content(text))
        else:
            texts.append(f"[{kind or 'content'} block not logged]")
    return texts


def _logged_metadata_of(request_data: object) -> dict:
    if not isinstance(request_data, dict):
        return {}
    details = getattr(request_data.get("litellm_logging_obj"), "model_call_details", None)
    metadata = details.get("mcp_tool_call_metadata") if isinstance(details, dict) else None
    if not isinstance(metadata, dict):
        metadata = request_data.get("mcp_tool_call_metadata")
    return metadata if isinstance(metadata, dict) else {}


def scrub_mcp_tool_error(exc: Exception, request_data: object) -> None:
    """A tool result with ``isError`` is logged as a failure whose message IS the result text
    (LiteLLM's ``MCPToolResultError``). Off: keep only the JSON-RPC error code it starts with.
    Debug: the redacted text. Set on ``.message``, which LiteLLM's error information prefers."""
    import re

    text = str(getattr(exc, "message", None) or exc)
    if logged_metadata_is_debug(_logged_metadata_of(request_data)):
        exc.message = _redact_text(text)  # type: ignore[attr-defined]
        return
    code = re.match(r"\s*(MCP error -?\d+)", text)
    exc.message = f"{code.group(1)}: {_NOT_LOGGED}" if code else _NOT_LOGGED  # type: ignore[attr-defined]


def logged_metadata_is_debug(metadata: dict) -> bool:
    return metadata.get("content_logging") == _CONTENT_DEBUG


class ContentLoggingPolicy:
    """Which LiteLLM servers are in a content-logging debug session, and until when."""

    def __init__(self, fetch, ttl: float = _CONTENT_LOGGING_TTL, clock=None) -> None:
        import time

        self._fetch = fetch
        self._ttl = ttl
        self._clock = clock or time.time
        self._until: dict[str, float] = {}
        self._fetched_at: float | None = None
        self._lock: asyncio.Lock | None = None

    async def debug_until(self, server: str | None) -> float | None:
        """The session's end for ``server`` if one is running now, else None."""
        if not server:
            return None
        await self._refresh()
        until = self._until.get(server)
        return until if until is not None and until > self._clock() else None

    async def _refresh(self) -> None:
        now = self._clock()
        if self._fetched_at is not None and now - self._fetched_at < self._ttl:
            return
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            if self._fetched_at is not None and self._clock() - self._fetched_at < self._ttl:
                return
            try:
                self._until = await self._fetch()
            except Exception as e:  # noqa: BLE001 - keep the last answer; entries expire on their own
                logger.warning("[mcp-content] content-logging sessions not refreshed: %s", type(e).__name__)
            self._fetched_at = self._clock()


async def _fetch_content_logging() -> dict[str, float]:
    """``{litellm server name: session end (epoch seconds)}`` from console-backend."""
    from datetime import datetime

    if not CONSOLE_BACKEND_URL:
        return {}
    headers = {"Authorization": f"Bearer {GATEWAY_INGEST_TOKEN}"} if GATEWAY_INGEST_TOKEN else {}
    resp = await _get_client().get(
        f"{CONSOLE_BACKEND_URL}{_CONTENT_LOGGING_PATH}", headers=headers, timeout=_CONTENT_LOGGING_TIMEOUT
    )
    resp.raise_for_status()
    sessions: dict[str, float] = {}
    for entry in resp.json().get("servers") or []:
        try:
            sessions[str(entry["server"])] = datetime.fromisoformat(str(entry["until"])).timestamp()
        except (KeyError, TypeError, ValueError):
            continue
    return sessions


content_logging_policy = ContentLoggingPolicy(_fetch_content_logging)


async def scrub_mcp_logging(logging_obj: object, policy: ContentLoggingPolicy | None = None) -> None:
    """Replace the call's logged tool-call metadata with what may be logged. Never raises:
    on any failure the arguments are dropped from the log (fail closed)."""
    policy = policy or content_logging_policy
    details = getattr(logging_obj, "model_call_details", None)
    if not isinstance(details, dict):
        return
    metadata = details.get("mcp_tool_call_metadata")
    if not isinstance(metadata, dict) or metadata.get("content_logging"):
        return
    try:
        until = await policy.debug_until(mcp_server_of(metadata))
        details["mcp_tool_call_metadata"] = logged_mcp_metadata(metadata, until)
    except Exception as e:  # noqa: BLE001
        logger.warning("[mcp-content] tool-call arguments dropped from the log: %s", type(e).__name__)
        details["mcp_tool_call_metadata"] = logged_mcp_metadata(metadata, None)


def record_mcp_result(model_call_details: object, response_obj: object) -> None:
    """In a debug session, put the result's redacted text on the logged metadata."""
    if not isinstance(model_call_details, dict):
        return
    metadata = model_call_details.get("mcp_tool_call_metadata")
    if not isinstance(metadata, dict) or metadata.get("content_logging") != _CONTENT_DEBUG:
        return
    content = getattr(response_obj, "mcp_tool_call_response", None)
    model_call_details["mcp_tool_call_metadata"] = {**metadata, "result": _result_text(content or [])}


class NannosCostLogger(CustomLogger):
    """Captures usage off the LLM hot path: each success event builds its record and
    enqueues it (non-blocking); a background worker batches enqueued records and POSTs them
    over the shared client. This keeps the per-call critical path free of a TCP/TLS
    handshake and a synchronous round-trip to console-backend.
    """

    def __init__(self) -> None:
        self._queue: asyncio.Queue[dict] | None = None
        self._worker: asyncio.Task | None = None

    def _ensure_worker(self) -> None:
        """Lazily create the queue + worker on the running proxy loop (first event)."""
        if self._queue is None:
            self._queue = asyncio.Queue(maxsize=_MAX_BUFFER)
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._run())

    async def async_pre_call_hook(self, user_api_key_dict, cache, data, call_type):
        """Normalize structured-output schemas before the request leaves the gateway.

        LiteLLM calls this on every proxied request and uses the returned ``data`` as the
        (possibly mutated) request. We force ``additionalProperties: false`` on every object
        node of a ``response_format`` json_schema so Bedrock's Converse structured-output
        validator accepts it (see ``_force_additional_properties_false``). Never raise — a
        sanitization bug must not block a request, so on any error we pass ``data`` through
        unchanged.
        """
        if call_type == "call_mcp_tool":
            # Tool calls: only what the proxy LOGS changes (see "MCP tool-call content").
            if isinstance(data, dict):
                await scrub_mcp_logging(data.get("litellm_logging_obj"))
            return data
        try:
            if isinstance(data, dict):
                _sanitize_response_format(data)
        except Exception as e:  # never break the call on a sanitization failure
            logger.warning(
                "[schema] response_format sanitization failed: %s", e, exc_info=True
            )
        return data

    async def async_post_call_failure_hook(self, request_data, original_exception, user_api_key_dict, traceback_str=None):
        """A failed tool call's message is tool output: scrub it before LiteLLM's own failure
        hook (registered after this callback) writes the spend-log row."""
        if type(original_exception).__name__ == "MCPToolResultError":
            try:
                scrub_mcp_tool_error(original_exception, request_data)
            except Exception as e:  # noqa: BLE001
                logger.warning("[mcp-content] tool error message not scrubbed: %s", type(e).__name__)
        return None

    async def async_post_mcp_tool_call_hook(self, kwargs, response_obj, start_time, end_time):
        """A debug session's result text onto the logged metadata (before LiteLLM logs the
        call). Returns None: the result the caller gets is never changed."""
        try:
            record_mcp_result(kwargs, response_obj)
        except Exception as e:  # noqa: BLE001 - logging must never break a tool call
            logger.warning("[mcp-content] tool result not added to the log: %s", type(e).__name__)
        return None

    async def async_pre_call_deployment_hook(self, kwargs, call_type):
        """Per-deployment request fixes; each needs the deployment the router picked, which
        ``async_pre_call_hook`` runs too early to see — and under failover the requested alias
        no longer names the serving deployment, so this is the only place with a correct answer
        (ADR-0014).

        * Thinking off: a `reasoning_effort: "none"` request takes the deployment's recorded
          off-switch or floor; unprobed, the effort goes alone. See ``_apply_thinking_off``.
        * Forced tool_choice: downgraded to `auto` on a deployment recorded as rejecting it.
          See ``_apply_forced_tool_choice``.
        * thinking_blocks: also stripped on a deployment recorded as rejecting their replay.
        * None of the record-driven rewrites touch registration-probe traffic
          (``is_probe_request``): the probe must measure the deployment, not this hook.
        * Anthropic idiom: `cache_control` markers and top-level `thinking_blocks` are stripped
          from requests routed to a deployment that does not speak it. See
          ``_CACHE_CONTROL_KEEP_RULES`` for the why.

        Returning the (mutated) kwargs replaces the request for this attempt only; returning
        None leaves it unchanged. Never raise: each fix is logged and skipped on failure.
        """
        changed = False
        probe = False
        try:
            probe = is_probe_request(kwargs)
        except Exception:  # noqa: BLE001 — a malformed metadata bucket is not probe traffic
            probe = False
        try:
            # The probe measures the deployment as it is; every record-driven rewrite would
            # make it measure this hook instead (and flip its own record on a re-test).
            changed = not probe and _apply_thinking_off(kwargs)
        except Exception as e:  # never break the call on a failed fix
            logger.warning(
                "[thinking] off-switch failed for model=%s: %s",
                kwargs.get("model"),
                e,
                exc_info=True,
            )
        try:
            if not probe and _apply_forced_tool_choice(kwargs):
                changed = True
                logger.info(
                    "[tool-choice] forced tool_choice downgraded to 'auto' for model=%s (probe record)",
                    kwargs.get("model"),
                )
        except Exception as e:  # never break the call on a failed fix
            logger.warning(
                "[tool-choice] downgrade failed for model=%s: %s", kwargs.get("model"), e, exc_info=True
            )
        try:
            model = kwargs.get("model") or ""
            provider = kwargs.get("custom_llm_provider")
            if not provider and "/" in model:
                provider = model.split("/", 1)[0]
            bare_model = model.split("/", 1)[1] if "/" in model else model
            speaks_idiom = _speaks_anthropic_idiom(provider, bare_model)
            if not speaks_idiom:
                for key in ("messages", "tools"):
                    items = kwargs.get(key)
                    if isinstance(items, list):
                        stripped = _strip_cache_control_entries(items)
                        if stripped is not None:
                            kwargs[key] = stripped
                            changed = True
            if not speaks_idiom or (not probe and _rejects_thinking_replay(kwargs)):
                messages = kwargs.get("messages")
                if isinstance(messages, list):
                    stripped = _strip_thinking_blocks(messages)
                    if stripped is not None:
                        kwargs["messages"] = stripped
                        changed = True
        except Exception as e:  # never break the call on a stripping failure
            logger.warning(
                "[cache-control] strip failed for model=%s: %s",
                kwargs.get("model"),
                e,
                exc_info=True,
            )
        return kwargs if changed else None

    async def async_log_success_event(self, kwargs, response_obj, start_time, end_time):
        try:
            record = _build_record(kwargs, response_obj)
            if record is None:
                return
            if not CONSOLE_BACKEND_URL:
                logger.info(
                    "[cost] (no CONSOLE_BACKEND_URL) dropping usage record: provider=%s model=%s units=%s",
                    record.get("provider"),
                    record.get("model_name"),
                    sorted((record.get("billing_unit_breakdown") or {}).keys()),
                )
                return
            self._ensure_worker()
            try:
                self._queue.put_nowait(record)  # type: ignore[union-attr]
            except asyncio.QueueFull:
                # console-backend unreachable long enough to fill the buffer; drop rather
                # than grow memory, but dead-letter the payload so it stays recoverable. We
                # never break the LLM call on a logging failure.
                logger.error(
                    "[cost] ingest buffer full (%d); dead-lettering usage record",
                    _MAX_BUFFER,
                )
                self._dead_letter([record], None)
        except Exception as e:  # never break the LLM call on a logging failure
            logger.error("[cost] failed to enqueue usage: %s", e, exc_info=True)

    async def _run(self) -> None:
        """Drain the queue and POST records in batches until cancelled."""
        assert self._queue is not None
        while True:
            batch = [await self._queue.get()]
            # Opportunistically coalesce whatever else is already queued.
            while len(batch) < _FLUSH_MAX_BATCH:
                try:
                    batch.append(self._queue.get_nowait())
                except asyncio.QueueEmpty:
                    break
            try:
                await self._flush(batch)
            finally:
                for _ in batch:
                    self._queue.task_done()

    async def _flush(self, batch: list[dict]) -> None:
        headers = {"Content-Type": "application/json"}
        if GATEWAY_INGEST_TOKEN:
            headers["Authorization"] = f"Bearer {GATEWAY_INGEST_TOKEN}"
        last_exc: Exception | None = None
        for attempt in range(_FLUSH_MAX_RETRIES + 1):
            try:
                resp = await _get_client().post(
                    f"{CONSOLE_BACKEND_URL}{_INGEST_PATH}",
                    json={"logs": batch},
                    headers=headers,
                )
                resp.raise_for_status()
                return
            except Exception as e:  # a flush failure must not kill the worker
                last_exc = e
                if not _is_retryable(e) or attempt == _FLUSH_MAX_RETRIES:
                    break
                backoff = _FLUSH_BACKOFF_BASE * (2**attempt)
                logger.warning(
                    "[cost] flush attempt %d/%d for %d record(s) failed (%s); retrying in %.1fs",
                    attempt + 1,
                    _FLUSH_MAX_RETRIES + 1,
                    len(batch),
                    e,
                    backoff,
                )
                await asyncio.sleep(backoff)
        # Retries exhausted (or a non-retryable error): dead-letter so the records survive
        # in log aggregation for later reconciliation, instead of vanishing silently.
        self._dead_letter(batch, last_exc)

    def _dead_letter(self, batch: list[dict], exc: Exception | None) -> None:
        """Last-resort handling for records we cannot deliver. Emit one redacted, non-PII line
        per record (marker `[cost][dead-letter]`, keys per _DEAD_LETTER_SAFE_KEYS) so an operator
        can see which provider/model/agent dropped usage and how much. user_sub/conversation_id
        are stripped, so these records are NOT billing-recoverable from the log — this is a loss
        alert, not a replay source. Durable, attributable recovery is the managed-queue TODO."""
        logger.error(
            "[cost] dead-lettering %d undeliverable usage record(s) — BILLING DATA LOST: %s",
            len(batch),
            exc,
        )
        for record in batch:
            safe = {k: record[k] for k in _DEAD_LETTER_SAFE_KEYS if k in record}
            logger.error("[cost][dead-letter] %s", json.dumps(safe, default=str))


proxy_handler_instance = NannosCostLogger()


# Trim trace chatter as a side effect of the callback import. This module is the
# only product code the proxy image loads, so it is the one startup hook we have:
# LiteLLM imports it when it resolves `callbacks:` from config.yaml, by which
# point the injected OTel agent has already built the tracer provider.
#
# Best-effort by design. The file is baked by the Dockerfile, but a bad mount or
# an older image must degrade to noisy traces, never to a proxy that will not
# start.
try:
    from nannos_span_filter import install_span_export_filter

    install_span_export_filter()
except Exception as exc:  # noqa: BLE001 - telemetry must never block startup
    logger.info("[trace] span export filter not installed: %s", exc)


# --- Startup resilience check (nannos#204) -----------------------------------------------
# The fallback *chains* are DB-backed (console-backend writes them via POST /fallback), but
# the settings that make a chain actually fire — retries and cooldowns — are config-only.
# A deployment whose config.yaml sits on `num_retries: 0` therefore has failover on paper and
# none in practice, with nothing to say so — and because the settings are duplicated between
# this repo's local config and each deployment's own, a comment claiming the two match is the
# only thing holding them together. This check makes that silence audible on every pod start.
#
# Warnings only — a proxy must always boot. See litellm-settings.yaml for the intended
# values, which deployments are expected to copy verbatim.
_CONFIG_PATH = os.environ.get("CONFIG_FILE_PATH") or "/etc/litellm/config.yaml"


def resilience_warnings(config: dict) -> list[str]:
    """Problems with a parsed proxy config that would silently disable failover.

    Pure so it can be tested without a file. ``num_retries`` is only flagged when it is
    explicitly 0 — absent means LiteLLM's own default applies, which is not the bug.
    """
    warnings: list[str] = []
    router = config.get("router_settings") or {}
    settings = config.get("litellm_settings") or {}
    if not isinstance(router, dict) or not isinstance(settings, dict):
        return warnings

    retries = router.get("num_retries", settings.get("num_retries"))
    if retries == 0:
        warnings.append(
            "num_retries is 0 — the gateway will not retry a transient provider failure, "
            "and a fallback chain declared in the console will never fire. See "
            "packages/litellm-proxy/litellm-settings.yaml."
        )
    # Cooldowns are what make a chain useful rather than merely present: without them a sick
    # deployment is retried on every single request and each call pays its full retry budget
    # before the chain is consulted. LiteLLM has defaults, so this is a nudge, not an error —
    # but the shipped example carries them, and a config missing both usually means the file
    # was copied before they existed.
    # Gated on the config actually configuring a proxy: an empty or unrelated dict is not a
    # deployment that forgot its cooldowns, it is simply not this file.
    if settings and "allowed_fails" not in router and "cooldown_time" not in router:
        warnings.append(
            "router_settings has neither allowed_fails nor cooldown_time — a failing deployment "
            "is never benched, so every request pays the full retry budget before its fallback "
            "chain is tried. See packages/litellm-proxy/litellm-settings.yaml."
        )
    if router.get("fallbacks"):
        warnings.append(
            "router_settings.fallbacks is set in config — Nannos manages fallback chains in "
            "the proxy DB (console → Model Gateway → chat tiers) so they cannot drift "
            "against the model registry. A config-defined chain will not be visible there."
        )
    return warnings


def _check_config_resilience(path: str = _CONFIG_PATH) -> None:
    """Parse the mounted config and log any resilience warnings. Never raises."""
    try:
        import yaml  # provided by the upstream LiteLLM image

        with open(path) as fh:
            config = yaml.safe_load(fh) or {}
        if not isinstance(config, dict):
            return
        for warning in resilience_warnings(config):
            logger.warning("[gateway-config] %s", warning)
    except Exception as exc:  # noqa: BLE001 - a config check must never block startup
        logger.info("[gateway-config] resilience check skipped: %s", exc)


_check_config_resilience()
