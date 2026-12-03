"""MCP tool calls through ``langchain.mcp`` (FastMCP 4, mcp 2.x): one client per server per run.

Inside an agent run (:func:`mcp_run`: a user turn, a scheduled run) every call to one MCP
server shares one ``fastmcp.Client``, opened by the first call and closed when the run ends,
so the protocol is negotiated once per run. Outside a run a call opens and closes its own.
Tools hold a connection (a dict), never a client, so they outlive runs. Its keys: ``url``,
``headers``, ``timeout`` / ``sse_read_timeout``, ``httpx_client_factory``, ``auth`` (an
``httpx2.Auth``, normally :class:`McpAuth`: the token is asked for per request and is never in
the connection, a tool, state or config) and ``call_headers`` (a callable evaluated in the
calling task, e.g. cost attribution).
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import functools
import inspect
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import timedelta
from typing import Any

import httpx2
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from langchain.mcp import as_langchain_tool
from langchain_core.tools import BaseTool
from mcp import types

from .mcp_progress import CallbackContext

logger = logging.getLogger(__name__)
StreamableHttpConnection = dict  # its keys: see the module docstring


class McpAuth(httpx2.Auth):
    """Bearer from ``token(stale)``, asked per request; on a 401 one new token and one replay.

    ``stale`` is the token the server just rejected (``None`` otherwise), so a memoising source
    can drop it. A 403, or a 401 for the new token, is final.
    """

    def __init__(self, token: Callable[[str | None], Awaitable[str]]) -> None:
        self.token = token

    async def async_auth_flow(self, request: httpx2.Request) -> AsyncIterator[httpx2.Request]:
        token = await self.token(None)
        request.headers["Authorization"] = f"Bearer {token}"
        response = yield request
        if response.status_code != 401:
            return
        try:
            fresh = await self.token(token)
        except Exception as error:  # noqa: BLE001 - raising here would end the session; the 401 stands
            logger.warning("MCP server answered 401 and no new token could be minted (%s)", type(error).__name__)
            return
        if fresh != token:
            request.headers["Authorization"] = f"Bearer {fresh}"
            yield request


def mcp_client(
    connection: dict[str, Any],
    *,
    headers: dict[str, str] | None = None,
    on_progress: Callable[..., Awaitable[None]] | None = None,
    server_name: str | None = None,
) -> Client:
    """A FastMCP client for ``connection``, not yet connected: use it as a context manager."""
    limits = [connection.get("timeout") or 30.0, connection.get("sse_read_timeout") or 300.0]
    connect, read = (v.total_seconds() if isinstance(v, timedelta) else float(v) for v in limits)
    build = connection.get("httpx_client_factory") or httpx2.AsyncClient

    def factory(**kwargs: Any) -> httpx2.AsyncClient:
        return build(**{"follow_redirects": True, **kwargs, "timeout": httpx2.Timeout(connect, read=read)})

    progress_handler = None
    if on_progress is not None:
        # Set per client, so it knows the server but not which of the run's calls reported.
        async def progress_handler(progress: float, total: float | None, message: str | None) -> None:
            await on_progress(progress, total, message, CallbackContext(server_name=server_name))

    transport = StreamableHttpTransport(
        connection["url"],
        headers={**(connection.get("headers") or {}), **(headers or {})},
        auth=connection.get("auth"),
        httpx_client_factory=factory,
    )
    return Client(transport, progress_handler=progress_handler)


class _Run:
    """The clients of one agent run, one per (server, credential source, headers)."""

    def __init__(self) -> None:
        self.closed = False
        self._live: dict[Any, Client] = {}
        self._opened: list[Client] = []
        self._lock = asyncio.Lock()

    async def client(self, key: Any, make: Callable[[], Client]) -> Client:
        async with self._lock:
            client = self._live.get(key)
            # A transport failure ends a FastMCP session for good: the next call gets a new client.
            if client is None or not client.is_connected():
                client = make()
                await client.__aenter__()
                self._live[key] = client
                self._opened.append(client)
            return client

    async def aclose(self) -> None:
        self.closed = True
        for client in self._opened:
            with contextlib.suppress(Exception):  # a dead session re-raises what killed it
                await client.close()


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


async def call_mcp_tool(
    tool: types.Tool,
    arguments: dict[str, Any],
    *,
    connection: dict[str, Any],
    server_name: str | None = None,
    on_progress: Callable[..., Awaitable[None]] | None = None,
) -> Any:
    """``tools/call`` → ``(content, artifact)``; an ``isError`` result raises ``ToolException``."""
    auth = connection.get("auth")
    if isinstance(auth, McpAuth):
        await auth.token(None)  # a credential failure is raised here, in the caller's task
    call_headers = connection.get("call_headers")
    headers = call_headers() if call_headers else {}
    make = functools.partial(mcp_client, connection, headers=headers, on_progress=on_progress, server_name=server_name)
    run = _RUN.get()
    if run is None or run.closed:
        client = make()
    else:
        key = (connection["url"], id(auth), *sorted({**(connection.get("headers") or {}), **headers}.items()))
        client = await run.client(key, make)
    return await (await as_langchain_tool(tool, client)).coroutine(**arguments)  # type: ignore[misc]


async def load_mcp_tools(
    connection: dict[str, Any],
    *,
    server_name: str,
    auth: httpx2.Auth | None = None,
    on_progress: Callable[..., Awaitable[None]] | None = None,
) -> list[BaseTool]:
    """A server's tools as LangChain tools that call it with ``auth`` (see :func:`call_mcp_tool`)."""
    async with mcp_client(connection) as client:
        definitions = await client.list_tools()
        tools = [await as_langchain_tool(definition, client) for definition in definitions]
    calls = {**connection, "auth": auth} if auth is not None else connection

    def caller(definition: types.Tool) -> Callable[..., Awaitable[Any]]:
        async def call(**arguments: Any) -> Any:
            return await call_mcp_tool(
                definition, arguments, connection=calls, server_name=server_name, on_progress=on_progress
            )

        return call

    for tool, definition in zip(tools, definitions, strict=True):
        tool.coroutine = caller(definition)  # type: ignore[attr-defined]
        tool.handle_tool_error = False  # the auth and retry middleware classify the raised ToolException
    return tools
