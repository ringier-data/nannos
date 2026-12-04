"""The upstream half of Nannos-held connections: talking OAuth to a tool server's
authorization server.

* MCP OAuth discovery: protected-resource metadata (RFC 9728) → authorization server
  metadata (RFC 8414 / OpenID discovery) → dynamic client registration (RFC 7591).
* The authorization-code flow with PKCE (S256) and, for MCP servers, the resource
  indicator (RFC 8707).
* Refresh and revocation (RFC 7009).

Nothing here logs a token, a code, a verifier or a response body. An upstream failure is
reported as its HTTP status and, when it is one of the RFC 6749 error codes, that code;
anything else the authorization server says stays out of our logs and our answers.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import re
from dataclasses import dataclass, field, replace
from typing import Any
from urllib.parse import quote, urlencode, urlsplit, urlunsplit

import httpx

logger = logging.getLogger(__name__)

#: RFC 6749 §5.2 / §4.1.2.1 and RFC 7591 §3.2.2 error codes. Only these are ever repeated
#: from an upstream answer; anything else is reported as "other".
_KNOWN_ERRORS = frozenset(
    {
        "invalid_request",
        "invalid_client",
        "incorrect_client_credentials",  # GitHub's invalid_client
        "invalid_grant",
        "unauthorized_client",
        "unsupported_grant_type",
        "invalid_scope",
        "access_denied",
        "unsupported_response_type",
        "server_error",
        "temporarily_unavailable",
        "invalid_redirect_uri",
        "invalid_client_metadata",
        "unsupported_token_type",
        "interaction_required",
        "login_required",
        "consent_required",
    }
)

_RESOURCE_METADATA_RE = re.compile(r'resource_metadata="([^"]+)"')


def safe_error_code(value: Any) -> str:
    """An upstream ``error`` value we may repeat: a known OAuth code, else ``other``."""
    return value if isinstance(value, str) and value in _KNOWN_ERRORS else "other"


class UpstreamOAuthError(Exception):
    """The authorization server refused or failed a request. Carries only the step, the
    HTTP status and a known error code; never the response body."""

    def __init__(self, step: str, status: int | None = None, error: str = "other") -> None:
        self.step = step
        self.status = status
        self.error = error
        super().__init__(f"{step} failed (status={status}, error={error})")

    @property
    def invalid_grant(self) -> bool:
        """The grant itself is dead: the remedy is a new connect, not a retry."""
        return self.error == "invalid_grant"


class DiscoveryError(Exception):
    """MCP OAuth discovery or registration did not produce a usable client. The message is
    ours, safe to show an admin; it never carries upstream content."""


@dataclass(frozen=True)
class DiscoveredServer:
    issuer: str | None
    resource: str | None
    authorize_url: str
    token_url: str
    revocation_url: str | None
    registration_endpoint: str | None
    scopes_supported: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class OAuthClientConfig:
    """Everything a flow against one server needs: which client, which endpoints."""

    client_id: str
    client_secret: str | None
    auth_method: str
    authorize_url: str
    token_url: str
    revocation_url: str | None
    scopes: list[str]
    redirect_uri: str
    #: RFC 8707 resource indicator, for MCP servers.
    resource: str | None = None


@dataclass(frozen=True)
class TokenSet:
    access_token: str
    refresh_token: str | None
    expires_in: int | None
    refresh_expires_in: int | None
    scopes: list[str] | None
    #: The client authentication the token endpoint accepted, when it was not the configured
    #: one (the configured one was refused as an invalid client): the caller remembers it.
    auth_method_switched_to: str | None = None


#: The secret-based client authentications one can stand in for the other.
_ALTERNATE_METHOD = {"client_secret_basic": "client_secret_post", "client_secret_post": "client_secret_basic"}
#: Errors meaning "the client did not authenticate": RFC 6749's, and GitHub's own.
_CLIENT_AUTH_ERRORS = ("invalid_client", "incorrect_client_credentials")


def pkce_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _positive_int(value: Any) -> int | None:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _well_known_urls(base: str, suffix: str) -> list[str]:
    """RFC 8414 §3 / RFC 9728 §3: the well-known segment goes between host and path; an
    origin-only URL has just one candidate."""
    parts = urlsplit(base)
    path = parts.path.rstrip("/")
    urls = [urlunsplit((parts.scheme, parts.netloc, f"/.well-known/{suffix}{path}", "", ""))]
    if path:
        urls.append(urlunsplit((parts.scheme, parts.netloc, f"/.well-known/{suffix}", "", "")))
    return urls


class UpstreamOAuthClient:
    """Stateless OAuth calls against upstream authorization servers."""

    def __init__(self, *, timeout_seconds: float = 15.0, allow_http: bool = False) -> None:
        self._timeout = timeout_seconds
        self._allow_http = allow_http

    def _client(self) -> httpx.AsyncClient:
        # No redirects: a token endpoint that redirects is misconfigured, and following one
        # would replay a code or a refresh token to wherever it points.
        return httpx.AsyncClient(timeout=self._timeout, follow_redirects=False)

    def _require_secure(self, url: str | None, what: str) -> str:
        if not url or not isinstance(url, str):
            raise DiscoveryError(f"The authorization server's metadata has no {what}")
        parts = urlsplit(url)
        if parts.scheme == "https" or (self._allow_http and parts.scheme == "http"):
            if parts.hostname:
                return url
        raise DiscoveryError(f"The {what} announced by the authorization server is not an https URL")

    # ------------------------------------------------------------------ discovery

    async def _get_json(self, http: httpx.AsyncClient, url: str) -> dict[str, Any] | None:
        try:
            response = await http.get(url, headers={"Accept": "application/json"})
        except httpx.HTTPError:
            return None
        if response.status_code != 200:
            return None
        try:
            data = response.json()
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    async def _protected_resource_metadata(self, http: httpx.AsyncClient, resource_url: str) -> dict[str, Any] | None:
        for url in _well_known_urls(resource_url, "oauth-protected-resource"):
            data = await self._get_json(http, url)
            if data and data.get("authorization_servers"):
                return data
        # The MCP server's own 401 may point at its metadata (RFC 9728 §5.1).
        try:
            response = await http.get(resource_url, headers={"Accept": "application/json, text/event-stream"})
        except httpx.HTTPError:
            return None
        if response.status_code == 401:
            match = _RESOURCE_METADATA_RE.search(response.headers.get("www-authenticate", ""))
            if match:
                data = await self._get_json(http, self._require_secure(match.group(1), "resource metadata URL"))
                if data and data.get("authorization_servers"):
                    return data
        return None

    async def _authorization_server_metadata(self, http: httpx.AsyncClient, issuer: str) -> dict[str, Any] | None:
        parts = urlsplit(issuer)
        path = parts.path.rstrip("/")
        candidates = [
            urlunsplit((parts.scheme, parts.netloc, f"/.well-known/oauth-authorization-server{path}", "", "")),
            urlunsplit((parts.scheme, parts.netloc, f"/.well-known/openid-configuration{path}", "", "")),
        ]
        if path:
            candidates.append(
                urlunsplit((parts.scheme, parts.netloc, f"{path}/.well-known/openid-configuration", "", ""))
            )
        for url in candidates:
            data = await self._get_json(http, url)
            if data and data.get("authorization_endpoint") and data.get("token_endpoint"):
                return data
        return None

    async def discover(self, resource_url: str) -> DiscoveredServer:
        """Find the authorization server of an MCP server. Raises ``DiscoveryError``."""
        async with self._client() as http:
            prm = await self._protected_resource_metadata(http, resource_url)
            if prm is not None:
                servers = prm.get("authorization_servers") or []
                issuer = self._require_secure(servers[0] if servers else None, "authorization server")
                resource = prm.get("resource") if isinstance(prm.get("resource"), str) else resource_url
                scopes = [s for s in prm.get("scopes_supported") or [] if isinstance(s, str)]
            else:
                # MCP's 2025-03-26 revision: no resource metadata, the server's origin is
                # its own authorization server.
                parts = urlsplit(resource_url)
                issuer = urlunsplit((parts.scheme, parts.netloc, "", "", ""))
                resource = resource_url
                scopes = []
            metadata = await self._authorization_server_metadata(http, issuer)
        if metadata is None:
            raise DiscoveryError("The authorization server publishes no usable metadata")
        methods = metadata.get("code_challenge_methods_supported")
        if isinstance(methods, list) and "S256" not in methods:
            raise DiscoveryError("The authorization server does not support PKCE with S256")
        # Scopes come from the resource's metadata only (MCP: the client asks for what the
        # resource names, else for nothing); the authorization server's list covers every
        # resource it serves.
        revocation = metadata.get("revocation_endpoint")
        registration = metadata.get("registration_endpoint")
        return DiscoveredServer(
            issuer=metadata.get("issuer") if isinstance(metadata.get("issuer"), str) else issuer,
            resource=resource,
            authorize_url=self._require_secure(metadata.get("authorization_endpoint"), "authorization endpoint"),
            token_url=self._require_secure(metadata.get("token_endpoint"), "token endpoint"),
            revocation_url=self._require_secure(revocation, "revocation endpoint") if revocation else None,
            registration_endpoint=(
                self._require_secure(registration, "registration endpoint") if registration else None
            ),
            scopes_supported=scopes,
        )

    async def register(
        self, registration_endpoint: str, *, redirect_uri: str, client_name: str, scopes: list[str]
    ) -> tuple[str, str | None, str]:
        """Dynamic client registration. Returns (client_id, client_secret, auth method).

        Asks for a confidential client first, since console-backend is a server; an
        authorization server that only registers public clients gets a second request for
        one. PKCE protects either.
        """
        async with self._client() as http:
            for method in ("client_secret_post", "none"):
                body: dict[str, Any] = {
                    "client_name": client_name,
                    "redirect_uris": [redirect_uri],
                    "grant_types": ["authorization_code", "refresh_token"],
                    "response_types": ["code"],
                    "token_endpoint_auth_method": method,
                }
                if scopes:
                    body["scope"] = " ".join(scopes)
                try:
                    response = await http.post(registration_endpoint, json=body, headers={"Accept": "application/json"})
                except httpx.HTTPError as exc:
                    raise DiscoveryError("The registration endpoint is unreachable") from exc
                if response.status_code in (200, 201):
                    try:
                        data = response.json()
                    except ValueError:
                        raise DiscoveryError("The registration endpoint answered something that is not JSON") from None
                    client_id = data.get("client_id") if isinstance(data, dict) else None
                    if not isinstance(client_id, str) or not client_id:
                        raise DiscoveryError("The registration endpoint returned no client_id")
                    secret = data.get("client_secret")
                    secret = secret if isinstance(secret, str) and secret else None
                    granted = data.get("token_endpoint_auth_method")
                    if granted not in ("none", "client_secret_post", "client_secret_basic"):
                        granted = method if secret else "none"
                    if granted != "none" and secret is None:
                        granted = "none"
                    return client_id, secret, granted
                logger.info(
                    "Dynamic registration as %s refused: status %s, error %s",
                    method,
                    response.status_code,
                    safe_error_code(_json_field(response, "error")),
                )
                if response.status_code != 400:
                    break
        raise DiscoveryError("The authorization server refused to register Nannos as a client")

    # --------------------------------------------------------------------- flow

    def authorize_url(self, cfg: OAuthClientConfig, *, state: str, verifier: str) -> str:
        params: dict[str, str] = {
            "response_type": "code",
            "client_id": cfg.client_id,
            "redirect_uri": cfg.redirect_uri,
            "state": state,
            "code_challenge": pkce_challenge(verifier),
            "code_challenge_method": "S256",
        }
        if cfg.scopes:
            params["scope"] = " ".join(cfg.scopes)
        if cfg.resource:
            params["resource"] = cfg.resource
        separator = "&" if urlsplit(cfg.authorize_url).query else "?"
        return f"{cfg.authorize_url}{separator}{urlencode(params, quote_via=quote)}"

    def _client_auth(self, cfg: OAuthClientConfig, data: dict[str, str]) -> dict[str, str]:
        """Client authentication at the token and revocation endpoints. Returns headers."""
        if cfg.auth_method == "client_secret_basic" and cfg.client_secret:
            # RFC 6749 §2.3.1: both parts form-urlencoded before base64.
            raw = f"{quote(cfg.client_id, safe='')}:{quote(cfg.client_secret, safe='')}".encode()
            return {"Authorization": "Basic " + base64.b64encode(raw).decode("ascii")}
        data["client_id"] = cfg.client_id
        if cfg.auth_method == "client_secret_post" and cfg.client_secret:
            data["client_secret"] = cfg.client_secret
        return {}

    async def _token_request(self, cfg: OAuthClientConfig, step: str, data: dict[str, str]) -> TokenSet:
        """A token request. When the endpoint refuses the client's authentication
        (``invalid_client``), a client with a secret is retried ONCE with the other
        secret-based method (Basic header vs. form body): providers differ, and metadata
        often does not say (RFC 8414's default, Basic, is not what every provider takes)."""
        try:
            return await self._token_request_once(cfg, step, dict(data))
        except UpstreamOAuthError as e:
            alternate = _ALTERNATE_METHOD.get(cfg.auth_method)
            if not (alternate and cfg.client_secret and e.error in _CLIENT_AUTH_ERRORS and e.status in (400, 401)):
                raise
        tokens = await self._token_request_once(replace(cfg, auth_method=alternate), step, dict(data))
        return replace(tokens, auth_method_switched_to=alternate)

    async def _token_request_once(self, cfg: OAuthClientConfig, step: str, data: dict[str, str]) -> TokenSet:
        headers = {"Accept": "application/json", **self._client_auth(cfg, data)}
        if cfg.resource:
            data["resource"] = cfg.resource
        try:
            async with self._client() as http:
                response = await http.post(cfg.token_url, data=data, headers=headers)
        except httpx.HTTPError as exc:
            raise UpstreamOAuthError(step, None, "unreachable") from exc
        try:
            body = response.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise UpstreamOAuthError(step, response.status_code, "other")
        # Some servers (GitHub) answer an error with 200.
        if response.status_code != 200 or not isinstance(body.get("access_token"), str):
            status = response.status_code if response.status_code != 200 else 400
            raise UpstreamOAuthError(step, status, safe_error_code(body.get("error")))
        token_type = body.get("token_type")
        if isinstance(token_type, str) and token_type.lower() not in ("bearer", ""):
            raise UpstreamOAuthError(step, response.status_code, "unsupported_token_type")
        refresh = body.get("refresh_token")
        scope = body.get("scope")
        return TokenSet(
            access_token=body["access_token"],
            refresh_token=refresh if isinstance(refresh, str) and refresh else None,
            expires_in=_positive_int(body.get("expires_in")),
            refresh_expires_in=_positive_int(body.get("refresh_token_expires_in")),
            scopes=scope.split() if isinstance(scope, str) else None,
        )

    async def exchange_code(self, cfg: OAuthClientConfig, *, code: str, verifier: str) -> TokenSet:
        return await self._token_request(
            cfg,
            "code exchange",
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": cfg.redirect_uri,
                "code_verifier": verifier,
            },
        )

    async def refresh(self, cfg: OAuthClientConfig, *, refresh_token: str) -> TokenSet:
        return await self._token_request(
            cfg, "refresh", {"grant_type": "refresh_token", "refresh_token": refresh_token}
        )

    async def revoke(self, cfg: OAuthClientConfig, *, token: str, token_type_hint: str) -> bool | None:
        """RFC 7009. None when the server offers no revocation; else whether it confirmed."""
        if not cfg.revocation_url:
            return None
        data = {"token": token, "token_type_hint": token_type_hint}
        headers = self._client_auth(cfg, data)
        try:
            async with self._client() as http:
                response = await http.post(cfg.revocation_url, data=data, headers=headers)
        except httpx.HTTPError:
            logger.info("Revocation endpoint unreachable")
            return False
        if response.status_code == 200:
            return True
        logger.info("Revocation refused: status %s", response.status_code)
        return False


def _json_field(response: httpx.Response, name: str) -> Any:
    try:
        data = response.json()
    except ValueError:
        return None
    return data.get(name) if isinstance(data, dict) else None
