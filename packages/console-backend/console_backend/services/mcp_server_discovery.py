"""Discover an MCP server's settings from its URL, to prefill the MCP Servers form.

Nothing is registered: an admin reviews the result and saves it. Probes, in order:

1. **MCP ``initialize``** over streamable HTTP (``POST``); when that is not answered as MCP,
   an SSE stream (``GET``). Gives the transport and the server's ``serverInfo``.
2. **A 401** means each user logs in: the ``WWW-Authenticate`` header's
   ``resource_metadata``, else the RFC 9728 well-known paths, give the protected-resource
   metadata (``resource_name``, ``authorization_servers``, ``scopes_supported``).
3. **Authorization-server metadata** (RFC 8414 with path insertion, then OpenID discovery):
   the endpoints, the client authentication methods, and whether there is a
   ``registration_endpoint`` (dynamic client registration, so ``mcp_oauth``; otherwise an
   OAuth app must be registered at the provider, so ``preregistered``).
4. **Without a login**, ``tools/list`` as a preview.

The probe can reach any URL an admin types, so it runs behind the web-fetch SSRF guard:
http(s) only, no credentials in the URL, no internal host names or non-public addresses
(checked again at connect time against DNS rebinding), redirects never followed, short
timeouts, bounded reads. In local development private addresses are allowed, and
``host.docker.internal`` (how the slot's gateway container reaches the host) is probed
as ``localhost``. Every step reports its outcome; nothing from a response body is echoed
beyond the parsed fields named above.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx

from .web_grounding.ssrf import BlockedURLError, GuardedTransport, check_url

PROTOCOL_VERSION = "2025-06-18"
_TIMEOUT = httpx.Timeout(8.0, connect=5.0)
_MAX_BYTES = 512 * 1024
_ALLOWED_PORTS = (80, 443, *range(1024, 65536))
_RESOURCE_METADATA_RE = re.compile(r'resource_metadata="([^"]+)"')
_SLUG_RE = re.compile(r"[^a-z0-9]+")


class DiscoveryRefused(ValueError):
    """The URL is not one the probe may reach. The message names the rule only."""


@dataclass
class Step:
    step: str
    ok: bool
    detail: str


@dataclass
class Found:
    url: str
    transport: str | None = None
    server_name: str | None = None
    server_title: str | None = None
    auth: str | None = None
    note: str | None = None
    resource_url: str | None = None
    resource_name: str | None = None
    authorization_server: str | None = None
    authorize_url: str | None = None
    token_url: str | None = None
    revocation_url: str | None = None
    token_endpoint_auth_methods: list[str] = field(default_factory=list)
    registration_supported: bool = False
    scopes_supported: list[str] = field(default_factory=list)
    tools: list[str] | None = None
    steps: list[Step] = field(default_factory=list)

    @property
    def suggested_name(self) -> str | None:
        for candidate in (self.server_name, self.resource_name, urlsplit(self.url).hostname or ""):
            slug = _SLUG_RE.sub("-", (candidate or "").lower()).strip("-")[:63].strip("-")
            if slug:
                return slug
        return None

    @property
    def suggested_display_name(self) -> str | None:
        return self.server_title or self.resource_name or self.server_name


def _sse_or_json(response_text: str, content_type: str, want_id: int) -> dict[str, Any] | None:
    """The JSON-RPC message with ``id == want_id`` from a JSON or SSE body."""
    if "text/event-stream" in content_type:
        for line in response_text.splitlines():
            if line.startswith("data:"):
                try:
                    message = json.loads(line[5:].strip())
                except ValueError:
                    continue
                if isinstance(message, dict) and message.get("id") == want_id:
                    return message
        return None
    try:
        message = json.loads(response_text)
    except ValueError:
        return None
    return message if isinstance(message, dict) else None


def _well_known(base: str, suffix: str) -> list[str]:
    """RFC 8414 / RFC 9728 path insertion first, then the origin-level document."""
    parts = urlsplit(base)
    path = parts.path.rstrip("/")
    urls = [urlunsplit((parts.scheme, parts.netloc, f"/.well-known/{suffix}{path}", "", ""))]
    if path:
        urls.append(urlunsplit((parts.scheme, parts.netloc, f"/.well-known/{suffix}", "", "")))
    return urls


class McpServerProber:
    def __init__(
        self,
        *,
        local: bool,
        client_factory: Callable[[], httpx.AsyncClient] | None = None,
    ) -> None:
        self._local = local
        self._client_factory = client_factory

    # ------------------------------------------------------------------ policy

    def _checked(self, url: str, what: str) -> str:
        """The URL to request, after the policy. Raises ``DiscoveryRefused``."""
        parts = urlsplit(url.strip())
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise DiscoveryRefused(f"{what}: only http(s) URLs with a host are probed")
        if self._local:
            if parts.hostname == "host.docker.internal":
                netloc = parts.netloc.replace("host.docker.internal", "localhost")
                return urlunsplit((parts.scheme, netloc, parts.path, parts.query, ""))
            return url.strip()
        try:
            return check_url(url, allowed_ports=_ALLOWED_PORTS)
        except BlockedURLError as e:
            raise DiscoveryRefused(f"{what}: {e}") from None

    def _client(self) -> httpx.AsyncClient:
        if self._client_factory is not None:
            return self._client_factory()
        transport = None if self._local else GuardedTransport()
        return httpx.AsyncClient(timeout=_TIMEOUT, follow_redirects=False, transport=transport, trust_env=False)

    async def _request(
        self, http: httpx.AsyncClient, method: str, url: str, *, what: str, **kwargs: Any
    ) -> tuple[httpx.Response, str]:
        """One request with a bounded body. Raises ``httpx.HTTPError`` or ``DiscoveryRefused``."""
        target = self._checked(url, what)
        async with http.stream(method, target, **kwargs) as response:
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body.extend(chunk)
                if len(body) > _MAX_BYTES:
                    break
            return response, body[:_MAX_BYTES].decode("utf-8", errors="replace")

    async def _get_json(self, http: httpx.AsyncClient, url: str, what: str) -> dict[str, Any] | None:
        try:
            response, text = await self._request(http, "GET", url, what=what, headers={"Accept": "application/json"})
        except (httpx.HTTPError, DiscoveryRefused):
            return None
        if response.status_code != 200:
            return None
        try:
            data = json.loads(text)
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    # ------------------------------------------------------------------ probes

    async def discover(self, url: str) -> Found:
        self._checked(url, "url")  # refuse early, before any request
        found = Found(url=url.strip())
        async with self._client() as http:
            started = time.perf_counter()
            challenge = await self._initialize(http, found)
            if found.transport is None and challenge is None:
                challenge = await self._sse(http, found)
            if challenge is not None:
                await self._login(http, found, challenge)
            elif found.transport is not None:
                found.auth = "none"
            found.steps.append(Step("total", True, f"{int((time.perf_counter() - started) * 1000)} ms"))
        return found

    async def _initialize(self, http: httpx.AsyncClient, found: Found) -> str | None:
        """Streamable HTTP. Returns the ``WWW-Authenticate`` value of a 401, else ``None``."""
        headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "MCP-Protocol-Version": PROTOCOL_VERSION,
        }
        body = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "nannos-discovery", "version": "1"},
            },
        }
        try:
            response, text = await self._request(http, "POST", found.url, what="url", json=body, headers=headers)
        except DiscoveryRefused as e:
            found.steps.append(Step("initialize", False, str(e)))
            return None
        except httpx.HTTPError as e:
            found.steps.append(Step("initialize", False, f"could not connect ({type(e).__name__})"))
            return None
        if response.status_code == 401:
            found.transport = "http"
            found.steps.append(Step("initialize", True, "401: the server needs a login"))
            return response.headers.get("www-authenticate", "")
        message = (
            _sse_or_json(text, response.headers.get("content-type", ""), 1) if response.status_code == 200 else None
        )
        result = message.get("result") if message else None
        if not isinstance(result, dict):
            found.steps.append(
                Step("initialize", False, f"not answered as MCP over HTTP (status {response.status_code})")
            )
            return None
        found.transport = "http"
        info = result.get("serverInfo") if isinstance(result.get("serverInfo"), dict) else {}
        found.server_name = info.get("name") if isinstance(info.get("name"), str) else None
        found.server_title = info.get("title") if isinstance(info.get("title"), str) else None
        found.steps.append(Step("initialize", True, f"MCP over HTTP, server {found.server_name or 'unnamed'}"))
        await self._tools(http, found, response.headers.get("mcp-session-id"), headers)
        return None

    async def _tools(self, http: httpx.AsyncClient, found: Found, session: str | None, headers: dict[str, str]) -> None:
        if session:
            headers = {**headers, "Mcp-Session-Id": session}
        try:
            await self._request(
                http,
                "POST",
                found.url,
                what="url",
                json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                headers=headers,
            )
            response, text = await self._request(
                http,
                "POST",
                found.url,
                what="url",
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                headers=headers,
            )
        except (httpx.HTTPError, DiscoveryRefused) as e:
            found.steps.append(Step("tools", False, f"could not list tools ({type(e).__name__})"))
            return
        message = _sse_or_json(text, response.headers.get("content-type", ""), 2)
        tools = (
            (message or {}).get("result", {}).get("tools") if isinstance((message or {}).get("result"), dict) else None
        )
        if not isinstance(tools, list):
            found.steps.append(Step("tools", False, f"no tool list (status {response.status_code})"))
            return
        found.tools = [t["name"] for t in tools if isinstance(t, dict) and isinstance(t.get("name"), str)]
        found.steps.append(Step("tools", True, f"{len(found.tools)} tool(s)"))

    async def _sse(self, http: httpx.AsyncClient, found: Found) -> str | None:
        try:
            target = self._checked(found.url, "url")
            async with http.stream("GET", target, headers={"Accept": "text/event-stream"}) as response:
                if response.status_code == 401:
                    found.transport = "sse"
                    found.steps.append(Step("sse", True, "401: the server needs a login"))
                    return response.headers.get("www-authenticate", "")
                is_sse = response.status_code == 200 and "text/event-stream" in response.headers.get("content-type", "")
        except (httpx.HTTPError, DiscoveryRefused) as e:
            found.steps.append(Step("sse", False, f"no SSE stream ({type(e).__name__})"))
            return None
        if is_sse:
            found.transport = "sse"
            found.auth = "none"
            found.steps.append(Step("sse", True, "MCP over SSE"))
        else:
            found.steps.append(Step("sse", False, f"no SSE stream (status {response.status_code})"))
        return None

    async def _login(self, http: httpx.AsyncClient, found: Found, challenge: str) -> None:
        found.auth = "user_login"
        prm: dict[str, Any] | None = None
        match = _RESOURCE_METADATA_RE.search(challenge or "")
        candidates = ([match.group(1)] if match else []) + _well_known(found.url, "oauth-protected-resource")
        for url in candidates:
            data = await self._get_json(http, url, "resource metadata")
            if data and isinstance(data.get("authorization_servers"), list) and data["authorization_servers"]:
                prm = data
                found.steps.append(Step("resource_metadata", True, f"found at {url}"))
                break
        if prm is None:
            found.auth = None
            found.note = "Shared key or a pre-registered client: discovery found no sign-in details."
            found.steps.append(Step("resource_metadata", False, "no protected-resource metadata"))
            return
        found.resource_url = prm.get("resource") if isinstance(prm.get("resource"), str) else found.url
        found.resource_name = prm.get("resource_name") if isinstance(prm.get("resource_name"), str) else None
        found.scopes_supported = [s for s in prm.get("scopes_supported") or [] if isinstance(s, str)]
        issuer = prm["authorization_servers"][0]
        found.authorization_server = issuer if isinstance(issuer, str) else None
        if not found.authorization_server:
            found.steps.append(Step("authorization_server", False, "the resource metadata names no server"))
            return
        metadata = None
        for url in self._as_candidates(found.authorization_server):
            data = await self._get_json(http, url, "authorization server metadata")
            if data and data.get("authorization_endpoint") and data.get("token_endpoint"):
                metadata = data
                found.steps.append(Step("authorization_server", True, f"found at {url}"))
                break
        if metadata is None:
            found.steps.append(Step("authorization_server", False, "no usable authorization-server metadata"))
            return

        def text(name: str) -> str | None:
            value = metadata.get(name)
            return value if isinstance(value, str) and value else None

        found.authorize_url = text("authorization_endpoint")
        found.token_url = text("token_endpoint")
        found.revocation_url = text("revocation_endpoint")
        methods = metadata.get("token_endpoint_auth_methods_supported")
        found.token_endpoint_auth_methods = (
            [m for m in methods if isinstance(m, str)] if isinstance(methods, list) else []
        )
        found.registration_supported = bool(text("registration_endpoint"))
        found.steps.append(
            Step(
                "registration",
                found.registration_supported,
                "dynamic client registration offered"
                if found.registration_supported
                else "no dynamic client registration: register an OAuth app at the provider",
            )
        )

    @staticmethod
    def _as_candidates(issuer: str) -> list[str]:
        parts = urlsplit(issuer)
        path = parts.path.rstrip("/")
        urls = [
            urlunsplit((parts.scheme, parts.netloc, f"/.well-known/oauth-authorization-server{path}", "", "")),
            urlunsplit((parts.scheme, parts.netloc, f"/.well-known/openid-configuration{path}", "", "")),
        ]
        if path:
            urls.append(urlunsplit((parts.scheme, parts.netloc, f"{path}/.well-known/openid-configuration", "", "")))
        return urls
