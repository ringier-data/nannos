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
from ringier_a2a_sdk.middleware.credential_injector import BaseCredentialInjector, PassThroughCredentialInjector
from ringier_a2a_sdk.utils.mcp_client import (
    McpAuth,
    McpAuthRejected,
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


async def test_every_call_carries_a_progress_token_and_survives_progress_notifications():
    """The token is what lets a gateway keep a long call alive; FastMCP's default handler sends it."""
    async with modern_stub() as stub:
        content, _ = await _call(stub, "slow")  # the server reports progress before answering
    assert content[0]["text"] == "ok"
    assert stub.wire.calls()[0]["params"]["_meta"]["progressToken"] is not None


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


async def test_a_lost_session_is_replaced_and_the_call_made_once_more():
    """A stateful server that restarted answers 404 to the old session id; it never ran the tool."""
    wire = legacy_app(sessions=True)
    tool = mcp.types.Tool(name="echo", inputSchema={"type": "object"})
    call = lambda: call_mcp_tool(tool, {}, connection=wire.connection())  # noqa: E731
    lost = iter([None, 404, None, None, 404, 404])
    wire.fault = lambda r: next(lost)
    first, second, third, fourth = await _run(call, call, call, call)

    assert [r[0][0]["text"] for r in (first, second, third)] == ["hi", "hi", "hi"]
    assert wire.methods().count("initialize") == 3, "one per lost session, and none for the call in between"
    sessions = [r["headers"].get("mcp-session-id") for r in wire.calls()]
    assert sessions == ["session-1", "session-1", "session-2", "session-2", "session-2", "session-3"]
    assert isinstance(fourth, mcp.MCPError) and fourth.message == "Session terminated", "asked once more, not for ever"


@pytest.mark.parametrize("code", [-32600, -32001])  # the Python and the TypeScript SDK servers
async def test_a_session_the_server_no_longer_knows_is_replaced_too(code):
    """An SDK-built server says so itself, in a JSON-RPC body mcp passes on as it is."""
    wire = legacy_app(sessions=True, not_found_code=code)
    tool = mcp.types.Tool(name="echo", inputSchema={"type": "object"})
    call = lambda: call_mcp_tool(tool, {}, connection=wire.connection())  # noqa: E731

    async def restart() -> None:
        wire.sessions.clear()

    first, _, second, third = await _run(call, restart, call, call)

    assert [r[0][0]["text"] for r in (first, second, third)] == ["hi", "hi", "hi"]
    sessions = [r["headers"].get("mcp-session-id") for r in wire.calls()]
    assert sessions == ["session-1", "session-1", "session-2", "session-2"], "refused once, then a new session"
    assert wire.methods().count("initialize") == 2


async def test_a_slow_server_does_not_hold_up_the_runs_calls_to_another():
    waiting, release = asyncio.Event(), asyncio.Event()

    async def slow_token(stale):
        waiting.set()
        await release.wait()
        return "slow"

    async with modern_stub() as slow, modern_stub() as fast:
        fast_connection = {**fast.wire.connection(), "url": "http://fast/mcp"}

        @mcp_run
        async def run() -> None:
            stuck = asyncio.create_task(_call(slow, "write", auth=McpAuth(slow_token)))
            await waiting.wait()  # the slow server's first call is minting, before its handshake
            for _ in range(2):  # a first call (handshake) and a later one, both meanwhile
                await asyncio.wait_for(call_mcp_tool(fast.definition("write"), {}, connection=fast_connection), 5)
            assert not stuck.done()
            release.set()
            await stuck

        await run()
    assert len(fast.wire.calls()) == 2 and len(slow.wire.calls()) == 1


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


async def test_a_401_for_the_new_token_too_is_raised_as_a_plain_tool_error():
    async with modern_stub() as stub:
        stub.wire.fault = lambda r: 401
        with pytest.raises(McpAuthRejected) as raised:
            await call_mcp_tool(
                stub.definition("write"),
                {},
                connection=stub.wire.connection(auth=McpAuth(Minting("alice"))),
                server_name="gh",
            )
    assert [c["authorization"] for c in stub.wire.calls()] == ["Bearer alice-1", "Bearer alice-2"]
    assert stub.executed == [] and not is_mcp_connect_failure(raised.value)
    # Plain text, not need-credentials: Nannos minted the rejected token, the user has nothing to authorize.
    assert str(raised.value) == "The MCP server gh rejected the credential (HTTP 401)."


async def test_a_401_for_the_new_token_during_the_runs_handshake_is_an_authentication_rejection():
    """In a run the first request to carry a token is the handshake, not the call."""
    async with modern_stub() as stub:
        stub.wire.fault_on = ("server/discover", "initialize", "tools/call")
        stub.wire.fault = lambda r: 401
        call = lambda: call_mcp_tool(  # noqa: E731
            stub.definition("write"), {}, connection=stub.wire.connection(auth=auth), server_name="gh"
        )
        auth = McpAuth(Minting("alice"))
        rejected, again = await _run(call, call)
        stub.wire.fault = lambda r: 500
        (failed,) = await _run(call)
    assert isinstance(rejected, McpAuthRejected) and isinstance(again, McpAuthRejected)
    assert str(rejected) == "The MCP server gh rejected the credential (HTTP 401)."
    assert [r["authorization"] for r in stub.wire.requests[:2]] == ["Bearer alice-1", "Bearer alice-2"]
    assert "tools/call" not in stub.wire.methods(), "rejected by the handshake, before any call"
    assert not isinstance(failed, McpAuthRejected) and stub.executed == []


@pytest.mark.parametrize("status", [403, 500, 502, 503])
async def test_any_other_error_status_is_final_and_is_not_an_authentication_rejection(status):
    async with modern_stub() as stub:
        stub.wire.fault = lambda r: status
        with pytest.raises(mcp.MCPError) as raised:
            await _call(stub, "write", auth=McpAuth(Minting("alice")))
    assert len(stub.wire.calls()) == 1 and stub.executed == []
    assert not is_mcp_connect_failure(raised.value)


async def test_a_500_after_a_rejected_call_is_not_reported_as_a_rejection():
    async with modern_stub() as stub:
        answers = iter([401, 401, 500, None])
        stub.wire.fault = lambda r: next(answers)
        call = lambda: _call(stub, "write", auth=auth)
        auth = McpAuth(Minting("alice"))
        rejected, failed, content = await _run(call, call, call)
    assert isinstance(rejected, McpAuthRejected)
    assert isinstance(failed, mcp.MCPError) and content[0][0]["text"] == "ok"


class Exchanging(BaseCredentialInjector):
    """An injector that does not memoise, like ``TokenExchangeCredentialInjector``."""

    def __init__(self) -> None:
        self.exchanges: list[str] = []

    async def _get_authorization_header(self, access_token: str, user_sub: str | None = None) -> str:
        self.exchanges.append(access_token)
        return f"Bearer {access_token}-exchange-{len(self.exchanges)}"


async def test_an_unmemoised_injector_exchanges_once_per_run_per_server():
    injector = Exchanging()
    auth = McpAuth(injector.token)
    async with modern_stub() as github, modern_stub() as jira:
        jira_connection = {**jira.wire.connection(auth=auth), "url": "http://jira/mcp"}

        @mcp_run
        async def user_run(user: str) -> None:
            set_request_user_sub(user)
            set_request_access_token(user)
            for _ in range(3):
                await _call(github, "write", auth=auth)
                await call_mcp_tool(jira.definition("write"), {}, connection=jira_connection)
            await asyncio.gather(*[_call(github, "write", auth=auth) for _ in range(3)])

        await asyncio.create_task(user_run("alice"))
        assert injector.exchanges == ["alice", "alice"]  # one per server, for 9 calls and 13 requests
        assert {r["authorization"] for r in github.wire.requests} == {"Bearer alice-exchange-1"}
        assert {r["authorization"] for r in jira.wire.requests} == {"Bearer alice-exchange-2"}
        assert len(github.wire.requests) == 8 and len(jira.wire.requests) == 5

        # The token lived on the run's client only: the next run, of another user, exchanges anew.
        github.wire.requests.clear()
        await asyncio.create_task(user_run("bob"))
        assert injector.exchanges == ["alice", "alice", "bob", "bob"]
        assert {r["authorization"] for r in github.wire.requests} == {"Bearer bob-exchange-3"}
        assert not [value for value in vars(auth).values() if isinstance(value, str)]


async def test_a_held_token_is_exchanged_again_only_after_a_401():
    injector = Exchanging()
    set_request_user_sub("alice")
    set_request_access_token("alice")
    async with modern_stub() as stub:
        answers = iter([None, 401, None, None])
        stub.wire.fault = lambda r: next(answers)
        call = lambda: _call(stub, "write", auth=auth)
        auth = McpAuth(injector.token)
        await _run(call, call, call)
    assert [c["authorization"].rsplit("-", 1)[1] for c in stub.wire.calls()] == ["1", "1", "2", "2"]
    assert len(injector.exchanges) == 2


async def test_a_held_token_is_dropped_once_the_source_serves_tokens_itself():
    """Held while the source would not memoise it (a user token in its last seconds); after
    the user's token is renewed the source memoises again, and the held one must not come back."""
    memoising = False
    minted = []

    async def token(stale):
        if not minted or stale == minted[-1]:
            minted.append(f"token-{len(minted) + 1}")
        return minted[-1]

    async with modern_stub() as stub:
        stub.wire.fault = lambda r: 401 if r["authorization"] == "Bearer token-1" else None
        call = lambda: _call(stub, "write", auth=auth)  # noqa: E731
        auth = McpAuth(token, memoised=lambda token: memoising)
        stub.wire.fault_on = ()
        await _run(call)  # token-1 is held by the client

        async def renew() -> None:
            nonlocal memoising
            memoising = True
            stub.wire.fault_on = ("tools/call",)  # and token-1 has expired

        stub.wire.requests.clear()
        results = await _run(call, renew, call, call, call)
    assert not [r for r in results if isinstance(r, Exception)]
    sent = [c["authorization"] for c in stub.wire.calls()]
    assert sent == ["Bearer token-1", "Bearer token-1", "Bearer token-2", "Bearer token-2", "Bearer token-2"]


async def test_a_memoising_source_is_asked_on_every_request():
    asked = []

    async def token(stale):
        asked.append(stale)
        return "memoised"

    async with modern_stub() as stub:
        auth = McpAuth(token, memoised=lambda token: True)
        await _run(*[lambda: _call(stub, "write", auth=auth)] * 2)
    assert len(asked) > len(stub.wire.requests) == 4  # every request, and the pre-flight of each call


async def test_a_token_that_cannot_be_minted_fails_the_call_in_the_callers_task():
    async def no_consent(stale):
        raise PermissionError("consent required")

    async with modern_stub() as stub:
        with pytest.raises(PermissionError):
            await _call(stub, "write", auth=McpAuth(no_consent))
    assert stub.wire.requests == []


def _everything_on(error: BaseException, seen: set[int] | None = None) -> list[str]:
    """The text of an error, of its attributes, and of every error chained to or grouped in it.

    A request's headers are read as a dict: their repr masks the authorization value.
    """
    seen = set() if seen is None else seen
    if id(error) in seen:
        return []
    seen.add(id(error))
    texts = [f"{error!s} {error!r} {error.args!r}"]
    names = {*getattr(error, "__dict__", {}), "request", "response"}
    for name in names:
        try:
            value = getattr(error, name)
        except (AttributeError, RuntimeError):  # httpx2: no request was attached
            continue
        request = getattr(value, "request", value) if name == "response" else value
        if isinstance(request, httpx2.Request):
            texts.append(f"{request.url} {dict(request.headers)!r}")
        texts.append(repr(value))
    for linked in (error.__cause__, error.__context__, *getattr(error, "exceptions", ())):
        if linked is not None:
            texts.extend(_everything_on(linked, seen))
    return texts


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
        for fault in ("refused", "connect_timeout", "read_timeout", "closed", 401, 500):
            stub.wire.fault = lambda r, fault=fault: fault
            with pytest.raises(Exception) as raised:
                await next(t for t in tools if t.name == "write").ainvoke({})
            errors.extend(_everything_on(raised.value))

    persisted = repr([c async for c in saver.alist(config)])
    exposed = [
        repr(state),
        persisted,
        repr(config),
        repr([t.model_dump() for t in tools]),
        caplog.text,
        *errors,
    ]
    assert len(errors) >= 6 and "ToolMessage" in persisted
    assert any("stub/mcp" in text for text in errors)  # the walk does reach the requests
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
