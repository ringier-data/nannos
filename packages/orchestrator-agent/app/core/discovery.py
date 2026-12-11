"""Agent discovery services for dynamic sub-agent and tool discovery.

This module handles the discovery of available sub-agents and tools,
including caching and error handling.
"""

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any, List, Optional

import httpx
from a2a.types import AgentCard
from agent_common.a2a.config import A2AClientConfig
from agent_common.a2a.factory import make_a2a_async_runnable
from agent_common.core.connect_placeholder import GATEWAY_METADATA_KEY, connect_placeholder_tool
from agent_common.core.catalogue_ingest import (
    STATELESS_TIMEOUT_S,
    console_mcp_url,
    fetch_catalogue,
    fetch_with_retry,
)
from agent_common.core.token_provider import UserTokenProvider, bearer_auth
from agent_common.core.tool_catalogue import ServerCatalogue, build_lazy_tools
from agent_common.core.tool_gateways import (
    default_upstream_headers,
    gateway_call,
    gateway_connection,
    listing_upstream_headers,
    select_by_entries,
)
from deepagents import CompiledSubAgent
from google.protobuf.json_format import ParseDict
from langchain_core.tools import BaseTool
from ringier_a2a_sdk.auth.need_credentials import NeedCredentials
from ringier_a2a_sdk.cost_tracking.attribution import context_header
from ringier_a2a_sdk.oauth import OidcOAuth2Client
from ringier_a2a_sdk.tools import (
    CONSOLE_SERVER,
    GatewayConfigError,
    GatewayRegistry,
    GatewayServer,
    ToolGateway,
    UpstreamHeaders,
    agent_gateways_from_env,
    build_gateways,
)
from ringier_a2a_sdk.utils.mcp_errors import (
    format_mcp_error,
    get_mcp_http_status_error,
    log_mcp_gateway_error,
)
from ringier_a2a_sdk.utils.mcp_client import StreamableHttpConnection, mcp_client

from ..models.config import AgentSettings

logger = logging.getLogger(__name__)


@dataclass
class DiscoveryReport:
    """Whether a discovery saw every source it should have.

    A source that could not be listed (the gateway timed out, a server failed) leaves
    a PARTIAL toolset. Cached like a full one, it stood for the user's catalogue for
    the whole cache TTL: "Gmail isn't available" for five minutes after one timeout.
    """

    complete: bool = True
    reasons: list[str] = field(default_factory=list)

    def mark_incomplete(self, reason: str) -> None:
        self.complete = False
        self.reasons.append(reason)


class AgentDiscoveryService:
    """Service for discovering available sub-agents and tools.

    Handles fetching agent cards, registering streaming runnables,
    and caching discovery results.
    """

    def __init__(
        self,
        config: AgentSettings,
        oauth2_client: OidcOAuth2Client | None = None,
    ):
        """Initialize the discovery service.

        Args:
            config: AgentSettings instance containing configuration
            oauth2_client: OAuth2 client for agent-to-agent auth (None in local dev mode)
        """
        self.config = config
        self.oauth2_client = oauth2_client

    async def register_agents(
        self,
        agent_metadata: dict[str, dict[str, Any]],
        token: str,
        report: "DiscoveryReport | None" = None,
    ) -> List[CompiledSubAgent]:
        """Discover available sub-agents by fetching their agent cards.

        Args:
            agent_metadata: Metadata map from agent_url -> {sub_agent_id, name, description}
            token: User's access token for authentication and token exchange
            report: Marked incomplete when an agent's card could not be fetched, so the
                shortened list is not cached as the user's full set of sub-agents

        Returns:
            List of discovered sub-agents
        """

        logger.debug("Starting agent discovery...")

        sub_agents = []
        for base_url in agent_metadata.keys():
            try:
                # Get metadata for this agent URL
                metadata = agent_metadata.get(base_url, {})
                sub_agent_id = metadata.get("sub_agent_id")

                agent = await self._discover_single_agent(
                    base_url,
                    token,
                    sub_agent_id=sub_agent_id,  # Pass sub_agent_id to discovery
                )
                if agent:
                    sub_agents.append(agent)
            except Exception as e:
                logger.warning(f"Failed to discover agent at {base_url}: {type(e).__name__}: {e}")
                self._log_discovery_error(e, base_url)
                if report is not None:
                    report.mark_incomplete(f"sub-agent card unavailable ({type(e).__name__})")

        logger.debug(f"Agent discovery complete. Found {len(sub_agents)} agents")

        return sub_agents

    async def _discover_single_agent(
        self,
        base_url: str,
        user_token: Optional[str] = None,
        sub_agent_id: Optional[int] = None,
    ) -> Optional[CompiledSubAgent]:
        """Discover a single agent from the given URL.

        Args:
            base_url: Base URL of the agent
            user_token: User's access token for authentication

        Returns:
            CompiledSubAgent if discovery succeeds, None otherwise
        """
        logger.debug(f"Fetching agent card from: {base_url}")

        agent_card_url = f"{base_url.rstrip('/')}/.well-known/agent-card.json"
        logger.debug(f"Agent card URL: {agent_card_url}")

        async with httpx.AsyncClient(verify=False, timeout=5.0) as client:
            response = await client.get(agent_card_url)
            response.raise_for_status()
            agent_card_data = response.json()
            logger.debug(f"Agent card data: {agent_card_data}")

            # Create AgentCard from the fetched ProtoJSON (A2A v1.0+ uses protobuf types)
            agent_card = ParseDict(agent_card_data, AgentCard(), ignore_unknown_fields=True)
            card_url = agent_card.supported_interfaces[0].url if agent_card.supported_interfaces else ""
            logger.debug(f"Agent card parsed: name={agent_card.name}, url={card_url}")

        # Create the A2A runnable with the proper agent card and authentication
        # Pass sub_agent_id via config for cost tracking attribution
        config = A2AClientConfig(sub_agent_id=sub_agent_id)
        base_runnable = make_a2a_async_runnable(
            agent_card,
            self.oauth2_client,
            user_token=user_token,
            config=config,
        )
        logger.debug(f"A2A runnable created successfully for {card_url} with sub_agent_id={sub_agent_id}")

        # Create the sub-agent (middleware will be applied by create_deep_agent)
        # Registry key = tracking key: the same label must reach the `task` tool
        # enum, the a2a_tracking writers, and _extract_tracking_ids' reader.
        agent_name = base_runnable.tracking_key

        agent = CompiledSubAgent(
            name=agent_name,
            description=base_runnable.description,
            runnable=base_runnable,
        )
        # Attach console-backend integer ID for feedback attribution
        if sub_agent_id is not None:
            agent["sub_agent_id"] = sub_agent_id  # type: ignore[typeddict-unknown-key]
        logger.debug(f"Sub-agent created: name={agent['name']}, description={agent['description']}")

        return agent

    def _log_discovery_error(self, error: Exception, base_url: str) -> None:
        """Log appropriate warning message based on error type.

        Args:
            error: The exception that occurred
            base_url: URL where the error occurred
        """
        if isinstance(error, httpx.ConnectError):
            logger.warning(f"Agent at {base_url} is not reachable (connection refused). The agent may be offline.")
        elif isinstance(error, httpx.TimeoutException):
            logger.warning(f"Agent at {base_url} timed out. The agent may be slow or offline.")
        elif isinstance(error, httpx.HTTPStatusError):
            logger.warning(f"Agent at {base_url} returned HTTP error: {error.response.status_code}")
        elif isinstance(error, httpx.ReadError):
            logger.warning(
                f"Agent at {base_url} connection was interrupted (ReadError). The agent may have crashed or be offline."
            )
        else:
            # Only show full traceback for unexpected errors
            import traceback

            logger.debug(f"Traceback: {traceback.format_exc()}")


def _setting(config: Any, name: str, default: str = "") -> str:
    value = getattr(config, name, default)
    return value if isinstance(value, str) else default


def gateways_from_settings(config: Any) -> GatewayRegistry:
    """The deployment's tool gateways from ``AgentSettings`` (TOOL_GATEWAYS, MCP_GATEWAY_URL,
    MCP_GATEWAY_CLIENT_ID), or the tool-gateway service alone when ``AGENT_TOOLS_VIA_TOOL_GATEWAY``
    is on (ADR-0018 Amendment 11)."""
    if (via_service := agent_gateways_from_env()) is not None:
        return via_service
    return build_gateways(
        names=_setting(config, "TOOL_GATEWAYS") or None,
        gatana_url=_setting(config, "MCP_GATEWAY_URL"),
        gatana_audience=_setting(config, "MCP_GATEWAY_CLIENT_ID", "gatana") or "gatana",
    )


class ToolDiscoveryService:
    """Service for discovering available MCP tools.

    Tools come from the deployment's tool gateways (ADR-0018: Gatana, LiteLLM, or both —
    ``ringier_a2a_sdk.tools``), merged, plus console-backend's own MCP mount. Each gateway
    server is listed on its own connection, so every tool knows its server and carries its
    stored ``(server, tool)`` identity as ``metadata["tool_ref"]``.
    """

    def __init__(
        self,
        config: AgentSettings,
        oauth2_client: OidcOAuth2Client | None = None,
        *,
        gateways: GatewayRegistry | None = None,
        upstream_headers: UpstreamHeaders | None = None,
    ):
        """Initialize the tool discovery service.

        Args:
            config: AgentSettings instance containing configuration
            oauth2_client: OAuth2 client for the per-user token exchange (None in local dev mode)
            gateways: The deployment's tool gateways (default: built from ``config``)
            upstream_headers: Contract-4 hook adding a user's upstream credential headers per
                call (default: the process-wide provider, ``set_default_upstream_headers``;
                none installed means none — the gateway holds the user's upstream accounts)
        """
        self.config = config
        self.oauth2_client = oauth2_client
        self.gateways = gateways if gateways is not None else gateways_from_settings(config)
        # Resolved per discovery (not here) so a provider installed at startup after this
        # service was built still applies.
        self._upstream_headers: UpstreamHeaders | None = upstream_headers

    @property
    def upstream_headers(self) -> UpstreamHeaders:
        return self._upstream_headers or default_upstream_headers()

    async def fetch_available_servers(
        self, token_for: Any, report: "DiscoveryReport | None" = None
    ) -> List[tuple[ToolGateway, GatewayServer]]:
        """The servers this user may see, across every gateway, merged.

        A gateway that cannot be listed is logged and marks ``report`` incomplete; the
        others still count (a missing gateway must not take console tools down with it).
        A slug two gateways serve is listed once, on the copy the takeover rule picks
        (``GatewayRegistry.resolve``: the Nannos-administered gateway's for a user granted
        it there); the tools built from it are called through that gateway.

        Args:
            token_for: Mints a token for an OAuth audience as this user (the provider's ``get``)
            report: Marked incomplete when a gateway could not be listed
        """
        listing = await self.gateways.list_servers(token_for)
        for name, error in listing.failures.items():
            # A traceback (exc_info) and the gateway response body are both only logged
            # once between them: the body line already restates the status/URL that
            # exc_info's own str(e) would repeat, so pick whichever adds information.
            if get_mcp_http_status_error(error) is not None:
                log_mcp_gateway_error(logger, error, context=f"Failed to fetch MCP servers from {name} ")
            else:
                logger.error(f"Failed to fetch MCP servers from {name}: {error}", exc_info=error)
            if report is not None:
                report.mark_incomplete(f"gateway servers could not be listed ({type(error).__name__})")
        servers = list(listing.servers.values())
        logger.debug(f"Discovered {len(servers)} MCP servers across {len(self.gateways.gateways)} gateway(s)")
        return servers

    async def _ingest_server(
        self,
        server_name: str,
        connection: StreamableHttpConnection,
        *,
        http_client: httpx.AsyncClient | None,
    ) -> ServerCatalogue:
        """Fetch one server's catalogue (``agent_common.core.catalogue_ingest.fetch_catalogue``).

        The catalogue is this user's view (the gateway lists per bearer, profiles filter per
        user) and is owned by this user's discovery-cache entry — never shared with another
        user's.
        """
        return await fetch_catalogue(
            server_slug=server_name,
            url=connection["url"],
            headers=connection.get("headers"),
            http_client=http_client,
            session_factory=lambda: mcp_client(connection),
            stateless=self.config.MCP_CATALOGUE_STATELESS_LIST,
        )

    async def _get_catalogue_with_retry(
        self,
        server_name: str,
        connection: StreamableHttpConnection,
        *,
        http_client: httpx.AsyncClient | None = None,
        max_retries: int = 3,
        initial_delay: float = 1.0,
    ) -> ServerCatalogue:
        """Fetch a server's catalogue under the shared retry + concurrency policy.

        The policy — which failures count as transient, the exponential backoff, and the
        process-wide cap on fetches held open at once — is
        ``agent_common.core.catalogue_ingest.fetch_with_retry``, shared with agent-runner
        so the two services cannot drift apart on it. The cap stays process-wide there for
        the reason it was introduced here: a per-call limit still allows ``limit x N``, and
        an unbounded fan-out reached ~31 concurrent fetches and OOMKilled the pod
        (2026-08-15).

        What is deliberately NOT shared is what a failure means. This caller gathers with
        ``return_exceptions=True`` and tolerates a partial catalogue, because a user's turn
        is better served by most of their tools than by an error; a scheduled run does the
        opposite (ADR-0009).

        Args:
            server_name: Name of the server to get tools from
            connection: The server's MCP connection (URL + auth headers)
            http_client: Shared httpx client for the stateless fast path (None = SDK only)
            max_retries: Maximum number of retry attempts (default: 3)
            initial_delay: Initial delay between retries in seconds (default: 1.0)

        Returns:
            The server's catalogue (bytes + cards)

        Raises:
            Exception: If all retries are exhausted or a non-retryable error occurs
        """
        return await fetch_with_retry(
            lambda: self._ingest_server(server_name, connection, http_client=http_client),
            server_slug=server_name,
            concurrency=self.config.MCP_DISCOVERY_CONCURRENCY,
            max_attempts=max_retries,
            initial_delay=initial_delay,
        )

    def make_token_provider(self, token: str) -> UserTokenProvider:
        """A per-user provider of exchanged MCP bearer tokens (see agent_common.core.token_provider).

        ``MCP_TOKEN_LEEWAY_SECONDS`` sets how much validity a memoised token must keep to be
        reused. Setting it above the exchanged tokens' lifetime forces a fresh exchange on
        *every* call — a QA lever to watch the call-time path work without waiting for expiry.
        """
        return UserTokenProvider(
            token, self.oauth2_client.exchange_token, leeway_seconds=self.config.MCP_TOKEN_LEEWAY_SECONDS
        )

    async def discover_tools(
        self,
        token: str,
        white_list: Optional[List[str]] = None,
        include_server_slugs: Optional[List[str]] = None,
        token_provider: UserTokenProvider | None = None,
        report: "DiscoveryReport | None" = None,
    ) -> List[BaseTool]:
        """Discover available MCP tools with optional server filtering.

        Tokens: the user's token is exchanged per audience through a per-user
        :class:`UserTokenProvider`. The exchanged token is used to *list* tools now; the
        tools themselves are built on token-free connections: a gateway that identifies the
        user by a bearer (Gatana) and console-backend mint one on every request through the
        connection's auth slot, and every gateway call adds the rest of the user's identity
        and upstream credential per call (``agent_common.core.tool_gateways.gateway_call``).
        So a tool's credential is never older than the provider's leeway — however long the
        tool object lives (discovery cache, sub-agent hand-over).

        Args:
            token: User's access token from the orchestrator
            white_list: Optional stored whitelist entries (``"<server>/<tool>"`` keys or
                console tool names) to filter to (post-discovery filtering)
            include_server_slugs: Optional list of server slugs to include tools from
            token_provider: The user's provider (created here when not given; the executor
                passes the one it keeps across turns)
            report: Marked incomplete when a source could not be listed, so the caller
                does not cache a partial toolset as if it were the user's whole catalogue

        Returns:
            List of discovered tools with server_name (and, for gateway tools, tool_ref) in metadata

        Raises:
            GatewayConfigError: The deployment's gateway list cannot be built.
        """
        logger.debug("Discovering tools for orchestrator deep agent")
        try:
            provider = token_provider or self.make_token_provider(token)
            upstream_headers = self.upstream_headers
            # One McpAuth per audience for this user, shared by every connection: a run keeps
            # one client per (server, auth), so per-server auths would still be one client each.
            auths: dict[str, Any] = {}

            def bearer_auth_for(audience: str) -> Any:
                return auths.setdefault(audience, bearer_auth(provider, audience))

            # `connections` carry the credential for *listing* (this request);
            # `call_connections` are what the built tools keep — token-free (see above) but
            # with the endpoint's static headers.
            connections: dict[str, Any] = {}
            call_connections: dict[str, Any] = {}
            gateway_of: dict[str, ToolGateway] = {}
            # Servers the user may use but must connect first: a stand-in each, no listing.
            to_connect: dict[str, NeedCredentials] = {}

            # --- Gateway servers. A gateway that cannot be listed degrades to the others
            # and console (the report keeps the partial result out of the long-lived cache).
            servers = await self.fetch_available_servers(provider.get, report)
            if include_server_slugs:
                servers = [(g, s) for g, s in servers if s.slug in include_server_slugs]
                logger.debug(f"Filtered to {len(servers)} servers: {[s.slug for _, s in servers]}")
            for gateway, server in servers:
                endpoint = gateway.endpoint(server.slug)
                listing = {**endpoint.headers, **(await gateway.auth_headers(server.slug, provider.get))}
                # The user's upstream credential too, where the gateway needs it to list.
                listing.update(
                    await listing_upstream_headers(
                        [server.slug], upstream_headers, provider, taken=listing, needs=to_connect
                    )
                )
                if server.slug in to_connect:
                    # Not listed: it would refuse (or show tools that cannot run). The user
                    # gets ``connect_<server>`` instead, which raises the connect card.
                    continue
                # One connection per MCP server, so every tool knows which server it is from.
                connections[server.slug] = StreamableHttpConnection(url=endpoint.url, headers=listing)
                call_connections[server.slug] = gateway_connection(
                    gateway,
                    server.slug,
                    bearer_auth_for=bearer_auth_for,
                    upstream_headers=upstream_headers,
                    user_ctx=provider,
                )
                gateway_of[server.slug] = gateway

            # Add agent-console backend as an additional MCP server
            # Exchange token for agent-console audience (separate from the gateways)
            if self.config.CONSOLE_BACKEND_URL:
                console_url = console_mcp_url(self.config.CONSOLE_BACKEND_URL)
                console_token = await provider.get(self.config.CONSOLE_BACKEND_CLIENT_ID)
                connections[CONSOLE_SERVER] = StreamableHttpConnection(
                    url=console_url,
                    headers={"Authorization": f"Bearer {console_token}"},
                )
                # ``call_headers``: the cost attribution (conversation, sub-agent) of the calling task,
                # read per call because these tools outlive the conversation that discovered them.
                call_connections[CONSOLE_SERVER] = StreamableHttpConnection(
                    url=console_url,
                    auth=bearer_auth_for(self.config.CONSOLE_BACKEND_CLIENT_ID),
                    call_headers=context_header,
                )
                logger.debug(f"Added agent-console MCP connection: {console_url}")

            # One stand-in per server to connect first. A whitelist keeps those of the servers
            # it names (a key is "<server>/<tool>"): the stand-in is never a whitelist entry.
            wanted_servers = {entry.partition("/")[0] for entry in white_list or [] if "/" in entry}
            stand_ins = [
                connect_placeholder_tool(slug, need, recheck=lambda slug=slug: upstream_headers(slug, provider))
                for slug, need in to_connect.items()
                if not white_list or slug in wanted_servers
            ]
            if to_connect:
                logger.info("Servers to connect first (stand-ins): %s", sorted(to_connect))

            if not connections:
                if stand_ins:
                    return stand_ins
                logger.warning("No MCP server connections available, returning empty tool list")
                return []

            logger.debug(f"Created {len(connections)} MCP server connections: {list(connections.keys())}")

            # Gather tools from all servers with retry logic.
            # Use asyncio.gather with return_exceptions=True to handle partial failures gracefully.
            #
            # Each fetch takes a slot from a process-wide semaphore (see
            # _get_catalogue_with_retry), so the number of MCP sessions and response
            # bodies held open AT ONCE no longer scales with the size of the
            # gateway catalogue. On prod an unbounded fan-out reached ~31
            # concurrent fetches and OOMKilled the pod (2026-08-15).
            #
            # Note this bounds only what is IN FLIGHT. The tools that have already
            # been fetched are retained for the whole call, so total retained
            # memory still scales with the catalogue; it is the concurrent peak
            # that is capped. Results stay positionally aligned with `connections`
            # below, so the zip() that follows is unaffected.
            logger.debug(
                f"Discovering tools from {len(connections)} MCP servers "
                f"(max {self.config.MCP_DISCOVERY_CONCURRENCY} concurrent, process-wide)"
            )
            # follow_redirects: a mount such as console-backend's ``/mcp`` answers ``307 → /mcp/``;
            # the SDK transport follows it, so the stateless path must too or it falls back for
            # the wrong reason.
            async with httpx.AsyncClient(timeout=STATELESS_TIMEOUT_S, follow_redirects=True) as http_client:
                results = await asyncio.gather(
                    *[
                        self._get_catalogue_with_retry(slug, connection, http_client=http_client)
                        for slug, connection in connections.items()
                    ],
                    return_exceptions=True,
                )

            # Process results - filter out exceptions and log failures. Each catalogue
            # is wrapped into per-user LazyMcpTools bound to this user's connection
            # (token-free: identity is added per request and per call, see above); the
            # catalogue bytes themselves are shared across users via the store.
            tools: list[BaseTool] = []
            failed_servers = []
            source_by_server: dict[str, str] = {}
            for slug, result in zip(connections.keys(), results):
                if isinstance(result, BaseException):
                    error_msg = format_mcp_error(result) if isinstance(result, Exception) else str(result)
                    logger.error(f"Failed to discover tools from server '{slug}': {error_msg}")
                    failed_servers.append(slug)
                elif isinstance(result, ServerCatalogue):
                    source_by_server[slug] = result.source
                    gateway = gateway_of.get(slug)
                    if gateway is None:  # console-backend's own tools: no ToolRef, names are keys
                        tools.extend(build_lazy_tools(result, connection=call_connections[slug]))
                        continue
                    tools.extend(
                        build_lazy_tools(
                            result,
                            connection=call_connections[slug],
                            # Which gateway listed it: a connect stand-in counts only from the
                            # tool-gateway service (agent_common.core.connect_placeholder).
                            extra_metadata={GATEWAY_METADATA_KEY: gateway.name},
                            ref_for=lambda entry, g=gateway, s=slug: g.tool_ref(s, entry.call_name),
                            gateway_call=gateway_call(
                                gateway,
                                slug,
                                provider.get,
                                upstream_headers=upstream_headers,
                                user_ctx=provider,
                            ),
                        )
                    )

            # Which ingest path each server took must be visible: a silent fall-back to
            # the slow path would look like the optimisation simply not working.
            fast = sorted(s for s, src in source_by_server.items() if src == "stateless")
            slow = sorted(s for s, src in source_by_server.items() if src == "mcp")
            logger.info(
                "Tool catalogue ingest: %d server(s) via stateless tools/list %s, %d via SDK session %s",
                len(fast),
                fast,
                len(slow),
                slow,
            )

            if failed_servers and report is not None:
                report.mark_incomplete(f"{len(failed_servers)} server(s) failed to list tools")
            if failed_servers:
                logger.warning(
                    f"Tool discovery completed with failures from {len(failed_servers)} server(s): {failed_servers}"
                )

            logger.debug(
                f"Discovered {len(tools)} MCP tools from {len(connections) - len(failed_servers)}/{len(connections)} servers"
            )

            # Apply whitelist filtering if provided (stored keys, see agent_common.core.tool_gateways)
            if white_list:
                selected, _unmatched = select_by_entries(white_list, tools)
                tools = list(selected.values())
                logger.debug(f"Filtered tools based on white list: {len(tools)} tools remain")

            return tools + stand_ins

        except GatewayConfigError:
            # A misconfigured deployment (a gateway list that cannot be built) is not a
            # transient outage to degrade around: say so loudly.
            logger.error("Tool gateway configuration error", exc_info=True)
            raise
        except Exception as e:
            logger.error(f"Failed to discover tools with token exchange: {e}", exc_info=True)
            if report is not None:
                report.mark_incomplete(f"discovery failed ({type(e).__name__})")
            return []
