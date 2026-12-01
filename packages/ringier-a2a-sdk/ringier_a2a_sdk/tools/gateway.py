"""The tool-gateway seam (ADR-0018 point 3).

A *tool gateway* is whatever puts MCP servers in front of Nannos. The interface is
small on purpose:

* :meth:`ToolGateway.list_servers` — the servers a user may see, as normalized
  :class:`GatewayServer` metadata;
* :meth:`ToolGateway.endpoint` — the MCP endpoint (URL + static headers) that serves one
  server, for both ``tools/list`` and ``tools/call``; ``None`` names the aggregate
  endpoint when the gateway has one;
* :meth:`ToolGateway.auth_headers` — how the *user* is identified on a request, evaluated
  per call (for Gatana a bearer minted by token exchange to the gateway's audience; for a
  direct server nothing — its static headers are the credential);
* :meth:`ToolGateway.tool_ref` / :meth:`ToolGateway.listed_name` /
  :meth:`ToolGateway.model_name` — the translation between the gateway's tool names and
  the stored ``(server, tool)`` identity (:class:`~ringier_a2a_sdk.tools.tool_ref.ToolRef`).

A deployment lists its gateways (:func:`build_gateways`, ``TOOL_GATEWAYS``) and discovery
merges them (:class:`GatewayRegistry`); a server slug served by two gateways is a
configuration error raised at discovery (:class:`GatewayConfigError`).

Contract 4 lives here too: :data:`UpstreamHeaders` is the per-call hook that adds the
headers carrying a user's *upstream* credential for a server. The default
(:func:`no_upstream_headers`) adds nothing — in the Gatana configuration the gateway holds
the user's upstream accounts itself.

This module has no LangChain dependency; ``agent_common`` builds its MCP connections and
tool interceptors on top of it, console-backend and the voice agent use it directly.
"""

from __future__ import annotations

import json
import logging
import os
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

import httpx

from .tool_ref import CONSOLE_SERVER, ToolRef, sanitize_tool_name, split_prefixed_name

logger = logging.getLogger(__name__)

#: Mints a token for an OAuth audience on behalf of the current user (RFC 8693 exchange).
#: ``agent_common``'s ``UserTokenProvider.get`` and console-backend's exchange both fit.
TokenSource = Callable[[str], Awaitable[str]]

#: Contract 4: ``upstream_headers(server, user_ctx) -> headers`` evaluated per tool call.
UpstreamHeaders = Callable[[str, Any], Awaitable[dict[str, str]]]


async def no_upstream_headers(server: str, user_ctx: Any) -> dict[str, str]:
    """The default :data:`UpstreamHeaders`: no upstream credential is forwarded (Gatana mode)."""
    return {}


class GatewayConfigError(ValueError):
    """The deployment's gateway configuration is inconsistent (e.g. a slug served twice)."""


@dataclass(frozen=True, slots=True)
class GatewayServer:
    """One MCP server as a gateway reports it, normalized across gateways."""

    slug: str
    gateway: str
    description: str | None = None
    enabled: bool = True
    visibility: str | None = None
    #: The gateway's own fields, unnormalized — for diagnostics only; nothing may branch on them.
    extra: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class McpEndpoint:
    """Where to reach a server over streamable HTTP, and the headers that never vary per user."""

    url: str
    headers: Mapping[str, str] = field(default_factory=dict)


class ToolGateway(ABC):
    """One gateway a deployment routes tools through."""

    #: Short, stable implementation name (``"gatana"``, ``"direct"``, ...).
    name: str = ""

    @abstractmethod
    async def list_servers(self, token_for: TokenSource) -> list[GatewayServer]:
        """The servers the user behind ``token_for`` may see.

        Raises on a gateway failure; callers decide whether a missing gateway degrades.
        """

    def static_slugs(self) -> frozenset[str] | None:
        """The slugs this gateway serves when they are known without asking it, else ``None``."""
        return None

    @property
    def has_aggregate_endpoint(self) -> bool:
        """Whether :meth:`endpoint` accepts ``None`` (one endpoint serving every server)."""
        return False

    @abstractmethod
    def endpoint(self, server: str | None) -> McpEndpoint:
        """The endpoint serving ``server`` (``None``: the aggregate endpoint, if any)."""

    @abstractmethod
    async def auth_headers(self, server: str | None, token_for: TokenSource) -> dict[str, str]:
        """Headers identifying the user on a request to ``server``; evaluated per call."""

    @abstractmethod
    def tool_ref(self, server: str, listed_name: str) -> ToolRef:
        """The identity of a tool listed under ``listed_name`` by ``server``'s endpoint."""

    @abstractmethod
    def listed_name(self, ref: ToolRef) -> str:
        """The name to call ``ref`` by on this gateway's endpoints."""

    def model_name(self, ref: ToolRef) -> str:
        """The name the model is shown for ``ref`` (derived at the edge, never stored)."""
        return sanitize_tool_name(self.listed_name(ref))

    def tool_ref_from_aggregate(self, listed_name: str, slugs: Iterable[str]) -> ToolRef | None:
        """Identity of a tool listed by the aggregate endpoint, given the served slugs."""
        return None

    async def call_headers(
        self,
        server: str | None,
        token_for: TokenSource,
        *,
        user_ctx: Any = None,
        upstream_headers: UpstreamHeaders | None = None,
        include_static: bool = True,
    ) -> dict[str, str]:
        """Every header one call to ``server`` carries: static, user identity, upstream credential.

        ``include_static=False`` leaves out the endpoint's static headers, for a caller whose
        connection already carries them. Upstream headers never override a header the
        gateway set (static or identity), whatever its case. ``upstream_headers`` is asked
        only for a named server, never for the aggregate endpoint.
        """
        static = dict(self.endpoint(server).headers)
        headers: dict[str, str] = dict(static) if include_static else {}
        headers.update(await self.auth_headers(server, token_for))
        if upstream_headers is not None and server is not None:
            taken = {k.lower() for k in (*static, *headers)}
            for key, value in (await upstream_headers(server, user_ctx)).items():
                if key.lower() in taken:
                    logger.warning("Upstream header %s for server %s ignored: set by the gateway", key, server)
                    continue
                headers[key] = value
        return headers


class GatanaGateway(ToolGateway):
    """The Gatana MCP gateway.

    * One MCP endpoint; ``?includeOnlyServerSlugs=<slug>`` narrows it to one server.
    * ``GET <base>/api/v1/mcp-servers`` lists the servers a user may see.
    * The user is identified by a Keycloak token exchanged for the gateway's audience.
    * Tools are named ``<slug>_<tool>`` on both the aggregate and the per-server endpoint.
    """

    name = "gatana"

    def __init__(self, *, url: str, audience: str = "gatana", list_timeout: float = 10.0) -> None:
        if not url:
            raise GatewayConfigError("the gatana gateway needs MCP_GATEWAY_URL")
        self.url = url
        self.audience = audience
        self.list_timeout = list_timeout

    @property
    def base_url(self) -> str:
        # Strip the trailing slash first: removesuffix("/mcp") is a no-op on ".../mcp/".
        return self.url.rstrip("/").removesuffix("/mcp")

    @property
    def servers_url(self) -> str:
        return f"{self.base_url}/api/v1/mcp-servers"

    @property
    def has_aggregate_endpoint(self) -> bool:
        return True

    async def list_servers(self, token_for: TokenSource) -> list[GatewayServer]:
        token = await token_for(self.audience)
        return await self.list_servers_with_token(token)

    async def list_servers_with_token(self, token: str) -> list[GatewayServer]:
        """:meth:`list_servers` for a caller that already holds a gateway token."""
        async with httpx.AsyncClient(timeout=self.list_timeout) as client:
            response = await client.get(self.servers_url, headers={"Authorization": f"Bearer {token}"})
            response.raise_for_status()
            data = response.json()
        servers: list[GatewayServer] = []
        for raw in data.get("servers", []) if isinstance(data, dict) else []:
            if not isinstance(raw, dict) or not raw.get("slug"):
                continue
            servers.append(
                GatewayServer(
                    slug=str(raw["slug"]),
                    gateway=self.name,
                    description=raw.get("description"),
                    # Absent means disabled, as the console's server list always read it.
                    # The orchestrator lists tools of every server it is given and does not
                    # look at this flag.
                    enabled=bool(raw.get("isEnabled", False)),
                    visibility=raw.get("visibility"),
                    extra=raw,
                )
            )
        return servers

    def endpoint(self, server: str | None) -> McpEndpoint:
        if server is None:
            return McpEndpoint(url=self.url)
        return McpEndpoint(url=f"{self.url}?includeOnlyServerSlugs={server}")

    async def auth_headers(self, server: str | None, token_for: TokenSource) -> dict[str, str]:
        return {"Authorization": f"Bearer {await token_for(self.audience)}"}

    def tool_ref(self, server: str, listed_name: str) -> ToolRef:
        prefix = f"{server}_"
        if listed_name.startswith(prefix) and len(listed_name) > len(prefix):
            return ToolRef(server=server, tool=listed_name[len(prefix) :])
        # Not prefixed: the upstream name is the listed one.
        return ToolRef(server=server, tool=listed_name)

    def listed_name(self, ref: ToolRef) -> str:
        return f"{ref.server}_{ref.tool}"

    def tool_ref_from_aggregate(self, listed_name: str, slugs: Iterable[str]) -> ToolRef | None:
        return split_prefixed_name(listed_name, slugs)


class DirectGateway(ToolGateway):
    """MCP servers reached directly, without a gateway (``MCP_DIRECT_SERVERS``).

    Each server has its own URL and optional static headers. The static headers ARE the
    credential (a service identity, for local dev and embedding hosts); nothing is minted
    per user. Tools are listed under their own names (no prefix).
    """

    name = "direct"

    def __init__(self, servers: Iterable[Mapping[str, Any]]) -> None:
        self._servers: dict[str, McpEndpoint] = {}
        for entry in servers:
            slug = str(entry["slug"])
            self._servers[slug] = McpEndpoint(url=str(entry["url"]), headers=dict(entry.get("headers") or {}))

    @classmethod
    def from_json(cls, raw: str) -> DirectGateway:
        """Parse ``MCP_DIRECT_SERVERS`` (a JSON array of ``{slug, url, headers?}``).

        Invalid JSON or malformed entries are logged and skipped — a broken direct-server
        config must never take down gateway/console discovery.
        """
        return cls(parse_direct_servers(raw))

    @property
    def slugs(self) -> list[str]:
        return list(self._servers)

    def static_slugs(self) -> frozenset[str] | None:
        return frozenset(self._servers)

    async def list_servers(self, token_for: TokenSource) -> list[GatewayServer]:
        return [GatewayServer(slug=slug, gateway=self.name) for slug in self._servers]

    def endpoint(self, server: str | None) -> McpEndpoint:
        if server is None or server not in self._servers:
            raise KeyError(f"direct gateway does not serve {server!r}")
        return self._servers[server]

    async def auth_headers(self, server: str | None, token_for: TokenSource) -> dict[str, str]:
        return {}

    def tool_ref(self, server: str, listed_name: str) -> ToolRef:
        return ToolRef(server=server, tool=listed_name)

    def listed_name(self, ref: ToolRef) -> str:
        return ref.tool


def parse_direct_servers(raw: str | None) -> list[dict[str, Any]]:
    """Parse ``MCP_DIRECT_SERVERS``; see :meth:`DirectGateway.from_json`."""
    raw = raw or ""
    if not raw.strip():
        return []
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as e:
        logger.error(f"MCP_DIRECT_SERVERS is not valid JSON ({e}); ignoring")
        return []
    if not isinstance(parsed, list):
        logger.error("MCP_DIRECT_SERVERS must be a JSON array; ignoring")
        return []
    servers = []
    for entry in parsed:
        if not isinstance(entry, dict) or not entry.get("slug") or not entry.get("url"):
            # Name the slug only: an entry's headers can carry a static credential.
            slug = entry.get("slug") if isinstance(entry, dict) else None
            logger.error(f"Skipping malformed MCP_DIRECT_SERVERS entry (slug={slug!r})")
            continue
        headers = entry.get("headers")
        if headers is not None and not isinstance(headers, dict):
            logger.error(f"Skipping MCP_DIRECT_SERVERS entry with non-object headers: {entry.get('slug')}")
            continue
        servers.append({"slug": str(entry["slug"]), "url": str(entry["url"]), "headers": headers})
    return servers


@dataclass(slots=True)
class ServerListing:
    """The merged result of listing every gateway for one user."""

    #: slug -> (gateway, server), across every gateway that answered.
    servers: dict[str, tuple[ToolGateway, GatewayServer]] = field(default_factory=dict)
    #: gateway name -> the error it failed with.
    failures: dict[str, BaseException] = field(default_factory=dict)


class GatewayRegistry:
    """The gateways a deployment lists, merged."""

    def __init__(self, gateways: Iterable[ToolGateway]) -> None:
        self.gateways: list[ToolGateway] = list(gateways)
        names = [g.name for g in self.gateways]
        if len(names) != len(set(names)):
            raise GatewayConfigError(f"a gateway is listed twice: {names}")
        self._check_static_slugs()

    def _check_static_slugs(self) -> None:
        owner: dict[str, str] = {}
        for gateway in self.gateways:
            for slug in gateway.static_slugs() or ():
                self._claim(owner, slug, gateway.name)

    @staticmethod
    def _claim(owner: dict[str, str], slug: str, gateway: str) -> None:
        if slug == CONSOLE_SERVER:
            raise GatewayConfigError(
                f"gateway '{gateway}' serves a server named '{CONSOLE_SERVER}', which is reserved for console-backend"
            )
        if slug in owner and owner[slug] != gateway:
            raise GatewayConfigError(
                f"server '{slug}' is served by two gateways ('{owner[slug]}' and '{gateway}'); "
                "a server slug must be unique across gateways"
            )
        owner[slug] = gateway

    def __bool__(self) -> bool:
        return bool(self.gateways)

    def __iter__(self):
        return iter(self.gateways)

    def get(self, name: str) -> ToolGateway | None:
        return next((g for g in self.gateways if g.name == name), None)

    async def list_servers(self, token_for: TokenSource) -> ServerListing:
        """List every gateway for one user and merge the results.

        A gateway that fails is recorded in :attr:`ServerListing.failures` (the caller
        decides whether that degrades); a slug served by two gateways raises
        :class:`GatewayConfigError`.
        """
        listing = ServerListing()
        owner: dict[str, str] = {}
        for gateway in self.gateways:
            try:
                servers = await gateway.list_servers(token_for)
            except Exception as exc:  # noqa: BLE001 - the caller decides what a failure means
                listing.failures[gateway.name] = exc
                continue
            for server in servers:
                self._claim(owner, server.slug, gateway.name)
                listing.servers[server.slug] = (gateway, server)
        return listing

    def gateway_for(self, server: str) -> ToolGateway | None:
        """The gateway serving ``server`` when that is known WITHOUT listing.

        A gateway with a static slug list claims its own slugs; when exactly one gateway
        has no static list, every other slug belongs to it. With several dynamic gateways
        this returns ``None`` and the caller must list (:meth:`list_servers`).
        """
        dynamic: list[ToolGateway] = []
        for gateway in self.gateways:
            static = gateway.static_slugs()
            if static is None:
                dynamic.append(gateway)
            elif server in static:
                return gateway
        return dynamic[0] if len(dynamic) == 1 else None

    def static_slugs(self) -> frozenset[str]:
        slugs: set[str] = set()
        for gateway in self.gateways:
            slugs |= gateway.static_slugs() or set()
        return frozenset(slugs)


#: Known gateway implementations, by the name ``TOOL_GATEWAYS`` uses.
KNOWN_GATEWAYS = ("gatana", "direct")


def build_gateways(
    *,
    names: str | Iterable[str] | None = None,
    gatana_url: str | None = None,
    gatana_audience: str = "gatana",
    direct_servers: str | None = None,
) -> GatewayRegistry:
    """The deployment's gateways.

    ``names`` is ``TOOL_GATEWAYS`` (comma-separated). Unset, the list is inferred from what
    is configured, which is today's behaviour: ``gatana`` when ``MCP_GATEWAY_URL`` is set,
    ``direct`` when ``MCP_DIRECT_SERVERS`` lists a server.
    """
    if isinstance(names, str):
        names = [n.strip() for n in names.split(",") if n.strip()]
    selected = list(names or [])
    direct = parse_direct_servers(direct_servers)
    if not selected:
        if gatana_url:
            selected.append("gatana")
        if direct:
            selected.append("direct")
    gateways: list[ToolGateway] = []
    for name in selected:
        if name == "gatana":
            gateways.append(GatanaGateway(url=gatana_url or "", audience=gatana_audience))
        elif name == "direct":
            gateways.append(DirectGateway(direct))
        else:
            raise GatewayConfigError(f"unknown tool gateway {name!r}; known: {', '.join(KNOWN_GATEWAYS)}")
    return GatewayRegistry(gateways)


def build_gateways_from_env(
    *, gatana_url_default: str = "", gatana_audience_default: str = "gatana"
) -> GatewayRegistry:
    """:func:`build_gateways` from ``TOOL_GATEWAYS``, ``MCP_GATEWAY_URL``,
    ``MCP_GATEWAY_CLIENT_ID`` and ``MCP_DIRECT_SERVERS``."""
    return build_gateways(
        names=os.getenv("TOOL_GATEWAYS") or None,
        gatana_url=os.getenv("MCP_GATEWAY_URL", gatana_url_default),
        gatana_audience=os.getenv("MCP_GATEWAY_CLIENT_ID", gatana_audience_default),
        direct_servers=os.getenv("MCP_DIRECT_SERVERS", ""),
    )
