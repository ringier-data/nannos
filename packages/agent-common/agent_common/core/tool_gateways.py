"""Agent-side glue for the tool-gateway seam (ADR-0018).

``ringier_a2a_sdk.tools`` defines the gateways and the ``(server, tool)`` identity; this
module adapts them to LangChain MCP tools:

* :func:`default_gateways` — the deployment's gateways from the environment;
* :func:`gateway_interceptor` — a per-call ``langchain_mcp_adapters`` interceptor that
  identifies the user to the gateway (Gatana: a freshly minted bearer) and adds the
  Contract-4 upstream headers for the server;
* :func:`tool_key` / :func:`tool_matches` / :func:`select_by_entries` — whitelist matching on
  the stored identity rather than on the model-facing name;
* :func:`risk_identity` — the ``(tool_name, server_slug)`` pair the risk scores and HITL
  bypass rules are keyed by.

A gateway tool carries its identity as ``metadata["tool_ref"]`` (the ``"<server>/<tool>"``
key) next to ``metadata["server_name"]``. Console tools carry no ``tool_ref``: their key is
their name.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Awaitable, Callable, Iterable, Mapping
from contextvars import ContextVar
from typing import Any

from ringier_a2a_sdk.tools import (
    CONSOLE_SERVER,
    GatewayRegistry,
    ToolGateway,
    ToolRef,
    UpstreamHeaders,
    build_gateways,
    call_with_upstream_retry,
    entry_matches,
    no_upstream_headers,
    sanitize_tool_name,
)

logger = logging.getLogger(__name__)

#: Metadata key under which a gateway tool carries its stored identity.
TOOL_REF_METADATA_KEY = "tool_ref"

#: Server slug of tools that run in-process (no MCP server at all).
LOCAL_SERVER = "_self"


_default_upstream_headers: UpstreamHeaders | None = None


def set_default_upstream_headers(provider: UpstreamHeaders | None) -> None:
    """Install the process-wide Contract-4 provider (``None`` restores "no upstream headers").

    Every tool-call path in this process that is not handed a provider explicitly
    (orchestrator discovery, sub-agent discovery, scheduled runs) uses this one, so a
    service wires Nannos-held connections in once, at startup.
    """
    global _default_upstream_headers
    _default_upstream_headers = provider


def default_upstream_headers() -> UpstreamHeaders:
    """The process-wide provider; :func:`~ringier_a2a_sdk.tools.no_upstream_headers` unless one was installed."""
    return _default_upstream_headers or no_upstream_headers


def default_gateways(
    *,
    gatana_url: str | None = None,
    gatana_audience: str | None = None,
    direct_servers: str | None = None,
    names: str | None = None,
) -> GatewayRegistry:
    """The gateways this process routes tools through.

    Arguments override the environment (``TOOL_GATEWAYS``, ``MCP_GATEWAY_URL``,
    ``MCP_GATEWAY_CLIENT_ID``, ``MCP_DIRECT_SERVERS``); unset, ``TOOL_GATEWAYS`` is
    inferred from what is configured, which is the pre-seam behaviour.
    """
    return build_gateways(
        names=names if names is not None else (os.getenv("TOOL_GATEWAYS") or None),
        gatana_url=gatana_url if gatana_url is not None else os.getenv("MCP_GATEWAY_URL", ""),
        gatana_audience=gatana_audience or os.getenv("MCP_GATEWAY_CLIENT_ID", "gatana"),
        direct_servers=direct_servers if direct_servers is not None else os.getenv("MCP_DIRECT_SERVERS", ""),
    )


async def listing_upstream_headers(
    servers: Iterable[str],
    upstream_headers: UpstreamHeaders | None,
    user_ctx: Any,
    *,
    taken: Iterable[str] = (),
) -> dict[str, str]:
    """The user's upstream credential headers for LISTING ``servers``, best effort.

    A gateway that asks the upstream on the user's behalf to list its tools (LiteLLM: a
    server registered with ``oauth_delegate``, or an upstream that wants a token for
    ``tools/list``) lists nothing without the credential, so a listing carries the same
    upstream headers a call does. Unlike a call, a listing never fails on them: a user who
    has not connected a server (``NeedCredentialsError``) or a credentials store that is
    down is listed without, as before — the call raises ``need-credentials`` itself.
    Headers in ``taken`` (the gateway's own, case-insensitive) are never replaced.
    Gatana mode adds nothing: the provider answers ``{}`` for a gateway-held server.
    """
    if upstream_headers is None:
        return {}
    blocked = {k.lower() for k in taken}
    extra: dict[str, str] = {}
    for server in dict.fromkeys(servers):
        try:
            headers = await upstream_headers(server, user_ctx)
        except Exception as exc:  # noqa: BLE001 - a listing degrades, it never fails on a credential
            logger.info("Listing %s without the user's upstream credential (%s)", server, type(exc).__name__)
            continue
        for key, value in headers.items():
            if key.lower() not in blocked:
                extra[key] = value
    return extra


#: The MCP annotations of the tool being called, set by ``LazyMcpTool`` around each call.
#: The interceptors are bound per server, not per tool, so this is how the single
#: refresh-and-retry (``call_with_upstream_retry``) learns whether a rejected call is
#: safe to repeat (``readOnlyHint`` / ``idempotentHint``). Unset: not known safe.
current_tool_annotations: ContextVar[Mapping[str, Any] | None] = ContextVar("current_tool_annotations", default=None)


def gateway_interceptor(
    gateway: ToolGateway,
    server: str | None,
    token_source: Callable[[str], Awaitable[str]] | None,
    *,
    upstream_headers: UpstreamHeaders | None = None,
    user_ctx: Any = None,
) -> Callable[[Any, Any], Awaitable[Any]]:
    """An interceptor adding this call's identity + upstream headers for ``server``.

    Bound to one ``(gateway, server)`` — the connection it is attached to — so it never has
    to guess the server from ``request.server_name``. The endpoint's static headers are
    already on the connection and are not repeated. Without a ``token_source`` (standalone
    execution, a connection already carrying a bearer) the gateway's identity headers are
    left to the connection and only the upstream headers are added.

    A call to a named server goes through ``call_with_upstream_retry``: when the tool
    server rejects a Nannos-held token, the token is refreshed and the call re-run once
    where that is safe, else it raises ``NeedCredentialsError(rejected)`` (ADR-0018
    point 4). Every agent that calls gateway tools (orchestrator, sub-agents, scheduled
    runs) builds its interceptors here, so they all get it.
    """

    async def _inject(request: Any, handler: Any) -> Any:
        base: Mapping[str, Any] = request.headers or {}
        identity: dict[str, str] = {}
        if token_source is not None:
            identity = await gateway.call_headers(server, token_source, user_ctx=user_ctx, include_static=False)
            # Upstream headers never replace a header the gateway set (static or identity).
            taken = {k.lower() for k in (*gateway.endpoint(server).headers, *identity)}
        else:
            # Identity stays whatever the connection carries.
            taken = {k.lower() for k in base} | {"authorization"}

        async def _send(extra: Mapping[str, str]) -> Any:
            if not extra:
                return await handler(request)
            return await handler(request.override(headers={**base, **extra}))

        if upstream_headers is None or server is None:
            return await _send(identity)

        async def _attempt(upstream: Mapping[str, str]) -> Any:
            extra = dict(identity)
            for key, value in upstream.items():
                if key.lower() in taken:
                    logger.warning("Upstream header %s for server %s ignored: set by the gateway", key, server)
                    continue
                extra[key] = value
            return await _send(extra)

        listed = getattr(request, "name", None)
        tool = gateway.tool_ref(server, listed).tool if isinstance(listed, str) and listed else None
        return await call_with_upstream_retry(
            _attempt,
            server=server,
            upstream_headers=upstream_headers,
            user_ctx=user_ctx,
            tool=tool,
            annotations=current_tool_annotations.get(),
        )

    return _inject


def tool_key(tool: Any) -> str:
    """The stored identity of a tool: its ``tool_ref`` key, or its name for non-gateway tools."""
    metadata = getattr(tool, "metadata", None)
    if isinstance(metadata, Mapping):
        ref = metadata.get(TOOL_REF_METADATA_KEY)
        if isinstance(ref, str) and ref:
            return ref
    return str(getattr(tool, "name", ""))


def tool_ref_of(tool: Any) -> ToolRef | None:
    metadata = getattr(tool, "metadata", None)
    if isinstance(metadata, Mapping):
        ref = metadata.get(TOOL_REF_METADATA_KEY)
        if isinstance(ref, str) and ref:
            return ToolRef.try_parse(ref)
    return None


def tool_matches(entry: str, tool: Any) -> bool:
    """Whether a stored whitelist ``entry`` selects ``tool`` (see ``entry_matches``)."""
    return entry_matches(entry, key=tool_key(tool), model_name=str(getattr(tool, "name", "")))


def select_by_entries(entries: Iterable[str], tools: Iterable[Any]) -> tuple[dict[str, Any], set[str]]:
    """Resolve stored whitelist entries against ``tools``.

    Returns ``({model_name: tool}, unmatched_entries)``. One entry selects at most the
    tools it matches; a tool is returned once however many entries select it.
    """
    wanted = [e for e in entries if isinstance(e, str) and e.strip()]
    selected: dict[str, Any] = {}
    matched: set[str] = set()
    for tool in tools:
        for entry in wanted:
            if tool_matches(entry, tool):
                selected[str(tool.name)] = tool
                matched.add(entry)
    return selected, set(wanted) - matched


def risk_identity(tool_name: str, server_slug: str, tool: Any = None) -> tuple[str, str]:
    """The ``(tool_name, server_slug)`` pair risk scores and HITL bypass rules are keyed by.

    For a gateway tool that is its ``(server, tool)`` identity, with the tool part folded to
    its exposed form — the migrated stored form (console-backend migration 116). Console and
    in-process tools keep ``(name, server)``. A tool without a ``tool_ref`` on a gateway
    server (a tool built outside discovery) is keyed by its name with the ``<server>_``
    prefix stripped, which is the same identity in the Gatana naming.
    """
    ref = tool_ref_of(tool) if tool is not None else None
    if ref is not None:
        return sanitize_tool_name(ref.tool), ref.server
    if server_slug in (CONSOLE_SERVER, LOCAL_SERVER) or not server_slug:
        return tool_name, server_slug
    prefix = f"{server_slug}_"
    if tool_name.startswith(prefix) and len(tool_name) > len(prefix):
        return tool_name[len(prefix) :], server_slug
    return tool_name, server_slug


def bypass_rule_key(tool_name: str, server_slug: str, tool: Any = None) -> str:
    """The ``user_settings.tool_bypass_rules`` key of a tool: ``"<tool>::<server>"`` over :func:`risk_identity`."""
    name, server = risk_identity(tool_name, server_slug, tool)
    return f"{name}::{server}"
