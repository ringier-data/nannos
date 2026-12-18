"""What an outside client sees and what its calls do (ADR-0018 point 9, Amendments 8 and 10).

* **Who.** :class:`Caller`: the user (their :class:`~tool_gateway.identity.UserIdentity`,
  traded from the client's front-door token) and the OAuth client (``azp``), recorded, never
  matched; plus the client's conversation and request ids when it sends them.
* **What.** ``tools/list`` is the user's own tools: their gateway tools through the SDK's seam
  (each gateway lists per user, so the user's access policy applies; a server two gateways
  serve is listed once, from the copy the takeover rule picks), and the console's own tools
  (console-backend's ``/mcp`` as one more gateway). Nothing narrows them further. A server the
  user must connect first is one ``connect_<server>`` stand-in. A gateway that fails, or whose
  audience the identity provider will not exchange into, leaves the others' tools.
* **How.** A call goes to the gateway its listing came from, as the user (identity headers
  from the user's exchanged token), with the user's Nannos-held upstream credential where the
  server's holder is ``nannos`` and the single refresh-and-retry (Contract 4). A missing
  connection is a tool error with the connect link; a refused identity a tool error saying why.
* **Record.** Every call, refused or not, is one row of the tool-call log; never a value.
* **Channels.** The same service answers Nannos's own agents on the internal endpoint
  (Amendment 11, :mod:`tool_gateway.internal`): a caller's ``channel`` is ``agent`` there.
  Agents see gateway tools only (they reach console tools on console-backend's ``/mcp``
  themselves), named ``<server>_<tool>`` unsanitized (:func:`agent_tool_name`), and a server
  the user must connect answers Contract 2's ``need_credentials`` envelope as the error's text,
  which the agents' auth-card and run-parking paths read.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx
import mcp.types as mcp_types
from ringier_a2a_sdk.auth.need_credentials import (
    HOLDER_NANNOS,
    NeedCredentials,
    NeedCredentialsError,
    NeedCredentialsReason,
    connect_url_for,
    detect_need_credentials,
)
from ringier_a2a_sdk.tools import (
    CONNECT_FIRST_META_KEY,
    GatewayRegistry,
    ToolGateway,
    ToolRef,
    UpstreamCredentialsError,
    call_with_upstream_retry,
    sanitize_tool_name,
)

from .config import CHANNEL_AGENT, CHANNEL_FRONT_DOOR, Config
from .gateways import (
    CONSOLE_NOT_SERVED,
    ConsoleGateway,
    GatewayError,
    NeedsConnection,
    UpstreamCredentials,
    console_tool_name,
    list_gateway_raw_tools,
    rpc,
)
from .identity import GatewayIdentityRefused, UserIdentity
from .tool_calls import ToolCallLog, ToolCallRecord

logger = logging.getLogger(__name__)
#: Seconds a listing that missed a gateway is reused: the next request tries that gateway again.
PARTIAL_LISTING_TTL_S = 5.0
#: How long after a user's listing expired an agent's call may still resolve its tool name in it
#: (same entitlement stamp), while a fresh listing is made in the background.
STALE_NAME_RESOLUTION_S = 600.0

#: Longest tool name served (the MCP specification's limit; the shortest is one character).
_MAX_TOOL_NAME = 128
#: The ``_meta`` key of a tool error carrying Contract 2's ``NeedCredentials``. Not
#: ``structuredContent``, which must match the tool's own output schema when it has one.
NEED_CREDENTIALS_META_KEY = "nannos/need_credentials"
#: Characters of an upstream error message passed on to the client.
_MAX_ERROR_TEXT = 500
#: Request ``_meta`` keys a client names its conversation and the user's request by, best
#: first. ChatGPT: ``openai/session`` is the same for every call of one chat,
#: ``openai/request_id`` for every call answering one message.
CONVERSATION_META_KEYS = ("openai/session",)
REQUEST_META_KEYS = ("openai/request_id",)
_MAX_CORRELATION_ID = 200


class _Listing(list):
    """A user's listing, with the gateways that did not answer it (empty when complete)."""

    def __init__(self, tools: Iterable[Any], *, failed: tuple[str, ...] = ()) -> None:
        super().__init__(tools)
        self.failed = failed


class ToolView(Protocol):
    """The part of a caller's tools an endpoint works on (a tool set). ``None`` where one is
    taken means all of the caller's tools."""

    #: The set's slug, recorded on every call made through it.
    slug: str

    def selects(self, tool: ListedTool) -> bool:
        """Whether the listed tool is in the view."""
        ...

    def may_name(self, name: str) -> bool:
        """Whether a tool in the view could be listed under ``name``, whatever the gateways
        answer: false means the name is unknown here even when a listing is incomplete."""
        ...


class FrontDoorUnknownTool(Exception):
    """``tools/call`` named a tool the caller is not listed (already recorded): a protocol
    error for the client (``-32602``), not a tool result."""


@dataclass(frozen=True, slots=True)
class Caller:
    """Who is calling: the user, the OAuth client (an agent: its Keycloak client), the client's
    correlation ids, and the channel the call came in on."""

    identity: UserIdentity
    oauth_client_id: str
    conversation: str | None = None
    client_request: str | None = None
    channel: str = CHANNEL_FRONT_DOOR
    #: An agent's per-turn entitlement stamp (Amendment 11), part of its listing's cache key.
    entitlement: str | None = None

    @property
    def agent(self) -> bool:
        return self.channel == CHANNEL_AGENT

    @property
    def user_id(self) -> str:
        return self.identity.user_id


def client_correlation(meta: Any) -> tuple[str | None, str | None]:
    """The client's conversation and request ids from a request's ``_meta``, or None each.
    Opaque ids, kept as sent (trimmed); never content."""

    def first(keys: tuple[str, ...]) -> str | None:
        if not isinstance(meta, dict):
            return None
        for key in keys:
            value = meta.get(key)
            if isinstance(value, (str, int)) and str(value).strip():
                return str(value).strip()[:_MAX_CORRELATION_ID]
        return None

    return first(CONVERSATION_META_KEYS), first(REQUEST_META_KEYS)


@dataclass(frozen=True, slots=True)
class ListedTool:
    """A tool served to one caller."""

    name: str
    ref: ToolRef
    gateway: ToolGateway
    raw: dict[str, Any]
    #: Set for a connect stand-in: the server the user must connect first (no real tool).
    connect_first: NeedCredentials | None = None

    @property
    def console(self) -> bool:
        return isinstance(self.gateway, ConsoleGateway)

    def annotations(self) -> mcp_types.ToolAnnotations | None:
        """What the tool's server declared (console tools: what console-backend declares from
        each route), passed on as a gateway does; none declared, none sent."""
        raw = self.raw.get("annotations")
        if not isinstance(raw, dict):
            return None
        try:
            return mcp_types.ToolAnnotations.model_validate(raw)
        except ValueError:
            logger.warning("Front door: tool %s declares annotations Nannos cannot read; none passed on", self.ref.key)
            return None

    def as_mcp(self) -> mcp_types.Tool:
        return mcp_types.Tool(
            name=self.name,
            title=self.raw.get("title") or None,
            description=self.raw.get("description"),
            input_schema=self.raw.get("inputSchema") or {"type": "object"},
            output_schema=self.raw.get("outputSchema") or None,
            annotations=self.annotations(),
        )


@dataclass
class _Cached:
    value: Any
    expires: float


@dataclass
class _TtlCache:
    max_entries: int = 512
    _entries: dict[Any, _Cached] = field(default_factory=dict)

    def get(self, key: Any) -> Any:
        hit = self._entries.get(key)
        if hit is None or hit.expires <= time.monotonic():
            return None  # an expired entry stays (until evicted) for :meth:`stale`
        return hit.value

    def stale(self, key: Any, max_age: float) -> Any:
        """The entry even if expired, while it expired less than ``max_age`` seconds ago."""
        hit = self._entries.get(key)
        if hit is None or hit.expires + max_age <= time.monotonic():
            return None
        return hit.value

    def put(self, key: Any, value: Any, ttl: float) -> None:
        if ttl <= 0:
            return
        if len(self._entries) >= self.max_entries:
            now = time.monotonic()
            for stale in [k for k, v in self._entries.items() if v.expires <= now]:
                self._entries.pop(stale, None)
            if len(self._entries) >= self.max_entries:
                self._entries.pop(next(iter(self._entries)))
        self._entries[key] = _Cached(value, time.monotonic() + ttl)

    def clear(self) -> None:
        self._entries.clear()


def front_door_tool_name(ref: ToolRef) -> str:
    """The name an outside client sees for a gateway tool: ``<server>_<tool>`` in exposed form,
    whatever gateway serves it, so two servers' tools never collide in one client."""
    return sanitize_tool_name(f"{ref.server}_{ref.tool}")


def agent_tool_name(ref: ToolRef) -> str:
    """The name an agent sees for a gateway tool on the internal endpoint: ``<server>_<tool>``,
    as the agents' :class:`~ringier_a2a_sdk.tools.NannosToolGateway` splits it again (never
    sanitized here: the agents derive their model-facing names themselves)."""
    return f"{ref.server}_{ref.tool}"


def tool_error(message: str, *, need_credentials: NeedCredentials | None = None) -> mcp_types.CallToolResult:
    """A tool error the outside client's model reads: prose first (with the connect link),
    the contract as data in ``_meta``."""
    meta = None
    if need_credentials is not None:
        meta = {NEED_CREDENTIALS_META_KEY: need_credentials.model_dump(mode="json")}
    return mcp_types.CallToolResult(
        content=[mcp_types.TextContent(type="text", text=message)], meta=meta, is_error=True
    )


def _servable_name(name: str) -> bool:
    return 1 <= len(name) <= _MAX_TOOL_NAME


class FrontDoorService:
    def __init__(
        self,
        *,
        config: Config,
        registry: Callable[[], GatewayRegistry],
        console: ConsoleGateway | None,
        upstream: UpstreamCredentials | None,
        log: ToolCallLog | None,
        http_client: httpx.AsyncClient,
    ) -> None:
        self._config = config
        self._registry = registry
        self._console = console
        self._upstream = upstream
        self._log = log
        self._http = http_client
        self._listings = _TtlCache()
        self._listing_locks: dict[tuple[str, bool, str | None], asyncio.Lock] = {}
        self._background: set[asyncio.Task[Any]] = set()

    def need_credentials_message(self, need: NeedCredentials) -> str:
        """What the user is told when a server needs them to connect (no sign-in card here)."""
        server = need.server or "tool"
        if need.message:
            lead = need.message
        elif need.reason == NeedCredentialsReason.REJECTED:
            lead = f"Your {server} account refused the sign-in Nannos holds for it; connect it again."
        elif need.reason == NeedCredentialsReason.EXPIRED:
            lead = f"Your {server} sign-in in Nannos has expired."
        else:
            lead = f"Your {server} account is not connected to Nannos."
        parts = [lead]
        if need.connect_url:
            parts.append(f"Connect it here, then try again: {need.connect_url}")
        if need.holder == HOLDER_NANNOS and self._config.connections_page_url:
            parts.append(f"Your connections: {self._config.connections_page_url}")
        return "\n".join(parts)

    def need_credentials_error(self, caller: Caller, need: NeedCredentials) -> mcp_types.CallToolResult:
        """A tool error for a server the user must connect: prose for an outside client, the
        contract's envelope for an agent (whose detection reads it from the text)."""
        if caller.agent:
            return tool_error(need.to_error_text(), need_credentials=need)
        return tool_error(self.need_credentials_message(need), need_credentials=need)

    # ---------------------------------------------------------------------- tools/list

    @staticmethod
    def _listing_key(caller: Caller) -> tuple[str, bool, str | None]:
        return (caller.user_id, caller.agent, caller.entitlement)

    async def _call_listing(self, caller: Caller, name: str, server: str | None) -> list[ListedTool]:
        """The listing a call resolves ``name`` in. An agent's call does not wait for a full
        listing of every gateway when its cached one has just expired: the expired one (same
        user, same entitlement stamp, so no grant changed since) resolves the name while a
        fresh listing is made in the background. The gateway still checks the user's access
        on the call itself. Anything else lists as usual."""
        key = self._listing_key(caller)
        if caller.agent and self._listings.get(key) is None:
            stale = self._listings.stale(key, STALE_NAME_RESOLUTION_S)
            if stale is not None:
                listed = await self.channel_tools(caller, server, listing=stale)
                if any(t.name == name for t in listed):
                    self._refresh_in_background(caller)
                    return listed
        return await self.channel_tools(caller, server)

    def _refresh_in_background(self, caller: Caller) -> None:
        task = asyncio.create_task(self.list_tools(caller))
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def channel_tools(
        self, caller: Caller, server: str | None = None, *, listing: list[ListedTool] | None = None
    ) -> list[ListedTool]:
        """The tools served on ``caller``'s channel, optionally one server's.

        The front door: every listed tool, by its front-door name. An agent: the gateway tools
        and connect stand-ins (no console tools), named by :func:`agent_tool_name`; a name two
        servers would share in one listing is served once (the per-server endpoint has both).
        """
        listed = listing if listing is not None else await self.list_tools(caller)
        # A filtered list keeps the gateways the listing missed: a tool absent from it may be
        # served by one of them (call_tool answers "try again", not "unknown").
        failed = listed.failed if isinstance(listed, _Listing) else ()
        if not caller.agent:
            return _Listing((t for t in listed if server is None or t.ref.server == server), failed=failed)
        served: list[ListedTool] = []
        seen: set[str] = set()
        for tool in listed:
            if tool.console or (server is not None and tool.ref.server != server):
                continue
            name = agent_tool_name(tool.ref)
            if name in seen:
                logger.warning("Agent listing: tool %s skipped (name not unique; listed per server)", tool.ref.key)
                continue
            seen.add(name)
            served.append(dataclasses.replace(tool, name=name))
        return _Listing(sorted(served, key=lambda t: t.name), failed=failed)

    async def list_tools(self, caller: Caller) -> list[ListedTool]:
        """The tools ``caller`` may see, ordered by name; cached per user for the listing TTL.

        One listing per user at a time: concurrent requests (a client searching twice at once)
        wait for it instead of listing every gateway again. A listing that missed a gateway (a
        timeout, an error) is kept only briefly, so the next request tries that gateway again
        instead of serving the partial list for the whole TTL.

        Keyed by the user, the channel (an agent's listing leaves console-backend's tools out, so
        it is neither listed nor slowed by them) and an agent's per-turn entitlement stamp: a
        server connected or a grant changed moves the stamp, so the next turn lists afresh.
        """
        key = self._listing_key(caller)
        cached = self._listings.get(key)
        if cached is not None:
            return cached
        lock = self._listing_locks.setdefault(key, asyncio.Lock())
        try:
            async with lock:
                cached = self._listings.get(key)
                if cached is not None:
                    return cached
                listed, complete = await self._list_uncached(caller.identity, include_console=not caller.agent)
                ttl = (
                    self._config.listing_ttl_seconds
                    if complete
                    else min(PARTIAL_LISTING_TTL_S, self._config.listing_ttl_seconds)
                )
                self._listings.put(key, listed, ttl)
                return listed
        finally:
            if not lock.locked():
                self._listing_locks.pop(key, None)

    async def _list_uncached(
        self, user: UserIdentity, *, include_console: bool = True
    ) -> tuple[list[ListedTool], bool]:
        registry = self._registry()
        gateways = list(registry)
        needs: NeedsConnection = {}
        listers = [list_gateway_raw_tools(self._http, g, user, upstream=self._upstream, needs=needs) for g in gateways]
        console = self._console if include_console else None
        if console is not None:
            listers.append(list_gateway_raw_tools(self._http, console, user, "console"))
        results = await asyncio.gather(*listers, return_exceptions=True)
        answered: list[tuple[ToolGateway, list[tuple[dict[str, Any], ToolRef | None]]]] = []
        console_tools: list[tuple[dict[str, Any], ToolRef | None]] = []
        failed: list[str] = []
        for gateway, result in zip([*gateways, console], results):
            if isinstance(result, BaseException):
                # One gateway down leaves the others' tools.
                if isinstance(result, GatewayIdentityRefused):
                    logger.info(
                        "Front door: %s left out for user %s (no token for its audience)", gateway.name, user.user_id
                    )
                else:
                    failed.append(gateway.name)
                    logger.warning(
                        "Front door: listing %s for user %s failed: %s",
                        gateway.name,
                        user.user_id,
                        type(result).__name__,
                    )
                continue
            if gateway is self._console:
                console_tools = result
            else:
                answered.append((gateway, result))
        # A server two gateways serve is one server (the takeover rule).
        preferred = await registry.preferred_servers(user.get)  # never raises
        listed: list[ListedTool] = []
        seen: set[str] = set()

        def add(tool: ListedTool) -> None:
            if not _servable_name(tool.name) or tool.name in seen:
                logger.warning("Front door: tool %s skipped (name too long or not unique)", tool.ref.key)
                return
            seen.add(tool.name)
            listed.append(tool)

        for gateway, (raw, ref) in registry.keep_owned(answered, lambda t: t[1].server if t[1] else None, preferred):
            if ref is None or ref.server in needs:
                continue  # unattributable, or the user must connect it first: its stand-in, below
            add(ListedTool(name=front_door_tool_name(ref), ref=ref, gateway=gateway, raw=raw))
        for raw, ref in console_tools:
            if ref is None or ref.tool in CONSOLE_NOT_SERVED:
                continue
            assert self._console is not None
            add(ListedTool(name=console_tool_name(ref.tool), ref=ref, gateway=self._console, raw=raw))
        for server, need in sorted(needs.items()):
            # Only a gateway that forwards a Nannos-held credential has such servers.
            gateway = next((g for g in gateways if g.forwards_upstream_credentials), None)
            if gateway is None:
                continue
            add(
                ListedTool(
                    name=sanitize_tool_name(f"connect_{server}"),
                    ref=ToolRef(server=server, tool="connect"),
                    gateway=gateway,
                    raw=_connect_first_raw(server, need),
                    connect_first=need,
                )
            )
        # One order for every listing of the same tools (clients cache and diff listings).
        return _Listing(sorted(listed, key=lambda t: t.name), failed=tuple(failed)), not failed

    # ---------------------------------------------------------------------- tools/call

    async def call_tool(
        self,
        caller: Caller,
        name: str,
        arguments: dict[str, Any],
        *,
        script_id: str | None = None,
        server: str | None = None,
        view: ToolView | None = None,
    ) -> mcp_types.CallToolResult:
        """Run one call for ``caller`` and record it. A refused call is a tool error; only a
        name the caller is not listed raises (:class:`FrontDoorUnknownTool`, after the record).
        ``server`` narrows the lookup to one server (an agent's per-server endpoint), and
        ``view`` to the tools an endpoint works on (a tool set's: any other name is unknown there)."""
        started = time.perf_counter()
        record = ToolCallRecord(
            channel=caller.channel,
            outcome="",
            user_id=caller.user_id,
            client=caller.oauth_client_id,
            conversation=caller.conversation,
            client_request=caller.client_request,
            script_id=script_id,
            tool=name,
            arg_keys=sorted(str(k) for k in arguments),
            tool_set=view.slug if view is not None else None,
        )

        async def finish(outcome: str, result: mcp_types.CallToolResult) -> mcp_types.CallToolResult:
            record.outcome = outcome
            record.elapsed_ms = int((time.perf_counter() - started) * 1000)
            await self.record(record)
            return result

        if view is not None and not view.may_name(name):
            # A name nothing in the set could have under any listing: unknown here for good,
            # decided before listing the caller's tools on every gateway (seconds for a large
            # catalogue) only to throw the answer away.
            await finish("refused_unknown", tool_error(f"Unknown tool: {name}"))
            raise FrontDoorUnknownTool(name)
        listed = await self._call_listing(caller, name, server)
        tool = next((t for t in listed if t.name == name), None)
        if view is not None and tool is not None and not view.selects(tool):
            # Listed for the caller under a name the set could have, but not a tool the set
            # selects (another server's tool of that name): unknown here too.
            await finish("refused_unknown", tool_error(f"Unknown tool: {name}"))
            raise FrontDoorUnknownTool(name)
        if tool is None and isinstance(listed, _Listing) and listed.failed:
            # The listing missed a gateway, which may serve this tool: a retryable failure,
            # not the permanent "Unknown tool" a client would stop calling it for.
            return await finish(
                "failed",
                tool_error(
                    f"{name} could not be checked: {', '.join(listed.failed)} did not answer. Try again shortly."
                ),
            )
        if tool is None:
            await finish("refused_unknown", tool_error(f"Unknown tool: {name}"))
            raise FrontDoorUnknownTool(name)
        record.server, record.tool, record.gateway = tool.ref.server, tool.ref.tool, tool.gateway.name
        if tool.connect_first is not None:
            # The stand-in: nothing is called; the user is sent to connect in Nannos.
            need = tool.connect_first
            if self._config.connections_page_url and not caller.agent:
                need = need.model_copy(update={"connect_url": self._config.connections_page_url})
            return await finish("need_credentials", self.need_credentials_error(caller, need))

        user = caller.identity
        gateway, server = tool.gateway, tool.ref.server
        try:
            identity = await gateway.call_headers(server, user.get, include_static=True)
        except GatewayIdentityRefused:
            return await finish(
                "refused_identity",
                tool_error(f"Nannos cannot reach {server} for you right now: its identity provider refused a token."),
            )
        except Exception as e:  # noqa: BLE001 - the LiteLLM key or the token could not be had
            logger.warning(
                "Front door: no identity for %s for user %s (%s)", tool.ref.key, user.user_id, type(e).__name__
            )
            return await finish(
                "failed", tool_error(f"The call to '{name}' failed: Nannos could not identify you to {server}.")
            )
        url = gateway.endpoint(server).url
        params = {"name": gateway.listed_name(tool.ref), "arguments": arguments}

        async def attempt(extra: dict[str, str]) -> mcp_types.CallToolResult:
            return await self._forward(url, _with_upstream(identity, extra, server), params)

        try:
            if tool.console or self._upstream is None:
                result = await attempt({})
            else:
                # A rejected Nannos-held token is refreshed and the call re-run once where that
                # is safe; a gateway-held server's result passes untouched.
                result = await call_with_upstream_retry(
                    attempt,
                    server=server,
                    upstream_headers=self._upstream.for_call(gateway),
                    user_ctx=user,
                    tool=tool.ref.tool,
                    annotations=_annotations_of(tool.raw),
                    connect_url=connect_url_for(server),
                )
        except NeedCredentialsError as e:
            return await finish("need_credentials", self.need_credentials_error(caller, e.need_credentials))
        except (UpstreamCredentialsError, GatewayIdentityRefused) as e:
            logger.warning("Front door: no upstream credential for %s (%s)", tool.ref.key, type(e).__name__)
            return await finish(
                "refused_identity", tool_error(f"The connection to {server} is not available right now; try again.")
            )
        except (GatewayError, httpx.HTTPError) as e:
            logger.warning("Front door: call to %s failed: %s", tool.ref.key, type(e).__name__)
            return await finish("failed", tool_error(f"The call to '{name}' failed: {self._failure(e)}"))

        if result.is_error:
            if tool.console:
                return await finish("tool_error", _console_refusal(name, result))
            need = detect_need_credentials(
                result.model_dump(mode="json", exclude_none=True).get("content", []),
                server=tool.ref.server,
                tool=tool.ref.tool,
                is_error=True,
            )
            if need is not None:
                return await finish("need_credentials", self.need_credentials_error(caller, need))
            return await finish("tool_error", result)
        return await finish("ok", result)

    async def _forward(self, url: str, headers: dict[str, str], params: dict[str, Any]) -> mcp_types.CallToolResult:
        """One ``tools/call`` to the gateway; the upstream's result passed on as it came.
        Raw ``httpx`` errors escape: the refresh-and-retry reads a 401 off them."""
        envelope = await rpc(self._http, url, headers, "tools/call", params, self._config.call_timeout_seconds)
        error = envelope.get("error")
        if error is not None:
            message = str(error.get("message") if isinstance(error, dict) else error)[:_MAX_ERROR_TEXT]
            return tool_error(message or "The tool failed.")
        try:
            return mcp_types.CallToolResult.model_validate(envelope.get("result") or {})
        except ValueError:
            return tool_error("The tool answered in a shape Nannos cannot pass on.")

    def _failure(self, error: Exception) -> str:
        """What a failed forward is called in the tool error: never a body or a header."""
        if isinstance(error, httpx.TimeoutException):
            return f"no answer within {self._config.call_timeout_seconds:.0f}s"
        if isinstance(error, httpx.HTTPStatusError):
            return f"the gateway answered HTTP {error.response.status_code}"
        if isinstance(error, httpx.RequestError):
            return f"the gateway could not be reached ({type(error).__name__})"
        return str(error)

    # -------------------------------------------------------------------------- record

    async def record(self, record: ToolCallRecord) -> None:
        """One row of the tool-call log (never fails the call), and one log line (ids only)."""
        if self._log is not None:
            await self._log.write(record)
        logger.info(
            "Tool call (%s) by user %s via client %s%s: %s/%s -> %s",
            record.channel,
            record.user_id,
            record.client,
            f" in tool set {record.tool_set}" if record.tool_set else "",
            record.server,
            record.tool,
            record.outcome,
        )


def _with_upstream(headers: dict[str, str], upstream: dict[str, str], server: str) -> dict[str, str]:
    """``headers`` plus the upstream credential; never replacing a header the gateway set."""
    merged = dict(headers)
    taken = {k.lower() for k in headers}
    for key, value in upstream.items():
        if key.lower() in taken:
            logger.warning("Upstream header %s for server %s ignored: set by the gateway", key, server)
            continue
        merged[key] = value
    return merged


def _connect_first_raw(server: str, need: NeedCredentials) -> dict[str, Any]:
    state = {"expired": "has expired", "rejected": "is no longer accepted"}.get(str(need.reason), "is not set up yet")
    return {
        "name": f"connect_{server}",
        "title": f"{server} (connect first)",
        "description": (
            f"The user's {server} connection {state}, so {server}'s tools are not available. Call this when the "
            f"user's request needs {server}: it returns where they connect their {server} account in Nannos. "
            "Takes no arguments and changes nothing."
        ),
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": {"readOnlyHint": True, "idempotentHint": True, "destructiveHint": False},
        # Agents recognise their connect placeholder by this, not by name (Amendment 11).
        "_meta": {CONNECT_FIRST_META_KEY: True},
    }


def _annotations_of(raw: dict[str, Any]) -> dict[str, Any] | None:
    annotations = raw.get("annotations") if isinstance(raw, dict) else None
    return annotations if isinstance(annotations, dict) else None


def _console_refusal(name: str, result: mcp_types.CallToolResult) -> mcp_types.CallToolResult:
    """A refused or failed console tool: its status, never the route's response (which can
    echo the request)."""
    text = " ".join(c.text for c in result.content if isinstance(c, mcp_types.TextContent))
    status = None
    marker = "Status code: "
    if marker in text:
        status = text.split(marker, 1)[1].split(".", 1)[0].strip() or None
    logger.info("Front door: console tool %s refused or failed (%s)", name, status or "error")
    return tool_error(
        f"'{name}' did not succeed"
        + (f" (status {status})" if status else "")
        + ": you may not be allowed to do this, or the request was invalid."
    )
