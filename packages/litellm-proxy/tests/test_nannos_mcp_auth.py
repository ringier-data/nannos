"""Unit tests for the proxy's custom_auth hook (nannos_mcp_auth).

The image is built from upstream LiteLLM and this package has no venv of its own, so the few
LiteLLM types the hook builds are stubbed; tokens, keys and HTTP are real (PyJWT, cryptography,
httpx.MockTransport). Run like the other proxy tests:

    uv run --project ../agent-common pytest tests/test_nannos_mcp_auth.py
"""

import json
import sys
import time
import types
from pathlib import Path

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

# --- LiteLLM stand-ins: only what the hook constructs or raises -------------------------------


class _Model:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


class UserAPIKeyAuth(_Model):
    pass


class LiteLLM_ObjectPermissionTable(_Model):
    pass


class LitellmUserRoles:
    INTERNAL_USER = "internal_user"


class ProxyException(Exception):
    def __init__(self, message, type, param, code=None):
        super().__init__(message)
        self.message = message
        self.type = type
        self.param = param
        self.code = code


def _module(name, **attrs):
    module = sys.modules.get(name) or types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    sys.modules[name] = module
    return module


_module("litellm")
_module("litellm.proxy")
_module(
    "litellm.proxy._types",
    UserAPIKeyAuth=UserAPIKeyAuth,
    LiteLLM_ObjectPermissionTable=LiteLLM_ObjectPermissionTable,
    LitellmUserRoles=LitellmUserRoles,
    ProxyException=ProxyException,
)
_module("litellm.proxy.auth")
_module("litellm.proxy.auth.user_api_key_auth", enterprise_custom_auth=object())

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import nannos_mcp_auth as auth

ISSUER = "https://idp.test/realms/main"
AUDIENCE = "nannos-llm-gateway"
JWKS_URL = ISSUER + "/protocol/openid-connect/certs"
GRANTS_URL = "http://console.test/internal/mcp-grants/{sub}"

_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _jwk(key, kid):
    entry = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    entry.update({"kid": kid, "use": "sig", "alg": "RS256"})
    return entry


def token(sub="user-1", *, key=_KEY, kid="k1", alg="RS256", drop=(), **overrides):
    now = int(time.time())
    claims = {"iss": ISSUER, "aud": AUDIENCE, "sub": sub, "exp": now + 300, "iat": now, "typ": "Bearer"}
    claims.update(overrides)
    for name in drop:
        claims.pop(name)
    return jwt.encode(claims, key, algorithm=alg, headers={"kid": kid})


class FakeIdp:
    """Discovery, JWKS and grants behind one MockTransport, counting every request."""

    def __init__(self):
        self.keys = [_jwk(_KEY, "k1")]
        self.discovery_issuer = ISSUER
        self.grants = {"user-1": {"servers": ["alpha"], "tools": {"beta": ["read"]}}}
        self.grants_status = 200
        self.calls: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        url = str(request.url)
        if url == ISSUER + "/.well-known/openid-configuration":
            return httpx.Response(200, json={"issuer": self.discovery_issuer, "jwks_uri": JWKS_URL})
        if url == JWKS_URL:
            return httpx.Response(200, json={"keys": self.keys})
        if url.startswith("http://console.test/internal/mcp-grants/"):
            if self.grants_status != 200:
                return httpx.Response(self.grants_status, json={"detail": "nope"})
            sub = request.url.path.rsplit("/", 1)[1]
            return httpx.Response(200, json=self.grants.get(sub, {"servers": []}))
        return httpx.Response(404)

    def count(self, prefix):
        return sum(1 for r in self.calls if str(r.url).startswith(prefix))


class FakeRequest:
    def __init__(self, path, root_path=""):
        self.scope = {"type": "http", "path": path, "root_path": root_path}


def make_hook(idp, **config):
    cfg = auth.McpAuthConfig(issuer=ISSUER, audience=AUDIENCE, **config)
    return auth.McpAuthHook(cfg, httpx.AsyncClient(transport=httpx.MockTransport(idp.handler)))


@pytest.fixture
def idp():
    return FakeIdp()


# --- classification ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "credential, expected",
    [
        ("sk-1234567890abcdef", False),  # virtual key / master key
        ("sk-" + token(), False),  # a JWT behind the key prefix is still a key
        ("not-a-key", False),
        ("a.b.c", False),  # three segments, no JSON header
        ("", False),
        (token(), True),
    ],
)
def test_looks_like_jwt(credential, expected):
    assert auth.looks_like_jwt(credential) is expected


@pytest.mark.parametrize(
    "route, expected",
    [
        ("/mcp", True),
        ("/mcp/", True),
        ("/mcp/alpha", True),
        ("/mcp/tools/list", True),
        ("/alpha/mcp", True),
        ("/mcp-rest/tools/list", True),
        ("/mcp-rest/tools/call", True),
        ("/chat/completions", False),
        ("/v1/chat/completions", False),
        ("/v1/models", False),
        ("/key/generate", False),
        ("/v1/mcp/server", False),  # management, not data plane
        ("/mcp-rest/test/connection", False),
        ("/.well-known/oauth-protected-resource/mcp", False),
    ],
)
def test_is_mcp_route(route, expected):
    assert auth.is_mcp_route(route) is expected


def test_route_strips_root_path():
    assert auth.request_route(FakeRequest("/gw/mcp/", root_path="/gw")) == "/mcp/"
    assert auth.request_route(FakeRequest("/gwx/mcp/", root_path="/gw")) == "/gwx/mcp/"


# --- what the hook leaves to LiteLLM -----------------------------------------------------------


@pytest.mark.asyncio
async def test_off_without_configuration(idp):
    hook = auth.McpAuthHook(None, httpx.AsyncClient(transport=httpx.MockTransport(idp.handler)))
    assert await hook(FakeRequest("/mcp/"), f"Bearer {token()}") is None
    assert idp.calls == []


@pytest.mark.parametrize("route", ["/chat/completions", "/mcp/", "/v1/models", "/key/generate"])
@pytest.mark.asyncio
async def test_litellm_keys_fall_through_untouched(idp, route):
    hook = make_hook(idp)
    assert await hook(FakeRequest(route), "Bearer sk-virtual-key") is None
    assert await hook(FakeRequest(route), "sk-master") is None
    assert await hook(FakeRequest(route), "") is None
    assert await hook(FakeRequest(route), None) is None
    assert idp.calls == []


@pytest.mark.parametrize("route", ["/chat/completions", "/v1/models", "/key/info", "/v1/mcp/server"])
@pytest.mark.asyncio
async def test_token_off_the_mcp_routes_is_not_accepted(idp, route):
    # Falling through makes LiteLLM reject it as an unknown key, exactly as without the hook.
    assert await make_hook(idp)(FakeRequest(route), f"Bearer {token()}") is None
    assert idp.calls == []


# --- accepted tokens -------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_valid_token_becomes_the_user(idp):
    raw = token("user-1")
    result = await make_hook(idp)(FakeRequest("/mcp/"), f"Bearer {raw}")
    assert result.user_id == "user-1"
    assert result.user_role == LitellmUserRoles.INTERNAL_USER
    assert result.api_key == raw  # LiteLLM hashes it; marks Authorization as the admission credential
    assert result.object_permission is None  # no grants source: LiteLLM's own config decides


@pytest.mark.asyncio
async def test_audience_list_containing_the_gateway_is_accepted(idp):
    raw = token(aud=["account", AUDIENCE])
    assert (await make_hook(idp)(FakeRequest("/mcp/"), raw)).user_id == "user-1"


@pytest.mark.asyncio
async def test_per_server_and_rest_routes_accept_tokens(idp):
    hook = make_hook(idp)
    for route in ["/mcp/alpha", "/alpha/mcp", "/mcp-rest/tools/call"]:
        assert (await hook(FakeRequest(route), token())).user_id == "user-1"


# --- rejected tokens ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "make, reason",
    [
        (lambda: token(exp=int(time.time()) - 600), "expired"),
        (lambda: token(nbf=int(time.time()) + 600), "not valid yet"),
        (lambda: token(aud="account"), "not issued for this gateway"),
        (lambda: token(iss="https://evil.test/realms/main"), "issuer is not trusted"),
        (lambda: token(key=_OTHER_KEY), "signature or claims are invalid"),
        (lambda: token(key=_OTHER_KEY, kid="unknown"), "signing key is not one of the issuer's"),
        (lambda: token(typ="ID"), "not an access token"),
        (lambda: token(typ="Refresh"), "not an access token"),
        (lambda: token(drop=("exp",)), "has no exp claim"),
        (lambda: token(drop=("sub",)), "has no sub claim"),
        (lambda: token(sub=""), "no subject"),
        (
            lambda: jwt.encode(
                {"iss": ISSUER, "aud": AUDIENCE, "sub": "x", "exp": int(time.time()) + 60},
                "s" * 32,
                algorithm="HS256",
                headers={"kid": "k1"},
            ),
            "algorithm is not allowed",
        ),
        (lambda: jwt.encode({"sub": "x"}, _KEY, algorithm="RS256"), "names no signing key"),
    ],
)
@pytest.mark.asyncio
async def test_rejections_are_401_naming_the_check(idp, make, reason):
    with pytest.raises(ProxyException) as exc:
        await make_hook(idp)(FakeRequest("/mcp/"), f"Bearer {make()}")
    assert exc.value.code == 401
    assert reason in exc.value.message


@pytest.mark.asyncio
async def test_rejection_never_echoes_the_token(idp):
    raw = token(aud="account")
    with pytest.raises(ProxyException) as exc:
        await make_hook(idp)(FakeRequest("/mcp/"), raw)
    assert raw not in exc.value.message
    assert "user-1" not in exc.value.message


@pytest.mark.asyncio
async def test_unfetchable_keys_are_503_not_401(idp):
    idp.discovery_issuer = "https://someone-else.test"  # discovery for the wrong issuer: refused
    with pytest.raises(ProxyException) as exc:
        await make_hook(idp)(FakeRequest("/mcp/"), token())
    assert exc.value.code == 503


# --- JWKS caching ------------------------------------------------------------------------------


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now


@pytest.mark.asyncio
async def test_keys_are_fetched_once_and_rotation_is_picked_up(idp, monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(auth, "time", clock)
    hook = make_hook(idp, jwks_url=JWKS_URL)
    await hook(FakeRequest("/mcp/"), token())
    await hook(FakeRequest("/mcp/"), token())
    assert idp.count(JWKS_URL) == 1

    # The issuer rotates to a new key. A token with the new kid triggers a refetch...
    idp.keys.append(_jwk(_OTHER_KEY, "k2"))
    clock.now += 31
    assert (await hook(FakeRequest("/mcp/"), token(key=_OTHER_KEY, kid="k2"))).user_id == "user-1"
    assert idp.count(JWKS_URL) == 2


@pytest.mark.asyncio
async def test_unknown_kids_cannot_hammer_the_issuer(idp, monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(auth, "time", clock)
    hook = make_hook(idp, jwks_url=JWKS_URL)
    await hook(FakeRequest("/mcp/"), token())
    for i in range(5):
        with pytest.raises(ProxyException):
            await hook(FakeRequest("/mcp/"), token(key=_OTHER_KEY, kid=f"made-up-{i}"))
    assert idp.count(JWKS_URL) == 1
    clock.now += 31
    with pytest.raises(ProxyException):
        await hook(FakeRequest("/mcp/"), token(key=_OTHER_KEY, kid="made-up-later"))
    assert idp.count(JWKS_URL) == 2


@pytest.mark.asyncio
async def test_discovery_is_used_without_an_explicit_jwks_url(idp):
    await make_hook(idp)(FakeRequest("/mcp/"), token())
    assert idp.count(ISSUER + "/.well-known/openid-configuration") == 1
    assert idp.count(JWKS_URL) == 1


# --- grants ------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_grants_ride_on_the_auth_object(idp):
    hook = make_hook(idp, grants_url=GRANTS_URL, grants_token="svc-secret")
    result = await hook(FakeRequest("/mcp/"), token("user-1"))
    perm = result.object_permission
    # A server granted only through a tool restriction is listed as a server too.
    assert sorted(perm.mcp_servers) == ["alpha", "beta"]
    assert perm.mcp_tool_permissions == {"beta": ["read"]}
    grants_call = next(r for r in idp.calls if "mcp-grants" in str(r.url))
    assert grants_call.headers["authorization"] == "Bearer svc-secret"


@pytest.mark.asyncio
async def test_no_grants_means_no_servers_not_all_servers(idp):
    result = await make_hook(idp, grants_url=GRANTS_URL)(FakeRequest("/mcp/"), token("nobody"))
    assert result.object_permission.mcp_servers == [auth.NO_MCP_SERVERS]
    assert result.object_permission.mcp_tool_permissions is None


@pytest.mark.asyncio
async def test_grants_are_cached_per_user(idp, monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(auth, "time", clock)
    hook = make_hook(idp, jwks_url=JWKS_URL, grants_url=GRANTS_URL, grants_ttl_seconds=30)
    await hook(FakeRequest("/mcp/"), token("user-1"))
    await hook(FakeRequest("/mcp/"), token("user-1"))
    assert idp.count("http://console.test/") == 1
    await hook(FakeRequest("/mcp/"), token("user-2"))
    assert idp.count("http://console.test/") == 2
    clock.now += 31
    await hook(FakeRequest("/mcp/"), token("user-1"))
    assert idp.count("http://console.test/") == 3


@pytest.mark.asyncio
async def test_subject_is_url_quoted(idp):
    await make_hook(idp, grants_url=GRANTS_URL)(FakeRequest("/mcp/"), token("a/b c"))
    grants_call = next(r for r in idp.calls if "mcp-grants" in str(r.url))
    assert grants_call.url.raw_path.endswith(b"/a%2Fb%20c")


@pytest.mark.parametrize("status", [401, 404, 500])
@pytest.mark.asyncio
async def test_unanswered_grants_fail_closed_with_503(idp, status):
    idp.grants_status = status
    with pytest.raises(ProxyException) as exc:
        await make_hook(idp, grants_url=GRANTS_URL)(FakeRequest("/mcp/"), token())
    assert exc.value.code == 503


@pytest.mark.parametrize(
    "document",
    [[], {"servers": "alpha"}, {"servers": [1]}, {"servers": [], "tools": {"a": "read"}}, {"tools": {"": []}}],
)
def test_malformed_grants_are_refused(document):
    with pytest.raises(auth.GrantsUnavailable):
        auth.parse_grants(document)


# --- configuration -----------------------------------------------------------------------------


def test_config_off_without_issuer():
    assert auth.load_config({}) is None


def test_config_parses_everything():
    cfg = auth.load_config(
        {
            "NANNOS_MCP_JWT_ISSUER": ISSUER,
            "NANNOS_MCP_JWT_AUDIENCE": AUDIENCE,
            "NANNOS_MCP_JWT_ALGORITHMS": "RS256, ES256",
            "NANNOS_MCP_JWT_LEEWAY_SECONDS": "5",
            "NANNOS_MCP_GRANTS_URL": GRANTS_URL,
            "NANNOS_MCP_GRANTS_TOKEN": "svc",
        }
    )
    assert cfg.algorithms == ("RS256", "ES256")
    assert cfg.leeway_seconds == 5
    assert cfg.grants_url == GRANTS_URL
    assert "svc" not in repr(cfg)


@pytest.mark.parametrize(
    "env, message",
    [
        ({"NANNOS_MCP_JWT_AUDIENCE": ""}, "AUDIENCE is required"),
        ({"NANNOS_MCP_JWT_ALGORITHMS": "HS256"}, "asymmetric"),
        ({"NANNOS_MCP_JWT_ALGORITHMS": "none"}, "asymmetric"),
        ({"NANNOS_MCP_GRANTS_URL": "http://console.test/grants"}, "{sub}"),
        ({"NANNOS_MCP_JWT_LEEWAY_SECONDS": "soon"}, "integer"),
    ],
)
def test_config_refuses_unsafe_settings(env, message):
    base = {"NANNOS_MCP_JWT_ISSUER": ISSUER, "NANNOS_MCP_JWT_AUDIENCE": AUDIENCE}
    with pytest.raises(RuntimeError, match=message):
        auth.load_config({**base, **env})
