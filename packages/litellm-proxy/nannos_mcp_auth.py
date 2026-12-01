"""Identity-provider access tokens on the proxy's MCP routes (ADR-0018, LiteLLM gateway).

LiteLLM's own validation of an external JWT (``enable_jwt_auth``) is an Enterprise feature; its
``custom_auth`` hook is not. This module is that hook. Wire it in the deployment's config:

    general_settings:
      custom_auth: nannos_mcp_auth.user_api_key_auth

What it does with each request's credential:

- **A LiteLLM key** (virtual key or master key) is not looked at: the hook returns ``None`` and
  LiteLLM authenticates the request exactly as it does without a hook. Model traffic never takes
  any other branch.
- **An access token on an MCP route** is validated offline against the issuer's JWKS: the
  signature, ``iss`` (pinned), ``aud`` (the proxy's client id), ``exp`` and ``nbf``. The caller
  becomes ``user_id = sub``. When a grants source is configured, the user's MCP servers and tools
  ride on the returned auth object and LiteLLM enforces them (``tools/list`` is filtered, calls
  outside the grant are refused); without one, LiteLLM's own configuration decides.
- **An access token anywhere else** is not accepted: the hook returns ``None`` and LiteLLM
  rejects it as an unknown key, as it does today. A user token never reaches a model route.

How a key is told from a token: a credential starting with ``sk-`` is a LiteLLM key (the prefix
every LiteLLM virtual key carries and the master key is generated with). Anything else is a
token only if it has the compact JWS shape — three base64url segments whose first decodes to a
JSON header naming an ``alg``. A credential that is neither falls through to LiteLLM unchanged.

Why ``None`` means "LiteLLM decides": the proxy calls ``custom_auth`` through a thin wrapper
shipped in the upstream image (``litellm_enterprise.proxy.auth.user_api_key_auth.enterprise_custom_auth``,
with ``custom_auth_settings`` unset it only forwards the call). That wrapper's caller continues
with LiteLLM's built-in authentication when the hook returns ``None``. Without the wrapper the
OSS call site validates the hook's return value as an auth object, ``None`` included, which would
reject every model request — so this module refuses to load where the wrapper is absent rather
than take model traffic down. ``custom_auth_settings`` must stay unset: ``mode: off`` skips the
hook entirely and ``mode: auto`` turns a hook error into a LiteLLM key lookup.

Environment (no secrets are read from code; leave ``NANNOS_MCP_JWT_ISSUER`` unset to disable):

- ``NANNOS_MCP_JWT_ISSUER`` — the exact ``iss`` accepted, e.g. ``https://idp.example/realms/main``.
- ``NANNOS_MCP_JWT_AUDIENCE`` — the ``aud`` the token must carry: the proxy's client id.
- ``NANNOS_MCP_JWT_JWKS_URL`` — optional; default: ``jwks_uri`` from the issuer's
  ``/.well-known/openid-configuration``.
- ``NANNOS_MCP_JWT_ALGORITHMS`` — comma-separated allowlist, default ``RS256``.
- ``NANNOS_MCP_JWT_LEEWAY_SECONDS`` — clock skew allowed on ``exp``/``nbf``/``iat``, default 10.
- ``NANNOS_MCP_JWKS_TTL_SECONDS`` — how long fetched keys are trusted, default 300. An unknown
  ``kid`` refetches early; fetches are at least 30 seconds apart.
- ``NANNOS_MCP_GRANTS_URL`` — optional grants source, a URL template containing ``{sub}``. A
  ``GET`` returns ``{"servers": ["<server>", ...], "tools": {"<server>": ["<tool>", ...]}}``;
  a server listed without a ``tools`` entry grants all of its tools. Names are server aliases and
  upstream tool names (Contract 1 of ADR-0018).
- ``NANNOS_MCP_GRANTS_TOKEN`` — optional bearer for that ``GET``.
- ``NANNOS_MCP_GRANTS_TTL_SECONDS`` — how long one user's grants are reused, default 30.

A grants source that cannot answer fails the request (503) rather than show the user an empty
tool list.
"""

# No `from __future__ import annotations`: LiteLLM loads this file by path without registering it in
# sys.modules, and dataclasses then cannot resolve string annotations (the proxy fails to start).
import asyncio
import base64
import binascii
import json
import logging
import os
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

import httpx
import jwt
from litellm.proxy._types import (
    LiteLLM_ObjectPermissionTable,
    LitellmUserRoles,
    ProxyException,
    UserAPIKeyAuth,
)

logger = logging.getLogger("nannos.litellm.mcp_auth")

LITELLM_KEY_PREFIX = "sk-"
# LiteLLM's "this credential may use no MCP server" sentinel (SpecialMCPServerNames.no_mcp_servers).
# An empty server list is read as "unrestricted" at several levels, so an empty grant must use it.
NO_MCP_SERVERS = "no-mcp-servers"
_HTTP_TIMEOUT = 5.0
_MIN_JWKS_FETCH_INTERVAL = 30.0
_GRANTS_CACHE_MAX = 10_000


# --------------------------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class McpAuthConfig:
    issuer: str
    audience: str
    jwks_url: str | None = None
    algorithms: tuple[str, ...] = ("RS256",)
    leeway_seconds: int = 10
    jwks_ttl_seconds: int = 300
    grants_url: str | None = None
    grants_token: str | None = field(default=None, repr=False)
    grants_ttl_seconds: int = 30


def _int_env(env: dict[str, str], name: str, default: int) -> int:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise RuntimeError(f"{name} must be an integer") from None
    if value < 0:
        raise RuntimeError(f"{name} must not be negative")
    return value


def load_config(env: dict[str, str] | None = None) -> McpAuthConfig | None:
    """The hook's settings, or ``None`` when token auth is off (no issuer configured).

    A half configuration raises: an issuer without an audience would accept any client's token.
    """
    env = dict(os.environ) if env is None else env
    issuer = env.get("NANNOS_MCP_JWT_ISSUER", "").strip()
    if not issuer:
        return None
    audience = env.get("NANNOS_MCP_JWT_AUDIENCE", "").strip()
    if not audience:
        raise RuntimeError("NANNOS_MCP_JWT_AUDIENCE is required when NANNOS_MCP_JWT_ISSUER is set")
    algorithms = tuple(a.strip() for a in env.get("NANNOS_MCP_JWT_ALGORITHMS", "RS256").split(",") if a.strip())
    if not algorithms:
        raise RuntimeError("NANNOS_MCP_JWT_ALGORITHMS names no algorithm")
    for alg in algorithms:
        # Only asymmetric algorithms: an HS* token would be verified with a shared secret taken
        # from the JWKS, and "none" is no verification at all.
        if alg.lower() == "none" or alg.upper().startswith("HS"):
            raise RuntimeError("NANNOS_MCP_JWT_ALGORITHMS may name asymmetric algorithms only")
    grants_url = env.get("NANNOS_MCP_GRANTS_URL", "").strip() or None
    if grants_url is not None and "{sub}" not in grants_url:
        raise RuntimeError("NANNOS_MCP_GRANTS_URL must contain the {sub} placeholder")
    return McpAuthConfig(
        issuer=issuer,
        audience=audience,
        jwks_url=env.get("NANNOS_MCP_JWT_JWKS_URL", "").strip() or None,
        algorithms=algorithms,
        leeway_seconds=_int_env(env, "NANNOS_MCP_JWT_LEEWAY_SECONDS", 10),
        jwks_ttl_seconds=_int_env(env, "NANNOS_MCP_JWKS_TTL_SECONDS", 300),
        grants_url=grants_url,
        grants_token=env.get("NANNOS_MCP_GRANTS_TOKEN", "").strip() or None,
        grants_ttl_seconds=_int_env(env, "NANNOS_MCP_GRANTS_TTL_SECONDS", 30),
    )


# --------------------------------------------------------------------------------------------
# Classification: which credential is this, and which route is it on?
# --------------------------------------------------------------------------------------------


def bare_credential(api_key: str | None) -> str:
    if not api_key:
        return ""
    value = api_key.strip()
    if value[:7].lower() == "bearer ":
        value = value[7:].strip()
    return value


def _b64url_decode(segment: str) -> bytes:
    return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))


def looks_like_jwt(credential: str) -> bool:
    """True for a compact JWS whose header is a JSON object naming an ``alg``.

    A LiteLLM key is never one: keys carry the ``sk-`` prefix and no dots.
    """
    if not credential or credential.startswith(LITELLM_KEY_PREFIX):
        return False
    parts = credential.split(".")
    if len(parts) != 3 or not all(parts):
        return False
    try:
        header = json.loads(_b64url_decode(parts[0]))
    except (ValueError, binascii.Error):
        return False
    return isinstance(header, dict) and isinstance(header.get("alg"), str)


def request_route(request: Any) -> str:
    """The route LiteLLM authorizes against: ``scope["path"]`` with the root path stripped."""
    scope = getattr(request, "scope", None)
    if isinstance(scope, dict) and isinstance(scope.get("path"), str):
        path = scope["path"]
        root = str(scope.get("app_root_path", scope.get("root_path", "")) or "").rstrip("/")
        if root and (path == root or path.startswith(root + "/")):
            path = path[len(root) :] or "/"
        return path
    url = getattr(request, "url", None)
    return str(getattr(url, "path", "") or "")


_MCP_REST_ROUTES = frozenset({"/mcp-rest/tools/list", "/mcp-rest/tools/call"})


def is_mcp_route(route: str) -> bool:
    """The MCP data-plane routes: ``/mcp``, ``/mcp/...``, ``/{server}/mcp[/...]`` and the two REST
    tool routes. Not the MCP management routes (``/v1/mcp/...``) and not the OAuth endpoints."""
    if route == "/mcp" or route.startswith("/mcp/"):
        return True
    if route in _MCP_REST_ROUTES:
        return True
    segments = [s for s in route.split("/") if s]
    # `/{server}/mcp[/...]`, but not the versioned API namespace: `/v1/mcp/server` is management.
    return len(segments) >= 2 and segments[1] == "mcp" and segments[0] not in {"mcp", "v1", "v2"}


# --------------------------------------------------------------------------------------------
# Token validation
# --------------------------------------------------------------------------------------------


class TokenRejected(Exception):
    """The token is not acceptable. The message names the check, never the token or its claims."""


class KeysUnavailable(Exception):
    """The issuer's signing keys could not be fetched, so no token can be checked right now."""


class _Jwks:
    """The issuer's signing keys, fetched lazily and refetched on TTL or an unknown ``kid``.

    Fetches are spaced at least ``_MIN_JWKS_FETCH_INTERVAL`` apart, so neither a burst of tokens
    with a made-up ``kid`` nor an issuer outage turns into a request per call against the issuer.
    """

    def __init__(self, config: McpAuthConfig, client: httpx.AsyncClient) -> None:
        self._config = config
        self._client = client
        self._keys: dict[str, jwt.PyJWK] = {}
        self._fetched_at: float | None = None
        self._attempted_at: float | None = None
        self._lock = asyncio.Lock()

    async def _jwks_url(self) -> str:
        if self._config.jwks_url:
            return self._config.jwks_url
        discovery = self._config.issuer.rstrip("/") + "/.well-known/openid-configuration"
        response = await self._client.get(discovery)
        response.raise_for_status()
        document = response.json()
        if not isinstance(document, dict) or document.get("issuer") != self._config.issuer:
            raise ValueError("the discovery document names a different issuer")
        jwks_uri = document.get("jwks_uri")
        if not isinstance(jwks_uri, str) or not jwks_uri:
            raise ValueError("the discovery document has no jwks_uri")
        return jwks_uri

    async def _refresh(self) -> None:
        response = await self._client.get(await self._jwks_url())
        response.raise_for_status()
        document = response.json()
        entries = document.get("keys", []) if isinstance(document, dict) else []
        keys: dict[str, jwt.PyJWK] = {}
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("use", "sig") != "sig" or not entry.get("kid"):
                continue
            try:
                keys[entry["kid"]] = jwt.PyJWK(entry)
            except jwt.PyJWTError:
                # A key type this PyJWT cannot load is skipped, not fatal.
                continue
        self._keys = keys
        self._fetched_at = time.monotonic()

    async def key_for(self, kid: str) -> jwt.PyJWK:
        async with self._lock:
            now = time.monotonic()
            stale = self._fetched_at is None or now - self._fetched_at >= self._config.jwks_ttl_seconds
            may_fetch = self._attempted_at is None or now - self._attempted_at >= _MIN_JWKS_FETCH_INTERVAL
            if (stale or kid not in self._keys) and may_fetch:
                self._attempted_at = now
                try:
                    await self._refresh()
                except (httpx.HTTPError, ValueError) as exc:
                    # Keep the keys we have: a token signed with one of them stays verifiable.
                    logger.warning("JWKS fetch failed: %s", type(exc).__name__)
            if self._fetched_at is None:
                raise KeysUnavailable("the issuer's signing keys could not be fetched")
            key = self._keys.get(kid)
        if key is None:
            raise TokenRejected("the token's signing key is not one of the issuer's")
        return key


class TokenValidator:
    def __init__(self, config: McpAuthConfig, client: httpx.AsyncClient) -> None:
        self._config = config
        self._jwks = _Jwks(config, client)

    async def validate(self, token: str) -> dict[str, Any]:
        """The verified claims, or ``TokenRejected``."""
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError:
            raise TokenRejected("the token is malformed") from None
        alg = header.get("alg")
        if alg not in self._config.algorithms:
            raise TokenRejected("the token's algorithm is not allowed")
        kid = header.get("kid")
        if not isinstance(kid, str) or not kid:
            raise TokenRejected("the token names no signing key")
        key = await self._jwks.key_for(kid)
        try:
            claims = jwt.decode(
                token,
                key=key,
                algorithms=list(self._config.algorithms),
                audience=self._config.audience,
                issuer=self._config.issuer,
                leeway=self._config.leeway_seconds,
                options={"require": ["exp", "iss", "aud", "sub"], "verify_nbf": True},
            )
        except jwt.ExpiredSignatureError:
            raise TokenRejected("the token has expired") from None
        except jwt.ImmatureSignatureError:
            raise TokenRejected("the token is not valid yet") from None
        except jwt.InvalidAudienceError:
            raise TokenRejected("the token is not issued for this gateway") from None
        except jwt.InvalidIssuerError:
            raise TokenRejected("the token's issuer is not trusted") from None
        except jwt.MissingRequiredClaimError as exc:
            raise TokenRejected(f"the token has no {exc.claim} claim") from None
        except jwt.PyJWTError:
            raise TokenRejected("the token's signature or claims are invalid") from None
        sub = claims.get("sub")
        if not isinstance(sub, str) or not sub:
            raise TokenRejected("the token has no subject")
        # Keycloak marks its token kinds in `typ`; an ID or refresh token is not an access token.
        typ = claims.get("typ")
        if typ is not None and str(typ).lower() != "bearer":
            raise TokenRejected("the token is not an access token")
        return claims


# --------------------------------------------------------------------------------------------
# Grants: which MCP servers and tools this user may use
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class McpGrants:
    servers: tuple[str, ...]
    tools: dict[str, tuple[str, ...]]

    def object_permission(self, sub: str) -> LiteLLM_ObjectPermissionTable:
        """The grant as LiteLLM's key-level object permission.

        ``mcp_servers`` takes server aliases (LiteLLM expands names to ids). A server named only in
        ``mcp_tool_permissions`` is granted too, so every tool-restricted server is listed in both.
        """
        servers = sorted(set(self.servers) | set(self.tools))
        return LiteLLM_ObjectPermissionTable(
            # Required by the model; never looked up, because the permission is carried inline.
            object_permission_id=f"nannos-grants:{sub}",
            mcp_servers=servers or [NO_MCP_SERVERS],
            mcp_tool_permissions={server: list(tools) for server, tools in self.tools.items()} or None,
        )


class GrantsUnavailable(Exception):
    """The grants source did not give a usable answer. Carries no response body."""


def parse_grants(document: Any) -> McpGrants:
    if not isinstance(document, dict):
        raise GrantsUnavailable("grants response is not an object")
    servers = document.get("servers", [])
    tools = document.get("tools", {}) or {}
    if not isinstance(servers, list) or not all(isinstance(s, str) and s for s in servers):
        raise GrantsUnavailable("grants response: servers must be a list of names")
    if not isinstance(tools, dict) or not all(
        isinstance(server, str) and server and isinstance(names, list) and all(isinstance(n, str) for n in names)
        for server, names in tools.items()
    ):
        raise GrantsUnavailable("grants response: tools must map server names to lists of tool names")
    return McpGrants(servers=tuple(servers), tools={s: tuple(n) for s, n in tools.items()})


class GrantsSource:
    def __init__(self, config: McpAuthConfig, client: httpx.AsyncClient) -> None:
        assert config.grants_url is not None
        self._config = config
        self._client = client
        self._cache: OrderedDict[str, tuple[float, McpGrants]] = OrderedDict()

    async def grants_for(self, sub: str) -> McpGrants:
        now = time.monotonic()
        hit = self._cache.get(sub)
        if hit is not None and hit[0] > now:
            return hit[1]
        url = self._config.grants_url.replace("{sub}", quote(sub, safe=""))
        headers = {"Authorization": f"Bearer {self._config.grants_token}"} if self._config.grants_token else {}
        try:
            response = await self._client.get(url, headers=headers)
        except httpx.HTTPError as exc:
            raise GrantsUnavailable(f"grants request failed: {type(exc).__name__}") from None
        if response.status_code != 200:
            raise GrantsUnavailable(f"grants request answered HTTP {response.status_code}")
        try:
            document = response.json()
        except ValueError:
            raise GrantsUnavailable("grants response is not JSON") from None
        grants = parse_grants(document)
        self._cache[sub] = (now + self._config.grants_ttl_seconds, grants)
        self._cache.move_to_end(sub)
        while len(self._cache) > _GRANTS_CACHE_MAX:
            self._cache.popitem(last=False)
        return grants


# --------------------------------------------------------------------------------------------
# The hook
# --------------------------------------------------------------------------------------------


class McpAuthHook:
    def __init__(self, config: McpAuthConfig | None, client: httpx.AsyncClient | None = None) -> None:
        self.config = config
        self._client = client
        self._validator: TokenValidator | None = None
        self._grants: GrantsSource | None = None

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=_HTTP_TIMEOUT)
        return self._client

    def _token_validator(self) -> TokenValidator:
        if self._validator is None:
            assert self.config is not None
            self._validator = TokenValidator(self.config, self._http())
        return self._validator

    def _grants_source(self) -> GrantsSource | None:
        if self.config is None or self.config.grants_url is None:
            return None
        if self._grants is None:
            self._grants = GrantsSource(self.config, self._http())
        return self._grants

    async def __call__(self, request: Any, api_key: str | None) -> UserAPIKeyAuth | None:
        if self.config is None:
            return None
        credential = bare_credential(api_key)
        if not looks_like_jwt(credential) or not is_mcp_route(request_route(request)):
            # A LiteLLM key, no credential, or a token off the MCP routes: LiteLLM's own auth.
            return None
        try:
            claims = await self._token_validator().validate(credential)
        except TokenRejected as exc:
            raise ProxyException(
                message=f"Authentication error: {exc}",
                type="auth_error",
                param="Authorization",
                code=401,
            ) from None
        except KeysUnavailable:
            raise ProxyException(
                message="Authentication is unavailable: the identity provider's keys could not be fetched",
                type="auth_error",
                param=None,
                code=503,
            ) from None
        sub = claims["sub"]
        object_permission = None
        source = self._grants_source()
        if source is not None:
            try:
                object_permission = (await source.grants_for(sub)).object_permission(sub)
            except GrantsUnavailable as exc:
                logger.warning("MCP grants unavailable: %s", exc)
                raise ProxyException(
                    message="MCP access policy is unavailable; try again shortly",
                    type="auth_error",
                    param=None,
                    code=503,
                ) from None
        return UserAPIKeyAuth(
            # LiteLLM stores only a hash of it ("hashed-jwt-…"). Setting it marks the inbound
            # Authorization as the admission credential, which LiteLLM then never forwards upstream.
            api_key=credential,
            user_id=sub,
            user_role=LitellmUserRoles.INTERNAL_USER,
            object_permission=object_permission,
        )


def _assert_fallthrough_supported() -> None:
    """Refuse to load where returning ``None`` would not fall through to LiteLLM's own auth."""
    from litellm.proxy.auth import user_api_key_auth as auth_module

    if getattr(auth_module, "enterprise_custom_auth", None) is None:
        raise RuntimeError(
            "nannos_mcp_auth needs the custom-auth wrapper shipped in the LiteLLM image "
            "(litellm_enterprise); without it every LiteLLM key would be rejected"
        )


_assert_fallthrough_supported()
_hook = McpAuthHook(load_config())


async def user_api_key_auth(request: Any, api_key: str) -> UserAPIKeyAuth | None:
    """The ``custom_auth`` entry point LiteLLM calls for every authenticated request."""
    return await _hook(request, api_key)
