"""The front door as the service runs it, with its neighbours mocked: console-backend's trade
and connections routes and its ``/mcp`` (respx), the identity provider (a fake OAuth client and
the signing key of ``conftest``), and gateways whose MCP servers respx answers."""

from __future__ import annotations

import contextlib
import json
import time
from typing import Any

import httpx
import jwt
import respx
from ringier_a2a_sdk.oauth import TokenExchangeError
from ringier_a2a_sdk.tools import (
    GatewayRegistry,
    GatewayServer,
    McpEndpoint,
    NannosConnectionsProvider,
    ToolGateway,
    ToolRef,
)

from tests.conftest import ISSUER, sign
from tool_gateway.app import Components, create_app
from tool_gateway.config import Config
from tool_gateway.gateways import ConsoleGateway, UpstreamCredentials, parse_envelope
from tool_gateway.identity import Exchanger, FrontDoorTrade
from tool_gateway.internal import AgentIdentities
from tool_gateway.service import FrontDoorService
from tool_gateway.tool_calls import ToolCallRecord
from tool_gateway.tool_sets import ToolSets

CONSOLE = "https://console.example.test"
CONSOLE_MCP = f"{CONSOLE}/mcp/"
TRADE_URL = f"{CONSOLE}/api/v1/tool-gateway/front-door/token"
ME_URL = f"{CONSOLE}/api/v1/auth/me"
INTERNAL_ORIGIN = "http://tool-gateway:8080"
MCP_ORIGIN = "https://mcp.example.test"
RESOURCE = f"{MCP_ORIGIN}/mcp"
METADATA = f"{MCP_ORIGIN}/.well-known/oauth-protected-resource/mcp"
TOOLS_URL = "https://tools.example.test/mcp"
HELD_URL = "https://held.example.test/mcp"
CHATGPT = "https://chatgpt.com/oauth/client.json"
MODERN = "2026-07-28"


def config(**overrides: Any) -> Config:
    values: dict[str, Any] = {
        "oidc_issuer": ISSUER,
        "resource_url": RESOURCE,
        "scopes": ("nannos-front-door",),
        "client_secret": "secret",
        "console_backend_url": CONSOLE,
        "console_frontend_url": CONSOLE,
    }
    values.update(overrides)
    return Config(**values)


def front_door_token(sub: str = "sub-a", azp: str = CHATGPT, aud: Any = RESOURCE, **extra: Any) -> str:
    return sign({"sub": sub, "azp": azp, "aud": aud, "sid": "s", **extra})


def agent_token(sub: str = "sub-a", azp: str = "orchestrator", aud: Any = "tool-gateway", **extra: Any) -> str:
    """A user's token exchanged for the gateway's audience by an agent."""
    return sign({"sub": sub, "azp": azp, "aud": aud, "typ": "Bearer", "sid": "s", **extra})


def _plain_jwt(claims: dict[str, Any]) -> str:
    """An opaque-to-us token whose claims can be read unverified (cache lifetimes, keys)."""
    return jwt.encode(claims, "not-checked-by-anyone-in-these-tests-0123456789", algorithm="HS256")


class FakeOAuth:
    """The identity provider as the ``tool-gateway`` client sees it."""

    def __init__(self, refused: set[str] | None = None) -> None:
        self.refused = refused or set()
        self.exchanges: list[tuple[str, str]] = []
        self.client_credentials: list[str] = []

    async def get_token(self, audience: str) -> str:
        self.client_credentials.append(audience)
        return "cc-token"

    async def exchange_token(self, subject_token: str, target_client_id: str, **_: Any) -> str:
        sub = jwt.decode(subject_token, options={"verify_signature": False})["sub"]
        self.exchanges.append((sub, target_client_id))
        if target_client_id in self.refused:
            raise TokenExchangeError(f"Token exchange failed for {target_client_id}")
        return _plain_jwt({"sub": sub, "aud": target_client_id, "exp": int(time.time()) + 300, "tag": target_client_id})

    async def close(self) -> None:
        pass


class Users:
    """console-backend's trade route: users by ``sub``."""

    def __init__(self) -> None:
        self.known: dict[str, tuple[str, str]] = {"sub-a": ("user-a", "active"), "sub-b": ("user-b", "active")}
        self.trades: list[str] = []
        self.lookups: list[str] = []

    def answer(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer cc-token"
        token = json.loads(request.content)["token"]
        sub = jwt.decode(token, options={"verify_signature": False})["sub"]
        self.trades.append(sub)
        if sub not in self.known:
            return httpx.Response(
                409,
                json={"code": "sign_in_required", "message": f"Sign in to the Nannos console once: {CONSOLE}/login"},
            )
        user_id, status = self.known[sub]
        if status != "active":
            return httpx.Response(403, json={"code": "user_inactive", "message": f"Your Nannos account is {status}."})
        minted = _plain_jwt({"sub": sub, "aud": "tool-gateway", "exp": int(time.time()) + 300})
        return httpx.Response(200, json={"access_token": minted, "expires_in": 300, "user_id": user_id})

    def me(self, request: httpx.Request) -> httpx.Response:
        """``GET /api/v1/auth/me`` with the user's ``agent-console`` token."""
        token = request.headers["authorization"].removeprefix("Bearer ")
        claims = jwt.decode(token, options={"verify_signature": False})
        assert claims["aud"] == "agent-console"
        self.lookups.append(claims["sub"])
        known = self.known.get(claims["sub"])
        if known is None or known[1] != "active":
            return httpx.Response(401, json={"detail": "Unknown or inactive user"})
        return httpx.Response(200, json={"id": known[0], "email": "someone@example.test"})


class IdentityGateway(ToolGateway):
    """A gateway with fixed servers that identifies the user by a token for ``audience`` and
    forwards a Nannos-held credential as the server's ``Authorization``."""

    name = "test"
    forwards_upstream_credentials = True

    def __init__(self, servers: list[dict], audience: str = "gatana") -> None:
        self._servers = {s["slug"]: McpEndpoint(url=s["url"]) for s in servers}
        self.audience = audience

    async def list_servers(self, token_for):
        await token_for(self.audience)
        return [GatewayServer(slug=slug, gateway=self.name) for slug in self._servers]

    def endpoint(self, server):
        return self._servers[server]

    async def auth_headers(self, server, token_for):
        return {"X-Gateway-User": await token_for(self.audience)}

    def tool_ref(self, server, listed_name):
        return ToolRef(server, listed_name)

    def listed_name(self, ref):
        return ref.tool

    def upstream_credential_headers(self, server, access_token):
        return {"Authorization": f"Bearer {access_token}"}


def registry() -> GatewayRegistry:
    gateway = IdentityGateway([{"slug": "crm", "url": TOOLS_URL}, {"slug": "held", "url": HELD_URL}])
    gateway.holder_overrides = {"held": "nannos"}
    return GatewayRegistry([gateway])


CRM_TOOLS = [
    {
        "name": "list_accounts",
        "description": "List accounts",
        "inputSchema": {"type": "object", "properties": {"q": {"type": "string"}}},
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "update_account",
        "description": "Update an account",
        "inputSchema": {"type": "object"},
        "annotations": {"readOnlyHint": True, "destructiveHint": False},
    },
    {"name": "delete_account", "description": "Delete an account", "inputSchema": {"type": "object"}},
    {"name": "getReport", "description": "A report", "inputSchema": {"type": "object"}},
]
HELD_TOOLS = [{"name": "search_issues", "description": "Search", "inputSchema": {"type": "object"}}]
CONSOLE_TOOLS = [
    {
        "name": "console_list_models",
        "description": "List the models",
        "inputSchema": {"type": "object"},
        "annotations": {"readOnlyHint": True, "destructiveHint": False},
    },
    {
        "name": "scheduler_delete_job",
        "description": "Delete a scheduled job",
        "inputSchema": {"type": "object", "properties": {"job_id": {"type": "string"}}},
        "annotations": {"readOnlyHint": False, "destructiveHint": True},
    },
    {"name": "console_grep_mcp_tools", "description": "Search tools", "inputSchema": {"type": "object"}},
    {"name": "console_list_mcp_servers", "description": "List servers", "inputSchema": {"type": "object"}},
]


def rpc_reply(result: dict) -> httpx.Response:
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})


def mock_tools(router: respx.MockRouter, calls: list[dict]) -> None:
    """The test gateway's servers and console-backend's ``/mcp``: listings, and calls answered ``done``."""

    def handler(server_tools: list[dict]):
        def answer(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            if body["method"] == "tools/list":
                return rpc_reply({"tools": server_tools})
            calls.append({"url": str(request.url), "headers": dict(request.headers), "params": body["params"]})
            return rpc_reply({"content": [{"type": "text", "text": "done"}], "structuredContent": {"ok": True}})

        return answer

    router.post(TOOLS_URL).mock(side_effect=handler(CRM_TOOLS))
    router.post(HELD_URL).mock(side_effect=handler(HELD_TOOLS))
    router.post(CONSOLE_MCP).mock(side_effect=handler(CONSOLE_TOOLS))


class Connections:
    """console-backend's connections route (Contract 3)."""

    def __init__(self, connected: bool = True) -> None:
        self.connected = connected
        self.asked: list[tuple[str, str | None, bool]] = []

    def answer(self, request: httpx.Request) -> httpx.Response:
        server = request.url.path.split("/")[-2]
        body = json.loads(request.content)
        self.asked.append((server, body.get("tool"), bool(body.get("force_refresh"))))
        if not self.connected:
            return httpx.Response(
                409,
                json={
                    "server": server,
                    "reason": "not_connected",
                    "connect_url": f"{CONSOLE}/api/v1/connections/{server}/authorize",
                    "holder": "nannos",
                    "message": f"Connect your {server} account in Nannos to use this tool.",
                },
            )
        token = "fresh-token" if body.get("force_refresh") else "upstream-token"
        return httpx.Response(200, json={"access_token": token, "token_type": "Bearer", "expires_in": 300})


class Sets:
    """console-backend's tool-set entries route (``/api/v1/tool-sets/<slug>/entries``): sets by
    slug, each with the users (by ``sub``) it is assigned to."""

    def __init__(self, sets: dict[str, tuple[list[str], set[str]]] | None = None) -> None:
        self.sets = sets or {}
        self.asked: list[tuple[str, str]] = []
        self.status = 200

    def answer(self, request: httpx.Request) -> httpx.Response:
        token = request.headers["authorization"].removeprefix("Bearer ")
        claims = jwt.decode(token, options={"verify_signature": False})
        assert claims["aud"] == "agent-console"
        slug = request.url.path.removesuffix("/entries").rsplit("/", 1)[-1]
        self.asked.append((claims["sub"], slug))
        if self.status == 404:
            return httpx.Response(404, json={"detail": "Not Found"})  # no such route (an older console)
        if self.status != 200:
            return httpx.Response(self.status, json={"detail": "no"})
        tools, subs = self.sets.get(slug, ([], set()))
        if claims["sub"] not in subs:
            return httpx.Response(404, json={"detail": "Tool set not found"})
        return httpx.Response(200, json={"slug": slug, "tools": tools})


def mock_console(
    router: respx.MockRouter, users: Users, connections: Connections | None = None, sets: Sets | None = None
) -> None:
    router.get(url__regex=rf"{CONSOLE}/api/v1/tool-sets/[^/]+/entries").mock(side_effect=(sets or Sets()).answer)
    router.post(TRADE_URL).mock(side_effect=users.answer)
    router.get(ME_URL).mock(side_effect=users.me)
    router.post(url__regex=rf"{CONSOLE}/api/v1/connections/[^/]+/access-token").mock(
        side_effect=(connections or Connections()).answer
    )


class RecordingLog:
    """The tool-call log, in memory."""

    def __init__(self) -> None:
        self.rows: list[ToolCallRecord] = []

    async def write(self, record: ToolCallRecord) -> None:
        self.rows.append(record)


class Harness:
    """The service's app (its Host routing, FastMCP's auth and transport) over ASGI."""

    def __init__(
        self,
        *,
        cfg: Config | None = None,
        oauth: FakeOAuth | None = None,
        registry_factory=registry,
        log: Any = None,
        console: bool = True,
    ) -> None:
        self.config = cfg or config()
        self.oauth = oauth or FakeOAuth()
        self.log = log if log is not None else RecordingLog()
        self.http = httpx.AsyncClient()
        self.registry_factory = registry_factory
        exchanger = Exchanger(oauth=self.oauth)  # type: ignore[arg-type]
        provider = NannosConnectionsProvider(
            console_backend_url=CONSOLE,
            console_audience="agent-console",
            gateways=registry_factory,
            http_client=self.http,
        )
        self.service = FrontDoorService(
            config=self.config,
            registry=lambda: self.registry_factory(),
            console=ConsoleGateway(url=CONSOLE_MCP, audience="agent-console") if console else None,
            upstream=UpstreamCredentials(provider),
            log=self.log,
            http_client=self.http,
        )
        self.trade = FrontDoorTrade(
            console_backend_url=CONSOLE,
            console_audience="agent-console",
            oauth=self.oauth,  # type: ignore[arg-type]
            exchanger=exchanger,
            http_client=self.http,
            sign_in_url=self.config.console_sign_in_url,
        )
        self.agents = AgentIdentities(
            console_backend_url=CONSOLE, console_audience="agent-console", exchanger=exchanger, http_client=self.http
        )
        self.tool_sets = ToolSets(
            console_backend_url=CONSOLE,
            console_audience="agent-console",
            http_client=self.http,
            ttl_seconds=self.config.tool_set_ttl_seconds,
        )
        self.app = create_app(
            Components(
                config=self.config,
                service=self.service,
                trade=self.trade,
                log=None,
                http=self.http,
                agents=self.agents,
                tool_sets=self.tool_sets,
            ),
            retention=False,
        )
        self.door = self.app.state.front_door

    @contextlib.asynccontextmanager
    async def client(self, base_url: str = MCP_ORIGIN):
        async with self.app.router.lifespan_context(self.app):
            transport = httpx.ASGITransport(app=self.app)
            async with httpx.AsyncClient(transport=transport, base_url=base_url) as http:
                yield http


async def rpc(
    http: httpx.AsyncClient,
    method: str,
    params: dict | None = None,
    token: str | None = None,
    *,
    headers: dict[str, str] | None = None,
    protocol: str | None = None,
    path: str = "/mcp",
):
    sent = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json", **(headers or {})}
    if token is not None:
        sent["Authorization"] = f"Bearer {token}"
    params = dict(params or {})
    if protocol is not None:
        params["_meta"] = {
            **params.get("_meta", {}),
            "io.modelcontextprotocol/protocolVersion": protocol,
            "io.modelcontextprotocol/clientCapabilities": {},
        }
        sent.update({"MCP-Protocol-Version": protocol, "Mcp-Method": method})
        if method == "tools/call":
            sent["Mcp-Name"] = params["name"]
    response = await http.post(path, headers=sent, json={"jsonrpc": "2.0", "id": 7, "method": method, "params": params})
    if response.status_code != 200:
        return response, None
    return response, parse_envelope(response, expect_id=7)
