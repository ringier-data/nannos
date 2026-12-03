"""MCP tool calls through ``langchain.mcp`` (FastMCP 4, mcp 2.x): one client per server per run.

Inside an agent run (:func:`mcp_run`: a user turn, a scheduled run) every call to one MCP
server shares one ``fastmcp.Client``, opened by the first call and closed when the run ends,
so the protocol is negotiated once per run. Outside a run a call opens and closes its own.
Tools hold a connection (a dict), never a client, so they outlive runs. Its keys: ``url``,
``headers``, ``timeout`` / ``sse_read_timeout``, ``httpx_client_factory``, ``auth`` (an
``httpx2.Auth``, normally :class:`McpAuth`: a token source, so the token is never in the
connection, a tool, state or config) and ``call_headers`` (a callable evaluated in the calling
task, e.g. cost attribution).
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import functools
import inspect
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from datetime import timedelta
from typing import Any

import httpx2
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from langchain.mcp import as_langchain_tool
from langchain_core.tools import BaseTool, ToolException
from mcp import MCPError, types

logger = logging.getLogger(__name__)
StreamableHttpConnection = dict  # its keys: see the module docstring


class McpAuth(httpx2.Auth):
    """A bearer source, ``token(stale)``, shared by tools and users' runs: it never holds a token.

    ``stale`` is the token the server just rejected with a 401 (``None`` otherwise).
    ``memoised(token)`` says the source caches that token itself: it is then asked on every
    request, so its expiry leeway holds through a long run. For any other token the source is
    asked once per client, and again after a 401.
    """

    def __init__(
        self, token: Callable[[str | None], Awaitable[str]], *, memoised: Callable[[str], bool] | None = None
    ) -> None:
        self.token, self.memoised = token, memoised or (lambda token: False)

    def async_auth_flow(self, request: httpx2.Request) -> AsyncIterator[httpx2.Request]:
        return _ClientAuth(self).async_auth_flow(request)


class _ClientAuth(httpx2.Auth):
    """One client's use of an :class:`McpAuth`: the token it holds dies with the client."""

    def __init__(self, source: McpAuth) -> None:
        self._source, self._held, self._lock = source, None, asyncio.Lock()
        # The last answer was a 401 that a new token did not cure. The auth flow cannot raise
        # (that would end the session), so :func:`call_mcp_tool` reads this instead. It is per
        # client: a sibling call failing with a 500 at that moment may be reported as rejected.
        self.rejected = False

    async def bearer(self, stale: str | None = None) -> str:
        async with self._lock:
            if self._held is None or self._held == stale:
                token = await self._source.token(stale)
                if self._source.memoised(token):
                    self._held = None  # the source serves it from now on: a token held before is done
                    return token
                self._held = token
            return self._held

    async def async_auth_flow(self, request: httpx2.Request) -> AsyncIterator[httpx2.Request]:
        try:
            token = fresh = await self.bearer()
            request.headers["Authorization"] = f"Bearer {token}"
            response = yield request
            if response.status_code == 401:
                try:
                    fresh = await self.bearer(token)
                except Exception as error:  # noqa: BLE001 - the 401 stands
                    logger.warning("MCP server answered 401 and no new token was minted (%s)", type(error).__name__)
                if fresh != token:
                    request.headers["Authorization"] = f"Bearer {fresh}"
                    response = yield request
            self.rejected = response.status_code == 401
        finally:
            # httpx2 attaches the request to the errors it raises: they must not carry the token.
            request.headers.pop("Authorization", None)


class McpAuthRejected(ToolException):
    """The server answered 401 to a newly minted token as well.

    A plain tool error, deliberately not the gateway's ``need-credentials`` shape: the rejected
    credential is the one Nannos minted, so there is nothing for the user to authorize, and an
    auth card (or a scheduled run parked on one) would wait for nothing. The model reads the text.
    """

    def __init__(self, server_name: str | None) -> None:
        super().__init__(" ".join(filter(None, ["The MCP server", server_name, "rejected the credential (HTTP 401)."])))


async def _preflight(client: Client) -> None:
    """Mint in the caller's task: a credential failure is raised there, not inside the session."""
    auth = getattr(client.transport, "auth", None)
    if isinstance(auth, _ClientAuth):
        await auth.bearer()


@contextlib.contextmanager
def _rejections(client: Client, server_name: str | None) -> Iterator[None]:
    """mcp reports every HTTP error status as -32603; the auth flow knows which one was a 401."""
    try:
        yield
    except MCPError as error:
        if error.code == types.INTERNAL_ERROR and getattr(client.transport.auth, "rejected", False):
            raise McpAuthRejected(server_name) from error
        raise


def mcp_client(connection: dict[str, Any], *, headers: dict[str, str] | None = None) -> Client:
    """A FastMCP client for ``connection``, not yet connected: use it as a context manager.

    FastMCP's default progress handler makes every ``tools/call`` carry a ``progressToken``, so a
    server may report progress while it works, and every message resets the read timeout
    (``sse_read_timeout``, 300 s between bytes). Console-backend's tools do
    (``console_backend/utils/mcp_keepalive.py``); a server that sends nothing until its answer
    is bounded by that read timeout alone.
    """
    limits = [connection.get("timeout") or 30.0, connection.get("sse_read_timeout") or 300.0]
    connect, read = (v.total_seconds() if isinstance(v, timedelta) else float(v) for v in limits)
    build = connection.get("httpx_client_factory") or httpx2.AsyncClient

    def factory(**kwargs: Any) -> httpx2.AsyncClient:
        return build(**{**kwargs, "timeout": httpx2.Timeout(connect, read=read)})

    transport = StreamableHttpTransport(
        connection["url"],
        headers={**(connection.get("headers") or {}), **(headers or {})},
        auth=_ClientAuth(auth) if isinstance(auth := connection.get("auth"), McpAuth) else auth,
        httpx_client_factory=factory,
    )
    return Client(transport)


class _Run:
    """The clients of one agent run, one per (server, credential source, headers)."""

    def __init__(self) -> None:
        self.closed = False
        self._live: dict[Any, Client] = {}
        self._locks: dict[Any, asyncio.Lock] = {}
        self._opened: list[Client] = []

    async def client(self, key: Any, make: Callable[[], Client], server_name: str | None) -> Client:
        # One lock per key: a slow token exchange or handshake holds up that server's calls only.
        async with self._locks.setdefault(key, asyncio.Lock()):
            client = self._live.get(key)
            # A transport failure ends a FastMCP session for good: the next call gets a new client.
            if client is None or not client.is_connected():
                client = make()
                await _preflight(client)
                with _rejections(client, server_name):
                    await client.__aenter__()
                self._live[key] = client
                self._opened.append(client)
            return client

    def drop(self, key: Any, client: Client) -> None:
        if self._live.get(key) is client:
            del self._live[key]

    async def aclose(self) -> None:
        self.closed = True
        # return_exceptions: a dead session re-raises what killed it.
        await asyncio.gather(*(client.close() for client in self._opened), return_exceptions=True)
        self._live, self._opened = {}, []  # nor do the clients, and the tokens they hold, outlive it


_RUN: contextvars.ContextVar[_Run | None] = contextvars.ContextVar("mcp_run", default=None)


def mcp_run(function: Callable[..., Any]) -> Callable[..., Any]:
    """Decorator: the coroutine or async generator is one agent run (see the module docstring).

    Tasks started inside inherit the run. A nested run joins the outer one, which closes the
    clients; a task that outlives its run falls back to a client per call.
    """

    @contextlib.asynccontextmanager
    async def run() -> AsyncIterator[None]:
        current = _RUN.get()
        if current is not None and not current.closed:
            yield
            return
        _RUN.set(started := _Run())
        try:
            yield
        finally:
            await started.aclose()

    if inspect.isasyncgenfunction(function):

        @functools.wraps(function)
        async def generator(*args: Any, **kwargs: Any) -> AsyncIterator[Any]:
            async with run(), contextlib.aclosing(function(*args, **kwargs)) as items:
                async for item in items:
                    yield item

        return generator

    @functools.wraps(function)
    async def coroutine(*args: Any, **kwargs: Any) -> Any:
        async with run():
            return await function(*args, **kwargs)

    return coroutine


# A 404 for the session id: as mcp words a bare one, and as the MCP SDK servers word their own
# (Python -32600, TypeScript -32001).
_SESSION_LOST = {
    (types.INVALID_REQUEST, "Session terminated"),
    (types.INVALID_REQUEST, "Session not found"),
    (-32001, "Session not found"),
}


async def _call(client: Client, tool: types.Tool, arguments: dict[str, Any], server_name: str | None) -> Any:
    await _preflight(client)
    with _rejections(client, server_name):
        return await (await as_langchain_tool(tool, client)).coroutine(**arguments)  # type: ignore[misc]


async def call_mcp_tool(
    tool: types.Tool, arguments: dict[str, Any], *, connection: dict[str, Any], server_name: str | None = None
) -> Any:
    """``tools/call`` → ``(content, artifact)``; an ``isError`` result raises ``ToolException``."""
    call_headers = connection.get("call_headers")
    headers = call_headers() if call_headers else {}
    make = functools.partial(mcp_client, connection, headers=headers)
    run = _RUN.get()
    if run is None or run.closed:
        return await _call(make(), tool, arguments, server_name)
    sent = sorted({**(connection.get("headers") or {}), **headers}.items())
    key = (connection["url"], id(connection.get("auth")), *sent)
    client = await run.client(key, make, server_name)
    try:
        return await _call(client, tool, arguments, server_name)
    except MCPError as error:
        if (error.code, error.message) not in _SESSION_LOST:
            raise
        # The server lost the session (a restart, an eviction) and refused the request before
        # dispatching it, so it never ran the tool. The run replaces its client and asks once more.
        run.drop(key, client)
        return await _call(await run.client(key, make, server_name), tool, arguments, server_name)


async def load_mcp_tools(
    connection: dict[str, Any],
    *,
    server_name: str,
    auth: httpx2.Auth | None = None,
) -> list[BaseTool]:
    """A server's tools as LangChain tools that call it with ``auth`` (see :func:`call_mcp_tool`)."""
    async with mcp_client(connection) as client:
        definitions = await client.list_tools()
        tools = [await as_langchain_tool(definition, client) for definition in definitions]
    calls = {**connection, "auth": auth} if auth is not None else connection

    def caller(definition: types.Tool) -> Callable[..., Awaitable[Any]]:
        async def call(**arguments: Any) -> Any:
            return await call_mcp_tool(definition, arguments, connection=calls, server_name=server_name)

        return call

    for tool, definition in zip(tools, definitions, strict=True):
        tool.coroutine = caller(definition)  # type: ignore[attr-defined]
        tool.handle_tool_error = False  # the auth and retry middleware classify the raised ToolException
    return tools
