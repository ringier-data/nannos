"""Raw-bytes tool catalogue: cards + lazily decoded schemas, no pydantic on the catalogue path.

Why
---
Materialising a gateway's tool catalogue through the MCP SDK amplifies the wire size
~7x into pydantic objects at the parse site (a 21.9 MB ``tools/list`` became ~663 MB of
live blocks), while the parsed schemas are barely used afterwards: listings and the
toolset selector need name/description/server, ``describe`` needs one schema, model
binding needs a handful, and the MCP server validates arguments on invoke anyway.

This module keeps the catalogue as **bytes**: every tool's input schema is stored as
canonical JSON (``bytes``) next to a lightweight :class:`ToolCard` (name, description,
parameter names, server). A :class:`LazyMcpTool` is a real ``BaseTool`` whose
``args_schema`` is decoded from those bytes on first access — so every existing
consumer (``convert_to_openai_tool``, ``tool.args``, ``describe_tool``, PTC signature
rendering, the interface hash) keeps working unchanged and only pays for the tools it
actually touches.

Ingest is a strategy (see :mod:`catalogue_ingest`): a stateless JSON-RPC ``tools/list``
over plain HTTP, or the same call through the MCP SDK session. Both produce the same
:class:`ServerCatalogue`. A catalogue is a **per-user view** — the gateway answers
``tools/list`` per bearer and a profile may hide tools of a server from one user and not
another — so there is deliberately no process-wide catalogue registry: each user's tools
own their catalogue's bytes for as long as the per-user discovery cache holds them, and
nothing may answer *which tools exist* except a listing made with that user's own token.

Names have two spaces, and the split lives here. A tool is **exposed** under
``sanitize_tool_name(wire_name)`` — the wire name with characters that PTC's
``tools.<camelCase(name)>`` namespace cannot express folded away — and is **called** by
its wire name (``CatalogueTool.call_name``). Ingest is the only place that sanitises a
tool name, and the config boundary where a stored whitelist enters a process (orchestrator
``registry``, agent-runner's job config) is the only place that sanitises a whitelist;
everything in between — binding, PTC exposure, whitelist filtering, catalogue lookups —
compares exposed names and nothing else.

Dispatch goes through ``ringier_a2a_sdk.utils.mcp_client.call_mcp_tool``: the one tool
being called is rebuilt as an ``mcp.types.Tool`` (a single small pydantic object, built
once per tool) and called on the run's client for its server, with ``langchain.mcp``
converting the result.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from langchain_core.tools import BaseTool, ToolException
from pydantic import PrivateAttr
from ringier_a2a_sdk.tools.tool_ref import sanitize_tool_name

from agent_common.core.stream_watchdog import await_with_keepalive
from agent_common.core.tool_search import first_line

logger = logging.getLogger(__name__)

_MCP_TOOL_CALL_TIMEOUT_DEFAULT = 300.0


def mcp_tool_call_timeout() -> float:
    """Seconds one MCP tool call may take, end to end (``MCP_TOOL_CALL_TIMEOUT_SECONDS``).

    300 s by default: the cap a delegated sub-agent already lives under
    (``SUBAGENT_STREAM_STALL_TIMEOUT_SECONDS``), so a call ends as its own tool error rather
    than as the whole sub-agent stalling out. An unparsable or non-positive value keeps the default.
    """
    raw = os.getenv("MCP_TOOL_CALL_TIMEOUT_SECONDS")
    try:
        value = float(raw) if raw is not None else _MCP_TOOL_CALL_TIMEOUT_DEFAULT
    except ValueError:
        value = 0.0
    if value > 0:
        return value
    logger.warning("MCP_TOOL_CALL_TIMEOUT_SECONDS=%r is not a positive number; using the default", raw)
    return _MCP_TOOL_CALL_TIMEOUT_DEFAULT


CatalogueSource = Literal["stateless", "mcp"]


def canonical_bytes(value: Any) -> bytes:
    """Serialise ``value`` to compact, key-sorted UTF-8 JSON.

    Canonical so identical schemas hash identically regardless of ingest source.
    """
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


# A tool name is exposed to an agent with PTC-hostile characters folded to "_" at ingest.
# A PTC agent reaches its tools as ``tools.<camelCase(name)>`` and ``langchain_quickjs``
# SKIPS any tool whose camelCase name is not a valid JS identifier. The gateway serves dotted
# names (``authrion-atp-v1_okrs.v1.search_okrs``) whose camelCase form is not an identifier,
# so all 29 tools of that server were in the catalogue yet invisible to every agent
# (2026-08-28). Sanitising here — the one seam every ingest path goes through — keeps the
# catalogue, the model-facing name and the PTC namespace in agreement; the original name is
# kept as ``wire_name`` for dispatch. The function itself lives in the SDK next to ToolRef,
# whose keys fold their tool part the same way (console-backend uses it without this package).


@dataclass(frozen=True, slots=True)
class ToolCard:
    """What listings need about a tool — never the schema body."""

    name: str
    description: str
    param_names: tuple[str, ...]
    server_name: str

    @property
    def first_line(self) -> str:
        return first_line(self.description)


@dataclass(slots=True)
class CatalogueTool:
    """One tool: its card plus undecoded schema bytes and the small MCP extras."""

    card: ToolCard
    schema_bytes: bytes
    output_schema_bytes: bytes | None = None
    annotations: dict[str, Any] | None = None
    meta: dict[str, Any] | None = None
    # The upstream name, set only when it differs from the exposed one (see
    # ``sanitize_tool_name``). Dispatch must use it: the server knows the tool by the name
    # it listed, not by the name we show the model.
    wire_name: str | None = None

    @property
    def name(self) -> str:
        return self.card.name

    @property
    def call_name(self) -> str:
        """The name to call on the MCP server — the upstream one when it was sanitised."""
        return self.wire_name or self.card.name

    def decode_schema(self) -> dict[str, Any]:
        schema = json.loads(self.schema_bytes)
        if not isinstance(schema, dict):
            # An MCP inputSchema must be a JSON-schema object; tolerate garbage with an
            # accept-anything schema rather than failing the whole tool.
            return {"type": "object", "properties": {}}
        return schema


@dataclass(slots=True)
class ServerCatalogue:
    """All tools of one MCP server, as bytes + cards, with a stable interface hash."""

    server_name: str
    tools: dict[str, CatalogueTool]
    interface_hash: str
    source: CatalogueSource
    fetched_at: float = field(default_factory=time.time)

    @property
    def cards(self) -> list[ToolCard]:
        return [t.card for t in self.tools.values()]

    @property
    def byte_size(self) -> int:
        return sum(len(t.schema_bytes) + len(t.output_schema_bytes or b"") for t in self.tools.values())


def _param_names(schema: Mapping[str, Any] | None) -> tuple[str, ...]:
    props = schema.get("properties") if isinstance(schema, Mapping) else None
    return tuple(str(k) for k in props) if isinstance(props, Mapping) else ()


def make_catalogue_tool(
    *,
    server_name: str,
    name: str,
    description: str | None,
    input_schema: Mapping[str, Any] | None,
    output_schema: Mapping[str, Any] | None = None,
    annotations: Mapping[str, Any] | None = None,
    meta: Mapping[str, Any] | None = None,
) -> CatalogueTool:
    """Build a :class:`CatalogueTool` from already-decoded (transient) values.

    Callers decode one tool at a time and drop the dicts right after; only the bytes
    and the card are retained.
    """
    schema: Mapping[str, Any] = (
        input_schema if isinstance(input_schema, Mapping) else {"type": "object", "properties": {}}
    )
    exposed_name = sanitize_tool_name(name)
    if exposed_name != name:
        logger.debug("Exposing MCP tool '%s' of '%s' as '%s'", name, server_name, exposed_name)
    card = ToolCard(
        name=exposed_name,
        description=description or "",
        param_names=_param_names(schema),
        server_name=server_name,
    )
    return CatalogueTool(
        card=card,
        schema_bytes=canonical_bytes(schema),
        output_schema_bytes=canonical_bytes(output_schema) if isinstance(output_schema, Mapping) else None,
        annotations=dict(annotations) if isinstance(annotations, Mapping) and annotations else None,
        meta=dict(meta) if isinstance(meta, Mapping) and meta else None,
        wire_name=name if exposed_name != name else None,
    )


def compute_interface_hash(tools: Iterable[CatalogueTool]) -> str:
    """SHA-256 over the sorted (name, description, schema bytes) — the tool *interface*.

    Same intent as ``LangGraphAgent._compute_interface_hash`` in the SDK (change when
    tools are added/removed or their schemas change), computed on bytes so it never
    requires decoding a schema.
    """
    h = hashlib.sha256()
    for tool in sorted(tools, key=lambda t: t.name):
        h.update(tool.card.name.encode("utf-8"))
        h.update(b"\x00")
        h.update(tool.card.description.encode("utf-8"))
        h.update(b"\x00")
        h.update(tool.schema_bytes)
        h.update(b"\x01")
    return h.hexdigest()


def build_server_catalogue(
    server_name: str, tools: Iterable[CatalogueTool], source: CatalogueSource
) -> ServerCatalogue:
    by_name: dict[str, CatalogueTool] = {}
    for tool in tools:
        if tool.name in by_name:
            # Two upstream names can collide once sanitised ("a.b" and "a_b"): say which
            # wire names were involved, or the drop looks like the server listing a tool
            # twice.
            logger.warning(
                "Duplicate tool name '%s' on server '%s' — keeping the first (wire names: '%s', '%s')",
                tool.name,
                server_name,
                by_name[tool.name].call_name,
                tool.call_name,
            )
            continue
        by_name[tool.name] = tool
    return ServerCatalogue(
        server_name=server_name,
        tools=by_name,
        interface_hash=compute_interface_hash(by_name.values()),
        source=source,
    )


class LazyMcpTool(BaseTool):
    """A ``BaseTool`` over a :class:`CatalogueTool` whose schema stays as bytes until needed.

    * ``name`` / ``description`` / ``metadata`` come from the card (cheap, always set).
    * ``args_schema`` is a normal pydantic field, populated from ``schema_bytes`` the
      first time it is read (``__getattribute__`` hook), so ``convert_to_openai_tool``,
      ``tool.args``, ``tool_call_schema`` and direct ``tool.args_schema`` reads all see a
      plain JSON-schema dict exactly like a ``langchain.mcp`` tool — but only the
      tools that are bound, described or invoked ever decode.
    * Invocation goes through ``ringier_a2a_sdk.utils.mcp_client.call_mcp_tool``: the run's
      client for the tool's server, with ``langchain.mcp`` converting the result.

    The MCP connection and its auth slot (which mints the user's bearer for
    each call — see ``agent_common.core.token_provider``) are private attributes on the
    tool, never on the shared catalogue: catalogue bytes are shared across users,
    connections and credentials are not. A connection may still carry a static bearer
    when no token provider is configured (standalone execution).
    """

    server_name: str
    response_format: Literal["content", "content_and_artifact"] = "content_and_artifact"

    _entry: CatalogueTool = PrivateAttr()
    _connection: Any = PrivateAttr(default=None)
    _mcp_definition: Any = PrivateAttr(default=None)
    # How a call to a gateway tool is made around the ``tools/call`` (identity + upstream
    # headers, the single refresh-and-retry; ``agent_common.core.tool_gateways.gateway_call``).
    # ``None``: the connection alone carries everything (console-backend's own tools).
    _gateway_call: Any = PrivateAttr(default=None)

    def __getattribute__(self, item: str) -> Any:
        if item == "args_schema":
            values = object.__getattribute__(self, "__dict__")
            if values.get("args_schema") is None:
                private = object.__getattribute__(self, "__pydantic_private__") or {}
                entry = private.get("_entry")
                if entry is None:
                    raise RuntimeError(
                        f"LazyMcpTool '{values.get('name')}' is not bound to a catalogue entry; "
                        "construct it via make_lazy_tool()/build_lazy_tools()"
                    )
                values["args_schema"] = entry.decode_schema()
            return values["args_schema"]
        return object.__getattribute__(self, item)

    @property
    def coroutine(self) -> Callable[..., Awaitable[Any]]:
        """The async implementation, exposed like ``StructuredTool.coroutine``.

        Wrappers that re-package MCP tools (``_wrap_tool_with_agent_name`` in the
        orchestrator, ``DynamicLocalAgentRunnable._wrap_with_agent_name``) read
        ``tool.coroutine`` and would silently skip a tool without one.
        """

        async def _call(**kwargs: Any) -> Any:
            return await self._arun(**kwargs)

        return _call

    @property
    def catalogue_entry(self) -> CatalogueTool:
        return self._entry

    @property
    def schema_decoded(self) -> bool:
        """True once ``args_schema`` has been materialised (test/diagnostic hook)."""
        return object.__getattribute__(self, "__dict__").get("args_schema") is not None

    def _definition(self) -> Any:
        """The ``mcp.types.Tool`` this entry is called as (no network; built once per tool)."""
        if self._mcp_definition is None:
            from mcp.types import Tool as MCPTool

            entry = self._entry
            self._mcp_definition = MCPTool(
                # The server's own name for the tool; ``self.name`` may be the sanitised one.
                name=entry.call_name,
                description=entry.card.description or None,
                inputSchema=self.args_schema if isinstance(self.args_schema, dict) else entry.decode_schema(),
                annotations=entry.annotations,  # type: ignore[arg-type]
                _meta=entry.meta,
            )
        return self._mcp_definition

    def _run(self, *args: Any, **kwargs: Any) -> Any:
        raise NotImplementedError("MCP tools are async-only; use ainvoke()")

    async def _arun(self, *args: Any, **kwargs: Any) -> Any:
        # Raises ``ToolException`` on an MCP ``isError`` result rather than returning it: inside a
        # PTC ``eval`` a returned error would hide from the auth-park and need-credentials
        # detection (ptc_guard). Pinned by test_catalogue_tools_raise_on_an_mcp_is_error_result.
        from ringier_a2a_sdk.utils.mcp_client import call_mcp_tool

        # A tool call yields no stream parts while the server works, so the sub-agent's idle
        # watchdog (LLM_INTER_CHUNK_TIMEOUT, 60 s) cannot tell a slow tool from a hung stream.
        # Without the keepalive it aborts the turn and resumes from the checkpoint, which
        # replays this call: a write slower than the budget runs twice. With the keepalive the
        # watchdog no longer bounds the call, and the MCP read timeout resets on every byte (a
        # server that keeps pinging never trips it), so the call carries its own deadline. Past
        # it the call ends as a tool error, never a replay: the server may have done the work.
        definition = self._definition()
        connection = self._connection

        async def send(extra: Mapping[str, str]) -> Any:
            # ``extra``: this call's identity and upstream headers (a gateway call), never kept
            # on the tool's connection.
            sent = {**connection, "headers": {**(connection.get("headers") or {}), **extra}} if extra else connection
            return await call_mcp_tool(definition, kwargs, connection=sent, server_name=self.server_name)

        gateway_call = self._gateway_call
        entry = self._entry
        call = (
            send({})
            if gateway_call is None
            else gateway_call(send, listed_name=entry.call_name, annotations=entry.annotations or None)
        )
        deadline = mcp_tool_call_timeout()
        try:
            async with asyncio.timeout(deadline) as scope:
                return await await_with_keepalive(call, source=f"mcp:{self.name}")
        except TimeoutError:
            if not scope.expired():
                raise
            raise ToolException(
                f"{self.name} did not finish within {deadline:g} s and was stopped. The server may "
                "still have carried it out: check its effect before calling it again."
            ) from None


def build_lazy_tools(
    catalogue: ServerCatalogue,
    *,
    connection: Any,
    extra_metadata: Mapping[str, Any] | None = None,
    ref_for: Callable[[CatalogueTool], Any] | None = None,
    gateway_call: Any = None,
) -> list[LazyMcpTool]:
    """Wrap every catalogue entry as a :class:`LazyMcpTool` bound to ``connection``.

    Metadata is the tool's ``annotations`` flattened plus ``_meta``, and always carries
    ``server_name`` (discovery previously stamped it after the fact). ``ref_for`` maps an
    entry to its ``ToolRef`` (the gateway's translation of the listed name), stamped as
    ``metadata["tool_ref"]``; console tools have none. ``gateway_call`` (one per server, see
    ``agent_common.core.tool_gateways.gateway_call``) wraps every call of these tools.
    """
    return [
        make_lazy_tool(
            entry,
            server_name=catalogue.server_name,
            connection=connection,
            extra_metadata=extra_metadata,
            tool_ref=ref_for(entry) if ref_for is not None else None,
            gateway_call=gateway_call,
        )
        for entry in catalogue.tools.values()
    ]


#: Metadata keys only Nannos sets; never taken from a listed tool's annotations.
_RESERVED_METADATA = frozenset({"_meta", "tool_ref", "server_name"})


def make_lazy_tool(
    entry: CatalogueTool,
    *,
    server_name: str,
    connection: Any,
    extra_metadata: Mapping[str, Any] | None = None,
    tool_ref: Any = None,
    gateway_call: Any = None,
) -> LazyMcpTool:
    """Wrap one catalogue entry as a :class:`LazyMcpTool` bound to ``connection``.

    ``tool_ref`` (a ``ToolRef``) is the tool's stored identity; its key is stamped as
    ``metadata["tool_ref"]`` and its server as ``server_name``.
    """
    # Annotations come from the listing, so from the upstream server: they may never set a key
    # Nannos itself decides on (the connect stand-in marker, the gateway stamp, the identity).
    metadata: dict[str, Any] = {
        k: v for k, v in (entry.annotations or {}).items() if k not in _RESERVED_METADATA and not k.startswith("nannos_")
    }
    if entry.meta is not None:
        metadata["_meta"] = entry.meta
    metadata["server_name"] = server_name
    if tool_ref is not None:
        metadata["tool_ref"] = tool_ref.key
        metadata["server_name"] = tool_ref.server
        server_name = tool_ref.server
    if extra_metadata:
        metadata.update(extra_metadata)
    tool = LazyMcpTool(
        name=entry.name,
        description=entry.card.description,
        metadata=metadata,
        server_name=server_name,
    )
    tool._entry = entry
    tool._connection = connection
    tool._gateway_call = gateway_call
    return tool
