"""Unit tests for the gateway cost logger's batching/hot-path behavior.

The litellm-proxy image is built from upstream LiteLLM (no local venv), so we stub the
``litellm`` import and exercise NannosCostLogger directly. Run via a venv that has
pytest-asyncio + httpx, e.g.:

    uv run --project ../agent-common pytest tests/test_custom_logger.py
"""

import asyncio
import sys
import types
from pathlib import Path

import httpx
import pytest

# Stub the litellm base class so custom_logger imports without litellm installed.
_litellm = types.ModuleType("litellm")
_integrations = types.ModuleType("litellm.integrations")
_cl_mod = types.ModuleType("litellm.integrations.custom_logger")


class _CustomLoggerBase:  # minimal stand-in for litellm.integrations.custom_logger.CustomLogger
    pass


_cl_mod.CustomLogger = _CustomLoggerBase
sys.modules.setdefault("litellm", _litellm)
sys.modules.setdefault("litellm.integrations", _integrations)
sys.modules.setdefault("litellm.integrations.custom_logger", _cl_mod)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
# The Dockerfile copies ringier_a2a_sdk/model_capabilities.py into the image as
# nannos_model_capabilities.py; here it is imported from the SDK source under that name.
_SDK = Path(__file__).resolve().parents[2] / "ringier-a2a-sdk" / "ringier_a2a_sdk"
sys.path.insert(0, str(_SDK))
import model_capabilities as _model_capabilities  # noqa: E402

sys.modules.setdefault("nannos_model_capabilities", _model_capabilities)

import custom_logger as cl  # noqa: E402


class _FakeResponse:
    def raise_for_status(self) -> None:
        pass


class _StatusResponse:
    """A response whose raise_for_status() raises an httpx.HTTPStatusError for the given code."""

    def __init__(self, status_code: int) -> None:
        self.status_code = status_code
        self._request = httpx.Request("POST", "http://backend.test")

    def raise_for_status(self) -> None:
        resp = httpx.Response(self.status_code, request=self._request)
        raise httpx.HTTPStatusError(
            f"HTTP {self.status_code}", request=self._request, response=resp
        )


class _FakeClient:
    """Records every POST payload; counts how many times it was instantiated."""

    instances = 0

    def __init__(self) -> None:
        type(self).instances += 1
        self.posts: list[dict] = []

    async def post(self, url, json, headers):
        self.posts.append(json)
        return _FakeResponse()


@pytest.fixture
def logger_env(monkeypatch):
    monkeypatch.setattr(cl, "CONSOLE_BACKEND_URL", "http://backend.test")
    monkeypatch.setattr(cl, "_build_record", lambda kwargs, resp: {"id": kwargs["id"]})
    _FakeClient.instances = 0
    client = _FakeClient()
    monkeypatch.setattr(cl, "_get_client", lambda: client)
    # Reset the module-level shared client so _get_client isn't bypassed by a prior test.
    monkeypatch.setattr(cl, "_client", None)
    return client


async def _drain(logger: "cl.NannosCostLogger") -> None:
    assert logger._queue is not None
    await asyncio.wait_for(logger._queue.join(), timeout=2.0)


@pytest.mark.asyncio
async def test_records_are_not_posted_on_the_hot_path(logger_env):
    """async_log_success_event must enqueue and return without awaiting the POST."""
    logger = cl.NannosCostLogger()
    for i in range(5):
        await logger.async_log_success_event({"id": i}, None, None, None)
    # Worker hasn't been given the loop yet → nothing has been POSTed.
    assert logger_env.posts == []
    await _drain(logger)
    assert sum(len(p["logs"]) for p in logger_env.posts) == 5


@pytest.mark.asyncio
async def test_records_are_batched_and_delivered_once(logger_env):
    logger = cl.NannosCostLogger()
    for i in range(250):
        await logger.async_log_success_event({"id": i}, None, None, None)
    await _drain(logger)

    delivered = [r["id"] for p in logger_env.posts for r in p["logs"]]
    assert sorted(delivered) == list(range(250))  # every record exactly once
    assert len(logger_env.posts) < 250  # coalesced into fewer POSTs than records
    assert all(len(p["logs"]) <= cl._FLUSH_MAX_BATCH for p in logger_env.posts)


@pytest.mark.asyncio
async def test_single_client_reused_across_calls(logger_env):
    logger = cl.NannosCostLogger()
    for i in range(20):
        await logger.async_log_success_event({"id": i}, None, None, None)
    await _drain(logger)
    # The fixture pre-builds one client; the logger must reuse it, never build its own.
    assert _FakeClient.instances == 1


@pytest.mark.asyncio
async def test_flush_failure_does_not_kill_worker(logger_env, monkeypatch):
    """A POST failure is logged but the worker keeps draining subsequent records."""
    calls = {"n": 0}

    async def flaky_post(url, json, headers):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("backend down")
        return _FakeResponse()

    monkeypatch.setattr(logger_env, "post", flaky_post)

    logger = cl.NannosCostLogger()
    await logger.async_log_success_event({"id": 1}, None, None, None)
    await _drain(logger)
    # Worker survived the first failed flush; enqueue more and confirm they still flush.
    await logger.async_log_success_event({"id": 2}, None, None, None)
    await _drain(logger)
    assert calls["n"] >= 2


# --- Retry-with-backoff + dead-letter on flush failure ---


def test_is_retryable_classification():
    """5xx and the transient 4xx (408/429) / timeouts / connection errors retry; other 4xx
    and unknown shapes do not."""
    req = httpx.Request("POST", "http://x")

    def status(code: int) -> httpx.HTTPStatusError:
        return httpx.HTTPStatusError(
            "", request=req, response=httpx.Response(code, request=req)
        )

    assert cl._is_retryable(status(503))
    assert cl._is_retryable(status(500))
    # Transient 4xx: a throttled or server-timed-out ingest will succeed on a retry — dropping
    # these would lose billing records the backend was simply too busy to accept right now.
    assert cl._is_retryable(status(429))  # Too Many Requests
    assert cl._is_retryable(status(408))  # Request Timeout
    # Non-transient 4xx: bad token / rejected payload — never retried (would wedge the worker).
    assert not cl._is_retryable(status(400))
    assert not cl._is_retryable(status(401))
    assert cl._is_retryable(httpx.ConnectError("refused"))
    assert cl._is_retryable(httpx.ReadTimeout("slow"))
    assert not cl._is_retryable(RuntimeError("unknown"))


@pytest.mark.asyncio
async def test_retryable_failure_is_retried_then_succeeds(logger_env, monkeypatch):
    """A transient connection error is retried with backoff and the batch still delivers."""
    monkeypatch.setattr(cl, "_FLUSH_BACKOFF_BASE", 0)  # don't actually sleep
    calls = {"n": 0}

    async def flaky_post(url, json, headers):
        calls["n"] += 1
        if calls["n"] < 3:
            raise httpx.ConnectError("connection refused")
        return _FakeResponse()

    monkeypatch.setattr(logger_env, "post", flaky_post)
    logger = cl.NannosCostLogger()
    dead: list = []
    monkeypatch.setattr(logger, "_dead_letter", lambda batch, exc: dead.append(batch))

    await logger._flush([{"id": 1}])

    assert calls["n"] == 3  # failed twice, succeeded on the third attempt
    assert dead == []  # delivered → nothing dead-lettered


@pytest.mark.asyncio
async def test_non_retryable_status_is_not_retried_and_dead_letters(
    logger_env, monkeypatch
):
    """A 4xx won't fix itself, so it is dead-lettered immediately without retrying."""
    monkeypatch.setattr(cl, "_FLUSH_BACKOFF_BASE", 0)
    calls = {"n": 0}

    async def bad_request_post(url, json, headers):
        calls["n"] += 1
        return _StatusResponse(400)

    monkeypatch.setattr(logger_env, "post", bad_request_post)
    logger = cl.NannosCostLogger()
    dead: list = []
    monkeypatch.setattr(logger, "_dead_letter", lambda batch, exc: dead.append(batch))

    await logger._flush([{"id": 1}])

    assert calls["n"] == 1  # single attempt, no retry on 4xx
    assert dead == [[{"id": 1}]]


@pytest.mark.asyncio
async def test_exhausted_retries_dead_letter(logger_env, monkeypatch):
    """A sustained outage retries the cap then dead-letters the batch (no silent loss)."""
    monkeypatch.setattr(cl, "_FLUSH_BACKOFF_BASE", 0)
    calls = {"n": 0}

    async def always_down(url, json, headers):
        calls["n"] += 1
        raise httpx.ConnectError("backend down")

    monkeypatch.setattr(logger_env, "post", always_down)
    logger = cl.NannosCostLogger()
    dead: list = []
    monkeypatch.setattr(logger, "_dead_letter", lambda batch, exc: dead.append(batch))

    await logger._flush([{"id": 1}, {"id": 2}])

    assert calls["n"] == cl._FLUSH_MAX_RETRIES + 1  # first attempt + the retries
    assert dead == [[{"id": 1}, {"id": 2}]]


@pytest.mark.asyncio
async def test_buffer_full_dead_letters_record(logger_env, monkeypatch):
    """When the bounded queue is full, the dropped record is dead-lettered, not lost."""
    logger = cl.NannosCostLogger()
    dead: list = []
    monkeypatch.setattr(logger, "_dead_letter", lambda batch, exc: dead.append(batch))
    # Full queue + a no-op worker spawn, so put_nowait raises QueueFull deterministically.
    logger._queue = asyncio.Queue(maxsize=1)
    logger._queue.put_nowait({"id": 0})
    monkeypatch.setattr(logger, "_ensure_worker", lambda: None)

    await logger.async_log_success_event({"id": 1}, None, None, None)

    assert dead == [[{"id": 1}]]


def test_dead_letter_emits_parseable_redacted_line(caplog):
    """Each dead-lettered record is logged as a JSON line under the [cost][dead-letter] marker,
    redacted to the non-PII allow-list: user_sub/conversation_id are stripped, the safe keys
    (provider/model/units/resource ids) are kept for operational diagnosis."""
    import json as _json
    import logging as _logging

    record = {
        "user_sub": "u1",
        "conversation_id": "c1",
        "provider": "bedrock",
        "model_name": "claude-sonnet",
        "billing_unit_breakdown": {"base_input_tokens": 10},
        "sub_agent_id": "agent-1",
        "scheduled_job_id": None,
        "sub_agent_config_version_id": "cfg-1",
        "catalog_id": "cat-1",
        "service": "scheduler",
    }
    logger = cl.NannosCostLogger()
    with caplog.at_level(_logging.ERROR, logger="nannos.litellm.custom_logger"):
        logger._dead_letter([record], RuntimeError("boom"))

    lines = [
        r.getMessage()
        for r in caplog.records
        if "[cost][dead-letter]" in r.getMessage()
    ]
    assert len(lines) == 1
    payload = _json.loads(lines[0].split("[cost][dead-letter]", 1)[1].strip())
    # PII is gone; safe operational context survives.
    assert "user_sub" not in payload
    assert "conversation_id" not in payload
    assert payload == {
        "provider": "bedrock",
        "model_name": "claude-sonnet",
        "billing_unit_breakdown": {"base_input_tokens": 10},
        "sub_agent_id": "agent-1",
        "scheduled_job_id": None,
        "sub_agent_config_version_id": "cfg-1",
        "catalog_id": "cat-1",
        # Not PII, and it says which service's spend was lost — worth having in a loss alert.
        "service": "scheduler",
    }


# --- Billing breakdown: embedding token-counting edge cases (#7) ---


def test_total_tokens_only_billed_as_input():
    """An embedding provider that reports ONLY total_tokens bills real tokens, not $0/estimate."""
    bd = cl._billing_unit_breakdown({"total_tokens": 1234})
    assert bd == {"base_input_tokens": 1234}


def test_chat_total_tokens_not_miscounted_as_input():
    """A chat call with a normal split is unaffected (total_tokens fallback must not trigger)."""
    bd = cl._billing_unit_breakdown(
        {"prompt_tokens": 100, "completion_tokens": 40, "total_tokens": 140}
    )
    assert bd["base_input_tokens"] == 100
    assert bd["base_output_tokens"] == 40


def test_output_only_does_not_borrow_total_as_input():
    # If only output + total are present (degenerate), the input fallback stays off.
    bd = cl._billing_unit_breakdown({"completion_tokens": 50, "total_tokens": 50})
    assert "base_input_tokens" not in bd
    assert bd["base_output_tokens"] == 50


def test_web_search_billed_one_unit_per_grounded_call():
    """A grounded call (provider reports web_search_requests) bills exactly ONE web_search unit,
    regardless of how many underlying searches ran — matching LiteLLM's per-request grounding fee."""
    bd = cl._billing_unit_breakdown(
        {
            "prompt_tokens": 12,
            "completion_tokens": 251,
            "prompt_tokens_details": {"text_tokens": 12, "web_search_requests": 2},
        }
    )
    assert (
        bd["web_search"] == 1
    )  # NOT 2 — would over-bill the flat per-call grounding fee
    assert bd["base_input_tokens"] == 12
    assert bd["base_output_tokens"] == 251


def test_no_web_search_unit_when_call_did_not_ground():
    """A plain chat call (no web_search_requests) emits no web_search unit."""
    bd = cl._billing_unit_breakdown({"prompt_tokens": 100, "completion_tokens": 40})
    assert "web_search" not in bd


# --- Billing breakdown: usage exactly as LiteLLM v1.111.1 returned it on dev (2026-12-03) ---
# Each expected split is the one LiteLLM's own spend log priced for the same request.

_SONNET_CACHE_WRITE = {
    "prompt_tokens": 8344,
    "completion_tokens": 5,
    "completion_tokens_details": {"reasoning_tokens": 0, "text_tokens": 5},
    "prompt_tokens_details": {"cached_tokens": 0, "text_tokens": 12, "cache_creation_tokens": 8332},
    "cache_creation_input_tokens": 8332,
    "cache_read_input_tokens": 0,
}
_SONNET_CACHE_READ = {
    "prompt_tokens": 8344,
    "completion_tokens": 5,
    "completion_tokens_details": {"reasoning_tokens": 0, "text_tokens": 5},
    "prompt_tokens_details": {"cached_tokens": 8332, "text_tokens": 12, "cache_creation_tokens": 0},
    "cache_creation_input_tokens": 0,
    "cache_read_input_tokens": 8332,
}
_OPUS_REASONING = {
    "prompt_tokens": 84,
    "completion_tokens": 60,
    "completion_tokens_details": {"reasoning_tokens": 57, "text_tokens": 3},
    "prompt_tokens_details": {"cached_tokens": 0, "text_tokens": 84, "cache_creation_tokens": 0},
}
_GEMINI_UNCACHED = {
    "prompt_tokens": 7712,
    "completion_tokens": 49,
    "completion_tokens_details": {"reasoning_tokens": 48, "text_tokens": 1},
    "prompt_tokens_details": {"text_tokens": 7712},
}
# Vertex: text_tokens is the whole prompt's text, cached part included.
_GEMINI_IMPLICIT_CACHE_HIT = {
    "prompt_tokens": 7712,
    "completion_tokens": 58,
    "completion_tokens_details": {"reasoning_tokens": 57, "text_tokens": 1},
    "prompt_tokens_details": {
        "cached_tokens": 5664,
        "text_tokens": 7712,
        "cached_tokens_details": {"text_tokens": 5664},
    },
    "cache_read_input_tokens": 5664,
}
_GPT_CACHE_WRITE = {
    "prompt_tokens": 7566,
    "completion_tokens": 4,
    "completion_tokens_details": {"reasoning_tokens": 0},
    "prompt_tokens_details": {"cached_tokens": 0, "cache_creation_tokens": 7563},
}
_GPT_CACHE_READ = {
    "prompt_tokens": 7566,
    "completion_tokens": 4,
    "completion_tokens_details": {"reasoning_tokens": 0},
    "prompt_tokens_details": {"cached_tokens": 7563, "cache_creation_tokens": 0},
}


# --- Shapes not captured on dev, built from LiteLLM v1.111.1's Vertex usage mapping ---

# Cache creation reported only under prompt_tokens_details (no top-level mirror).
_CACHE_CREATION_DETAILS_ONLY = {
    "prompt_tokens": 1000,
    "completion_tokens": 5,
    "prompt_tokens_details": {"text_tokens": 1000, "cache_creation_tokens": 600},
}
# Gemini with an image part: image tokens sit outside text_tokens but inside prompt_tokens.
_GEMINI_IMAGE_UNCACHED = {
    "prompt_tokens": 9002,
    "completion_tokens": 5,
    "prompt_tokens_details": {"text_tokens": 7712, "image_tokens": 1290},
}
# Same, with an implicit cache hit smaller than the image: text_tokens + cache stays under the
# prompt total, so no overrun check can see that the cached part is inside text_tokens.
_GEMINI_IMAGE_IMPLICIT_CACHE_HIT = {
    "prompt_tokens": 4290,
    "completion_tokens": 5,
    "prompt_tokens_details": {
        "text_tokens": 3000,
        "image_tokens": 1290,
        "cached_tokens": 1024,
        "cached_tokens_details": {"text_tokens": 1024},
    },
    "cache_read_input_tokens": 1024,
}
# No cacheTokensDetails and a mostly-media cached prefix: LiteLLM nets the whole cache out of
# the text count, which goes negative.
_GEMINI_NEGATIVE_TEXT_TOKENS = {
    "prompt_tokens": 2056,
    "completion_tokens": 5,
    "prompt_tokens_details": {"text_tokens": -1000, "image_tokens": 2032, "cached_tokens": 1024},
    "cache_read_input_tokens": 1024,
}


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        pytest.param(
            _SONNET_CACHE_WRITE,
            {"base_input_tokens": 12, "cache_creation_input_tokens": 8332, "base_output_tokens": 5},
            id="sonnet-cache-write",
        ),
        pytest.param(
            _SONNET_CACHE_READ,
            {"base_input_tokens": 12, "cache_read_input_tokens": 8332, "base_output_tokens": 5},
            id="sonnet-cache-read",
        ),
        pytest.param(
            _OPUS_REASONING,
            {"base_input_tokens": 84, "base_output_tokens": 3, "reasoning_output_tokens": 57},
            id="opus-reasoning",
        ),
        pytest.param(
            _GEMINI_UNCACHED,
            {"base_input_tokens": 7712, "base_output_tokens": 1, "reasoning_output_tokens": 48},
            id="gemini",
        ),
        pytest.param(
            _GEMINI_IMPLICIT_CACHE_HIT,
            {
                "base_input_tokens": 2048,
                "cache_read_input_tokens": 5664,
                "base_output_tokens": 1,
                "reasoning_output_tokens": 57,
            },
            id="gemini-implicit-cache",
        ),
        pytest.param(
            _GPT_CACHE_WRITE,
            {"base_input_tokens": 3, "cache_creation_input_tokens": 7563, "base_output_tokens": 4},
            id="gpt-cache-write",
        ),
        pytest.param(
            _GPT_CACHE_READ,
            {"base_input_tokens": 3, "cache_read_input_tokens": 7563, "base_output_tokens": 4},
            id="gpt-cache-read",
        ),
        pytest.param(
            _CACHE_CREATION_DETAILS_ONLY,
            {"base_input_tokens": 400, "cache_creation_input_tokens": 600, "base_output_tokens": 5},
            id="cache-creation-details-only",
        ),
        pytest.param(
            _GEMINI_IMAGE_UNCACHED,
            {"base_input_tokens": 9002, "base_output_tokens": 5},
            id="gemini-image",
        ),
        pytest.param(
            _GEMINI_IMAGE_IMPLICIT_CACHE_HIT,
            {"base_input_tokens": 3266, "cache_read_input_tokens": 1024, "base_output_tokens": 5},
            id="gemini-image-implicit-cache",
        ),
        pytest.param(
            _GEMINI_NEGATIVE_TEXT_TOKENS,
            {"base_input_tokens": 1032, "cache_read_input_tokens": 1024, "base_output_tokens": 5},
            id="gemini-negative-text-tokens",
        ),
    ],
)
def test_billing_units_match_what_the_gateway_priced(usage, expected):
    """Every input token is billed once: base + cache_read + cache_creation = prompt_tokens."""
    bd = cl._billing_unit_breakdown(usage)
    assert bd == expected
    input_units = ("base_input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
    billed_input = sum(bd.get(k, 0) for k in input_units)
    assert billed_input == usage["prompt_tokens"]


def _record_kwargs(**overrides):
    """Minimal kwargs for _build_record with a billable usage + user attribution."""
    kwargs = {
        "model": "bedrock/anthropic.claude-3-5-sonnet",
        "litellm_params": {"metadata": {"spend_logs_metadata": {"user_sub": "u1"}}},
    }
    kwargs.update(overrides)
    return kwargs


def test_a_fused_embedding_bills_its_image_once():
    """gemini-embedding-2 counts the image inside prompt_tokens; the image is billed as an
    input_images unit, so its tokens must not stay in the base as well."""

    class _Resp:
        usage = {"prompt_tokens": 270, "prompt_tokens_details": {"text_tokens": 12, "image_tokens": 258}}

    kwargs = _record_kwargs(
        model="vertex_ai/gemini-embedding-2",
        custom_llm_provider="vertex_ai",
        input=["a product page", "data:image/png;base64,AAAA"],
    )
    rec = cl._build_record(kwargs, _Resp())
    assert rec is not None
    assert rec["billing_unit_breakdown"] == {"base_input_tokens": 12, "input_images": 1}


def test_provider_falls_back_to_deployment_prefix_when_unset():
    """No custom_llm_provider → derive it from the deployment id prefix so the record is priceable."""

    class _Resp:
        usage = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}

    rec = cl._build_record(_record_kwargs(), _Resp())
    assert rec is not None
    assert rec["provider"] == "bedrock"


def test_the_declared_service_reaches_the_record():
    """Console-backend says which of its own workloads a call was; without carrying it here
    the ingest can only fall back to deriving it from whichever id happens to be set."""

    class _Resp:
        usage = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}

    kwargs = _record_kwargs(
        litellm_params={"metadata": {"spend_logs_metadata": {"user_sub": "u1", "service": "console"}}}
    )
    rec = cl._build_record(kwargs, _Resp())
    assert rec is not None
    assert rec["service"] == "console"


def test_a_record_without_a_declared_service_carries_none():
    class _Resp:
        usage = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}

    rec = cl._build_record(_record_kwargs(), _Resp())
    assert rec is not None
    assert rec["service"] is None


def test_provider_uses_explicit_custom_llm_provider_when_present():
    class _Resp:
        usage = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}

    rec = cl._build_record(_record_kwargs(custom_llm_provider="anthropic"), _Resp())
    assert rec is not None
    assert rec["provider"] == "anthropic"


def test_unified_search_call_is_billed_one_request():
    """/v1/search/{tool} carries no token usage; without its own unit the record was dropped,
    so web-search spend never reached the usage rows. Shape as captured from v1.111.1."""

    class _SearchResponse:  # a SearchResponse has results, no usage
        results = [{"title": "t", "url": "https://example.com"}]

    kwargs = {
        "call_type": "asearch",
        "model": "searxng/search",
        "custom_llm_provider": "searxng",
        "input": ["musterkasse ceo", "musterkasse prämien"],
        "litellm_params": {
            "metadata": {"model_group": "web-search", "spend_logs_metadata": {"user_sub": "u1", "conversation_id": "c1"}}
        },
    }
    rec = cl._build_record(kwargs, _SearchResponse())
    assert rec is not None
    assert rec["billing_unit_breakdown"] == {"search_requests": 1}
    assert rec["model_name"] == "web-search"
    assert rec["provider"] == "searxng"
    assert rec["user_sub"] == "u1" and rec["conversation_id"] == "c1"


def test_unattributed_search_call_is_skipped():
    kwargs = {"call_type": "search", "model": "brave/search", "litellm_params": {"metadata": {}}}
    assert cl._build_record(kwargs, object()) is None


def test_estimate_counts_pretokenized_integer_input():
    # Pre-tokenized embedding input (list of token ids) counts one token per id, never $0.
    assert cl._estimate_text_token_units({"input": [[1, 2, 3, 4], [5, 6]]}) == 6


def test_estimate_text_input_still_uses_char_heuristic():
    assert cl._estimate_text_token_units({"input": "x" * 40}) == 10  # ceil(40 / 4)


def test_estimate_short_text_bills_at_least_one_token():
    # A 1-3 char input must not floor to 0 tokens and get billed $0 (ceil division).
    assert cl._estimate_text_token_units({"input": "ok"}) == 1
    assert cl._estimate_text_token_units({"input": "x"}) == 1
    assert cl._estimate_text_token_units({"input": "x" * 5}) == 2  # ceil(5 / 4)
    assert cl._estimate_text_token_units({"input": ""}) == 0  # genuinely empty → 0


def test_non_image_data_uri_is_billed_as_binary_input():
    # data:application/pdf / data:text are excluded from the char estimate; they must be
    # counted as a binary (input_images) part rather than billed nothing by both paths.
    assert (
        cl._estimate_text_token_units({"input": ["data:application/pdf;base64,AAAA"]})
        == 0
    )
    assert cl._count_image_inputs({"input": ["data:application/pdf;base64,AAAA"]}) == 1
    assert cl._count_image_inputs({"input": ["data:text/plain;base64,AAAA"]}) == 1
    # image data URIs and gs:// still count (unchanged behavior).
    assert (
        cl._count_image_inputs(
            {"input": ["data:image/png;base64,AAAA", "gs://bucket/x"]}
        )
        == 2
    )


# --- Bedrock structured-output schema sanitization ----------------------------------------


def test_force_additional_properties_false_on_flat_object():
    # The real-world failing case: a flat object (FinalResponseSchema shape) with no
    # additionalProperties. Bedrock requires it set to false.
    schema = {
        "type": "object",
        "properties": {"task_state": {"type": "string"}, "message": {"type": "string"}},
        "required": ["task_state", "message"],
    }
    cl._force_additional_properties_false(schema)
    assert schema["additionalProperties"] is False


def test_force_additional_properties_overrides_object_value():
    # Bedrock's exact complaint: additionalProperties is an object (e.g. an open map). Force false.
    schema = {
        "type": "object",
        "properties": {},
        "additionalProperties": {"type": "string"},
    }
    cl._force_additional_properties_false(schema)
    assert schema["additionalProperties"] is False


def test_force_additional_properties_preserves_explicit_bool():
    # A caller that deliberately set a boolean is left alone (both true and false).
    open_schema = {"type": "object", "properties": {}, "additionalProperties": True}
    cl._force_additional_properties_false(open_schema)
    assert open_schema["additionalProperties"] is True


def test_force_additional_properties_recurses_nested_and_defs():
    schema = {
        "type": "object",
        "properties": {
            "child": {"type": "object", "properties": {"x": {"type": "string"}}},
            "items": {"type": "array", "items": {"type": "object", "properties": {}}},
            "variant": {
                "anyOf": [{"type": "object", "properties": {}}, {"type": "null"}]
            },
        },
        "$defs": {
            "Nested": {"type": "object", "properties": {"y": {"type": "integer"}}}
        },
    }
    cl._force_additional_properties_false(schema)
    assert schema["additionalProperties"] is False
    assert schema["properties"]["child"]["additionalProperties"] is False
    assert schema["properties"]["items"]["items"]["additionalProperties"] is False
    assert schema["properties"]["variant"]["anyOf"][0]["additionalProperties"] is False
    assert schema["$defs"]["Nested"]["additionalProperties"] is False
    # the null branch and scalar leaves are untouched
    assert "additionalProperties" not in schema["properties"]["variant"]["anyOf"][1]


def test_force_additional_properties_object_detected_via_properties_without_type():
    # Some generators omit "type": "object" but include properties — still an object node.
    schema = {"properties": {"a": {"type": "string"}}}
    cl._force_additional_properties_false(schema)
    assert schema["additionalProperties"] is False


def test_sanitize_response_format_openai_shape():
    data = {
        "model": "claude-sonnet-4.6",
        "response_format": {
            "type": "json_schema",
            "json_schema": {
                "name": "FinalResponseSchema",
                "schema": {"type": "object", "properties": {"m": {"type": "string"}}},
            },
        },
    }
    cl._sanitize_response_format(data)
    assert (
        data["response_format"]["json_schema"]["schema"]["additionalProperties"]
        is False
    )


def test_sanitize_response_format_flat_schema_shape():
    # Tolerate the variant where the schema sits directly under response_format.schema.
    data = {
        "response_format": {
            "type": "json_schema",
            "schema": {"type": "object", "properties": {}},
        }
    }
    cl._sanitize_response_format(data)
    assert data["response_format"]["schema"]["additionalProperties"] is False


def test_sanitize_response_format_ignores_non_json_schema():
    for rf in ({"type": "json_object"}, {"type": "text"}, None, "json"):
        data = {"response_format": rf}
        cl._sanitize_response_format(data)  # must not raise
        assert data["response_format"] == rf


def test_pre_call_hook_mutates_and_returns_data():
    data = {
        "response_format": {
            "type": "json_schema",
            "json_schema": {
                "name": "S",
                "schema": {"type": "object", "properties": {}},
            },
        }
    }
    out = asyncio.run(
        cl.proxy_handler_instance.async_pre_call_hook(None, None, data, "completion")
    )
    assert out is data
    assert (
        data["response_format"]["json_schema"]["schema"]["additionalProperties"]
        is False
    )


def test_pre_call_hook_passthrough_without_response_format():
    data = {"model": "claude-sonnet-4.6", "messages": []}
    out = asyncio.run(
        cl.proxy_handler_instance.async_pre_call_hook(None, None, data, "completion")
    )
    assert out == {"model": "claude-sonnet-4.6", "messages": []}


# ---- cache_control stripping (gemini-format deployments) --------------------------------


def _gemini_kwargs(**overrides):
    """Deployment-hook kwargs as the router builds them: resolved deployment model id."""
    kwargs = {
        "model": "vertex_ai/gemini-3.5-flash",
        "messages": [
            {
                "role": "system",
                "content": [
                    {
                        "type": "text",
                        "text": "sys",
                        "cache_control": {"type": "ephemeral"},
                    }
                ],
            },
            {"role": "user", "content": "hi"},
        ],
    }
    kwargs.update(overrides)
    return kwargs


def _run_deployment_hook(kwargs):
    return asyncio.run(
        cl.proxy_handler_instance.async_pre_call_deployment_hook(kwargs, "acompletion")
    )


def test_strip_removes_part_level_marker_for_vertex_gemini():
    kwargs = _gemini_kwargs()
    out = _run_deployment_hook(kwargs)
    assert out is kwargs
    assert out["messages"][0]["content"][0] == {"type": "text", "text": "sys"}


def test_strip_removes_message_and_tool_level_markers():
    kwargs = _gemini_kwargs(
        messages=[
            {
                "role": "system",
                "content": "sys",
                "cache_control": {"type": "ephemeral"},
            },
        ],
        tools=[
            {
                "type": "function",
                "function": {"name": "t", "parameters": {}},
                "cache_control": {"type": "ephemeral"},
            }
        ],
    )
    out = _run_deployment_hook(kwargs)
    assert out["messages"][0] == {"role": "system", "content": "sys"}
    assert out["tools"][0] == {
        "type": "function",
        "function": {"name": "t", "parameters": {}},
    }


def test_strip_is_copy_on_write():
    """A fallback attempt to another provider must still see the original markers."""
    original_messages = _gemini_kwargs()["messages"]
    kwargs = {"model": "vertex_ai/gemini-3.5-flash", "messages": original_messages}
    out = _run_deployment_hook(kwargs)
    # the input list and its marked message dict are untouched
    assert "cache_control" in original_messages[0]["content"][0]
    # untouched entries are reused, not copied
    assert out["messages"][1] is original_messages[1]


def test_no_strip_for_bedrock_claude():
    kwargs = _gemini_kwargs(model="bedrock/eu.anthropic.claude-sonnet-4-6")
    out = _run_deployment_hook(kwargs)
    assert out is None
    assert "cache_control" in kwargs["messages"][0]["content"][0]


def test_no_strip_for_claude_on_vertex():
    """vertex_ai serves Claude too; its Anthropic transform honors cache_control natively."""
    kwargs = _gemini_kwargs(model="vertex_ai/claude-sonnet-4-6")
    assert _run_deployment_hook(kwargs) is None


def test_strip_for_google_ai_studio_provider_any_model():
    kwargs = _gemini_kwargs(model="gemini/gemini-3.5-flash")
    out = _run_deployment_hook(kwargs)
    assert out is not None
    assert "cache_control" not in out["messages"][0]["content"][0]


def test_explicit_custom_llm_provider_wins_over_prefix():
    kwargs = _gemini_kwargs(model="gemini-3.5-flash", custom_llm_provider="vertex_ai")
    out = _run_deployment_hook(kwargs)
    assert out is not None


def test_no_change_returns_none_for_gemini_without_markers():
    kwargs = _gemini_kwargs(
        messages=[{"role": "user", "content": "hi"}],
    )
    assert _run_deployment_hook(kwargs) is None


def test_strip_never_raises_on_odd_shapes():
    for kwargs in (
        {"model": "vertex_ai/gemini-3.5-flash", "messages": "not-a-list"},
        {"model": "vertex_ai/gemini-3.5-flash", "messages": [None, "x", 42]},
        {"model": "vertex_ai/gemini-3.5-flash"},
        {"model": None},
        {},
    ):
        assert _run_deployment_hook(kwargs) is None


# --- thinking off, per deployment -------------------------------------------------------


def _off_kwargs(model, **overrides):
    kwargs = {
        "model": model,
        "messages": [{"role": "user", "content": "hi"}],
        "reasoning_effort": "none",
    }
    kwargs.update(overrides)
    return kwargs


# ---- cache_control allowlist (ADR-0014) -------------------------------------------------
# The rule keeps markers only for deployments that speak Anthropic's idiom. These cover the
# inversion from the old denylist: everything unlisted now strips instead of forwarding.


def test_strip_for_azure_openai_deployment():
    """An OpenAI-format provider must never receive Anthropic cache_control markers — the
    old denylist forwarded them, and a fallback onto Azure would have carried them too."""
    kwargs = _gemini_kwargs(model="azure/gpt-4o-deployment")
    out = _run_deployment_hook(kwargs)
    assert out is not None
    assert "cache_control" not in out["messages"][0]["content"][0]


def test_strip_for_plain_openai_deployment():
    kwargs = _gemini_kwargs(model="openai/gpt-4o")
    assert _run_deployment_hook(kwargs) is not None


def test_strip_for_unknown_provider_fails_closed():
    """An unlisted provider loses caching rather than risking a rejected request."""
    kwargs = _gemini_kwargs(model="some-new-provider/some-model")
    assert _run_deployment_hook(kwargs) is not None


def test_no_strip_for_direct_anthropic_api():
    kwargs = _gemini_kwargs(model="anthropic/claude-sonnet-4-6")
    assert _run_deployment_hook(kwargs) is None


def test_no_strip_for_bedrock_converse_provider():
    kwargs = _gemini_kwargs(
        model="eu.anthropic.claude-sonnet-4-6", custom_llm_provider="bedrock_converse"
    )
    assert _run_deployment_hook(kwargs) is None


def test_strip_for_non_anthropic_bedrock_model():
    """Bedrock serves Titan and Llama too; only its Anthropic models honour the markers."""
    kwargs = _gemini_kwargs(model="bedrock/amazon.titan-embed-text-v2:0")
    assert _run_deployment_hook(kwargs) is not None


def test_bedrock_geographic_inference_profiles_keep_markers():
    """Geographic profiles prefix the id, so markers match as substrings, not prefixes."""
    for model in (
        "bedrock/eu.anthropic.claude-sonnet-4-6",
        "bedrock/us.anthropic.claude-sonnet-4-6",
        "bedrock/anthropic.claude-haiku-4-5-20251001-v1:0",
    ):
        assert _run_deployment_hook(_gemini_kwargs(model=model)) is None, model


# ---- startup resilience check (nannos#204) ----------------------------------------------


def test_num_retries_zero_is_flagged():
    warnings = cl.resilience_warnings({"litellm_settings": {"num_retries": 0}})
    assert any("num_retries is 0" in w for w in warnings)


def test_router_settings_num_retries_wins_over_litellm_settings():
    """router_settings is the proxy's routing-level home; a non-zero there is fine even if
    the legacy litellm_settings copy still says 0."""
    warnings = cl.resilience_warnings(
        {
            "router_settings": {"num_retries": 2, "cooldown_time": 30},
            "litellm_settings": {"num_retries": 0},
        }
    )
    assert warnings == []


def test_absent_num_retries_is_not_flagged():
    """Absent means LiteLLM's own default applies — that was never the bug."""
    assert not any(
        "num_retries" in w for w in cl.resilience_warnings({"litellm_settings": {"drop_params": True}})
    )
    assert cl.resilience_warnings({}) == []  # not a proxy config at all — nothing to say


def test_config_defined_fallbacks_are_flagged():
    warnings = cl.resilience_warnings(
        {"router_settings": {"num_retries": 2, "fallbacks": [{"a": ["b"]}]}}
    )
    assert any("drift" in w for w in warnings)


def test_resilience_warnings_tolerates_odd_shapes():
    for config in ({"router_settings": "nope"}, {"litellm_settings": []}, {"x": 1}):
        assert cl.resilience_warnings(config) == []


def test_config_check_never_raises_on_a_missing_file(caplog):
    cl._check_config_resilience("/definitely/not/a/path/config.yaml")


def test_shipped_settings_file_passes_its_own_check():
    """litellm-settings.yaml is the file deployments are told to copy — it must not itself
    trip the warning it exists to prevent."""
    yaml = pytest.importorskip("yaml")
    path = Path(__file__).resolve().parent.parent / "litellm-settings.yaml"
    config = yaml.safe_load(path.read_text())
    assert cl.resilience_warnings(config) == []
    assert config["router_settings"]["num_retries"] > 0
    assert config["litellm_settings"]["callbacks"] == "custom_logger.proxy_handler_instance"


# ---- thinking_blocks normalization (ADR-0014, review round 1) ----------------------------
# The app attaches signed thinking_blocks as a TOP-LEVEL message field, keyed on the requested
# alias' provider. Under failover the alias no longer names the serving provider, so the strip
# has to happen here, where the resolved deployment is known.


def _thinking_kwargs(**overrides):
    kwargs = {
        "model": "bedrock/eu.anthropic.claude-sonnet-4-6",
        "messages": [
            {"role": "user", "content": "hi"},
            {
                "role": "assistant",
                "content": "answer",
                "thinking_blocks": [
                    {"type": "thinking", "thinking": "reasoning", "signature": "sig"}
                ],
            },
        ],
    }
    kwargs.update(overrides)
    return kwargs


@pytest.mark.parametrize(
    "model",
    [
        "bedrock/eu.anthropic.claude-sonnet-5",
        "vertex_ai/claude-opus-5-5",
        "vertex_ai/gemini-3.5-flash",
        "bedrock/arn:aws:bedrock:eu-central-1:000000000000:application-inference-profile/x",
    ],
)
def test_an_unprobed_deployment_gets_the_effort_alone(model):
    # nannos#330: nothing is guessed from the model's name. A switch the caller sent is still
    # dropped — the switch is the deployment's (Gemini 3 400s on the pair, "Cannot specify both").
    out = _run_deployment_hook(_off_kwargs(model, thinking={"type": "disabled"}))
    assert "thinking" not in out
    assert out["reasoning_effort"] == "none"


def test_thinking_off_leaves_a_clean_unprobed_request_alone():
    assert _run_deployment_hook(_off_kwargs("bedrock/eu.anthropic.claude-sonnet-5")) is None


def test_a_real_effort_is_not_touched():
    kwargs = _off_kwargs(
        "bedrock/eu.anthropic.claude-sonnet-5", reasoning_effort="high"
    )
    assert _run_deployment_hook(kwargs) is None
    assert "thinking" not in kwargs


def test_thinking_off_and_cache_control_strip_compose():
    # Both fixes apply to one request — a deployment on a provider the allowlist does not know,
    # which strips markers (fail-closed) and still takes its recorded off-switch.
    out = _run_deployment_hook(
        _gemini_kwargs(
            model="some-new-provider/claude-x",
            reasoning_effort="none",
            model_info={"nannos_capabilities": {"thinking_off": "disabled"}},
        )
    )
    assert out["thinking"] == {"type": "disabled"}
    assert out["messages"][0]["content"][0] == {"type": "text", "text": "sys"}


def test_thinking_blocks_kept_for_anthropic_deployment():
    assert _run_deployment_hook(_thinking_kwargs()) is None


def test_thinking_blocks_stripped_on_failover_to_non_anthropic():
    """The failover attempt must not carry a field the fallback provider does not define —
    that would fail the very request the chain exists to save."""
    kwargs = _thinking_kwargs(model="azure/gpt-4o-deployment")
    out = _run_deployment_hook(kwargs)
    assert out is not None
    assert "thinking_blocks" not in out["messages"][1]
    assert out["messages"][1]["content"] == "answer"


def test_thinking_blocks_strip_is_copy_on_write():
    """The Anthropic attempt of the same request must still see its blocks."""
    original = _thinking_kwargs()["messages"]
    _run_deployment_hook({"model": "openai/gpt-4o", "messages": original})
    assert "thinking_blocks" in original[1]


def test_unresolvable_provider_on_an_anthropic_model_warns(caplog):
    """Fail-closed costs prompt caching at a 5-10x input multiple; it must not be silent."""
    with caplog.at_level("WARNING"):
        out = _run_deployment_hook(_gemini_kwargs(model="eu.anthropic.claude-sonnet-4-6"))
    assert out is not None  # stripped
    assert "provider could not be resolved" in caplog.text


def test_unresolvable_provider_on_a_non_anthropic_model_stays_quiet(caplog):
    with caplog.at_level("WARNING"):
        _run_deployment_hook(_gemini_kwargs(model="some-model"))
    assert "provider could not be resolved" not in caplog.text


def test_missing_cooldown_settings_warns():
    """A chain that is declared but never benches its sick deployment is failover in name only."""
    warnings = cl.resilience_warnings(
        {"litellm_settings": {"num_retries": 2}, "router_settings": {}}
    )
    assert any("allowed_fails" in w for w in warnings)


def test_cooldown_warning_silent_when_either_is_set():
    for router in ({"allowed_fails": 3}, {"cooldown_time": 30}, {"allowed_fails": 3, "cooldown_time": 30}):
        warnings = cl.resilience_warnings({"litellm_settings": {"num_retries": 2}, "router_settings": router})
        assert not any("allowed_fails" in w for w in warnings), router


# --- the probe's record on the serving deployment (nannos#318) --------------------------------
# Registration records what each deployment accepts under model_info.nannos_capabilities; the
# router copies that model_info onto every attempt's kwargs, so the hook reads the record of
# the deployment that actually serves — the fallback's own record on a failover attempt.


def _probed(model, caps, **overrides):
    kwargs = {
        "model": model,
        "messages": [{"role": "user", "content": "hi"}],
        "model_info": {"id": "dep", "nannos_capabilities": caps},
    }
    kwargs.update(overrides)
    return kwargs


@pytest.mark.parametrize(
    "model, caps, effort, thinking",
    [
        ("bedrock/eu.anthropic.claude-sonnet-5-5", {"thinking_off": "between_tools"}, "none", {"type": "between_tools"}),
        ("bedrock/eu.anthropic.claude-sonnet-5", {"thinking_off": "disabled"}, "none", {"type": "disabled"}),
        ("bedrock/eu.anthropic.claude-x", {"thinking_off": "none"}, "none", None),
        # nannos#330: an always-on deployment gets its measured floor — on Claude, "none" alone
        # would run at the DEFAULT effort with the thinking text omitted.
        ("bedrock/eu.anthropic.claude-opus-5-5", {"thinking_off": "always_on", "thinking_floor": "low"}, "low", None),
        ("vertex_ai/gemini-3.1-pro", {"thinking_off": "always_on", "thinking_floor": "minimal"}, "minimal", None),
        # Recorded before the floor was measured, or no level was accepted: the effort alone.
        ("vertex_ai/gemini-3.1-pro", {"thinking_off": "always_on"}, "none", None),
        # Every off request was refused (gpt-5 / o-series on OpenAI direct): a plain request.
        ("openai/gpt-5", {"thinking_off": "unsupported"}, None, None),
    ],
)
def test_thinking_off_follows_the_serving_deployments_record(model, caps, effort, thinking):
    kwargs = _probed(model, caps, reasoning_effort="none", thinking={"type": "enabled"})
    _run_deployment_hook(kwargs)
    assert kwargs.get("reasoning_effort") == effort
    assert kwargs.get("thinking") == thinking


def test_thinking_off_record_is_read_per_attempt():
    # A failover attempt carries the fallback's model_info; a Gemini fallback recorded as
    # `none` must not inherit the Claude primary's `disabled`.
    primary = _probed("bedrock/eu.anthropic.claude-sonnet-5", {"thinking_off": "disabled"}, reasoning_effort="none")
    assert _run_deployment_hook(primary)["thinking"] == {"type": "disabled"}
    fallback = _probed("vertex_ai/gemini-3.5-flash", {"thinking_off": "none"}, reasoning_effort="none")
    assert _run_deployment_hook(fallback) is None


@pytest.mark.parametrize("tool_choice", ["required", {"type": "function", "function": {"name": "f"}}])
def test_forced_tool_choice_is_downgraded_on_a_deployment_recorded_as_rejecting_it(tool_choice):
    out = _run_deployment_hook(
        _probed("bedrock/eu.anthropic.claude-sonnet-5-5", {"forced_tool_choice": False}, tool_choice=tool_choice)
    )
    assert out["tool_choice"] == "auto"


@pytest.mark.parametrize("caps", [{}, {"forced_tool_choice": True}])
def test_forced_tool_choice_is_left_to_litellm_when_not_recorded_unsupported(caps):
    # Unprobed (or recorded as fine): LiteLLM's own map-driven handling applies, untouched.
    kwargs = _probed("bedrock/eu.anthropic.claude-sonnet-5-5", caps, tool_choice="required")
    assert _run_deployment_hook(kwargs) is None
    assert kwargs["tool_choice"] == "required"


def test_record_fixes_compose_with_the_idiom_strip():
    # One Gemini fallback attempt: downgrade the forced choice, add no switch, strip markers.
    kwargs = _gemini_kwargs(
        reasoning_effort="none",
        tool_choice="required",
        model_info={"id": "dep", "nannos_capabilities": {"forced_tool_choice": False, "thinking_off": "none"}},
    )
    out = _run_deployment_hook(kwargs)
    assert out["tool_choice"] == "auto"
    assert "thinking" not in out
    assert out["messages"][0]["content"][0] == {"type": "text", "text": "sys"}


# --- probe traffic measures the deployment, not this hook ------------------------------------


def _probe(model, caps=None, **overrides):
    kwargs = _probed(model, caps or {}, **overrides)
    kwargs["metadata"] = {"nannos_probe": True, "user_api_key": "hash"}
    return kwargs


def test_a_re_probe_of_a_recorded_deployment_keeps_its_forced_tool_choice():
    # Without this, a deployment recorded as unable to force would have its forced probe
    # downgraded to `auto`, pass, and flip its own record to True on every Test.
    kwargs = _probe("bedrock/eu.anthropic.claude-sonnet-5-5", {"forced_tool_choice": False}, tool_choice="required")
    assert _run_deployment_hook(kwargs) is None
    assert kwargs["tool_choice"] == "required"


@pytest.mark.parametrize("switch", ["disabled", "between_tools"])
def test_a_probe_thinking_switch_is_sent_as_is_on_every_deployment(switch):
    for model, caps in (
        ("bedrock/eu.anthropic.claude-sonnet-5-5", {"thinking_off": "between_tools"}),
        ("vertex_ai/gemini-3.5-flash", {}),
        ("bedrock/eu.anthropic.claude-sonnet-5", {}),
    ):
        kwargs = _probe(model, caps, reasoning_effort="none", thinking={"type": switch})
        _run_deployment_hook(kwargs)
        assert kwargs["thinking"] == {"type": switch}, model


def test_a_probe_still_gets_the_idiom_strip():
    # The strip is about the wire format the provider defines, not about capability.
    kwargs = _gemini_kwargs(metadata={"nannos_probe": True})
    out = _run_deployment_hook(kwargs)
    assert out["messages"][0]["content"][0] == {"type": "text", "text": "sys"}


# --- thinking replay recorded as rejected ---------------------------------------------------


def test_thinking_blocks_are_stripped_on_a_deployment_recorded_as_rejecting_replay():
    kwargs = _thinking_kwargs(model_info={"id": "dep", "nannos_capabilities": {"thinking_replay": False}})
    original = kwargs["messages"]
    out = _run_deployment_hook(kwargs)
    assert "thinking_blocks" not in out["messages"][1]
    assert original[1]["thinking_blocks"]  # copy-on-write: the caller's list is intact


def test_thinking_blocks_are_kept_when_replay_is_recorded_fine_or_unknown():
    for caps in ({}, {"thinking_replay": True}, {"thinking_replay": None}):
        kwargs = _thinking_kwargs(model_info={"id": "dep", "nannos_capabilities": caps})
        assert _run_deployment_hook(kwargs) is None, caps
