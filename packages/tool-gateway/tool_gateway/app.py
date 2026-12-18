"""The tool-gateway service: the app, its hosts and its lifespan.

* **The front door's host** (``FRONT_DOOR_RESOURCE_URL``'s): the MCP endpoints (``/mcp``,
  ``/mcp/code``, ``/mcp/sets/<slug>``) and their metadata (:mod:`tool_gateway.mcp_server`) and
  ``/health``; nothing else.
* **Every other host** (the in-cluster service name, a pod IP the load balancer's health
  check uses): ``/health``, the internal API (``GET /api/v1/tool-calls``, ``…/facets``) and the
  agents' endpoint (``/internal/mcp``, ``/internal/v1/servers``, Amendment 11,
  :mod:`tool_gateway.internal`); the front door's MCP paths are 404 there, so the front door is
  never served on another host and the internal API and the agents' endpoint never on the
  public one.
* **Lifespan**: the MCP transports, the tool-call log's engine and its retention task
  (``TOOL_CALL_RETENTION_DAYS``, checked every ``TOOL_CALL_RETENTION_INTERVAL_SECONDS``), the
  OAuth client and the pooled HTTP client.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass

import httpx
from ringier_a2a_sdk.oauth import OidcOAuth2Client
from ringier_a2a_sdk.tools import GatanaGateway, GatewayRegistry, NannosConnectionsProvider, build_gateways
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Host, Mount, Route, Router

from .api import facets_endpoint, tool_calls_endpoint
from .config import Config, load_config
from .gateways import ConsoleGateway, UpstreamCredentials
from .identity import Exchanger, FrontDoorTrade
from .internal import AgentIdentities, InternalMcp
from .mcp_server import FrontDoorMcp
from .service import FrontDoorService
from .tool_calls import ToolCallLog, make_engine
from .tool_sets import ToolSets

logger = logging.getLogger(__name__)


async def health(request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok"})


def gateways_from_config(config: Config) -> GatewayRegistry:
    """The deployment's gateways, as the agents build them (``TOOL_GATEWAYS``,
    ``MCP_GATEWAY_URL``, ``MCP_GATEWAY_CLIENT_ID``, ``LITELLM_MCP_URL`` / ``LLM_GATEWAY_URL``,
    ``LITELLM_SERVER_NAMES``), with LiteLLM keys from console-backend for its audience."""
    return build_gateways(
        names=os.getenv("TOOL_GATEWAYS") or None,
        gatana_url=os.getenv("MCP_GATEWAY_URL", ""),
        gatana_audience=os.getenv("MCP_GATEWAY_CLIENT_ID", "gatana"),
        console_backend_url=config.console_backend_url,
        console_audience=config.console_client_id,
    )


def warn_about_gateways(registry: GatewayRegistry, config: Config) -> None:
    """Say at startup what the gateway needs from the identity provider per gateway."""
    for gateway in registry:
        if isinstance(gateway, GatanaGateway):
            logger.warning(
                "Gateway gatana: client %s must be allowed to exchange users' tokens for audience %s; if the identity "
                "provider refuses, Gatana's tools are left out of every listing (logged once). Drop gatana from "
                "TOOL_GATEWAYS for this service to switch it off.",
                config.client_id,
                gateway.audience,
            )
    logger.info("Tool gateways: %s, plus console tools", ", ".join(g.name for g in registry) or "none")


@dataclass
class Components:
    """What the app is assembled from; tests build their own."""

    config: Config
    service: FrontDoorService
    trade: FrontDoorTrade
    log: ToolCallLog | None
    http: httpx.AsyncClient
    oauth: OidcOAuth2Client | None = None
    #: The user behind an agent's token (the internal endpoint); ``None``: not served.
    agents: AgentIdentities | None = None
    #: Tool sets read at console-backend (``<front door>/sets/<slug>``); ``None``: not served.
    tool_sets: ToolSets | None = None


def build_components(config: Config, registry: Callable[[], GatewayRegistry] | None = None) -> Components:
    oauth = OidcOAuth2Client(client_id=config.client_id, client_secret=config.client_secret, issuer=config.oidc_issuer)
    exchanger = Exchanger(oauth=oauth)
    http = httpx.AsyncClient()
    if registry is None:
        built = gateways_from_config(config)
        warn_about_gateways(built, config)

        def registry() -> GatewayRegistry:
            return built

    provider = NannosConnectionsProvider(
        console_backend_url=config.console_backend_url,
        console_audience=config.console_client_id,
        gateways=registry,
        http_client=http,
    )
    console = (
        ConsoleGateway(url=config.console_mcp_url, audience=config.console_client_id)
        if config.console_mcp_url
        else None
    )
    log = ToolCallLog(make_engine(config.postgres))
    service = FrontDoorService(
        config=config,
        registry=registry,
        console=console,
        upstream=UpstreamCredentials(provider),
        log=log,
        http_client=http,
    )
    trade = FrontDoorTrade(
        console_backend_url=config.console_backend_url,
        console_audience=config.console_client_id,
        oauth=oauth,
        exchanger=exchanger,
        http_client=http,
        sign_in_url=config.console_sign_in_url,
    )
    agents = AgentIdentities(
        console_backend_url=config.console_backend_url,
        console_audience=config.console_client_id,
        exchanger=exchanger,
        http_client=http,
        ttl_seconds=config.agent_identity_ttl_seconds,
    )
    tool_sets = (
        ToolSets(
            console_backend_url=config.console_backend_url,
            console_audience=config.console_client_id,
            http_client=http,
            ttl_seconds=config.tool_set_ttl_seconds,
        )
        if config.console_backend_url
        else None
    )
    return Components(
        config=config, service=service, trade=trade, log=log, http=http, oauth=oauth, agents=agents, tool_sets=tool_sets
    )


async def _retention(log: ToolCallLog, days: int, interval: float) -> None:
    while True:
        try:
            deleted = await log.purge(days)
            if deleted:
                logger.info("Tool-call log: %d row(s) older than %d days deleted", deleted, days)
        except Exception as e:  # noqa: BLE001 - try again next round
            logger.warning("Tool-call log: retention failed (%s)", type(e).__name__)
        await asyncio.sleep(interval)


def create_app(components: Components | None = None, *, retention: bool = True) -> Starlette:
    parts = components or build_components(load_config())
    config = parts.config
    door = FrontDoorMcp(config, parts.service, parts.trade, parts.tool_sets)
    agents = InternalMcp(config, parts.service, parts.agents) if parts.agents is not None else None
    internal = Router(
        routes=[
            Route("/health", health, methods=["GET"]),
            Route("/api/v1/tool-calls", tool_calls_endpoint(config, parts.log), methods=["GET"]),
            Route("/api/v1/tool-calls/facets", facets_endpoint(config, parts.log), methods=["GET"]),
            *(agents.routes if agents is not None else []),
        ],
        redirect_slashes=False,
    )
    public = Router(routes=[Route("/health", health, methods=["GET"]), *door.routes], redirect_slashes=False)
    routes: list = []
    if door.host:
        routes.append(Host(door.host, app=public))
    # Every other host: the in-cluster name, a pod IP (the load balancer's health check).
    routes.append(Mount("", app=internal))

    @contextlib.asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        task = None
        if retention and parts.log is not None and config.retention_days > 0:
            task = asyncio.create_task(_retention(parts.log, config.retention_days, config.retention_interval_seconds))
        try:
            async with door.lifespan(), agents.lifespan() if agents is not None else contextlib.nullcontext():
                yield
        finally:
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            if parts.log is not None:
                await parts.log.engine.dispose()
            if parts.oauth is not None:
                await parts.oauth.close()
            await parts.http.aclose()

    app = Starlette(routes=routes, lifespan=lifespan)
    app.state.front_door = door
    app.state.internal_mcp = agents
    app.state.components = parts
    return app
