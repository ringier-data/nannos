"""``ringier_a2a_sdk.utils.mcp_client`` against real MCP servers (see ``mcp_stub``)."""

from __future__ import annotations

import asyncio
import contextvars
import logging
from typing import Any

import httpx2
import mcp
import pytest
from langchain_core.messages import AIMessage
from langchain_core.tools import ToolException
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode
from mcp_stub import NOTIFICATIONS, ModernStub, legacy_app, modern_stub

from ringier_a2a_sdk.cost_tracking.logger import (
    set_request_access_token,
    set_request_user_sub,
)
from ringier_a2a_sdk.middleware.credential_injector import PassThroughCredentialInjector
from ringier_a2a_sdk.utils.mcp_client import (
    McpAuth,
    call_mcp_tool,
    load_mcp_tools,
    mcp_run,
)
from ringier_a2a_sdk.utils.mcp_errors import is_mcp_connect_failure

pytestmark = pytest.mark.asyncio


class Minting:
    """A token source for one user: ``<user>-1``, then ``<user>-2`` once the first is stale."""

    def __init__(self, user: str) -> None:
        self.user, self.minted, self.stale_seen = user, 0, []

    async def __call__(self, stale: str | None) -> str:
        if stale is not None:
            self.stale_seen.append(stale)
        if self.minted == 0 or stale == f"{self.user}-{self.minted}":
            self.minted += 1
        return f"{self.user}-{self.minted}"


async def _call(stub: ModernStub, name: str, arguments: dict | None = None, **extra: Any) -> Any:
    return await call_mcp_tool(stub.definition(name), arguments or {}, connection=stub.wire.connection(**extra))


@mcp_run
async def _run(*steps: Any) -> list[Any]:
    """One agent run: awaits each step in turn, keeping what it returned or raised."""
    results = []
    for step in steps:
        try:
            results.append(await step())
        except Exception as error:
            results.append(error)
    return results


# -- results ---------------------------------------------------------------------------


async def test_a_non_object_structured_content_reaches_the_artifact():
    async with modern_stub() as stub:
        content, artifact = await _call(stub, "list_notifications")
    assert artifact == {"structured_content": NOTIFICATIONS}
    assert content[0]["type"] == "text"


async def test_an_is_error_result_raises_tool_exception_with_the_servers_text():
    """Raised, not returned as an error ToolMessage: the auth and retry middleware classify on it."""
    async with modern_stub() as stub:
        with pytest.raises(ToolException) as raised:
            await _call(stub, "fail")
        loaded = {t.name: t for t in await load_mcp_tools(stub.wire.connection(), server_name="gh")}
        with pytest.raises(ToolException):
            await loaded["fail"].ainvoke({})
    assert '"errorCode": "need-credentials"' in str(raised.value)


async def test_progress_reaches_the_callback_with_its_server():
    seen = []

    async def on_progress(progress, total, message, context):
        seen.append((progress, total, message, context.server_name))

    async with modern_stub() as stub:
        await call_mcp_tool(
            stub.definition("slow"),
            {},
            connection=stub.wire.connection(),
            server_name="gh",
            on_progress=on_progress,
        )
    assert seen == [(1, 2, "half way", "gh")]


# -- one client per run ----------------------------------------------------------------


async def test_a_run_negotiates_once_and_closes_its_client():
    async with modern_stub() as stub:
        await _run(*[lambda: _call(stub, "write")] * 3)
        in_run = stub.wire.methods()
        stub.wire.requests.clear()
        await _call(stub, "write")  # outside a run: a client for the call
        await _call(stub, "write")
    assert in_run == [
        "server/discover",
        "tools/call",
        "tools/list",
        "tools/call",
        "tools/call",
    ]
    assert stub.wire.methods() == ["server/discover", "tools/call", "tools/list"] * 2


async def test_a_handshake_era_server_is_initialised_once_per_run():
    wire = legacy_app()
    tool = mcp.types.Tool(name="echo", inputSchema={"type": "object"})
    results = await _run(*[lambda: call_mcp_tool(tool, {}, connection=wire.connection())] * 2)
    assert [r[0][0]["text"] for r in results] == ["hi", "hi"]
    assert wire.methods() == [
        "server/discover",
        "initialize",
        "notifications/initialized",
        "tools/call",
        "tools/list",
        "tools/call",
    ]
    (initialize,) = [r["params"] for r in wire.requests if r["method"] == "initialize"]
    assert "elicitation" not in initialize["capabilities"], "no handler, so the capability is not advertised"


async def test_call_headers_are_read_in_the_calling_task_for_every_call():
    conversation = contextvars.ContextVar("conversation")
    async with modern_stub() as stub:

        async def call(value: str) -> None:
            conversation.set(value)
            await _call(
                stub,
                "write",
                call_headers=lambda: {"x-nannos-context": conversation.get()},
            )

        await _run(lambda: asyncio.gather(asyncio.create_task(call("a")), asyncio.create_task(call("b"))))
    assert sorted(r["headers"]["x-nannos-context"] for r in stub.wire.calls()) == [
        "a",
        "b",
    ]


# -- credentials -----------------------------------------------------------------------


async def test_two_users_running_concurrently_never_share_a_credential():
    async with modern_stub() as stub:
        stub.gate = asyncio.Event()

        async def user_run(user: str) -> None:
            connection = stub.wire.connection(auth=McpAuth(Minting(user)))
            tool = stub.definition("whoami")
            calls = [lambda: call_mcp_tool(tool, {"user": user}, connection=connection)] * 4
            await _run(lambda: asyncio.gather(*[c() for c in calls]), *calls)

        runs = [asyncio.create_task(user_run(user)) for user in ("alice", "bob", "carol")]
        while len(stub.executed) < 12:  # every run's parallel calls are in flight together
            await asyncio.sleep(0.01)
        stub.gate.set()
        await asyncio.gather(*runs)

    calls = stub.wire.calls()
    assert len(calls) == 24
    assert all(c["authorization"] == f"Bearer {c['arguments']['user']}-1" for c in calls)


async def test_tools_shared_by_users_send_each_requests_own_credential():
    """SDK agents load tools once for everyone; the injector reads the request's user."""
    async with modern_stub() as stub:
        tools = await load_mcp_tools(
            stub.wire.connection(),
            server_name="gh",
            auth=McpAuth(PassThroughCredentialInjector().token),
        )
        whoami = next(t for t in tools if t.name == "whoami")
        stub.gate = asyncio.Event()

        @mcp_run
        async def user_run(user: str) -> None:
            set_request_user_sub(user)
            set_request_access_token(f"token-of-{user}")
            await asyncio.gather(*[whoami.ainvoke({"user": user}) for _ in range(3)])

        runs = [asyncio.create_task(user_run(user)) for user in ("alice", "bob")]
        while len(stub.executed) < 6:
            await asyncio.sleep(0.01)
        stub.gate.set()
        await asyncio.gather(*runs)

    assert len(stub.wire.calls()) == 6
    assert all(c["authorization"] == f"Bearer token-of-{c['arguments']['user']}" for c in stub.wire.calls())


async def test_a_401_mints_once_more_and_replays_the_request():
    async with modern_stub() as stub:
        source = Minting("alice")
        stub.wire.fault = lambda r: 401 if r["authorization"] == "Bearer alice-1" else None
        content, _ = await _call(stub, "write", auth=McpAuth(source))
    assert content[0]["text"] == "ok"
    assert [c["authorization"] for c in stub.wire.calls()] == [
        "Bearer alice-1",
        "Bearer alice-2",
    ]
    assert source.stale_seen == ["alice-1"] and stub.executed == ["write"]


@pytest.mark.parametrize("status, attempts", [(401, 2), (403, 1)])
async def test_a_second_401_and_any_403_are_final(status, attempts):
    async with modern_stub() as stub:
        stub.wire.fault = lambda r: status
        with pytest.raises(mcp.MCPError) as raised:
            await _call(stub, "write", auth=McpAuth(Minting("alice")))
    assert len(stub.wire.calls()) == attempts and stub.executed == []
    assert not is_mcp_connect_failure(raised.value)


async def test_a_token_that_cannot_be_minted_fails_the_call_in_the_callers_task():
    async def no_consent(stale):
        raise PermissionError("consent required")

    async with modern_stub() as stub:
        with pytest.raises(PermissionError):
            await _call(stub, "write", auth=McpAuth(no_consent))
    assert stub.wire.requests == []


async def test_the_token_stays_out_of_tools_checkpoints_logs_and_errors(caplog):
    caplog.set_level(logging.DEBUG)
    secret = "s3cr3t-bearer"

    async def token(stale):
        return secret

    async with modern_stub() as stub:
        tools = await load_mcp_tools(stub.wire.connection(), server_name="gh", auth=McpAuth(token))
        graph = StateGraph(MessagesState).add_node("tools", ToolNode(tools, handle_tool_errors=False))
        saver = InMemorySaver()
        app = graph.add_edge(START, "tools").add_edge("tools", END).compile(checkpointer=saver)
        config = {"configurable": {"thread_id": "t"}}
        ask = AIMessage(
            content="",
            tool_calls=[{"name": "write", "args": {}, "id": "1", "type": "tool_call"}],
        )
        state = await mcp_run(app.ainvoke)({"messages": [ask]}, config)
        assert stub.wire.calls()[-1]["authorization"] == f"Bearer {secret}"

        errors = []
        for fault in ("refused", "read_timeout", 401, 500):
            stub.wire.fault = lambda r, fault=fault: fault
            with pytest.raises(Exception) as raised:
                await next(t for t in tools if t.name == "write").ainvoke({})
            error: BaseException | None = raised.value
            while error is not None:
                errors.append(f"{error!s} {error!r}")
                error = error.__cause__

    persisted = repr([c async for c in saver.alist(config)])
    exposed = [
        repr(state),
        persisted,
        repr(config),
        repr([t.model_dump() for t in tools]),
        caplog.text,
        *errors,
    ]
    assert len(errors) >= 4 and "ToolMessage" in persisted
    assert not [text for text in exposed if secret in text]


# -- failures: what is retried ---------------------------------------------------------


@pytest.mark.parametrize("failure, retryable", [(httpx2.ConnectError, True), (httpx2.ConnectTimeout, False)])
async def test_only_a_refused_connection_is_known_not_to_have_reached_the_server(failure, retryable):
    """Refused while connecting: nothing was sent, so it is retried. mcp 2.x reports a connect
    timeout as the same MCPError(408) as any other timeout, so that one is not."""

    class Unreachable(httpx2.AsyncBaseTransport):
        async def handle_async_request(self, request):
            raise failure("could not connect", request=request)

    def factory(**kwargs):
        return httpx2.AsyncClient(transport=Unreachable(), **kwargs)

    connection = {"url": "http://down/mcp", "httpx_client_factory": factory}
    tool = mcp.types.Tool(name="write", inputSchema={"type": "object"})
    (in_a_run,) = await _run(lambda: call_mcp_tool(tool, {}, connection=connection))
    with pytest.raises(Exception) as on_its_own:
        await call_mcp_tool(tool, {}, connection=connection)
    assert is_mcp_connect_failure(in_a_run) is retryable
    assert is_mcp_connect_failure(on_its_own.value) is retryable


@pytest.mark.parametrize(
    "fault, executed",
    [
        (500, 0),
        (502, 0),
        (503, 0),
        (504, 0),
        (404, 0),
        ("read_timeout", 1),
        ("closed", 1),
        ("refused", 0),
    ],
)
async def test_a_failure_on_an_open_session_is_never_retryable(fault, executed):
    """mcp 2.x folds every status into one MCPError and every transport failure on an open
    session into "Connection closed": a 502 cannot be told from a 500, nor a refused
    connection from a lost response. So none of them is retried, and a write runs at most once."""
    async with modern_stub() as stub:

        async def failing() -> Any:
            stub.wire.fault = lambda r: fault
            return await _call(stub, "write")

        _, error = await _run(lambda: _call(stub, "write"), failing)
    assert isinstance(error, mcp.MCPError) and not is_mcp_connect_failure(error)
    assert stub.executed.count("write") == 1 + executed


async def test_a_transport_failure_ends_the_runs_client_and_the_next_call_gets_a_new_one():
    async with modern_stub() as stub:
        stub.gate = asyncio.Event()

        async def lose_one_response() -> list[Any]:
            sibling = asyncio.create_task(_call(stub, "whoami"))
            while "whoami" not in stub.executed:
                await asyncio.sleep(0.01)
            stub.wire.fault = lambda r: "read_timeout" if r["tool"] == "write" else None
            results = await asyncio.gather(_call(stub, "write"), sibling, return_exceptions=True)
            stub.wire.fault = None
            stub.gate.set()
            return results

        (failed, sibling), after = await _run(lose_one_response, lambda: _call(stub, "write"))
    # The sibling in flight on the same client fails with it; neither is retryable, so neither runs twice.
    assert isinstance(failed, mcp.MCPError) and isinstance(sibling, mcp.MCPError)
    assert not is_mcp_connect_failure(sibling)
    assert after[0][0]["text"] == "ok"
    assert stub.wire.methods().count("server/discover") == 2
