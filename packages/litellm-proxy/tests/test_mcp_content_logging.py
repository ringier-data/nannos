"""What the proxy logs of an MCP tool call (ADR-0018 Amendment 3).

Default: metadata only (no arguments, no result, a tool error's text reduced to its code).
A server in a debug session: arguments and result text with PII and secrets masked. Only the
LOGGED copy changes: the arguments the tool receives are never touched.

Run like test_custom_logger.py (litellm stubbed, so only our own redaction patterns apply):

    uv run --project ../agent-common pytest tests/test_mcp_content_logging.py
"""

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_custom_logger  # noqa: E402,F401  (installs the litellm stubs)

import custom_logger as cl  # noqa: E402

ARGS = {"query": "Zebra-4711", "email": "anna.muster@example.ch", "nested": {"api_key": "sk-abc", "n": 3}}


def _metadata() -> dict:
    return {
        "name": "search",
        "arguments": ARGS,
        "mcp_server_name": "github",
        "namespaced_tool_name": "github/search",
    }


class _Logging:
    def __init__(self) -> None:
        self.model_call_details = {"mcp_tool_call_metadata": _metadata()}


class _Policy(cl.ContentLoggingPolicy):
    def __init__(self, sessions: dict[str, float], now: float = 1000.0) -> None:
        async def fetch():
            return sessions

        super().__init__(fetch, ttl=30, clock=lambda: self.now)
        self.now = now


def test_default_logs_no_arguments_and_leaves_the_call_alone():
    original = _metadata()
    logged = cl.logged_mcp_metadata(original, None)
    assert logged["arguments"] == {} and logged["content_logging"] == "off"
    assert logged["namespaced_tool_name"] == "github/search"
    assert original["arguments"] is ARGS and ARGS["query"] == "Zebra-4711", "the call's arguments are untouched"


def test_debug_masks_pii_and_secrets():
    logged = cl.logged_mcp_metadata(_metadata(), 2000.0)
    args = logged["arguments"]
    assert logged["content_logging"] == "debug_redacted" and logged["content_logging_until"].startswith("1970-")
    assert args["query"] == "Zebra-4711", "plain content is kept"
    assert "example.ch" not in args["email"]
    assert args["nested"]["api_key"] == "[redacted]", "a secret-named key is masked whatever its value"
    assert args["nested"]["n"] == 3
    assert ARGS["email"] == "anna.muster@example.ch", "the call's arguments are untouched"


@pytest.mark.parametrize(
    "text",
    [
        "call +41 79 123 45 67 now",
        "IBAN CH93 0076 2011 6238 5295 7",
        "AHV 756.1234.5678.97",
        "card 4111 1111 1111 1111",
        "Authorization: Bearer abcdefghijklmnop",
        "jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTYifQ.c2lnbmF0dXJlLXZhbHVl",
    ],
)
def test_debug_masks_common_identifiers(text):
    assert "[redacted]" in cl.redact_content(text)


def test_long_content_is_cut():
    out = cl.redact_content("x" * (cl._CONTENT_MAX_CHARS + 50))
    assert out.endswith("[50 more characters]")


def test_server_of_a_call_is_its_litellm_name():
    assert cl.mcp_server_of({"namespaced_tool_name": "demo_oauth/whoami"}) == "demo_oauth"
    assert cl.mcp_server_of({"mcp_server_name": "hello"}) == "hello"
    assert cl.mcp_server_of({}) is None


def test_scrub_replaces_the_logged_metadata_with_a_new_dict():
    logging_obj = _Logging()
    original = logging_obj.model_call_details["mcp_tool_call_metadata"]
    asyncio.run(cl.scrub_mcp_logging(logging_obj, _Policy({})))
    logged = logging_obj.model_call_details["mcp_tool_call_metadata"]
    assert logged is not original and logged["arguments"] == {}
    assert original["arguments"] is ARGS


def test_scrub_runs_once():
    logging_obj = _Logging()
    asyncio.run(cl.scrub_mcp_logging(logging_obj, _Policy({"github": 2000.0})))
    first = logging_obj.model_call_details["mcp_tool_call_metadata"]
    asyncio.run(cl.scrub_mcp_logging(logging_obj, _Policy({})))
    assert logging_obj.model_call_details["mcp_tool_call_metadata"] is first


def test_a_debug_session_covers_its_server_until_it_ends():
    policy = _Policy({"github": 1100.0})
    assert asyncio.run(policy.debug_until("github")) == 1100.0
    assert asyncio.run(policy.debug_until("hello")) is None
    policy.now = 1100.0
    assert asyncio.run(policy.debug_until("github")) is None, "ends on time, without a refresh"


def test_a_failed_refresh_keeps_the_last_answer_and_sessions_still_end():
    answers = [{"github": 1100.0}]

    async def fetch():
        if answers:
            return answers.pop()
        raise RuntimeError("console-backend down")

    clock = {"now": 1000.0}
    policy = cl.ContentLoggingPolicy(fetch, ttl=30, clock=lambda: clock["now"])
    assert asyncio.run(policy.debug_until("github")) == 1100.0
    clock["now"] = 1050.0  # stale: refresh fails
    assert asyncio.run(policy.debug_until("github")) == 1100.0
    clock["now"] = 1101.0
    assert asyncio.run(policy.debug_until("github")) is None


def test_a_policy_failure_drops_the_arguments():
    class _Broken(cl.ContentLoggingPolicy):
        async def debug_until(self, server):
            raise RuntimeError("boom")

    logging_obj = _Logging()
    asyncio.run(cl.scrub_mcp_logging(logging_obj, _Broken(lambda: None)))
    assert logging_obj.model_call_details["mcp_tool_call_metadata"]["arguments"] == {}


class _Text:
    type = "text"

    def __init__(self, text: str) -> None:
        self.text = text


class _Response:
    def __init__(self, blocks) -> None:
        self.mcp_tool_call_response = blocks


def test_a_debug_sessions_result_text_is_logged_masked():
    details = {"mcp_tool_call_metadata": cl.logged_mcp_metadata(_metadata(), 2000.0)}
    cl.record_mcp_result(details, _Response([_Text("found anna.muster@example.ch"), {"type": "image"}]))
    result = details["mcp_tool_call_metadata"]["result"]
    assert result[0].startswith("found ") and "example.ch" not in result[0]
    assert result[1] == "[image block not logged]"


def test_no_result_is_logged_by_default():
    details = {"mcp_tool_call_metadata": cl.logged_mcp_metadata(_metadata(), None)}
    cl.record_mcp_result(details, _Response([_Text("secret result")]))
    assert "result" not in details["mcp_tool_call_metadata"]


class MCPToolResultError(Exception):
    pass


def _request_for(metadata: dict) -> dict:
    logging_obj = _Logging()
    logging_obj.model_call_details["mcp_tool_call_metadata"] = metadata
    return {"litellm_logging_obj": logging_obj}


def test_a_tool_errors_text_keeps_only_its_code_by_default():
    exc = MCPToolResultError("MCP error -32602: no customer anna.muster@example.ch")
    cl.scrub_mcp_tool_error(exc, _request_for(cl.logged_mcp_metadata(_metadata(), None)))
    assert exc.message == "MCP error -32602: [not logged]"


def test_a_tool_errors_text_without_a_code_is_not_logged():
    exc = MCPToolResultError("customer anna.muster@example.ch not found")
    cl.scrub_mcp_tool_error(exc, {})
    assert exc.message == "[not logged]"


def test_a_debug_sessions_tool_error_is_logged_masked():
    exc = MCPToolResultError("customer anna.muster@example.ch not found")
    cl.scrub_mcp_tool_error(exc, _request_for(cl.logged_mcp_metadata(_metadata(), 2000.0)))
    assert exc.message.startswith("customer ") and "example.ch" not in exc.message


def test_the_hooks_never_change_the_call():
    logger = cl.NannosCostLogger()
    data = {"litellm_logging_obj": _Logging(), "arguments": ARGS}
    original_policy = cl.content_logging_policy
    cl.content_logging_policy = _Policy({})
    try:
        out = asyncio.run(logger.async_pre_call_hook(None, None, data, "call_mcp_tool"))
    finally:
        cl.content_logging_policy = original_policy
    assert out is data and data["arguments"] is ARGS
    assert asyncio.run(logger.async_post_mcp_tool_call_hook({}, _Response([]), None, None)) is None
