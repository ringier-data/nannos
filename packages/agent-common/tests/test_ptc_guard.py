"""Unit tests for the PTC runtime risk-guard wrappers (ptc_guard)."""

from __future__ import annotations

import json
import types
from typing import Any

import pytest
from langchain_core.tools import BaseTool, StructuredTool, ToolException
from langgraph.prebuilt import ToolRuntime
from pydantic import BaseModel, Field

from agent_common.middleware import ptc_guard
from agent_common.middleware.ptc_guard import (
    HiddenToolsFromModelMiddleware,
    _inject_for_inner,
    _resolve_server_slug,
    annotate_need_credentials,
    approval_required_payload,
    rejection_payload,
    wrap_tool_for_ptc,
)


class _Args(BaseModel):
    path: str = Field(description="path")


def _make_inner(record: list[dict[str, Any]]) -> BaseTool:
    async def _inner(path: str) -> str:
        record.append({"path": path})
        return f"read:{path}"

    return StructuredTool.from_function(
        coroutine=_inner, name="read_file", description="read a file", args_schema=_Args
    )


def _make_runtime(
    *,
    bypass_rules: dict | None = None,
    tool_server_map: dict | None = None,
    risk_threshold: float | None = None,
) -> types.SimpleNamespace:
    context = types.SimpleNamespace(
        tool_bypass_rules=bypass_rules,
        tool_server_map=tool_server_map,
        tool_risk_cache=None,
        risk_threshold=risk_threshold,
    )
    return types.SimpleNamespace(context=context, state={}, store=None)


def _scorer(score: float, *, recorder: dict | None = None):
    async def _fn(tool_name, args, *, tool=None, cache=None, server_slug="_self"):
        if recorder is not None:
            recorder.update(
                {
                    "tool_name": tool_name,
                    "args": dict(args),
                    "server_slug": server_slug,
                    "tool": tool,
                }
            )
        return score, None

    return _fn


# ---------------------------------------------------------------------------
# approval_required_payload
# ---------------------------------------------------------------------------


def test_approval_payload_carries_tool_name_and_guidance():
    payload = approval_required_payload("write_file")
    assert payload["error"] == "human_approval_required"
    assert payload["tool"] == "write_file"
    assert "write_file" in payload["message"]
    assert "approval" in payload["message"].lower()


# ---------------------------------------------------------------------------
# wrap_tool_for_ptc: schema preservation
# ---------------------------------------------------------------------------


def test_wrapper_preserves_name_description_and_hides_runtime():
    inner = _make_inner([])
    wrapped = wrap_tool_for_ptc(inner, risk_scorer=_scorer(0.0))
    assert wrapped.name == "read_file"
    assert wrapped.description == "read a file"
    # The injected ``runtime`` must not be model-facing.
    assert set(wrapped.args.keys()) == {"path"}


def test_wrapper_marks_runtime_as_injected_arg():
    """Regression: ``from __future__ import annotations`` turns ``_guarded``'s
    ``runtime`` annotation into a string, which would make
    ``StructuredTool._injected_args_keys`` miss it. If that happens,
    ``BaseTool._parse_input`` strips the PTC-injected ``runtime`` and the inner
    tool crashes with a missing ``runtime`` argument."""
    inner = _make_inner([])
    wrapped = wrap_tool_for_ptc(inner, risk_scorer=_scorer(0.0))
    assert "runtime" in wrapped._injected_args_keys


async def test_arun_delivers_injected_runtime_to_guard(monkeypatch):
    """Regression: the real PTC bridge calls ``wrapped.arun({..., "runtime": rt})``.
    The wrapper reuses the inner tool's LLM-facing ``args_schema`` (no ``runtime``
    field), so ``runtime`` only survives ``BaseTool._parse_input`` if the wrapper
    recognises it as an injected arg. If stripped, ``_guarded`` receives
    ``runtime=None`` and the inner tool crashes with a missing ``runtime``.

    Asserts ``runtime`` reaches ``_guarded`` (and is forwarded to the inner via
    ``_inject_for_inner``) when invoked through the real ``arun`` path."""
    captured: dict[str, Any] = {}
    real_inject = ptc_guard._inject_for_inner

    def _spy(inner, kwargs, runtime):  # noqa: ANN001, ANN202
        captured["runtime"] = runtime
        return real_inject(inner, kwargs, runtime)

    monkeypatch.setattr(ptc_guard, "_inject_for_inner", _spy)

    record: list[dict] = []
    inner = _make_inner(record)  # inner takes only ``path``; no runtime needed
    wrapped = wrap_tool_for_ptc(inner, risk_scorer=None)
    rt = _make_runtime()

    out = await wrapped.arun({"path": "/tmp/x", "runtime": rt}, tool_call_id="c1")

    assert getattr(out, "content", out) == "read:/tmp/x"
    assert record == [{"path": "/tmp/x"}]
    # The injected runtime survived ``_parse_input`` and reached the guard.
    assert captured["runtime"] is rt


# ---------------------------------------------------------------------------
# wrap_tool_for_ptc: guard decision
# ---------------------------------------------------------------------------


async def test_high_score_returns_payload_and_does_not_execute():
    record: list[dict] = []
    inner = _make_inner(record)
    wrapped = wrap_tool_for_ptc(inner, risk_scorer=_scorer(0.9), default_risk_threshold=0.8)
    rt = _make_runtime()
    out = await wrapped.coroutine(runtime=rt, path="/etc/passwd")
    assert out["error"] == "human_approval_required"
    assert out["tool"] == "read_file"
    assert record == []  # inner never executed


async def test_low_score_executes_inner():
    record: list[dict] = []
    inner = _make_inner(record)
    seen: dict = {}
    wrapped = wrap_tool_for_ptc(inner, risk_scorer=_scorer(0.2, recorder=seen), default_risk_threshold=0.8)
    rt = _make_runtime()
    out = await wrapped.coroutine(runtime=rt, path="/tmp/x")
    assert out == "read:/tmp/x"
    assert record == [{"path": "/tmp/x"}]
    assert seen["tool_name"] == "read_file"
    assert seen["args"] == {"path": "/tmp/x"}
    assert seen["tool"] is inner
    assert seen["server_slug"] == "_self"


async def test_no_scorer_executes_without_guard():
    record: list[dict] = []
    inner = _make_inner(record)
    wrapped = wrap_tool_for_ptc(inner, risk_scorer=None)
    rt = _make_runtime()
    out = await wrapped.coroutine(runtime=rt, path="/tmp/y")
    assert out == "read:/tmp/y"
    assert record == [{"path": "/tmp/y"}]


async def test_scorer_exception_skips_guard_and_executes():
    record: list[dict] = []
    inner = _make_inner(record)

    async def _boom(*a, **k):
        raise RuntimeError("scorer down")

    wrapped = wrap_tool_for_ptc(inner, risk_scorer=_boom)
    rt = _make_runtime()
    out = await wrapped.coroutine(runtime=rt, path="/tmp/z")
    assert out == "read:/tmp/z"
    assert record == [{"path": "/tmp/z"}]


# ---------------------------------------------------------------------------
# wrap_tool_for_ptc: per-user bypass rules
# ---------------------------------------------------------------------------


async def test_bypass_all_skips_scoring_and_executes():
    record: list[dict] = []
    inner = _make_inner(record)
    seen: dict = {}
    wrapped = wrap_tool_for_ptc(inner, risk_scorer=_scorer(0.99, recorder=seen))
    rt = _make_runtime(bypass_rules={"read_file::_self": {"bypass_all": True}})
    out = await wrapped.coroutine(runtime=rt, path="/etc/shadow")
    assert out == "read:/etc/shadow"
    assert record == [{"path": "/etc/shadow"}]
    assert seen == {}  # scorer never consulted


async def test_bypass_pattern_match_skips_scoring():
    record: list[dict] = []
    inner = _make_inner(record)
    seen: dict = {}
    wrapped = wrap_tool_for_ptc(inner, risk_scorer=_scorer(0.99, recorder=seen))
    rt = _make_runtime(bypass_rules={"read_file::_self": {"bypass_patterns": {"path": ["/tmp/*"]}}})
    out = await wrapped.coroutine(runtime=rt, path="/tmp/ok")
    assert out == "read:/tmp/ok"
    assert seen == {}


async def test_bypass_pattern_non_match_still_guards():
    record: list[dict] = []
    inner = _make_inner(record)
    wrapped = wrap_tool_for_ptc(inner, risk_scorer=_scorer(0.99), default_risk_threshold=0.8)
    rt = _make_runtime(bypass_rules={"read_file::_self": {"bypass_patterns": {"path": ["/tmp/*"]}}})
    out = await wrapped.coroutine(runtime=rt, path="/etc/passwd")
    assert out["error"] == "human_approval_required"
    assert record == []


# ---------------------------------------------------------------------------
# wrap_tool_for_ptc: threshold override + server slug
# ---------------------------------------------------------------------------


async def test_per_request_threshold_override_allows_call():
    record: list[dict] = []
    inner = _make_inner(record)
    wrapped = wrap_tool_for_ptc(inner, risk_scorer=_scorer(0.9), default_risk_threshold=0.8)
    rt = _make_runtime(risk_threshold=0.95)  # raise bar above the 0.9 score
    out = await wrapped.coroutine(runtime=rt, path="/x")
    assert out == "read:/x"
    assert record == [{"path": "/x"}]


async def test_server_slug_resolved_from_context_map():
    seen: dict = {}
    inner = _make_inner([])
    wrapped = wrap_tool_for_ptc(inner, risk_scorer=_scorer(0.0, recorder=seen))
    rt = _make_runtime(tool_server_map={"read_file": "console"})
    await wrapped.coroutine(runtime=rt, path="/x")
    assert seen["server_slug"] == "console"


def test_resolve_server_slug_precedence():
    ctx = types.SimpleNamespace(tool_server_map={"t": "ctx_server"})
    assert _resolve_server_slug("t", ctx, {"t": "static_server"}) == "ctx_server"
    assert _resolve_server_slug("t", None, {"t": "static_server"}) == "static_server"
    assert _resolve_server_slug("t", None, None) == "_self"


def test_resolve_server_slug_falls_back_to_tool_metadata():
    """When neither context map nor static map has the tool, resolve from the
    tool's own metadata['server_name'] — mirrors ConditionalHITL so a tool scored
    inside eval keys under the same slug as at the model boundary (not '_self')."""

    class _T(BaseTool):
        name: str = "alloy-riad_delete_campaign_by_id"
        description: str = "x"

        def _run(self, *a, **k):  # pragma: no cover - not executed
            return None

    tool = _T(metadata={"server_name": "alloy-riad"})
    # No map anywhere → without the tool it would be _self; with it, the slug.
    assert _resolve_server_slug(tool.name, None, None) == "_self"
    assert _resolve_server_slug(tool.name, None, None, tool) == "alloy-riad"
    # A populated map still wins over metadata (higher precedence).
    ctx = types.SimpleNamespace(tool_server_map={tool.name: "from_ctx"})
    assert _resolve_server_slug(tool.name, ctx, None, tool) == "from_ctx"


# ---------------------------------------------------------------------------
# _inject_for_inner
# ---------------------------------------------------------------------------


def test_inject_for_inner_without_injected_args_is_passthrough():
    inner = _make_inner([])
    rt = _make_runtime()
    enriched = _inject_for_inner(inner, {"path": "/a"}, rt)  # type: ignore[arg-type]
    assert enriched == {"path": "/a"}


def test_inject_for_inner_forwards_runtime_when_declared():
    async def _needs_rt(runtime: ToolRuntime, path: str) -> str:
        return path

    inner = StructuredTool.from_function(coroutine=_needs_rt, name="rt_tool", description="d", args_schema=_Args)
    rt = _make_runtime()
    enriched = _inject_for_inner(inner, {"path": "/a"}, rt)  # type: ignore[arg-type]
    assert enriched["path"] == "/a"
    assert enriched["runtime"] is rt


# ---------------------------------------------------------------------------
# HiddenToolsFromModelMiddleware
# ---------------------------------------------------------------------------


class _FakeRequest:
    def __init__(self, tools: list[BaseTool]) -> None:
        self.tools = tools
        self.override_calls: list[dict] = []

    def override(self, **overrides):
        self.override_calls.append(overrides)
        new = _FakeRequest(overrides.get("tools", self.tools))
        return new


def test_hidden_middleware_strips_hidden_tools():
    a = _make_inner([])  # name read_file
    b = StructuredTool.from_function(coroutine=a.coroutine, name="write_file", description="d", args_schema=_Args)
    req = _FakeRequest([a, b])
    mw = HiddenToolsFromModelMiddleware({"read_file"})
    filtered = mw._filter(req)
    names = {t.name for t in filtered.tools}
    assert names == {"write_file"}


def test_hidden_middleware_noop_when_nothing_hidden():
    a = _make_inner([])
    req = _FakeRequest([a])
    mw = HiddenToolsFromModelMiddleware({"does_not_exist"})
    filtered = mw._filter(req)
    assert filtered is req  # unchanged, no override
    assert req.override_calls == []


# ---------------------------------------------------------------------------
# Per-turn collector + decision-aware guard
# ---------------------------------------------------------------------------


_TID = ptc_guard._PTC_DEFAULT_THREAD_ID


def _runtime_with_thread(thread_id: str) -> types.SimpleNamespace:
    rt = _make_runtime()
    rt.config = {"configurable": {"thread_id": thread_id}}
    return rt


def test_default_thread_id_constant_is_used_without_config():
    assert ptc_guard.resolve_ptc_thread_id(_make_runtime()) == _TID


def test_call_key_is_stable_and_arg_sensitive():
    k1 = ptc_guard._call_key("read_file", {"path": "/a"})
    k2 = ptc_guard._call_key("read_file", {"path": "/a"})
    k3 = ptc_guard._call_key("read_file", {"path": "/b"})
    assert k1 == k2
    assert k1 != k3


async def test_high_score_records_pending_when_turn_active():
    record: list[dict] = []
    inner = _make_inner(record)
    wrapped = wrap_tool_for_ptc(inner, risk_scorer=_scorer(0.9), default_risk_threshold=0.8)
    rt = _runtime_with_thread("t1")
    ptc_guard.begin_ptc_turn("t1")
    try:
        out = await wrapped.coroutine(runtime=rt, path="/etc/passwd")
        assert out["error"] == "human_approval_required"
        assert record == []  # inner not executed
        pending = ptc_guard.take_ptc_pending("t1")
        assert len(pending) == 1
        assert pending[0].tool_name == "read_file"
        assert pending[0].args == {"path": "/etc/passwd"}
        assert "edit" not in pending[0].allowed_actions
    finally:
        ptc_guard.end_ptc_turn("t1")


async def test_recorded_reject_decision_returns_rejection_payload():
    record: list[dict] = []
    inner = _make_inner(record)
    wrapped = wrap_tool_for_ptc(inner, risk_scorer=_scorer(0.9), default_risk_threshold=0.8)
    rt = _runtime_with_thread("t2")
    turn = ptc_guard.begin_ptc_turn("t2")
    try:
        call_key = ptc_guard._call_key("read_file", {"path": "/etc/passwd"})
        turn.decisions[call_key] = "reject"
        out = await wrapped.coroutine(runtime=rt, path="/etc/passwd")
        assert out["error"] == "human_rejected"
        assert record == []  # inner never executed on reject
    finally:
        ptc_guard.end_ptc_turn("t2")


async def test_recorded_approve_decision_executes_and_caches():
    record: list[dict] = []
    inner = _make_inner(record)
    wrapped = wrap_tool_for_ptc(inner, risk_scorer=_scorer(0.99), default_risk_threshold=0.8)
    rt = _runtime_with_thread("t3")
    turn = ptc_guard.begin_ptc_turn("t3")
    try:
        call_key = ptc_guard._call_key("read_file", {"path": "/etc/passwd"})
        turn.decisions[call_key] = "approve"
        out = await wrapped.coroutine(runtime=rt, path="/etc/passwd")
        assert out == "read:/etc/passwd"
        assert record == [{"path": "/etc/passwd"}]
        assert turn.results[call_key] == "read:/etc/passwd"

        # A second call within the same process execution hits the result cache.
        out2 = await wrapped.coroutine(runtime=rt, path="/etc/passwd")
        assert out2 == "read:/etc/passwd"
        assert record == [{"path": "/etc/passwd"}]  # inner not re-executed
    finally:
        ptc_guard.end_ptc_turn("t3")


async def test_low_score_caches_result_when_turn_active():
    record: list[dict] = []
    inner = _make_inner(record)
    wrapped = wrap_tool_for_ptc(inner, risk_scorer=_scorer(0.1), default_risk_threshold=0.8)
    rt = _runtime_with_thread("t4")
    turn = ptc_guard.begin_ptc_turn("t4")
    try:
        out = await wrapped.coroutine(runtime=rt, path="/data/a")
        assert out == "read:/data/a"
        call_key = ptc_guard._call_key("read_file", {"path": "/data/a"})
        assert turn.results[call_key] == "read:/data/a"
    finally:
        ptc_guard.end_ptc_turn("t4")


def test_apply_ptc_decisions_matches_by_id_not_position():
    """Per-call decisions are matched to pending by call_id, not by position.

    Repro for the observed swap: with ``Promise.all`` the eval's calls register
    concurrently, so the re-run's ``pending`` order can differ from the order the
    decisions were collected/displayed in. Here ``pending`` is [root, memories] but
    the decisions (aligned to the first-run order) are [memories=approve, root=reject].
    A positional zip would approve root and reject memories (the bug); by-id matching
    must approve memories and reject root.
    """
    from agent_common.core.graph_utils import _PTCToleranceCodeInterpreterMiddleware

    root = ptc_guard._call_key("ls", {"path": "/"})
    mem = ptc_guard._call_key("ls", {"path": "/memories/"})

    pending = [
        types.SimpleNamespace(call_key=root, tool_name="ls", server_slug="_self"),
        types.SimpleNamespace(call_key=mem, tool_name="ls", server_slug="_self"),
    ]
    # Client approved /memories and rejected / — decisions carry their call ids and
    # are deliberately ordered opposite to `pending`.
    decisions = [
        {"id": mem, "type": "approve"},
        {"id": root, "type": "reject"},
    ]
    turn = types.SimpleNamespace(decisions={})

    _PTCToleranceCodeInterpreterMiddleware._apply_ptc_decisions(turn, pending, decisions, context=None)

    assert turn.decisions[mem] == "approve"
    assert turn.decisions[root] == "reject"


def test_apply_ptc_decisions_positional_fallback_without_ids():
    """Legacy decisions (no ids) fall back to positional application."""
    from agent_common.core.graph_utils import _PTCToleranceCodeInterpreterMiddleware

    a = ptc_guard._call_key("ls", {"path": "/a"})
    b = ptc_guard._call_key("ls", {"path": "/b"})
    pending = [
        types.SimpleNamespace(call_key=a, tool_name="ls", server_slug="_self"),
        types.SimpleNamespace(call_key=b, tool_name="ls", server_slug="_self"),
    ]
    decisions = [{"type": "approve"}, {"type": "reject"}]
    turn = types.SimpleNamespace(decisions={})

    _PTCToleranceCodeInterpreterMiddleware._apply_ptc_decisions(turn, pending, decisions, context=None)

    assert turn.decisions[a] == "approve"
    assert turn.decisions[b] == "reject"


def test_apply_ptc_decisions_matches_scoped_ask_ids():
    """The PRIMARY arm: decisions echoing the ask id we actually stamped.

    The two tests above answer with a bare ``call_key`` — the compatibility arm for a
    client build predating ask ids. A current client echoes
    ``ask_id(call_key, ask_scope, ask_round)``, so that path needs its own coverage,
    again with the decisions ordered opposite to ``pending``.
    """
    from agent_common.core.graph_utils import _PTCToleranceCodeInterpreterMiddleware

    root = ptc_guard._call_key("ls", {"path": "/"})
    mem = ptc_guard._call_key("ls", {"path": "/memories/"})
    pending = [
        types.SimpleNamespace(call_key=root, tool_name="ls", server_slug="_self"),
        types.SimpleNamespace(call_key=mem, tool_name="ls", server_slug="_self"),
    ]
    decisions = [
        {"id": ptc_guard.ask_id(mem, "c1", 2), "type": "approve"},
        {"id": ptc_guard.ask_id(root, "c1", 2), "type": "reject"},
    ]
    turn = types.SimpleNamespace(decisions={}, reject_reasons={})

    _PTCToleranceCodeInterpreterMiddleware._apply_ptc_decisions(
        turn, pending, decisions, context=None, ask_scope="c1", ask_round=2
    )

    assert turn.decisions[mem] == "approve"
    assert turn.decisions[root] == "reject"


def test_apply_ptc_decisions_rejects_unmatched_instead_of_going_positional():
    """A PARTIAL id match must not flip the batch to positional alignment.

    ``executor._decisions_for_interrupt`` pads calls it has no answer for with id-less
    ``{"type": "reject"}`` placeholders, so a real approval can arrive alongside them.
    Falling back to position for the whole batch could then apply that approval to a
    call the human never saw — here, ordering the list opposite to ``pending`` would
    approve ``/`` when the human approved ``/memories/``. The unanswered call must
    simply be rejected.
    """
    from agent_common.core.graph_utils import _PTCToleranceCodeInterpreterMiddleware

    root = ptc_guard._call_key("ls", {"path": "/"})
    mem = ptc_guard._call_key("ls", {"path": "/memories/"})
    pending = [
        types.SimpleNamespace(call_key=root, tool_name="ls", server_slug="_self"),
        types.SimpleNamespace(call_key=mem, tool_name="ls", server_slug="_self"),
    ]
    decisions = [
        {"id": ptc_guard.ask_id(mem, "c1", 0), "type": "approve"},
        {"type": "reject"},  # id-less placeholder for the call with no answer
    ]
    turn = types.SimpleNamespace(decisions={}, reject_reasons={})

    _PTCToleranceCodeInterpreterMiddleware._apply_ptc_decisions(
        turn, pending, decisions, context=None, ask_scope="c1", ask_round=0
    )

    assert turn.decisions[mem] == "approve", "the id-bearing approval must land on its own call"
    assert turn.decisions[root] == "reject", "the unanswered call must fail closed, not borrow by position"
    assert "No approval decision was received" in turn.reject_reasons[root]


# ── Naming the tool behind a sandbox authorization error ────────────────────────
#
# A `need-credentials` raised by an MCP call made inside `eval` escapes as an
# `eval` failure, so the middleware that reads it saw only the sandbox tool. The
# user was asked to "authorize eval", and the agent, told `eval` had been
# declined, answered "github_get_me is not available in the current environment"
# — a false statement about a tool that merely lacks a credential.

NEED_CREDENTIALS = json.dumps(
    {
        "errorCode": "need-credentials",
        "authorizeUrl": "https://gatana.example/oauth/gt_x/begin",
        "message": "This tool requires secondary authorization.",
    }
)


def test_annotate_need_credentials_names_the_inner_tool_and_server():
    annotated = annotate_need_credentials(ToolException(NEED_CREDENTIALS), "github_get_me", "github")
    payload = json.loads(str(annotated))
    assert payload["tool"] == "github_get_me"
    assert payload["service"] == "github"
    # Everything the detector already keys on survives untouched.
    assert payload["errorCode"] == "need-credentials"
    assert payload["authorizeUrl"] == "https://gatana.example/oauth/gt_x/begin"


def test_annotate_need_credentials_does_not_overwrite_a_named_producer():
    original = json.dumps({"errorCode": "need-credentials", "tool": "real_tool", "service": "real_service"})
    payload = json.loads(str(annotate_need_credentials(ToolException(original), "wrapper", "wrapper_slug")))
    assert (payload["tool"], payload["service"]) == ("real_tool", "real_service")


def test_annotate_leaves_an_unnamed_server_alone():
    payload = json.loads(str(annotate_need_credentials(ToolException(NEED_CREDENTIALS), "github_get_me", None)))
    assert "service" not in payload


@pytest.mark.parametrize(
    "exc",
    [
        ToolException("plain failure"),
        ToolException('{"errorCode":"rate-limited"}'),
        ToolException('not json but mentions need-credentials and "errorCode"'),
        ValueError("not even a tool exception"),
    ],
)
def test_annotate_returns_anything_else_untouched(exc):
    """Best effort only: it must never swallow or reshape another error."""
    assert annotate_need_credentials(exc, "github_get_me", "github") is exc


def test_rejection_payload_carries_the_reason():
    payload = rejection_payload("github_get_me", "The user skipped the authorization this call needs.")
    assert payload["error"] == "human_rejected"
    assert payload["message"].startswith("The user skipped the authorization")
    assert "github_get_me" in payload["message"]


def test_rejection_payload_without_a_reason_is_unchanged():
    assert rejection_payload("github_get_me")["message"].startswith("Tool 'github_get_me' was not approved")


# ---------------------------------------------------------------------------
# Rate limits and identical-call loops inside ``eval`` (#211)
# ---------------------------------------------------------------------------

_GITHUB_RATE_LIMIT = (
    "Error calling tool search_issues on server github: failed to search issues: GET "
    "https://api.example.com/search/issues?q=x: 403 API rate limit exceeded for user ID 1."
)
_GATEWAY_THROTTLE = "Error: Streamable HTTP error: Error POSTing to endpoint: too many requests"


def _make_raising_inner(exc: Exception, record: list[dict[str, Any]]) -> BaseTool:
    async def _inner(path: str) -> str:
        record.append({"path": path})
        raise exc

    return StructuredTool.from_function(coroutine=_inner, name="search_issues", description="search", args_schema=_Args)


@pytest.mark.parametrize(
    "text",
    [_GITHUB_RATE_LIMIT, _GATEWAY_THROTTLE, "HTTP 429 Too Many Requests", "secondary rate-limit hit", "ratelimit"],
)
def test_is_rate_limit_error_recognises_provider_and_gateway_wording(text):
    assert ptc_guard.is_rate_limit_error(text)


@pytest.mark.parametrize(
    "text",
    [
        "403 Forbidden: insufficient scope",
        "404 Not Found",
        "",
        "timeout",
        # ``429`` inside a longer number is not a status code.
        "GET https://api.example.com/repos/o/r/issues/4291: 404 Not Found []",
        "request-id 8F4297AA: permission denied",
        # Echoed standard headers are not a quota error.
        "403 Forbidden: insufficient scope (x-ratelimit-remaining: 4999)",
        "404 Not Found; headers: X-RateLimit-Reset=1700000000",
    ],
)
def test_is_rate_limit_error_ignores_other_failures(text):
    assert not ptc_guard.is_rate_limit_error(text)


async def test_rate_limited_inner_call_returns_terminal_payload_instead_of_raising():
    """A quota error comes back as a value the program can read, not a throw it will retry."""
    record: list[dict] = []
    wrapped = wrap_tool_for_ptc(_make_raising_inner(ToolException(_GITHUB_RATE_LIMIT), record), risk_scorer=None)
    out = await wrapped.coroutine(runtime=_make_runtime(), path="q")
    assert out["error"] == "rate_limited"
    assert out["tool"] == "search_issues"
    assert "do not" in out["message"].lower() or "stop calling" in out["message"].lower()
    assert "403 API rate limit exceeded" in out["detail"]
    assert record == [{"path": "q"}]


async def test_gateway_throttle_is_a_rate_limit_too():
    record: list[dict] = []
    wrapped = wrap_tool_for_ptc(_make_raising_inner(ToolException(_GATEWAY_THROTTLE), record), risk_scorer=None)
    out = await wrapped.coroutine(runtime=_make_runtime(), path="q")
    assert out["error"] == "rate_limited"


async def test_rate_limited_payload_is_cached_for_the_turn():
    """Within one eval turn the same call is not sent to the provider again."""
    record: list[dict] = []
    wrapped = wrap_tool_for_ptc(
        _make_raising_inner(ToolException(_GITHUB_RATE_LIMIT), record), risk_scorer=_scorer(0.1)
    )
    rt = _runtime_with_thread("t-rl")
    ptc_guard.begin_ptc_turn("t-rl")
    try:
        first = await wrapped.coroutine(runtime=rt, path="q")
        second = await wrapped.coroutine(runtime=rt, path="q")
    finally:
        ptc_guard.end_ptc_turn("t-rl")
    assert first["error"] == second["error"] == "rate_limited"
    assert record == [{"path": "q"}]


async def test_other_tool_exceptions_still_raise():
    record: list[dict] = []
    wrapped = wrap_tool_for_ptc(_make_raising_inner(ToolException("404 Not Found"), record), risk_scorer=None)
    with pytest.raises(ToolException, match="404"):
        await wrapped.coroutine(runtime=_make_runtime(), path="q")


def _loop_policy(**kwargs):
    from agent_common.middleware.loop_detection_middleware import RepeatedToolCallMiddleware

    kwargs.setdefault("max_tool_repeats", None)
    return RepeatedToolCallMiddleware(**kwargs)


async def test_identical_inner_call_is_refused_by_the_stacks_loop_policy():
    """The PTC guard applies the *same* ``RepeatedToolCallMiddleware`` — same thresholds, same
    history, same wording — to a call a program makes inside ``eval``."""
    policy = _loop_policy(max_repeats=3)
    record: list[dict] = []
    wrapped = wrap_tool_for_ptc(_make_inner(record), risk_scorer=None, loop_detection=policy)
    rt = _runtime_with_thread("t-loop")
    same = policy._hash_args({"path": "/same"})

    turn = ptc_guard.begin_ptc_turn("t-loop")
    try:
        for _ in range(3):
            assert await wrapped.coroutine(runtime=rt, path="/same") == "read:/same"
        refused = await wrapped.coroutine(runtime=rt, path="/same")
        assert refused["error"] == "repeated_call"
        assert refused["tool"] == "read_file"
        # Byte-identical to what the model gets when it makes the call directly.
        assert refused["message"].startswith("BLOCKED: 'read_file' — Tool 'read_file' called 3 times with identical")
        assert "Do NOT retry with the same arguments" in refused["message"]
        assert len(record) == 3  # the refused call never ran
        # Different arguments are a different call — and a blocked call is recorded too.
        assert await wrapped.coroutine(runtime=rt, path="/other") == "read:/other"
        assert turn.tool_call_history == {
            "eval:read_file": [same, same, same, same, policy._hash_args({"path": "/other"})]
        }
    finally:
        ptc_guard.end_ptc_turn("t-loop")

    # The durable copy is the loop middleware's own state: a turn seeded with the thread's
    # history continues it, an empty seed starts over.
    turn = ptc_guard.begin_ptc_turn("t-loop")
    turn.tool_call_history = {"eval:read_file": [same, same, same]}
    try:
        assert (await wrapped.coroutine(runtime=rt, path="/same"))["error"] == "repeated_call"
    finally:
        ptc_guard.end_ptc_turn("t-loop")
    turn = ptc_guard.begin_ptc_turn("t-loop")
    try:
        assert await wrapped.coroutine(runtime=rt, path="/same") == "read:/same"
    finally:
        ptc_guard.end_ptc_turn("t-loop")

    # Outside an eval turn there is no history to judge against: the check is inert.
    for _ in range(5):
        assert await wrapped.coroutine(runtime=rt, path="/same") == "read:/same"


async def test_no_loop_policy_means_no_loop_check():
    """Without a ``RepeatedToolCallMiddleware`` in the stack the guard adds none of its own."""
    record: list[dict] = []
    wrapped = wrap_tool_for_ptc(_make_inner(record), risk_scorer=None)
    rt = _runtime_with_thread("t-none")
    turn = ptc_guard.begin_ptc_turn("t-none")
    try:
        for _ in range(8):
            assert await wrapped.coroutine(runtime=rt, path="/same") == "read:/same"
        assert turn.tool_call_history == {}
    finally:
        ptc_guard.end_ptc_turn("t-none")


async def test_loop_policy_configuration_governs_the_ptc_path():
    """Configure the middleware and the PTC path follows for the rules that describe a program's
    calls: ``max_repeats``, ``window_size``, the tool filter. The same-tool cap is the one rule that
    does not — it counts model turns, and a program iterating over distinct items is one turn."""
    record: list[dict] = []
    policy = _loop_policy(max_repeats=2, max_tool_repeats=3, window_size=10)
    wrapped = wrap_tool_for_ptc(_make_inner(record), risk_scorer=None, loop_detection=policy)
    rt = _runtime_with_thread("t-cfg")
    turn = ptc_guard.begin_ptc_turn("t-cfg")
    try:
        # A bulk loop over 12 distinct items — the pattern PTC exists for — is not a loop.
        for i in range(12):
            assert await wrapped.coroutine(runtime=rt, path=f"/p{i}") == f"read:/p{i}"
        # ...while the identical-arguments rule still binds, with the configured threshold
        # (``/p0`` has left the window by now, so it starts over: two allowed, the third blocked).
        assert await wrapped.coroutine(runtime=rt, path="/p0") == "read:/p0"
        assert await wrapped.coroutine(runtime=rt, path="/p0") == "read:/p0"
        assert (await wrapped.coroutine(runtime=rt, path="/p0"))["error"] == "repeated_call"
        # Program calls live under their own key: the model boundary's same-tool count for
        # *direct* calls to read_file is untouched, so the loop above cannot prime a block.
        assert set(turn.tool_call_history) == {"eval:read_file"}
        direct = policy.evaluate("read_file", {"path": "/direct"}, turn.tool_call_history.get("read_file", []))
        assert not direct.blocked
    finally:
        ptc_guard.end_ptc_turn("t-cfg")

    # The tool filter is shared too: a policy scoped to another tool ignores this one.
    policy = _loop_policy(tool_name="write_file", max_repeats=1)
    wrapped = wrap_tool_for_ptc(_make_inner(record), risk_scorer=None, loop_detection=policy)
    rt = _runtime_with_thread("t-cfg2")
    turn = ptc_guard.begin_ptc_turn("t-cfg2")
    try:
        for _ in range(3):
            assert await wrapped.coroutine(runtime=rt, path="/same") == "read:/same"
        assert turn.tool_call_history == {}
    finally:
        ptc_guard.end_ptc_turn("t-cfg2")


async def test_identical_call_threshold_applies_on_the_guarded_path_too():
    """Within one eval turn the per-turn result cache already dedups an identical low-risk call, so
    the rule is about the same call re-issued on *successive* eval turns — each seeded from the
    history the previous one wrote to state."""
    policy = _loop_policy(max_repeats=2)
    record: list[dict] = []
    wrapped = wrap_tool_for_ptc(_make_inner(record), risk_scorer=_scorer(0.1), loop_detection=policy)
    rt = _runtime_with_thread("t-loop2")
    history: dict[str, list[str]] = {}

    async def eval_turn():
        turn = ptc_guard.begin_ptc_turn("t-loop2")
        turn.tool_call_history = {k: list(v) for k, v in history.items()}
        try:
            return await wrapped.coroutine(runtime=rt, path="/same")
        finally:
            history.clear()
            history.update(turn.tool_call_history)
            ptc_guard.end_ptc_turn("t-loop2")

    assert await eval_turn() == "read:/same"
    assert await eval_turn() == "read:/same"
    assert (await eval_turn())["error"] == "repeated_call"
    assert len(record) == 2


def test_resolve_thread_id_falls_back_to_langgraph_config(monkeypatch):
    """``after_agent`` gets a Runtime without ``config``; it must still key like the guard."""
    monkeypatch.setattr(ptc_guard, "get_config", lambda: {"configurable": {"thread_id": "from-ctx"}})
    assert ptc_guard.resolve_ptc_thread_id(types.SimpleNamespace()) == "from-ctx"
    # An explicit runtime config still wins.
    assert ptc_guard.resolve_ptc_thread_id(_runtime_with_thread("explicit")) == "explicit"


async def test_hitl_round_trips_do_not_consume_the_repeat_budget():
    """Only calls that reach the inner tool are judged and recorded: a pending approval, its interrupt
    replay and a recorded rejection all leave the history alone (the reviewer's approval-round
    accounting). Each phase is its own eval turn seeded from the previous one, as the middleware
    does from state."""
    policy = _loop_policy(max_repeats=1)
    record: list[dict] = []
    wrapped = wrap_tool_for_ptc(
        _make_inner(record), risk_scorer=_scorer(0.9), default_risk_threshold=0.8, loop_detection=policy
    )
    rt = _runtime_with_thread("t-hitl")
    call_key = ptc_guard._call_key("read_file", {"path": "/etc/passwd"})
    history: dict[str, list[str]] = {}

    async def phase(decision: str | None):
        turn = ptc_guard.begin_ptc_turn("t-hitl")
        turn.tool_call_history = {k: list(v) for k, v in history.items()}
        if decision:
            turn.decisions[call_key] = decision
        try:
            return await wrapped.coroutine(runtime=rt, path="/etc/passwd")
        finally:
            history.clear()
            history.update(turn.tool_call_history)
            ptc_guard.end_ptc_turn("t-hitl")

    # Probe run: recorded as pending, not executed, not judged. Interrupt replay: same again.
    assert (await phase(None))["error"] == "human_approval_required"
    assert (await phase(None))["error"] == "human_approval_required"
    assert history == {}

    # The human approves: the call executes exactly once and is the first recorded occurrence.
    assert await phase("approve") == "read:/etc/passwd"
    assert record == [{"path": "/etc/passwd"}]
    assert history == {"eval:read_file": [policy._hash_args({"path": "/etc/passwd"})]}

    # A rejection is not recorded either.
    assert (await phase("reject"))["error"] == "human_rejected"
    assert history == {"eval:read_file": [policy._hash_args({"path": "/etc/passwd"})]}


# The LiteLLM proxy's upstream-auth error names no server and no URL; inside `eval`
# the server is known, so it leaves as the Nannos envelope with both filled in.
_LITELLM_AUTH_ERROR = "Error: upstream authentication required (HTTP 401)"


def test_annotate_turns_a_litellm_error_into_the_nannos_envelope(monkeypatch):
    from ringier_a2a_sdk.auth.need_credentials import detect_need_credentials

    monkeypatch.setenv("CONSOLE_FRONTEND_URL", "https://console.example")
    monkeypatch.delenv("NEED_CREDENTIALS_CONNECT_URL_TEMPLATE", raising=False)
    monkeypatch.delenv("TOOL_GATEWAYS", raising=False)
    annotated = annotate_need_credentials(ToolException(_LITELLM_AUTH_ERROR), "github-get_me", "github")
    assert isinstance(annotated, ToolException)
    # Read back by the outer middleware even though `eval` is all it sees, and
    # whatever status the eval result carries.
    nc = detect_need_credentials(str(annotated), tool="eval")
    assert (nc.server, nc.tool) == ("github", "github-get_me")
    assert nc.connect_url == "https://console.example/api/v1/connections/github/authorize"


def test_annotate_does_not_name_the_self_slug():
    from ringier_a2a_sdk.auth.need_credentials import detect_need_credentials

    annotated = annotate_need_credentials(ToolException(_LITELLM_AUTH_ERROR), "local_tool", "_self")
    assert detect_need_credentials(str(annotated)).server == ""


def test_annotate_carries_a_nannos_need_credentials_error():
    from ringier_a2a_sdk.auth.need_credentials import NeedCredentials, NeedCredentialsError, detect_need_credentials

    nc = NeedCredentials(server="", reason="not_connected", holder="nannos")
    annotated = annotate_need_credentials(NeedCredentialsError(nc), "github_get_me", "github")
    found = detect_need_credentials(str(annotated))
    assert (found.server, found.tool, found.reason.value) == ("github", "github_get_me", "not_connected")


def test_annotate_names_the_upstream_tool_from_the_inner_tool_ref(monkeypatch):
    from ringier_a2a_sdk.auth.need_credentials import detect_need_credentials

    monkeypatch.setenv("CONSOLE_FRONTEND_URL", "https://console.example")
    monkeypatch.delenv("NEED_CREDENTIALS_CONNECT_URL_TEMPLATE", raising=False)
    monkeypatch.delenv("TOOL_GATEWAYS", raising=False)
    inner = StructuredTool.from_function(
        func=lambda: "x", name="alloy-riad_getHealth", description="d", metadata={"tool_ref": "alloy-riad/getHealth"}
    )
    annotated = annotate_need_credentials(ToolException(_LITELLM_AUTH_ERROR), inner.name, "stale", inner)
    nc = detect_need_credentials(str(annotated), tool="eval")
    assert (nc.server, nc.tool) == ("alloy-riad", "getHealth")
    assert nc.connect_url == "https://console.example/api/v1/connections/alloy-riad/authorize"


def test_an_always_allow_inside_the_code_interpreter_is_keyed_by_the_tools_ref():
    """The reader keys a LiteLLM tool (``github-get_me``) by its ToolRef; the writer must too, or
    "always allow" is saved under a key nothing ever looks up."""
    from agent_common.core.graph_utils import _PTCToleranceCodeInterpreterMiddleware
    from agent_common.core.tool_gateways import TOOL_REF_METADATA_KEY

    tool = types.SimpleNamespace(name="github-get_me", metadata={TOOL_REF_METADATA_KEY: "github/get_me"})
    key = ptc_guard._call_key("github-get_me", {})
    pending = [types.SimpleNamespace(call_key=key, tool_name="github-get_me", server_slug="github", tool=tool)]
    context = types.SimpleNamespace(tool_bypass_rules={}, _pending_bypass_rules=[])
    turn = types.SimpleNamespace(decisions={})
    _PTCToleranceCodeInterpreterMiddleware._apply_ptc_decisions(
        turn, pending, [{"id": key, "type": "approve", "bypass": True, "bypass_all": True}], context=context
    )
    assert "get_me::github" in context.tool_bypass_rules
