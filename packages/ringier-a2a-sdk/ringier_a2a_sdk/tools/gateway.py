"""The tool-gateway seam (ADR-0018 point 3).

A *tool gateway* is whatever puts MCP servers in front of Nannos. The interface is
small on purpose:

* :meth:`ToolGateway.list_servers` — the servers a user may see, as normalized
  :class:`GatewayServer` metadata;
* :meth:`ToolGateway.endpoint` — the MCP endpoint (URL + static headers) that serves one
  server, for both ``tools/list`` and ``tools/call``; ``None`` names the aggregate
  endpoint when the gateway has one;
* :meth:`ToolGateway.auth_headers` — how the *user* is identified on a request, evaluated
  per call (for Gatana a bearer minted by token exchange to the gateway's audience; for
  LiteLLM the user's own LiteLLM virtual key, handed out by console-backend; for a direct
  server nothing — its static headers are the credential);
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

Who holds a user's upstream logins (ADR-0018 point 4) is a property of each gateway entry
in ``TOOL_GATEWAYS``: ``connections_holder`` is ``gateway`` (the gateway keeps them; Gatana
today) or ``nannos`` (console-backend keeps them and a Contract-4 provider forwards a
short-lived access token per call), with an optional per-server override. See
:func:`parse_tool_gateways`.

This module has no LangChain dependency; ``agent_common`` builds its MCP connections and
tool interceptors on top of it, console-backend and the voice agent use it directly.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import time
from abc import ABC, abstractmethod
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

import httpx

from ..auth.need_credentials.model import HOLDER_GATEWAY, HOLDER_NANNOS
from .tool_ref import CONSOLE_SERVER, LiteLLMServerNames, ToolRef, sanitize_tool_name, split_prefixed_name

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

    #: Whether this gateway can carry a caller-supplied upstream credential to a server
    #: (:meth:`upstream_credential_headers`). A gateway that cannot only supports the
    #: ``gateway`` connections holder.
    forwards_upstream_credentials: bool = False

    #: Who holds users' upstream logins for this gateway's servers, unless overridden per
    #: server (:meth:`connections_holder_for`). Set by :func:`build_gateways`.
    connections_holder: str = HOLDER_GATEWAY
    holder_overrides: Mapping[str, str] = {}

    def connections_holder_for(self, server: str) -> str:
        """``gateway`` or ``nannos``: who holds the user's login to ``server``."""
        return self.holder_overrides.get(server, self.connections_holder)

    @property
    def identity_audience(self) -> str | None:
        """The OAuth audience whose bearer alone identifies the user, else ``None``.

        When set, :meth:`auth_headers` is ``Authorization: Bearer <token for it>``, and an MCP
        client carries that bearer in its auth slot (``ringier_a2a_sdk.utils.mcp_client.McpAuth``),
        which re-mints it once on a 401. A gateway that identifies the user otherwise (LiteLLM's
        per-user key header) or not at all (a direct server) answers ``None``.
        """
        return None

    def upstream_credential_headers(self, server: str, access_token: str) -> dict[str, str]:
        """The headers carrying a Nannos-held upstream ``access_token`` to ``server``.

        Only meaningful when :attr:`forwards_upstream_credentials` is set; a gateway that
        cannot forward a credential never gets the ``nannos`` holder (:func:`build_gateways`
        refuses it), so this is never asked of it.
        """
        raise NotImplementedError(f"gateway '{self.name}' cannot forward an upstream credential")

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
    * It keeps users' upstream logins itself. Whether it accepts a caller-supplied
      credential is unconfirmed (ADR-0018, Consequences), so the ``nannos`` holder is
      refused for it.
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

    @property
    def identity_audience(self) -> str | None:
        return self.audience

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

    With the ``nannos`` holder a server's call carries the user's upstream access token as
    ``Authorization: Bearer <token>`` — what a Nannos function runtime reads by default
    (``FUNCTION_CREDENTIALS_HEADER``). A server whose static headers already set
    ``Authorization`` keeps them: upstream headers never replace a gateway's.
    """

    name = "direct"
    forwards_upstream_credentials = True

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

    def upstream_credential_headers(self, server: str, access_token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {access_token}"}


class LiteLLMKeyError(RuntimeError):
    """The user's LiteLLM key could not be had (console-backend unreachable or refusing)."""


@dataclass(frozen=True, slots=True)
class LiteLLMUserAccess:
    """What one user may reach through the LiteLLM gateway, as console-backend hands it out."""

    #: The user's own LiteLLM virtual key. Confined to the MCP data plane, no models.
    api_key: str
    #: The server slugs the user's grant names that LiteLLM serves (the union of their groups').
    servers: tuple[str, ...] = ()


#: Resolves the user behind ``token_for`` to their LiteLLM access (key + servers).
LiteLLMKeySource = Callable[[TokenSource], Awaitable[LiteLLMUserAccess]]

#: console-backend's route handing a Nannos service the user's LiteLLM key.
LITELLM_KEY_ROUTE = "/api/v1/tool-gateway/litellm/key"


def _unverified_sub(token: str) -> str | None:
    """The ``sub`` of a JWT, unverified. A cache key only: console-backend validates the token."""
    try:
        segment = token.split(".")[1]
        segment += "=" * (-len(segment) % 4)
        claims = json.loads(base64.urlsafe_b64decode(segment))
    except Exception:  # noqa: BLE001 - an opaque token simply is not cached
        return None
    sub = claims.get("sub") if isinstance(claims, dict) else None
    return sub if isinstance(sub, str) and sub else None


class ConsoleBackendKeySource:
    """A :data:`LiteLLMKeySource` asking console-backend (``POST /api/v1/tool-gateway/litellm/key``).

    Authenticated like the connections ``access-token`` route: the USER's token exchanged
    for console-backend's audience by the calling service (``token_for(audience)``), whose
    ``azp`` console-backend checks against its allow-list. The answer is cached per user
    (``sub`` of that token, read unverified as a cache key only) for ``cache_seconds`` or
    less when console-backend says so. Revocation does not wait for the cache: a deleted key
    is refused by the proxy at once; the cache only bounds how long a rotated or revoked
    key keeps being tried.

    Never logged: the key, a response body. Users are named by nothing.
    """

    def __init__(
        self,
        *,
        console_backend_url: str,
        audience: str,
        cache_seconds: float = 60.0,
        timeout_seconds: float = 10.0,
        http_client: httpx.AsyncClient | None = None,
        cache_size: int = 4096,
    ) -> None:
        if not console_backend_url:
            raise GatewayConfigError("the litellm gateway needs CONSOLE_BACKEND_URL to fetch users' keys")
        self._url = console_backend_url.rstrip("/") + LITELLM_KEY_ROUTE
        self.audience = audience
        self._ttl = cache_seconds
        self._timeout = timeout_seconds
        self._client = http_client
        self._cache_size = cache_size
        self._cache: OrderedDict[str, tuple[float, LiteLLMUserAccess]] = OrderedDict()
        self._locks: dict[str, asyncio.Lock] = {}

    async def __call__(self, token_for: TokenSource) -> LiteLLMUserAccess:
        bearer = await token_for(self.audience)
        sub = _unverified_sub(bearer)
        if sub is None:
            access, _ = await self._fetch(bearer)
            return access
        if (hit := self._fresh(sub)) is not None:
            return hit
        lock = self._locks.setdefault(sub, asyncio.Lock())
        async with lock:
            if (hit := self._fresh(sub)) is not None:
                return hit
            access, ttl = await self._fetch(bearer)
            if ttl > 0:
                self._cache[sub] = (time.monotonic() + ttl, access)
                self._cache.move_to_end(sub)
                while len(self._cache) > self._cache_size:
                    old, _ = self._cache.popitem(last=False)
                    self._locks.pop(old, None)
            return access

    def invalidate(self, sub: str | None = None) -> None:
        """Forget one user's cached access (``sub``), or everyone's."""
        if sub is None:
            self._cache.clear()
        else:
            self._cache.pop(sub, None)

    def _fresh(self, sub: str) -> LiteLLMUserAccess | None:
        entry = self._cache.get(sub)
        if entry is None:
            return None
        if entry[0] <= time.monotonic():
            self._cache.pop(sub, None)
            return None
        self._cache.move_to_end(sub)
        return entry[1]

    async def _fetch(self, bearer: str) -> tuple[LiteLLMUserAccess, float]:
        headers = {"Authorization": f"Bearer {bearer}"}
        try:
            if self._client is not None:
                response = await self._client.post(self._url, headers=headers, timeout=self._timeout)
            else:
                async with httpx.AsyncClient(timeout=self._timeout) as client:
                    response = await client.post(self._url, headers=headers)
        except httpx.HTTPError as e:
            raise LiteLLMKeyError(f"console-backend unreachable for the LiteLLM key ({type(e).__name__})") from None
        if response.status_code != 200:
            logger.warning("LiteLLM key route answered %s", response.status_code)
            raise LiteLLMKeyError(f"console-backend answered {response.status_code} for the LiteLLM key")
        try:
            data = response.json()
            key = data["api_key"]
            servers = tuple(str(s) for s in data.get("servers") or ())
        except (ValueError, KeyError, TypeError):
            raise LiteLLMKeyError("console-backend sent no LiteLLM key") from None
        if not isinstance(key, str) or not key:
            raise LiteLLMKeyError("console-backend sent no LiteLLM key")
        ttl = self._ttl
        hint = data.get("cache_seconds")
        if isinstance(hint, (int, float)) and hint >= 0:
            ttl = min(ttl, float(hint))
        return LiteLLMUserAccess(api_key=key, servers=servers), ttl


_KEY_SOURCES: dict[tuple[str, str], ConsoleBackendKeySource] = {}


def console_backend_key_source(console_backend_url: str, audience: str) -> ConsoleBackendKeySource:
    """The process's one :class:`ConsoleBackendKeySource` per (console-backend, audience), so every
    registry built in the process shares one key cache."""
    key = (console_backend_url.rstrip("/"), audience)
    source = _KEY_SOURCES.get(key)
    if source is None:
        source = _KEY_SOURCES[key] = ConsoleBackendKeySource(console_backend_url=key[0], audience=audience)
    return source


class LiteLLMGateway(ToolGateway):
    """The LiteLLM proxy's MCP gateway, on per-user LiteLLM virtual keys (ADR-0018, Amendment 1).

    * Every user has their own LiteLLM key, minted and held by console-backend, carrying the
      user's grant (the union of their groups') as the key's ``object_permission``. LiteLLM
      filters ``tools/list`` and refuses calls by it. The key is confined to the MCP routes
      and to no model.
    * The user is identified by ``x-litellm-api-key: Bearer <their key>``, never by
      ``Authorization`` (on the aggregate ``/mcp`` LiteLLM treats a plain ``Authorization``
      differently per server).
    * A Nannos-held upstream credential travels ONLY as ``x-mcp-<litellm name>-authorization``,
      which LiteLLM forwards to that server as its ``Authorization``.
    * One endpoint per server (``<base>/mcp/<litellm name>``) and the aggregate ``<base>/mcp/``.
      Tools are listed as ``<litellm name>-<tool>`` on both.
    * The servers a user may see are the ones console-backend lists with their key (Nannos
      owns the policy; LiteLLM enforces the projection of it).
    * LiteLLM refuses ``-`` in server names, so slugs go through :class:`LiteLLMServerNames`
      (``-`` folded to ``_`` unless ``server_names`` names one explicitly).
    """

    name = "litellm"
    forwards_upstream_credentials = True

    def __init__(
        self,
        *,
        url: str,
        key_source: LiteLLMKeySource,
        server_names: Mapping[str, str] | None = None,
    ) -> None:
        if not url:
            raise GatewayConfigError("the litellm gateway needs LITELLM_MCP_URL (or LLM_GATEWAY_URL)")
        self.base_url = url.rstrip("/").removesuffix("/mcp")
        self.key_source = key_source
        self.server_names: dict[str, str] = dict(server_names or {})
        try:
            # Validates the explicit names (no "-", no two slugs on one name) at build time.
            self._names = LiteLLMServerNames(self.server_names, self.server_names)
        except ValueError as e:
            raise GatewayConfigError(f"LITELLM_SERVER_NAMES: {e}") from None

    def litellm_name(self, server: str) -> str:
        """The name LiteLLM knows ``server`` by."""
        return self._names.litellm_name(server)

    @property
    def has_aggregate_endpoint(self) -> bool:
        return True

    async def list_servers(self, token_for: TokenSource) -> list[GatewayServer]:
        access = await self.key_source(token_for)
        return [GatewayServer(slug=slug, gateway=self.name) for slug in dict.fromkeys(access.servers)]

    def endpoint(self, server: str | None) -> McpEndpoint:
        if server is None:
            return McpEndpoint(url=f"{self.base_url}/mcp/")
        return McpEndpoint(url=f"{self.base_url}/mcp/{self.litellm_name(server)}")

    async def auth_headers(self, server: str | None, token_for: TokenSource) -> dict[str, str]:
        access = await self.key_source(token_for)
        return {"x-litellm-api-key": f"Bearer {access.api_key}"}

    def tool_ref(self, server: str, listed_name: str) -> ToolRef:
        prefix = f"{self.litellm_name(server)}-"
        if listed_name.startswith(prefix) and len(listed_name) > len(prefix):
            return ToolRef(server=server, tool=listed_name[len(prefix) :])
        return ToolRef(server=server, tool=listed_name)

    def listed_name(self, ref: ToolRef) -> str:
        return f"{self.litellm_name(ref.server)}-{ref.tool}"

    def tool_ref_from_aggregate(self, listed_name: str, slugs: Iterable[str]) -> ToolRef | None:
        name, sep, tool = listed_name.partition("-")
        if not sep or not name or not tool:
            return None
        try:
            server = LiteLLMServerNames(slugs, self.server_names).server(name)
        except ValueError:  # two served slugs on one LiteLLM name: a config error, raised at build
            return None
        return ToolRef(server=server, tool=tool) if server is not None else None

    def upstream_credential_headers(self, server: str, access_token: str) -> dict[str, str]:
        return {self._names.credential_header(server): f"Bearer {access_token}"}


def parse_litellm_server_names(raw: str | Mapping[str, str] | None) -> dict[str, str]:
    """``LITELLM_SERVER_NAMES``: a JSON object of server slug -> LiteLLM server name, for the
    slugs whose default name (``-`` folded to ``_``) is wrong or taken. Malformed: refused."""
    if raw is None:
        return {}
    if isinstance(raw, Mapping):
        parsed: Any = dict(raw)
    else:
        text = raw.strip()
        if not text:
            return {}
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as e:
            raise GatewayConfigError(f"LITELLM_SERVER_NAMES is not valid JSON ({e.msg})") from None
    if not isinstance(parsed, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in parsed.items()):
        raise GatewayConfigError("LITELLM_SERVER_NAMES must map server slugs to LiteLLM server names")
    return parsed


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

    def connections_holder_for(self, server: str) -> str | None:
        """Who holds the user's login to ``server``, or ``None`` when its gateway is not
        known without listing (see :meth:`gateway_for`)."""
        gateway = self.gateway_for(server)
        return gateway.connections_holder_for(server) if gateway is not None else None

    @property
    def uses_nannos_connections(self) -> bool:
        """Whether any gateway or server is configured with the ``nannos`` holder."""
        return any(
            g.connections_holder == HOLDER_NANNOS or HOLDER_NANNOS in g.holder_overrides.values() for g in self.gateways
        )


#: Known gateway implementations, by the name ``TOOL_GATEWAYS`` uses.
KNOWN_GATEWAYS = ("gatana", "direct", "litellm")

#: Names ``TOOL_GATEWAYS`` may configure.
CONFIGURABLE_GATEWAYS = KNOWN_GATEWAYS

#: Who holds users' upstream logins when ``TOOL_GATEWAYS`` does not say, per gateway.
#: Gatana keeps its own store (today's behaviour); a direct server's static headers are
#: its credential; LiteLLM's per-user store gives no consent signal, so Nannos holds them.
DEFAULT_CONNECTIONS_HOLDER: Mapping[str, str] = {
    "gatana": HOLDER_GATEWAY,
    "direct": HOLDER_GATEWAY,
    "litellm": HOLDER_NANNOS,
}

_HOLDERS = (HOLDER_GATEWAY, HOLDER_NANNOS)


@dataclass(frozen=True, slots=True)
class GatewaySpec:
    """One ``TOOL_GATEWAYS`` entry: a gateway and who holds its servers' user logins."""

    name: str
    connections_holder: str
    #: server slug -> holder, for servers that differ from the gateway's holder.
    holder_overrides: Mapping[str, str] = field(default_factory=dict)

    def holder_for(self, server: str) -> str:
        return self.holder_overrides.get(server, self.connections_holder)


def _holder(value: Any, where: str) -> str:
    holder = str(value).strip().lower() if value is not None else ""
    if holder not in _HOLDERS:
        raise GatewayConfigError(f"{where}: connections_holder must be one of {', '.join(_HOLDERS)}, got {value!r}")
    return holder


def _spec(entry: Any) -> GatewaySpec:
    if isinstance(entry, str):
        entry = {"name": entry}
    if not isinstance(entry, Mapping) or not isinstance(entry.get("name"), str) or not entry["name"].strip():
        raise GatewayConfigError("TOOL_GATEWAYS: every entry needs a gateway name")
    name = entry["name"].strip()
    if name not in CONFIGURABLE_GATEWAYS:
        raise GatewayConfigError(f"unknown tool gateway {name!r}; known: {', '.join(CONFIGURABLE_GATEWAYS)}")
    raw_holder = entry.get("connections_holder")
    holder = DEFAULT_CONNECTIONS_HOLDER[name] if raw_holder is None else _holder(raw_holder, f"gateway '{name}'")
    raw_overrides = entry.get("servers") or {}
    if not isinstance(raw_overrides, Mapping):
        raise GatewayConfigError(f"gateway '{name}': servers must map a server slug to its settings")
    overrides: dict[str, str] = {}
    for server, settings in raw_overrides.items():
        value = settings.get("connections_holder") if isinstance(settings, Mapping) else settings
        overrides[str(server)] = _holder(value, f"gateway '{name}', server '{server}'")
    return GatewaySpec(name=name, connections_holder=holder, holder_overrides=overrides)


def parse_tool_gateways(raw: str | Iterable[Any] | None) -> list[GatewaySpec]:
    """Parse ``TOOL_GATEWAYS``.

    Two forms:

    * names, comma-separated (``gatana,direct``): each gateway with its default holder
      (:data:`DEFAULT_CONNECTIONS_HOLDER`);
    * a JSON array, of names or of objects::

        [{"name": "litellm", "connections_holder": "nannos",
          "servers": {"web-search": {"connections_holder": "gateway"}}},
         "direct"]

      ``servers`` overrides the holder per server (the value may also be the holder
      string itself).

    Raises :class:`GatewayConfigError` on an unknown gateway, an unknown holder, a gateway
    listed twice, or malformed JSON — a misconfigured list must fail loudly, not fall back.
    """
    if raw is None:
        return []
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                entries: Iterable[Any] = json.loads(text)
            except json.JSONDecodeError as e:
                raise GatewayConfigError(f"TOOL_GATEWAYS is not valid JSON ({e.msg})") from None
            if not isinstance(entries, list):  # pragma: no cover - startswith("[") guarantees a list
                raise GatewayConfigError("TOOL_GATEWAYS must be a JSON array")
        else:
            entries = [n.strip() for n in text.split(",") if n.strip()]
    else:
        entries = raw
    specs = [_spec(e) for e in entries]
    names = [spec.name for spec in specs]
    if len(names) != len(set(names)):
        raise GatewayConfigError(f"a gateway is listed twice in TOOL_GATEWAYS: {names}")
    return specs


def gateway_spec_from_env(name: str) -> GatewaySpec:
    """The ``TOOL_GATEWAYS`` entry for gateway ``name``, or its defaults when not listed."""
    for spec in parse_tool_gateways(os.getenv("TOOL_GATEWAYS")):
        if spec.name == name:
            return spec
    return GatewaySpec(name=name, connections_holder=DEFAULT_CONNECTIONS_HOLDER.get(name, HOLDER_GATEWAY))


def build_gateways(
    *,
    names: str | Iterable[Any] | None = None,
    gatana_url: str | None = None,
    gatana_audience: str = "gatana",
    direct_servers: str | None = None,
    litellm_url: str | None = None,
    litellm_server_names: str | Mapping[str, str] | None = None,
    litellm_key_source: LiteLLMKeySource | None = None,
    console_backend_url: str | None = None,
    console_audience: str | None = None,
) -> GatewayRegistry:
    """The deployment's gateways.

    ``names`` is ``TOOL_GATEWAYS`` (see :func:`parse_tool_gateways`). Unset, the list is
    inferred from what is configured, which is today's behaviour: ``gatana`` when
    ``MCP_GATEWAY_URL`` is set, ``direct`` when ``MCP_DIRECT_SERVERS`` lists a server, each
    with its default connections holder. ``litellm`` is never inferred; it must be listed.

    The ``litellm`` gateway's settings default to the environment when not given:
    ``LITELLM_MCP_URL`` (else ``LLM_GATEWAY_URL``), ``LITELLM_SERVER_NAMES``, and a key
    source asking console-backend (``CONSOLE_BACKEND_URL``, audience
    ``CONSOLE_BACKEND_CLIENT_ID``). console-backend passes its own key source.
    """
    specs = parse_tool_gateways(names)
    direct = parse_direct_servers(direct_servers)
    if not specs:
        if gatana_url:
            specs.append(GatewaySpec(name="gatana", connections_holder=DEFAULT_CONNECTIONS_HOLDER["gatana"]))
        if direct:
            specs.append(GatewaySpec(name="direct", connections_holder=DEFAULT_CONNECTIONS_HOLDER["direct"]))
    gateways: list[ToolGateway] = []
    for spec in specs:
        gateway: ToolGateway
        if spec.name == "gatana":
            gateway = GatanaGateway(url=gatana_url or "", audience=gatana_audience)
        elif spec.name == "direct":
            gateway = DirectGateway(direct)
        elif spec.name == "litellm":
            gateway = _build_litellm(
                url=litellm_url,
                server_names=litellm_server_names,
                key_source=litellm_key_source,
                console_backend_url=console_backend_url,
                console_audience=console_audience,
            )
        else:  # pragma: no cover - parse_tool_gateways refuses unknown names
            raise GatewayConfigError(f"unknown tool gateway {spec.name!r}; known: {', '.join(KNOWN_GATEWAYS)}")
        holders = {spec.connections_holder, *spec.holder_overrides.values()}
        if HOLDER_NANNOS in holders and not gateway.forwards_upstream_credentials:
            raise GatewayConfigError(
                f"gateway '{spec.name}' cannot forward a Nannos-held credential; "
                "its servers need connections_holder 'gateway'"
            )
        gateway.connections_holder = spec.connections_holder
        gateway.holder_overrides = dict(spec.holder_overrides)
        gateways.append(gateway)
    return GatewayRegistry(gateways)


def _build_litellm(
    *,
    url: str | None,
    server_names: str | Mapping[str, str] | None,
    key_source: LiteLLMKeySource | None,
    console_backend_url: str | None,
    console_audience: str | None,
) -> LiteLLMGateway:
    url = url or os.getenv("LITELLM_MCP_URL") or os.getenv("LLM_GATEWAY_URL") or ""
    names = parse_litellm_server_names(server_names if server_names is not None else os.getenv("LITELLM_SERVER_NAMES"))
    if key_source is None:
        key_source = console_backend_key_source(
            console_backend_url or os.getenv("CONSOLE_BACKEND_URL", ""),
            console_audience or os.getenv("CONSOLE_BACKEND_CLIENT_ID") or "agent-console",
        )
    return LiteLLMGateway(url=url, key_source=key_source, server_names=names)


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
