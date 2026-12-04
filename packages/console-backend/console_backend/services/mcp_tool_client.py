"""Calling a single MCP tool.

Two callers need this, and they must agree: the scheduler evaluates a watch job's check
tool here, and the console UI previews the same call so a condition can be written
against a real response. If the two unwrapped a tool's output differently, the preview
would show a payload the job never sees.

Tools come from two places. Most are behind a tool gateway (``services/tool_gateways.py``),
named by their stored key ``"<server>/<tool>"``. The rest are this backend's own routes,
exposed on its own /mcp mount and named ``console_*``/``scheduler_*`` — reaching those
means calling ourselves over loopback with a token minted for our own audience, which is
exactly what agent-runner has always done to reach them from outside.

Both speak JSON-RPC over HTTP and answer in either JSON or SSE depending on the request,
so both shapes are handled for every method.
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass
from typing import Any

import httpx
from ringier_a2a_sdk.tools import (
    LiteLLMKeyError,
    UpstreamCredentialsError,
    UpstreamHeaders,
    call_with_upstream_retry,
    no_upstream_headers,
)
from ringier_a2a_sdk.utils.http_pool import LazyClient

from ..config import config
from ..utils.user_token import exchange_for_audience
from .connection_service import ConnectionService
from .tool_gateways import ToolRoutingError, ToolTarget, resolve_tool

logger = logging.getLogger(__name__)

#: How long a single tool call may take. The scheduler evaluates jobs concurrently, so a
#: slow tool delays only its own job, but an unbounded wait would hold a run open.
DEFAULT_TIMEOUT_SECONDS = 60.0


def _console_mcp_url() -> str:
    """This backend's own MCP mount, over loopback.

    Deliberately loopback rather than a configured public URL: the call must reach *this*
    instance, and it has no business leaving the pod to do it.
    """
    # API_PORT is what deployments set; CONSOLE_BACKEND_PORT is the local-dev
    # override, and must be honoured here too or this loopback call goes to a
    # port the backend is no longer listening on.
    port = os.getenv("API_PORT") or os.getenv("CONSOLE_BACKEND_PORT") or "5001"
    return f"http://127.0.0.1:{port}/mcp/"


@dataclass(frozen=True, slots=True)
class PreparedCall:
    """Where a stored tool name is called for one user, and the credential to call it with."""

    target: ToolTarget
    #: The token the server hosting the tool accepts ("" for a gateway that names no
    #: audience: LiteLLM identifies the user by their key, added per call).
    token: str


async def prepare_call(tool_name: str, user_access_token: str, *, user_id: str | None = None) -> PreparedCall:
    """Route `tool_name` for the user and mint the credential its server accepts.

    Each audience validates its own: the gateway rejects a token minted for this backend
    and vice versa, so which server a tool lives on decides which exchange to perform. For
    a gateway tool the gateway itself names the audience (``auth_headers``); a gateway
    that names no audience (LiteLLM: the user's key is added per call) asks for none, and
    the credential is then empty.

    Which gateway serves a key can depend on the user (Gatana next to LiteLLM): the
    gateways are then listed as the user, with tokens exchanged from the same subject
    token, and the answer cached per ``user_id`` (``tool_gateways.ServerOwners``).

    Raises:
        ValueError: the exchange was refused, or no gateway serves the tool.
    """
    exchanged: dict[str, str] = {}

    async def source(audience: str) -> str:
        if audience not in exchanged:
            exchanged[audience] = await exchange_for_audience(user_access_token, audience)
        return exchanged[audience]

    try:
        target = await resolve_tool(tool_name, user_id=user_id, token_for=source)
    except ToolRoutingError as exc:
        raise ValueError(str(exc)) from exc
    if target.is_console:
        return PreparedCall(target=target, token=await source(config.oidc.client_id))
    minted: list[str] = []

    async def identity(audience: str) -> str:
        token = await source(audience)
        minted.append(token)
        return token

    assert target.gateway is not None
    await target.gateway.auth_headers(target.server, identity)
    return PreparedCall(target=target, token=minted[-1] if minted else "")


async def _headers_for(target: ToolTarget, token: str) -> tuple[str, dict[str, str]]:
    """The URL and auth headers for one call to `target` with an already-minted `token`."""
    if target.is_console:
        return _console_mcp_url(), {"Authorization": f"Bearer {token}"}
    gateway = target.gateway
    assert gateway is not None
    # The aggregate endpoint when there is one: it resolves by name, so a Gatana call goes
    # to the same URL it always did.
    endpoint = gateway.endpoint(None if gateway.has_aggregate_endpoint else target.server)

    async def minted(_audience: str) -> str:
        return token

    headers = dict(endpoint.headers)
    headers.update(await gateway.auth_headers(target.server, minted))
    return endpoint.url, headers


#: The JSON-RPC id this client sends, so a streamed reply can be told from a
#: notification that happens to arrive first.
_CALL_ID = 1

# One process-wide pooled client, as llm_gateway does, instead of a fresh DNS lookup, TCP
# connect and TLS handshake to the same host on every call. This is the scheduler's
# per-poll hot path, and every "Run check now" as well. Per-call timeouts still vary, so
# each request passes its own `timeout=`.
_client = LazyClient(lambda: httpx.AsyncClient())


class GatewayError(RuntimeError):
    """The gateway could not be reached, or refused the call."""


class ToolNotFound(GatewayError):
    """The gateway does not expose a tool by that name."""


class GatewayTimeout(GatewayError):
    """The tool did not answer in time.

    A distinct type because callers map it differently — an HTTP 504 rather than a 502,
    a run failure rather than a configuration problem. It used to be recovered by
    matching the English of the message this module composes, so rewording that message
    silently turned every check-tool timeout into a 502 with no test failing.
    """


#: JSON-RPC codes that mean "no such method/tool" rather than "the server is unwell".
#: Preferred over reading the message, which is prose written by whichever server
#: answered: a tool legitimately reporting "resource not found" was classified as a
#: missing tool and surfaced as a 404.
_NOT_FOUND_CODES = frozenset({-32601, -32602})


@dataclass
class ToolCallResult:
    """Outcome of one tool call."""

    #: The response folded into a dict — the shape a JSONPath is evaluated against.
    result: dict[str, Any]
    elapsed_ms: int
    #: The tool ran but reported a failure of its own (MCP `isError`).
    is_error: bool = False


def parse_envelope(response: httpx.Response, expect_id: Any = None) -> dict[str, Any]:
    """Decode a JSON-RPC reply, which arrives as JSON or as a single SSE event.

    The reply is not necessarily the *first* event: a server may stream progress
    notifications or pings ahead of it. So take the first event that is a response —
    it carries `result` or `error`, and its `id` matches the request when one is given.
    Taking the first `data:` line whatever it is would hand a notification back as the
    tool's answer, and a condition would then be evaluated against `{}`.
    """
    content_type = response.headers.get("content-type", "")

    if "text/event-stream" not in content_type:
        return response.json()  # type: ignore[no-any-return]

    for line in response.text.strip().split("\n"):
        if not line.startswith("data:"):
            continue
        # A single optional space after the colon is SSE's own framing, not data.
        try:
            envelope = json.loads(line[5:].removeprefix(" "))
        except json.JSONDecodeError:
            continue
        if not isinstance(envelope, dict):
            continue
        if "result" not in envelope and "error" not in envelope:
            continue
        if expect_id is not None and envelope.get("id") != expect_id:
            continue
        return envelope

    logger.error("Unparsable SSE reply from MCP gateway: %s", response.text[:500])
    raise GatewayError("Invalid SSE response from MCP gateway")


def content_to_result(blocks: Any) -> dict[str, Any]:
    """Fold MCP content blocks into the dict a condition is evaluated against.

    A tool that returns a JSON object gives that object; one that returns text or a bare
    array is wrapped under "output", because a JSONPath needs a mapping at the root.
    """
    if isinstance(blocks, dict):
        return blocks
    if isinstance(blocks, str):
        return _from_text(blocks)
    if isinstance(blocks, list):
        texts = [b["text"] for b in blocks if isinstance(b, dict) and b.get("type") == "text" and "text" in b]
        combined = "\n".join(texts)
        return _from_text(combined) if combined else {}
    return {"output": str(blocks)}


def _from_text(text: str) -> dict[str, Any]:
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return {"output": text}
    return parsed if isinstance(parsed, dict) else {"output": parsed}


def extract_result(rpc_result: dict[str, Any]) -> dict[str, Any]:
    """Pull the payload out of a tools/call reply.

    Key presence, not truthiness: a tool that legitimately returns no content blocks
    must fold to {} rather than falling through to the raw JSON-RPC result.
    """
    if "structuredContent" in rpc_result:
        return content_to_result(rpc_result["structuredContent"])
    if "content" in rpc_result:
        return content_to_result(rpc_result["content"])
    return content_to_result(rpc_result)


#: Contract 4 for this backend's own calls: the in-process Nannos-held connections
#: provider (``services/upstream_credentials.py``), installed at startup. Unset, nothing
#: is forwarded — a gateway that holds its users' logins (Gatana) needs nothing.
_upstream_headers: UpstreamHeaders = no_upstream_headers


def set_upstream_credentials(provider: UpstreamHeaders | None) -> None:
    """Install the provider every tool call of this process uses (``None``: none)."""
    global _upstream_headers
    _upstream_headers = provider or no_upstream_headers


def upstream_credentials() -> UpstreamHeaders:
    return _upstream_headers


async def _post(url: str, headers: dict[str, str], body: dict[str, Any], timeout: float) -> dict[str, Any]:
    """One JSON-RPC POST; raw ``httpx`` errors escape (the retry reads a 401 off them)."""
    response = await _client.get().post(
        url,
        headers={**headers, "Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
        json=body,
        timeout=timeout,
    )
    response.raise_for_status()
    return parse_envelope(response, expect_id=body.get("id"))


def _with_upstream(headers: dict[str, str], upstream: dict[str, str], server: str | None) -> dict[str, str]:
    """``headers`` plus the upstream credential; never replacing a header the gateway set."""
    merged = dict(headers)
    taken = {k.lower() for k in headers}
    for key, value in upstream.items():
        if key.lower() in taken:
            logger.warning("Upstream header %s for server %s ignored: set by the gateway", key, server)
            continue
        merged[key] = value
    return merged


async def _annotations(url: str, headers: dict[str, str], call_name: str, timeout: float) -> dict[str, Any] | None:
    """The tool's MCP annotations from a ``tools/list`` on the same endpoint. Asked only
    when a rejected token makes a re-run's safety the question."""
    data = await _post(url, headers, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}, timeout)
    for tool in (data.get("result") or {}).get("tools") or []:
        if isinstance(tool, dict) and tool.get("name") == call_name:
            annotations = tool.get("annotations")
            return annotations if isinstance(annotations, dict) else None
    return None


async def call_tool(
    token: str,
    tool_name: str,
    arguments: dict[str, Any] | None = None,
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    user_ctx: Any = None,
    target: ToolTarget | None = None,
) -> ToolCallResult:
    """Call one MCP tool and return its response.

    The server is chosen from the tool's stored name — console tools are served here, a
    `"<server>/<tool>"` key by the gateway serving that server (see
    `services/tool_gateways.py`) — and `token` must come from `prepare_call`, whose
    `target` is passed on. Without a `target` the name is routed again for `user_ctx`
    without listing (enough wherever one gateway lists dynamically).

    `user_ctx` is the user the call runs as (a `User` or a user id). With it, a server
    whose logins Nannos holds is called with the user's upstream token, refreshed and
    re-run once when the server rejects it (ADR-0018 point 4).

    Raises:
        NeedCredentialsError: the user must connect the tool's server (again).
        ToolNotFound: the server rejected the tool name.
        GatewayTimeout: the tool did not answer within `timeout`.
        GatewayError: the server was unreachable or errored, or the user's gateway key
            could not be had.
    """
    if target is None:
        try:
            target = await resolve_tool(tool_name, user_id=_user_id_of(user_ctx))
        except ToolRoutingError as exc:
            raise ToolNotFound(str(exc)) from exc
    try:
        url, auth = await _headers_for(target, token)
    except LiteLLMKeyError as exc:
        # The user's gateway key could not be had (key source down, token refused): the
        # gateway is unavailable for this call, not a server bug.
        raise GatewayError(f"No gateway key for '{tool_name}': {exc}") from exc
    body = {
        "jsonrpc": "2.0",
        "id": _CALL_ID,
        "method": "tools/call",
        "params": {"name": target.call_name, "arguments": arguments or {}},
    }
    started = time.perf_counter()

    async def attempt(upstream: dict[str, str]) -> dict[str, Any]:
        return await _post(url, _with_upstream(auth, upstream, target.server), body, timeout)

    try:
        if target.server is None or target.is_console or user_ctx is None:
            data = await attempt({})
        else:
            server = target.server

            async def lookup() -> dict[str, Any] | None:
                return await _annotations(
                    url,
                    _with_upstream(auth, await _upstream_headers(server, user_ctx), server),
                    target.call_name,
                    timeout,
                )

            data = await call_with_upstream_retry(
                attempt,
                server=server,
                upstream_headers=_upstream_headers,
                user_ctx=user_ctx,
                tool=target.ref.tool if target.ref is not None else None,
                annotations=lookup,
                result_of=_rpc_outcome,
                connect_url=ConnectionService.connect_url(server),
            )
    except httpx.TimeoutException as exc:
        raise GatewayTimeout(f"'{tool_name}' did not respond within {timeout:.0f}s") from exc
    except httpx.HTTPStatusError as exc:
        raise GatewayError(f"{url} returned HTTP {exc.response.status_code} for '{tool_name}'") from exc
    except httpx.RequestError as exc:
        raise GatewayError(f"Cannot reach {url}: {type(exc).__name__}") from exc
    except UpstreamCredentialsError as exc:
        raise GatewayError(str(exc)) from exc

    elapsed_ms = int((time.perf_counter() - started) * 1000)

    if data.get("error") is not None:
        error = data["error"] if isinstance(data["error"], dict) else {}
        message = error.get("message") or "unknown gateway error"
        # An unknown tool is worth distinguishing: it means the job references something
        # the gateway no longer exposes, which is a configuration problem, not an outage.
        # Decided by code, with the message only as a fallback for servers that answer
        # a missing tool with a generic code.
        if error.get("code") in _NOT_FOUND_CODES or "unknown tool" in message.lower():
            raise ToolNotFound(f"'{tool_name}' is not available: {message}")
        raise GatewayError(f"'{tool_name}' failed: {message}")

    rpc_result = data.get("result") or {}
    return ToolCallResult(
        result=extract_result(rpc_result),
        elapsed_ms=elapsed_ms,
        is_error=bool(rpc_result.get("isError")),
    )


def _user_id_of(user_ctx: Any) -> str | None:
    """The user id a call's ``user_ctx`` names (a ``User`` or the id itself)."""
    if isinstance(user_ctx, str):
        return user_ctx or None
    user_id = getattr(user_ctx, "id", None)
    return user_id if isinstance(user_id, str) and user_id else None


def _rpc_outcome(data: dict[str, Any]) -> tuple[Any, bool]:
    """A JSON-RPC reply as ``(content, is_error)`` for the rejection check."""
    rpc_result = data.get("result") if isinstance(data, dict) else None
    if not isinstance(rpc_result, dict):
        return None, False
    return rpc_result.get("content"), bool(rpc_result.get("isError"))
