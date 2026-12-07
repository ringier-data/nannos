"""The gateways the front door reaches, through the SDK's tool-gateway seam.

* The deployment's gateways (``TOOL_GATEWAYS``: Gatana, LiteLLM on per-user keys, or both),
  built by ``ringier_a2a_sdk.tools`` exactly as the agents build them, with the takeover rule.
* **The console's own tools** as one more gateway (:class:`ConsoleGateway`, server
  ``console``): console-backend's ``/mcp`` over HTTP with the user's ``agent-console`` token,
  like an agent. It is listed beside the registry, never merged by name (``console`` is
  reserved: no gateway may serve it).
* **Nannos-held connections** (Contract 4, :class:`UpstreamCredentials`): the user's upstream
  access token from console-backend's connections route, for a server whose holder is
  ``nannos`` on the gateway that serves it, in that gateway's credential header.
* **Listing** (:func:`list_gateway_raw_tools`): one gateway's raw ``tools/list`` entries with
  their identity, carrying the user's upstream credentials so a server that wants the login
  even to list does; a server the user must connect first is noted, never a failure.

Never logged: a token, a header value, a response body.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Iterable
from typing import Any

import httpx
from ringier_a2a_sdk.auth.need_credentials import HOLDER_NANNOS, NeedCredentials, NeedCredentialsError
from ringier_a2a_sdk.tools import (
    CONSOLE_SERVER,
    GatewayServer,
    McpEndpoint,
    NannosConnectionsProvider,
    NotNannosHeld,
    ToolGateway,
    ToolRef,
)

logger = logging.getLogger(__name__)

#: Servers left out of a listing for want of the user's connection, by server slug.
NeedsConnection = dict[str, NeedCredentials]

#: Console tools never served: they list the user's gateway tools, which the client already
#: has through the front door, and need the user's own gateway identity.
CONSOLE_NOT_SERVED = frozenset({"console_grep_mcp_tools", "console_list_mcp_servers"})

# One gateway's tools/list. LiteLLM lists every granted server behind one call and took longer
# than 10 s on dev (2026-12-07); a listing waits for all gateways, so this bounds it.
LIST_TIMEOUT_S = 20.0


class GatewayError(RuntimeError):
    """The gateway could not be reached, or answered in a shape that is not MCP."""


class ConsoleGateway(ToolGateway):
    """console-backend's ``/mcp`` as a gateway: server ``console``, the user identified by
    their token for console-backend's audience (``Authorization: Bearer``), tool names as
    the console declares them (``console_*``, ``scheduler_*``)."""

    name = CONSOLE_SERVER

    def __init__(self, *, url: str, audience: str) -> None:
        self.url = url
        self.audience = audience

    async def list_servers(self, token_for) -> list[GatewayServer]:
        return [GatewayServer(slug=CONSOLE_SERVER, gateway=self.name)]

    def endpoint(self, server: str | None) -> McpEndpoint:
        return McpEndpoint(url=self.url)

    @property
    def identity_audience(self) -> str | None:
        return self.audience

    async def auth_headers(self, server: str | None, token_for) -> dict[str, str]:
        return {"Authorization": f"Bearer {await token_for(self.audience)}"}

    def tool_ref(self, server: str, listed_name: str) -> ToolRef:
        return ToolRef(server=CONSOLE_SERVER, tool=listed_name)

    def listed_name(self, ref: ToolRef) -> str:
        return ref.tool


def console_tool_name(tool: str) -> str:
    """The name an outside client sees for a console tool: ``console_<tool>``, without
    doubling the prefix a tool already has."""
    return tool if tool.startswith(f"{CONSOLE_SERVER}_") else f"{CONSOLE_SERVER}_{tool}"


# --------------------------------------------------------------------------- JSON-RPC


def parse_envelope(response: httpx.Response, expect_id: Any = None) -> dict[str, Any]:
    """A JSON-RPC reply, which arrives as JSON or as SSE events (the reply is the first event
    carrying ``result`` or ``error`` with the request's id; notifications may come first)."""
    content_type = response.headers.get("content-type", "")
    if "text/event-stream" not in content_type:
        try:
            data = response.json()
        except ValueError:
            raise GatewayError("the gateway's reply is not JSON") from None
        if not isinstance(data, dict):
            raise GatewayError("the gateway's reply is not a JSON-RPC envelope")
        return data
    for line in response.text.split("\n"):
        if not line.startswith("data:"):
            continue
        try:
            envelope = json.loads(line[5:].removeprefix(" "))
        except json.JSONDecodeError:
            continue
        if not isinstance(envelope, dict) or ("result" not in envelope and "error" not in envelope):
            continue
        if expect_id is not None and envelope.get("id") != expect_id:
            continue
        return envelope
    raise GatewayError("the gateway's event stream carried no reply")


async def rpc(
    client: httpx.AsyncClient, url: str, headers: dict[str, str], method: str, params: dict[str, Any], timeout: float
) -> dict[str, Any]:
    """One JSON-RPC request to an MCP endpoint (stateless streamable HTTP); the envelope.
    HTTP errors escape as ``httpx`` errors (the refresh-and-retry reads a 401 off them)."""
    response = await client.post(
        url,
        headers={**headers, "Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        timeout=timeout,
    )
    response.raise_for_status()
    return parse_envelope(response, expect_id=1)


async def rpc_tools_list(client: httpx.AsyncClient, url: str, headers: dict[str, str]) -> list[dict[str, Any]]:
    envelope = await rpc(client, url, headers, "tools/list", {}, LIST_TIMEOUT_S)
    result = envelope.get("result")
    if not isinstance(result, dict) or not isinstance(result.get("tools"), list):
        raise GatewayError("the gateway's reply is not a tools listing")
    return [t for t in result["tools"] if isinstance(t, dict) and t.get("name")]


# ------------------------------------------------------------- Nannos-held connections


class UpstreamCredentials:
    """Contract 4 for the front door: the user's Nannos-held upstream token for a server, in
    the credential header of the gateway that serves it (the listing says which).

    The tokens come from :class:`ringier_a2a_sdk.tools.NannosConnectionsProvider` (cached per
    user and server, a 409 raised as ``NeedCredentialsError``); a server console-backend holds
    no logins for is remembered as such for a minute and called without one.
    """

    NOT_HELD_TTL_S = 60.0

    def __init__(self, provider: NannosConnectionsProvider) -> None:
        self.provider = provider
        self._not_held_until: dict[str, float] = {}

    async def headers(
        self, gateway: ToolGateway, server: str, user_ctx: Any, *, force_refresh: bool = False
    ) -> dict[str, str]:
        if not gateway.forwards_upstream_credentials or gateway.connections_holder_for(server) != HOLDER_NANNOS:
            return {}
        if self._not_held_until.get(server, 0.0) > time.monotonic():
            return {}
        if force_refresh:
            self.provider.invalidate(server, user_ctx)
        try:
            token = await self.provider.access_token(server, user_ctx, force_refresh=force_refresh)
        except NotNannosHeld:
            self._not_held_until[server] = time.monotonic() + self.NOT_HELD_TTL_S
            return {}
        self._not_held_until.pop(server, None)
        return gateway.upstream_credential_headers(server, token)

    def for_call(self, gateway: ToolGateway) -> _BoundUpstream:
        return _BoundUpstream(self, gateway)


class _BoundUpstream:
    """:class:`UpstreamCredentials` bound to one gateway, in the shape
    ``call_with_upstream_retry`` expects (``__call__``, ``refresh``, ``invalidate``)."""

    def __init__(self, owner: UpstreamCredentials, gateway: ToolGateway) -> None:
        self._owner, self._gateway = owner, gateway

    async def __call__(self, server: str, user_ctx: Any) -> dict[str, str]:
        return await self._owner.headers(self._gateway, server, user_ctx)

    async def refresh(self, server: str, user_ctx: Any) -> dict[str, str]:
        return await self._owner.headers(self._gateway, server, user_ctx, force_refresh=True)

    def invalidate(self, server: str, user_ctx: Any = None) -> None:
        self._owner.provider.invalidate(server, user_ctx)


async def _listing_upstream_headers(
    upstream: UpstreamCredentials | None,
    gateway: ToolGateway,
    servers: Iterable[str],
    user_ctx: Any,
    taken: dict[str, str],
    needs: NeedsConnection | None,
) -> dict[str, str]:
    """The user's upstream credentials for LISTING ``servers``: a listing never fails on one.
    A server the user must connect first is noted in ``needs`` and listed without."""
    servers = list(dict.fromkeys(servers))
    if upstream is None or user_ctx is None or not gateway.forwards_upstream_credentials or not servers:
        return {}

    async def one(server: str) -> dict[str, str]:
        try:
            return await upstream.headers(gateway, server, user_ctx)
        except NeedCredentialsError as e:
            if needs is not None:
                needs[server] = e.need_credentials
        except Exception as e:  # noqa: BLE001 - a listing degrades, it never fails on a credential
            logger.info("Listing %s without the user's upstream credential (%s)", server, type(e).__name__)
        return {}

    blocked = {k.lower() for k in taken}
    extra: dict[str, str] = {}
    for headers in await asyncio.gather(*(one(server) for server in servers)):
        for key, value in headers.items():
            if key.lower() not in blocked:
                extra[key] = value
    return extra


async def list_gateway_raw_tools(
    client: httpx.AsyncClient,
    gateway: ToolGateway,
    user_ctx: Any,
    server_slug: str | None = None,
    *,
    upstream: UpstreamCredentials | None = None,
    needs: NeedsConnection | None = None,
) -> list[tuple[dict[str, Any], ToolRef | None]]:
    """One gateway's tools for this user, as the raw ``tools/list`` entries with their identity.

    With a server, that server's endpoint is listed. Without one, a gateway with an aggregate
    endpoint is listed there (one request; each name split against the servers the gateway
    reports, fetched only when needed); any other gateway is listed per server, in parallel.
    The raw entry keeps the annotations the server declares, which pass on to the client.
    ``user_ctx`` is the :class:`~tool_gateway.identity.UserIdentity`: the gateway's token
    source and the user of the upstream credentials.
    """
    token_for = user_ctx.get
    if server_slug is not None:
        endpoint = gateway.endpoint(server_slug)
        headers = {**endpoint.headers, **await gateway.auth_headers(server_slug, token_for)}
        found: NeedsConnection = {}
        headers.update(await _listing_upstream_headers(upstream, gateway, [server_slug], user_ctx, headers, found))
        if needs is not None:
            needs.update(found)
        try:
            raw_tools = await rpc_tools_list(client, endpoint.url, headers)
        except httpx.HTTPStatusError:
            if server_slug in found:
                return []  # it wants the login the user has not given: no tools, not an error
            raise
        return [(raw, gateway.tool_ref(server_slug, raw["name"])) for raw in raw_tools]

    if gateway.has_aggregate_endpoint:
        endpoint = gateway.endpoint(None)
        headers = {**endpoint.headers, **await gateway.auth_headers(None, token_for)}
        slugs: list[str] | None = None
        if upstream is not None and gateway.forwards_upstream_credentials:
            # Every server of the user's on the one request carries its own credential header.
            slugs = [s.slug for s in await gateway.list_servers(token_for)]
            headers.update(await _listing_upstream_headers(upstream, gateway, slugs, user_ctx, headers, needs))
        raw_tools = await rpc_tools_list(client, endpoint.url, headers)
        tools: list[tuple[dict[str, Any], ToolRef | None]] = []
        for raw in raw_tools:
            named = raw.get("server") or raw.get("serverName")
            if named:
                ref: ToolRef | None = gateway.tool_ref(str(named), raw["name"])
            else:
                if slugs is None:
                    slugs = [s.slug for s in await gateway.list_servers(token_for)]
                ref = gateway.tool_ref_from_aggregate(raw["name"], slugs)
                if ref is None:
                    logger.warning("Gateway %s listed a tool under no known server; left out", gateway.name)
            tools.append((raw, ref))
        return tools

    servers = await gateway.list_servers(token_for)
    listings = await asyncio.gather(
        *(list_gateway_raw_tools(client, gateway, user_ctx, s.slug, upstream=upstream, needs=needs) for s in servers)
    )
    return [tool for listing in listings for tool in listing]
