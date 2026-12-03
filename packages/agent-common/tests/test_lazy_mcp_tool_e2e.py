"""Catalogue tools against a real MCP server (the SDK's test stub), through the retry predicate."""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
import time
from pathlib import Path
from types import SimpleNamespace

import mcp
import pytest
from agent_common.core.graph_utils import should_retry_tool_error
from agent_common.core.token_provider import UserTokenProvider, bearer_auth
from agent_common.core.tool_catalogue import build_lazy_tools, build_server_catalogue, make_catalogue_tool
from agent_common.middleware.auth_error_middleware import AuthErrorDetectionMiddleware
from langchain_core.tools import ToolException
from ringier_a2a_sdk.utils.mcp_client import mcp_run

_spec = importlib.util.spec_from_file_location(
    "mcp_stub", Path(__file__).parents[2] / "ringier-a2a-sdk" / "tests" / "mcp_stub.py"
)
mcp_stub = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mcp_stub)


def _tools(stub, *names: str, **connection):
    entries = [
        make_catalogue_tool(
            server_name="gh",
            name=name,
            description="d",
            input_schema={"type": "object"},
            annotations={"readOnlyHint": name != "write"},
            meta={"origin": "stub"},
        )
        for name in names
    ]
    catalogue = build_server_catalogue("gh", entries, source="mcp")
    return {t.name: t for t in build_lazy_tools(catalogue, connection=stub.wire.connection(**connection))}


def _jwt(sub: str, n: int) -> str:
    def segment(data: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")

    return f"{segment({'alg': 'none'})}.{segment({'sub': sub, 'n': n, 'exp': time.time() + 3600})}.sig"


def _provider(user: str) -> UserTokenProvider:
    minted = []

    async def exchange(*, subject_token, target_client_id, requested_scopes):
        minted.append(target_client_id)
        return _jwt(user, len(minted))

    return UserTokenProvider(_jwt(user, 0), exchange)


async def _with_retries(call, attempts: int = 3):
    """What the tool-retry middleware does with ``should_retry_tool_error``."""
    for attempt in range(attempts):
        try:
            return await call()
        except Exception as error:
            if attempt == attempts - 1 or not should_retry_tool_error(error):
                raise


async def test_catalogue_tools_raise_on_an_mcp_is_error_result():
    """Raised as ``ToolException``, not returned: inside a PTC ``eval`` a returned error
    would be a plain value and the auth-park and need-credentials checks would miss it."""
    async with mcp_stub.modern_stub() as stub:
        tool = _tools(stub, "fail")["fail"]
        with pytest.raises(ToolException, match="need-credentials"):
            await tool.ainvoke({})
        with pytest.raises(ToolException, match="need-credentials"):
            await tool.coroutine()  # the path the agent-name wrappers take


async def test_a_dotted_name_is_sanitised_for_the_model_and_called_by_its_own_name():
    async with mcp_stub.modern_stub() as stub:
        tool = _tools(stub, "okrs.v1.search")["okrs_v1_search"]
        assert (await tool.ainvoke({"q": "x"}))[0]["text"] == "ok"
        assert stub.wire.calls()[0]["tool"] == "okrs.v1.search"
    assert tool.metadata == {"readOnlyHint": True, "_meta": {"origin": "stub"}, "server_name": "gh"}


async def test_array_structured_content_reaches_the_artifact():
    async with mcp_stub.modern_stub() as stub:
        tool = _tools(stub, "list_notifications")["list_notifications"]
        message = await tool.ainvoke({"type": "tool_call", "name": tool.name, "args": {}, "id": "1"})
    assert message.artifact == {"structured_content": mcp_stub.NOTIFICATIONS}


async def test_two_users_calling_concurrently_each_send_their_own_minted_bearer():
    async with mcp_stub.modern_stub() as stub:
        stub.gate = asyncio.Event()

        @mcp_run
        async def turn(user: str) -> None:
            tool = _tools(stub, "whoami", auth=bearer_auth(_provider(user), "gatana"))["whoami"]
            await asyncio.gather(*[tool.ainvoke({"user": user}) for _ in range(4)])

        turns = [asyncio.create_task(turn(user)) for user in ("alice", "bob")]
        while len(stub.executed) < 8:
            await asyncio.sleep(0.01)
        stub.gate.set()
        await asyncio.gather(*turns)

    def subject(call: dict) -> str:
        payload = call["authorization"].split(".")[1]
        return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))["sub"]

    assert len(stub.wire.calls()) == 8
    assert all(subject(call) == call["arguments"]["user"] for call in stub.wire.calls())


async def test_a_user_token_in_its_last_seconds_does_not_exchange_on_every_request():
    """The exchanged token is capped at the user token's expiry, so inside the provider's leeway
    it is never served twice: the run's client keeps it."""
    exchanges = []

    async def exchange(*, subject_token, target_client_id, requested_scopes):
        exchanges.append(target_client_id)
        return _jwt("alice", len(exchanges))

    subject = _jwt("alice", 0).split(".")
    subject[1] = base64.urlsafe_b64encode(json.dumps({"sub": "alice", "exp": time.time() + 60}).encode()).decode()
    provider = UserTokenProvider(".".join(subject), exchange)  # 60 s left, the leeway is 90 s

    async with mcp_stub.modern_stub() as stub:
        tool = _tools(stub, "write", auth=bearer_auth(provider, "gatana"))["write"]

        @mcp_run
        async def turn() -> None:
            for _ in range(3):
                await tool.ainvoke({})

        await turn()
    assert exchanges == ["gatana"] and len(stub.wire.requests) == 5
    assert len({r["authorization"] for r in stub.wire.requests}) == 1


async def test_an_opaque_token_is_exchanged_once_per_run_and_a_jwt_is_left_to_the_provider():
    exchanges = []

    async def exchange(*, subject_token, target_client_id, requested_scopes):
        exchanges.append(target_client_id)
        return f"opaque-{len(exchanges)}"

    async with mcp_stub.modern_stub() as stub:
        tool = _tools(stub, "write", auth=bearer_auth(UserTokenProvider(_jwt("alice", 0), exchange), "gatana"))["write"]

        @mcp_run
        async def turn() -> None:
            for _ in range(3):
                await tool.ainvoke({})

        await turn()
        assert exchanges == ["gatana"] and {r["authorization"] for r in stub.wire.requests} == {"Bearer opaque-1"}
        await turn()
    assert exchanges == ["gatana"] * 2


async def _through_the_auth_middleware(tool):
    """What ``AuthErrorDetectionMiddleware`` makes of one call: ``(result, auth_requirement)``."""
    request = SimpleNamespace(tool_call={"name": tool.name, "args": {}, "id": "call-1"})

    async def handler(_request):
        return await tool.ainvoke({})

    return await AuthErrorDetectionMiddleware()._call_and_detect(request, handler, tool.name, None)


async def test_a_final_401_is_not_an_auth_requirement_and_is_not_retried():
    # Nannos minted the rejected token: an auth card would give the user nothing to authorize
    # and would park a scheduled run for nothing, so the model gets the text instead.
    async with mcp_stub.modern_stub() as stub:
        tool = _tools(stub, "write", auth=bearer_auth(_provider("alice"), "gatana"))["write"]

        stub.wire.fault = lambda record: 401
        with pytest.raises(ToolException, match=r"gh rejected the credential \(HTTP 401\)") as raised:
            await mcp_run(_through_the_auth_middleware)(tool)
        assert len(stub.wire.calls()) == 2  # the first token, then the new one
        assert not should_retry_tool_error(raised.value)

        stub.wire.fault = lambda record: 500
        with pytest.raises(mcp.MCPError):
            await mcp_run(_through_the_auth_middleware)(tool)
    assert stub.executed == []


@pytest.mark.parametrize("fault", [500, 502, 503, 504, 401, 403, "read_timeout", "closed", "refused"])
async def test_a_write_is_sent_once_whatever_fails_after_the_run_connected(fault):
    """On an open session mcp 2.x cannot say whether the server ran the tool, so nothing is retried."""
    async with mcp_stub.modern_stub() as stub:
        tool = _tools(stub, "write")["write"]

        @mcp_run
        async def turn():
            await tool.ainvoke({})
            stub.wire.fault = lambda record: fault
            await _with_retries(lambda: tool.ainvoke({}))

        with pytest.raises(mcp.MCPError):
            await turn()
    assert len(stub.wire.calls()) == 2
    assert stub.executed.count("write") == (2 if fault in ("read_timeout", "closed") else 1)


async def test_a_server_that_refuses_the_connection_is_tried_again():
    async with mcp_stub.modern_stub() as stub:
        tool = _tools(stub, "write")["write"]
        real, refused = stub.wire.handle_async_request, []

        async def refuse_twice(request):
            if len(refused) < 2:
                refused.append(request)
                raise mcp_stub.httpx2.ConnectError("All connection attempts failed", request=request)
            return await real(request)

        stub.wire.handle_async_request = refuse_twice
        assert await mcp_run(_with_retries)(lambda: tool.ainvoke({}))
    assert len(refused) == 2 and stub.executed == ["write"]


async def test_a_tool_slower_than_the_idle_budget_runs_once_under_the_watchdog(monkeypatch):
    """A sub-agent's graph stream is watched for silence (LLM_INTER_CHUNK_TIMEOUT); a stall is
    resumed once from the checkpoint, which replays a pending tool call. A tool call yields no
    stream parts while the server works, so without a keepalive a call slower than the budget
    tripped the watchdog and ran a second time (seen on dev with a 60 s proposal tool)."""
    from typing import TypedDict

    from agent_common.core.stream_watchdog import watch_stream_with_resume
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.config import get_stream_writer
    from langgraph.graph import END, START, StateGraph

    monkeypatch.setenv("LLM_INTER_CHUNK_TIMEOUT", "2")  # keepalive every second

    class State(TypedDict, total=False):
        out: str

    async with mcp_stub.modern_stub() as stub:
        tool = _tools(stub, "whoami")["whoami"]
        stub.gate = asyncio.Event()

        async def call(state: State) -> State:
            get_stream_writer()(("status", "calling"))  # the model's tokens before the call: the idle budget runs
            return {"out": str(await tool.ainvoke({}))}

        graph = StateGraph(State)
        graph.add_node("call", call)
        graph.add_edge(START, "call")
        graph.add_edge("call", END)
        compiled = graph.compile(checkpointer=InMemorySaver())
        config = {"configurable": {"thread_id": "t"}}

        def make_stream(resuming: bool):
            return compiled.astream(None if resuming else {}, config, stream_mode=["custom", "updates"])

        @mcp_run
        async def turn():
            asyncio.get_running_loop().call_later(3.5, stub.gate.set)  # the server answers after 3.5 s
            return [part async for part in watch_stream_with_resume(make_stream, first_timeout=10)]

        parts = await turn()

    # Counted on the wire: the stub cancels a handler whose client gave up, a real server may not.
    assert len(stub.wire.calls()) == 1
    assert any(mode == "custom" and data[0] == "keepalive" for mode, data in parts)
    assert any(mode == "updates" and "ok" in data["call"]["out"] for mode, data in parts)


async def test_a_call_past_its_deadline_ends_as_a_tool_error_and_is_not_sent_again(monkeypatch):
    """With the keepalive the idle watchdog no longer bounds a tool call, and the read timeout
    resets on every byte a server sends, so the call carries its own deadline. Past it the call
    is an error the model sees (the server may have done the work), never a silent resend."""
    monkeypatch.setenv("MCP_TOOL_CALL_TIMEOUT_SECONDS", "0.5")
    async with mcp_stub.modern_stub() as stub:
        tool = _tools(stub, "whoami")["whoami"]
        stub.gate = asyncio.Event()  # never set: the server never answers
        with pytest.raises(ToolException, match="did not finish within 0.5 s"):
            await mcp_run(lambda: tool.ainvoke({}))()
    assert len(stub.wire.calls()) == 1
