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
  LiteLLM the user's own LiteLLM virtual key, handed out by console-backend);
* :meth:`ToolGateway.tool_ref` / :meth:`ToolGateway.listed_name` /
  :meth:`ToolGateway.model_name` — the translation between the gateway's tool names and
  the stored ``(server, tool)`` identity (:class:`~ringier_a2a_sdk.tools.tool_ref.ToolRef`).

A deployment lists its gateways (:func:`build_gateways`, ``TOOL_GATEWAYS``): ``gatana``,
``litellm``, or both (the mixed mode servers migrate through). Discovery merges them
(:class:`GatewayRegistry`). Every MCP server, our own function runtime and in-cluster
servers included, is registered at one of them: there is no "direct" route to a server.

**A server name two gateways serve (the takeover rule).** Registering a server in Nannos
under the name of a server Gatana serves *is* the takeover: wherever both serve a name to a
user, the copy of the gateway Nannos administers (:attr:`ToolGateway.nannos_administered`,
LiteLLM) is the server and the other copy is hidden. Because each gateway lists per user
(LiteLLM: the servers the user's grant names), a user without a grant on the Nannos copy
keeps the other one. Between two gateways of the same standing the one listed first in
``TOOL_GATEWAYS`` wins. A clash never fails a listing: the losing copy is dropped, with one
warning per process and name (:func:`resolve_server_clash`). The takeover is local to the
deployment that registers the Nannos copy: every environment shares one Gatana organization,
nothing here changes or removes Gatana's copy, and it keeps serving the other environments
(ADR-0018 Amendment 4).

Contract 4 lives here too: :data:`UpstreamHeaders` is the per-call hook that adds the
headers carrying a user's *upstream* credential for a server. The default
(:func:`no_upstream_headers`) adds nothing — in the Gatana configuration the gateway holds
the user's upstream accounts itself.

Who holds a user's upstream logins (ADR-0018 point 4) is a property of each gateway entry
in ``TOOL_GATEWAYS``: ``connections_holder`` is ``gateway`` (the gateway keeps them; Gatana
today) or ``nannos`` (console-backend may keep them and a Contract-4 provider forwards a
short-lived access token per call), with an optional per-server override. See
:func:`parse_tool_gateways`.

This module has no LangChain dependency; ``agent_common`` builds its MCP connections and
tool interceptors on top of it, console-backend and the voice agent use it directly.
"""

from __future__ import annotations

import contextvars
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
    """The deployment's gateway configuration is inconsistent (e.g. a gateway listed twice)."""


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

    #: Short, stable implementation name (``"gatana"``, ``"litellm"``).
    name: str = ""

    #: Whether Nannos administers this gateway's servers (registers them, projects access to
    #: them): such a gateway's copy of a server name wins over another gateway's (the
    #: takeover rule, see the module docstring).
    nannos_administered: bool = False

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
        per-user key header) answers ``None``.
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

#: Seconds the LiteLLM key asked for in this context must stay valid (set around one request,
#: e.g. a voice call opening its sessions); None: console-backend's usual key.
litellm_key_min_ttl: contextvars.ContextVar[int | None] = contextvars.ContextVar("nannos_litellm_key_min_ttl", default=None)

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
        min_ttl_seconds: int | None = None,
    ) -> None:
        if not console_backend_url:
            raise GatewayConfigError("the litellm gateway needs CONSOLE_BACKEND_URL to fetch users' keys")
        self._url = console_backend_url.rstrip("/") + LITELLM_KEY_ROUTE
        #: How long a key handed out must last without this process asking again (a voice call
        #: that outlives the caller's token cannot renew): console-backend renews shorter ones.
        self.min_ttl_seconds = min_ttl_seconds
        self.audience = audience
        self._ttl = cache_seconds
        self._timeout = timeout_seconds
        self._client = http_client
        self._cache_size = cache_size
        self._cache: OrderedDict[str, tuple[float, LiteLLMUserAccess, int]] = OrderedDict()
        self._locks: dict[str, asyncio.Lock] = {}

    async def __call__(self, token_for: TokenSource) -> LiteLLMUserAccess:
        bearer = await token_for(self.audience)
        # A caller that must keep the key past its token (a voice call opening) says how long,
        # for this request only (``litellm_key_min_ttl``); every other ask takes the usual key.
        min_ttl = litellm_key_min_ttl.get() or self.min_ttl_seconds
        sub = _unverified_sub(bearer)
        if sub is None:
            access, _ = await self._fetch(bearer, min_ttl)
            return access
        if (hit := self._fresh(sub, min_ttl)) is not None:
            return hit
        lock = self._locks.setdefault(sub, asyncio.Lock())
        async with lock:
            if (hit := self._fresh(sub, min_ttl)) is not None:
                return hit
            access, ttl = await self._fetch(bearer, min_ttl)
            if ttl > 0:
                self._cache[sub] = (time.monotonic() + ttl, access, min_ttl or 0)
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

    def _fresh(self, sub: str, min_ttl: int | None = None) -> LiteLLMUserAccess | None:
        entry = self._cache.get(sub)
        if entry is None:
            return None
        if entry[0] <= time.monotonic():
            self._cache.pop(sub, None)
            return None
        if min_ttl and entry[2] < min_ttl:
            return None  # fetched without that guarantee: ask console-backend once
        self._cache.move_to_end(sub)
        return entry[1]

    async def _fetch(self, bearer: str, min_ttl: int | None = None) -> tuple[LiteLLMUserAccess, float]:
        headers = {"Authorization": f"Bearer {bearer}"}
        params = {"min_ttl_seconds": min_ttl} if min_ttl else None
        try:
            if self._client is not None:
                response = await self._client.post(self._url, headers=headers, params=params, timeout=self._timeout)
            else:
                async with httpx.AsyncClient(timeout=self._timeout) as client:
                    response = await client.post(self._url, headers=headers, params=params)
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
    nannos_administered = True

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


@dataclass(slots=True)
class ServerListing:
    """The merged result of listing every gateway for one user."""

    #: slug -> (gateway, server), across every gateway that answered; a slug two gateways
    #: serve is the winner's (:func:`resolve_server_clash`).
    servers: dict[str, tuple[ToolGateway, GatewayServer]] = field(default_factory=dict)
    #: gateway name -> the error it failed with.
    failures: dict[str, BaseException] = field(default_factory=dict)


#: Names already warned about in this process: ``(slug, winner, loser)``. A clash is a
#: migration state that lasts days; one line per process says it, a line per request
#: would drown the log.
_WARNED_CLASHES: set[tuple[str, str, str]] = set()


def _warn_once(key: tuple[str, str, str], message: str, *args: Any) -> None:
    if key in _WARNED_CLASHES:
        return
    _WARNED_CLASHES.add(key)
    logger.warning(message, *args)


def reset_clash_warnings() -> None:
    """Forget which clashes were warned about (tests)."""
    _WARNED_CLASHES.clear()


def resolve_server_clash(slug: str, candidates: Iterable[ToolGateway], order: Iterable[ToolGateway]) -> ToolGateway:
    """The gateway that serves ``slug`` when several of ``candidates`` do (the takeover rule).

    A gateway Nannos administers (:attr:`ToolGateway.nannos_administered`) wins over one it
    does not; between two of the same standing, the first in ``order`` (the deployment's
    ``TOOL_GATEWAYS``) wins. The losers are warned about once per process and name.
    """
    ranked = [g.name for g in order]
    # Gateways are told apart by name (unique in a registry), not by object.
    pool = list({g.name: g for g in reversed(list(candidates))}.values())[::-1]
    if len(pool) == 1:
        return pool[0]

    def rank(gateway: ToolGateway) -> tuple[int, int]:
        position = ranked.index(gateway.name) if gateway.name in ranked else len(ranked)
        return (0 if gateway.nannos_administered else 1, position)

    pool.sort(key=rank)
    winner = pool[0]
    for loser in pool[1:]:
        if winner.nannos_administered and not loser.nannos_administered:
            _warn_once(
                (slug, winner.name, loser.name),
                "Server '%s' is served by %s and %s: the %s copy, registered in Nannos, takes it over "
                "for the users granted it; the others keep %s's until it is removed there",
                slug,
                winner.name,
                loser.name,
                winner.name,
                loser.name,
            )
        else:
            _warn_once(
                (slug, winner.name, loser.name),
                "Server '%s' is served by %s and %s: %s's copy is used, %s's is hidden "
                "(give the servers different names)",
                slug,
                winner.name,
                loser.name,
                winner.name,
                loser.name,
            )
    return winner


class GatewayRegistry:
    """The gateways a deployment lists, merged."""

    def __init__(self, gateways: Iterable[ToolGateway]) -> None:
        self.gateways: list[ToolGateway] = list(gateways)
        names = [g.name for g in self.gateways]
        if len(names) != len(set(names)):
            raise GatewayConfigError(f"a gateway is listed twice: {names}")

    def __bool__(self) -> bool:
        return bool(self.gateways)

    def __iter__(self):
        return iter(self.gateways)

    def get(self, name: str) -> ToolGateway | None:
        return next((g for g in self.gateways if g.name == name), None)

    def legacy_aggregate(self) -> ToolGateway | None:
        """The gateway that serves legacy tool names (``<slug>_<tool>``, not a ``ToolRef`` key).

        Such a name is Gatana-shaped by definition, so it is Gatana's aggregate endpoint or
        nothing: LiteLLM's aggregate endpoint names tools ``<server>-<tool>`` and would match
        none of them, whatever order the deployment lists the gateways in.
        """
        return next((g for g in self.gateways if isinstance(g, GatanaGateway) and g.has_aggregate_endpoint), None)

    def resolve(self, slug: str, candidates: Iterable[ToolGateway]) -> ToolGateway:
        """:func:`resolve_server_clash` in this registry's order."""
        return resolve_server_clash(slug, candidates, self.gateways)

    @staticmethod
    def reserved(slug: str, gateway: ToolGateway) -> bool:
        """Whether ``slug`` is a name no gateway may serve (``console``, console-backend's own
        tools). Such a server is dropped with a warning, never fails a listing."""
        if slug != CONSOLE_SERVER:
            return False
        _warn_once(
            (slug, gateway.name, ""),
            "Gateway %s serves a server named '%s', which is reserved for console-backend's own tools; "
            "it is ignored (rename it at the gateway)",
            gateway.name,
            slug,
        )
        return True

    async def list_servers(self, token_for: TokenSource) -> ServerListing:
        """List every gateway for one user and merge the results.

        A gateway that fails is recorded in :attr:`ServerListing.failures` (the caller
        decides whether that degrades). A slug several gateways serve goes to the winner of
        the takeover rule (:meth:`resolve`); nothing about a name fails the listing.
        """
        listing = ServerListing()
        claims: dict[str, list[tuple[ToolGateway, GatewayServer]]] = {}
        for gateway in self.gateways:
            try:
                servers = await gateway.list_servers(token_for)
            except Exception as exc:  # noqa: BLE001 - the caller decides what a failure means
                listing.failures[gateway.name] = exc
                continue
            for server in servers:
                if self.reserved(server.slug, gateway):
                    continue
                claims.setdefault(server.slug, []).append((gateway, server))
        for slug, found in claims.items():
            winner = self.resolve(slug, [g for g, _ in found])
            listing.servers[slug] = next(entry for entry in found if entry[0].name == winner.name)
        return listing

    async def preferred_servers(self, token_for: TokenSource) -> dict[str, ToolGateway]:
        """The servers of the gateways that would win a clash, without listing the others.

        For merging per-gateway TOOL listings (the console's, the front door's): a tool of
        a server named here belongs to the gateway named here, whatever the other gateways
        list. Only gateways that outrank another one are listed — with Gatana next to
        LiteLLM, LiteLLM alone, whose server list comes with the user's key (cached), so
        this costs no request to Gatana. A gateway that cannot be listed claims nothing
        (its tools are missing from the listing too).
        """
        if len(self.gateways) < 2 or not any(g.nannos_administered for g in self.gateways):
            return {}
        preferred: dict[str, ToolGateway] = {}
        for gateway in self.gateways:
            if not gateway.nannos_administered:
                continue
            try:
                servers = await gateway.list_servers(token_for)
            except Exception as exc:  # noqa: BLE001 - its tools are missing as well
                logger.info(
                    "Gateway %s could not be listed for a takeover check (%s)", gateway.name, type(exc).__name__
                )
                continue
            for server in servers:
                preferred.setdefault(server.slug, gateway)
        return preferred

    def keep_owned(
        self,
        listings: Iterable[tuple[ToolGateway, Iterable[Any]]],
        server_of: Callable[[Any], str | None],
        preferred: Mapping[str, ToolGateway] | None = None,
    ) -> list[tuple[ToolGateway, Any]]:
        """Merge per-gateway listings so that each server comes from one gateway only.

        ``listings`` pairs each gateway with the items it listed (tools, usually);
        ``server_of`` names an item's server (``None``: not tied to a server, always kept).
        A server listed by several gateways is kept from the winner of the takeover rule;
        ``preferred`` (:meth:`preferred_servers`) names servers whose owner is known even
        when that owner listed none of their items (a server the user must connect first),
        so the other gateway's copy is hidden then too. Items keep their order.
        """
        materialized = [(gateway, list(items)) for gateway, items in listings]
        claims: dict[str, list[ToolGateway]] = {}
        for gateway, items in materialized:
            for item in items:
                slug = server_of(item)
                if slug is not None and all(g.name != gateway.name for g in claims.setdefault(slug, [])):
                    claims[slug].append(gateway)
        owner: dict[str, str] = {}
        for slug, gateways in claims.items():
            known = (preferred or {}).get(slug)
            pool = gateways if known is None else [known, *gateways]
            owner[slug] = self.resolve(slug, pool).name
        kept: list[tuple[ToolGateway, Any]] = []
        for gateway, items in materialized:
            for item in items:
                slug = server_of(item)
                if slug is not None and (self.reserved(slug, gateway) or owner.get(slug) != gateway.name):
                    continue
                kept.append((gateway, item))
        return kept

    def gateway_for(self, server: str) -> ToolGateway | None:
        """The gateway serving ``server`` when that is known WITHOUT listing: the only one,
        when one is configured. With Gatana next to LiteLLM this returns ``None`` and the
        caller must list (:meth:`list_servers`) or ask per user."""
        return self.gateways[0] if len(self.gateways) == 1 else None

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
KNOWN_GATEWAYS = ("gatana", "litellm")

#: Names ``TOOL_GATEWAYS`` may configure.
CONFIGURABLE_GATEWAYS = KNOWN_GATEWAYS

#: Who holds users' upstream logins when ``TOOL_GATEWAYS`` does not say, per gateway.
#: Gatana keeps its own store (today's behaviour); LiteLLM's per-user store gives no
#: consent signal, so Nannos may hold them (exactly for the servers with a connection
#: server in console-backend).
DEFAULT_CONNECTIONS_HOLDER: Mapping[str, str] = {
    "gatana": HOLDER_GATEWAY,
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
    if name == "direct":
        raise GatewayConfigError(
            "the 'direct' tool gateway was removed: register the server at LiteLLM (an MCP server entry) instead"
        )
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

    * names, comma-separated (``gatana,litellm``): each gateway with its default holder
      (:data:`DEFAULT_CONNECTIONS_HOLDER`);
    * a JSON array, of names or of objects::

        [{"name": "litellm", "connections_holder": "nannos",
          "servers": {"web-search": {"connections_holder": "gateway"}}},
         "gatana"]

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
    litellm_url: str | None = None,
    litellm_server_names: str | Mapping[str, str] | None = None,
    litellm_key_source: LiteLLMKeySource | None = None,
    console_backend_url: str | None = None,
    console_audience: str | None = None,
) -> GatewayRegistry:
    """The deployment's gateways.

    ``names`` is ``TOOL_GATEWAYS`` (see :func:`parse_tool_gateways`). Unset, the list is
    inferred from what is configured: ``gatana`` when ``MCP_GATEWAY_URL`` is set, with its
    default connections holder. ``litellm`` is never inferred; it must be listed.

    The ``litellm`` gateway's settings default to the environment when not given:
    ``LITELLM_MCP_URL`` (else ``LLM_GATEWAY_URL``), ``LITELLM_SERVER_NAMES``, and a key
    source asking console-backend (``CONSOLE_BACKEND_URL``, audience
    ``CONSOLE_BACKEND_CLIENT_ID``). console-backend passes its own key source.
    """
    specs = parse_tool_gateways(names)
    if not specs and gatana_url:
        specs.append(GatewaySpec(name="gatana", connections_holder=DEFAULT_CONNECTIONS_HOLDER["gatana"]))
    gateways: list[ToolGateway] = []
    for spec in specs:
        gateway: ToolGateway
        if spec.name == "gatana":
            gateway = GatanaGateway(url=gatana_url or "", audience=gatana_audience)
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


#: The query parameter narrowing the tool-gateway's internal endpoint to one server.
TOOL_GATEWAY_SERVER_PARAM = "server"
#: The request header an agent names the conversation of a call by (the tool-call log's
#: ``conversation``). An opaque id, never content.
CONVERSATION_HEADER = "X-Nannos-Conversation-Id"
#: The ``_meta`` key the tool-gateway marks its connect stand-in with (``<server>_connect`` on
#: the agent channel): agents treat that tool as their own connect placeholder (no stored
#: identity, risk-free, kept for any whitelist naming its server).
CONNECT_FIRST_META_KEY = "nannos/connect_first"
#: The request header an agent names the user's entitlement stamp of this turn by. The
#: tool-gateway caches a user's listing per stamp, so a change that moves it (a server
#: connected, a grant changed) is seen on the user's next turn, as with the agent's own cache.
ENTITLEMENT_HEADER = "X-Nannos-Entitlement-Version"
#: The entitlement stamp of the turn being served, set by the orchestrator once per turn.
current_entitlement_version: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "nannos_entitlement_version", default=None
)


def _entitlement_headers() -> dict[str, str]:
    version = current_entitlement_version.get()
    return {ENTITLEMENT_HEADER: version} if version else {}


class NannosToolGateway(ToolGateway):
    """The Nannos tool-gateway service's internal endpoint, as an agent's only gateway
    (ADR-0018 Amendment 11).

    The service sits in front of the deployment's gateways (Gatana, LiteLLM on per-user keys,
    the takeover rule, Nannos-held connections and their refresh-and-retry) and records every
    call in its tool-call log, so an agent switched to it routes every gateway tool through it:

    * ``GET <base>/internal/v1/servers`` lists the servers the user may see;
    * ``<base>/internal/mcp`` serves every server's tools, ``?server=<slug>`` one server's;
      tools are named ``<slug>_<tool>`` on both (Gatana's shape), never sanitized;
    * the user is identified by their own token for the service's audience (an RFC 8693
      exchange by the agent, as for any bearer gateway), never by a shared service key;
    * it holds the user's upstream logins itself (Nannos-held ones included), so an agent
      forwards no upstream credential; a missing connection comes back as a tool error
      carrying Contract 2's ``need_credentials`` envelope.

    In-cluster only: the service answers these paths on its internal hosts, never on the
    public mcp host.
    """

    name = "tool-gateway"
    #: Calls carry the run's conversation id (:data:`CONVERSATION_HEADER`) for the log.
    records_conversation = True

    def __init__(self, *, url: str, audience: str = "tool-gateway", list_timeout: float = 20.0) -> None:
        if not url:
            raise GatewayConfigError("the tool-gateway service needs TOOL_GATEWAY_URL")
        self.base_url = url.rstrip("/")
        self.audience = audience
        self.list_timeout = list_timeout

    @property
    def servers_url(self) -> str:
        return f"{self.base_url}/internal/v1/servers"

    @property
    def mcp_url(self) -> str:
        return f"{self.base_url}/internal/mcp"

    @property
    def has_aggregate_endpoint(self) -> bool:
        return True

    @property
    def identity_audience(self) -> str | None:
        return self.audience

    async def list_servers(self, token_for: TokenSource) -> list[GatewayServer]:
        token = await token_for(self.audience)
        async with httpx.AsyncClient(timeout=self.list_timeout) as client:
            response = await client.get(
                self.servers_url, headers={"Authorization": f"Bearer {token}", **_entitlement_headers()}
            )
            response.raise_for_status()
            data = response.json()
        servers: list[GatewayServer] = []
        for raw in data.get("servers", []) if isinstance(data, dict) else []:
            if isinstance(raw, dict) and isinstance(raw.get("slug"), str) and raw["slug"]:
                servers.append(GatewayServer(slug=raw["slug"], gateway=self.name, extra=raw))
        return servers

    def endpoint(self, server: str | None) -> McpEndpoint:
        if server is None:
            return McpEndpoint(url=self.mcp_url)
        return McpEndpoint(url=f"{self.mcp_url}?{TOOL_GATEWAY_SERVER_PARAM}={server}")

    async def auth_headers(self, server: str | None, token_for: TokenSource) -> dict[str, str]:
        return {"Authorization": f"Bearer {await token_for(self.audience)}", **_entitlement_headers()}

    def tool_ref(self, server: str, listed_name: str) -> ToolRef:
        prefix = f"{server}_"
        if listed_name.startswith(prefix) and len(listed_name) > len(prefix):
            return ToolRef(server=server, tool=listed_name[len(prefix) :])
        return ToolRef(server=server, tool=listed_name)

    def listed_name(self, ref: ToolRef) -> str:
        return f"{ref.server}_{ref.tool}"

    def tool_ref_from_aggregate(self, listed_name: str, slugs: Iterable[str]) -> ToolRef | None:
        return split_prefixed_name(listed_name, slugs)


#: The switch of ADR-0018 Amendment 11 (default off): an agent reaches its gateway tools
#: through the tool-gateway service instead of the gateways themselves.
AGENT_TOOLS_VIA_TOOL_GATEWAY_ENV = "AGENT_TOOLS_VIA_TOOL_GATEWAY"


def _env_on(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in ("1", "true", "yes", "on")


def agent_tools_via_tool_gateway() -> bool:
    """Whether ``AGENT_TOOLS_VIA_TOOL_GATEWAY`` is on in this process."""
    return _env_on(AGENT_TOOLS_VIA_TOOL_GATEWAY_ENV)


def tool_gateway_audience() -> str:
    """The tool-gateway service's audience (``TOOL_GATEWAY_AUDIENCE``, default ``tool-gateway``)."""
    return os.getenv("TOOL_GATEWAY_AUDIENCE", "").strip() or "tool-gateway"


def exchange_scopes_for(audience: str) -> list[str]:
    """Extra scopes an RFC 8693 exchange for ``audience`` must request.

    The identity provider adds the tool-gateway's audience only through an optional client
    scope (``TOOL_GATEWAY_SCOPE``, default ``nannos-tool-gateway``) the agents' clients name
    on that one exchange; every other audience needs none (existing tokens never change).
    """
    if audience != tool_gateway_audience():
        return []
    scope = os.getenv("TOOL_GATEWAY_SCOPE", "").strip() or "nannos-tool-gateway"
    return [scope]


def agent_gateways_from_env() -> GatewayRegistry | None:
    """The agent's gateways when ``AGENT_TOOLS_VIA_TOOL_GATEWAY`` is on: the tool-gateway
    service alone (``TOOL_GATEWAY_URL``, ``TOOL_GATEWAY_AUDIENCE``), whatever
    ``TOOL_GATEWAYS`` says (the service reads that list itself). ``None`` when the switch is
    off: the agent builds its gateways from ``TOOL_GATEWAYS`` as before.

    Only agents ask this (orchestrator, agent-runner, the voice agent); console-backend and
    the tool-gateway service build their gateways from ``TOOL_GATEWAYS`` alone, so the switch
    can never route the service through itself.
    """
    if not agent_tools_via_tool_gateway():
        return None
    gateway = NannosToolGateway(url=os.getenv("TOOL_GATEWAY_URL", "").strip(), audience=tool_gateway_audience())
    return GatewayRegistry([gateway])


def build_gateways_from_env(
    *, gatana_url_default: str = "", gatana_audience_default: str = "gatana"
) -> GatewayRegistry:
    """:func:`build_gateways` from ``TOOL_GATEWAYS``, ``MCP_GATEWAY_URL`` and
    ``MCP_GATEWAY_CLIENT_ID`` — or the tool-gateway service alone when an agent's
    ``AGENT_TOOLS_VIA_TOOL_GATEWAY`` is on (:func:`agent_gateways_from_env`)."""
    if (via_service := agent_gateways_from_env()) is not None:
        return via_service
    return build_gateways(
        names=os.getenv("TOOL_GATEWAYS") or None,
        gatana_url=os.getenv("MCP_GATEWAY_URL", gatana_url_default),
        gatana_audience=os.getenv("MCP_GATEWAY_CLIENT_ID", gatana_audience_default),
    )
