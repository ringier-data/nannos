"""MCP tool discovery for scheduled runs: shared catalogue + call-time bearer tokens.

Before this module the runner exchanged the user's token once per audience, baked the
results into ``StreamableHttpConnection.headers`` and ran ``MultiServerMCPClient.get_tools()``
over the whole gateway — a full SDK parse of ~500 tools into pydantic objects on every run,
with credentials frozen into every tool at discovery time.

Now a run has the same shape as an orchestrator sub-agent (see ``agent_common``):

* **Catalogue** — each server the whitelist needs is listed with a stateless JSON-RPC
  ``tools/list`` (:func:`fetch_catalogue_stateless`, no handshake, no pydantic) and the SDK
  session (:func:`fetch_catalogue_mcp`) only as fallback. Either way the result is flattened
  to bytes; no ``mcp.types.Tool`` survives discovery.
* **Tools** — :class:`LazyMcpTool` per whitelisted name, so only the tools the run binds
  pay for schema decoding.
* **Credentials** — a per-run :class:`UserTokenProvider`; tool connections carry no
  ``Authorization`` header, :func:`bearer_auth` mints one per request (memoised until
  ``MCP_TOKEN_LEEWAY_SECONDS`` before ``exp``), so a token expiring mid-run is re-minted.
  For gateway tools each call adds the rest of the gateway's identification of the user
  and the Contract-4 upstream headers (ADR-0018, ``agent_common.core.tool_gateways``).
* **Identity** — every gateway tool carries its ``(server, tool)`` key as
  ``metadata["tool_ref"]``: listing the full catalogue also lists the gateway's servers to
  split the aggregate endpoint's ``<slug>_<tool>`` names.

"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Iterable
from datetime import timedelta
from typing import Any

import httpx
from agent_common.agents.dynamic_agent import is_console_backend_tool
from agent_common.core.catalogue_ingest import fetch_catalogue, fetch_with_retry
from agent_common.core.token_provider import UserTokenProvider, bearer_auth
from agent_common.core.tool_catalogue import ServerCatalogue, make_lazy_tool
from agent_common.core.tool_gateways import (
    default_upstream_headers,
    gateway_call,
    gateway_connection,
    listing_upstream_headers,
    select_by_entries,
)
from langchain_core.tools import BaseTool
from ringier_a2a_sdk.tools import ToolGateway, ToolRef, UpstreamHeaders, is_tool_key
from ringier_a2a_sdk.utils.mcp_client import McpAuth, StreamableHttpConnection, mcp_client

logger = logging.getLogger(__name__)

#: How many times a ``tools/list`` is attempted before the run gives up on a server.
#: Three matches the orchestrator. Past that a gateway is not blipping, it is down, and
#: a scheduled run waiting longer only delays the report.
_LIST_MAX_ATTEMPTS = 3

#: First backoff, doubled per attempt (1s, 2s). Short on purpose: this sits on the run's
#: critical path, and the errors it covers — a rolling gateway deploy, a pod restart —
#: resolve in seconds or not at all.
_RETRY_BASE_DELAY_SECONDS = 1.0

#: How many ``tools/list`` fetches this PROCESS may hold open at once, across all runs.
#:
#: A single run only ever lists two servers, so this is not about one run's fan-out. It is
#: about the process: the scheduler claims up to ``claim_limit`` jobs per tick and
#: dispatches them concurrently, so the runs overlap, and agent-runner is the service that
#: gets OOMKilled. Listing the two servers concurrently doubled what one run holds open at
#: the peak (1 → 2), which is a good trade for latency only if the total stays bounded.
#:
#: Same env var and default as the orchestrator — the cap itself now lives in
#: ``agent_common.core.catalogue_ingest`` and is shared with it.
_DISCOVERY_CONCURRENCY = max(1, int(os.getenv("MCP_DISCOVERY_CONCURRENCY", "5")))


GATEWAY_SERVER = "gateway"
CONSOLE_SERVER = "console"

# Console-backend tools (``console_*``, ``scheduler_*``) go to the console MCP; the rest to the gateway.
is_console_tool = is_console_backend_tool

# A ``tools/list`` is a per-user view (a Gatana profile can hide tools of a server from one
# user and not another), so every run lists with its own token; nothing is shared between runs
# except the per-URL "does this endpoint serve stateless requests" memo in catalogue_ingest.


class McpToolResolver:
    """Resolve a scheduled run's tool whitelist to token-free :class:`LazyMcpTool` instances.

    One instance per run: it owns that run's :class:`UserTokenProvider` and the two
    possible connections (the gateway's aggregate endpoint, console).
    """

    def __init__(
        self,
        *,
        token_provider: UserTokenProvider,
        gateway: ToolGateway | None,
        console_mcp_url: str,
        console_client_id: str,
        timeout: timedelta,
        stateless_list: bool = True,
        upstream_headers: UpstreamHeaders | None = None,
    ) -> None:
        """
        Args:
            gateway: The deployment's gateway with an aggregate endpoint (Gatana), or None
                when the deployment has none — the run then sees console tools only.
            upstream_headers: Contract-4 hook (default: the process-wide provider).
        """
        self.token_provider = token_provider
        self.gateway = gateway
        self.console_client_id = console_client_id
        self.stateless_list = stateless_list
        self._console_url = console_mcp_url
        self._timeout = timeout
        self._upstream_headers = upstream_headers
        # Discovery statistics for the last resolve(); logged and surfaced for measurements.
        self.stats: dict[str, Any] = {}
        # The gateway servers the current listing covers (for their upstream credentials).
        self._listing_slugs: list[str] = []
        # One auth slot per audience for the run: a run keeps one MCP client per (server, auth).
        self._auths: dict[str, McpAuth] = {}

    # -- identity / connections ----------------------------------------------------------
    def _url(self, server_name: str) -> str:
        if server_name == CONSOLE_SERVER:
            return self._console_url
        assert self.gateway is not None
        return self.gateway.endpoint(None).url

    async def _identity(self, server_name: str) -> dict[str, str]:
        """Headers identifying the user on ``server_name``'s endpoint (mints via the provider)."""
        if server_name == CONSOLE_SERVER:
            return {"Authorization": f"Bearer {await self.token_provider.get(self.console_client_id)}"}
        assert self.gateway is not None
        return {
            **self.gateway.endpoint(None).headers,
            **(await self.gateway.auth_headers(None, self.token_provider.get)),
        }

    def _bearer_auth(self, audience: str) -> McpAuth:
        return self._auths.setdefault(audience, bearer_auth(self.token_provider, audience))

    def _connection(self, server_name: str, *, headers: dict[str, str] | None = None) -> StreamableHttpConnection:
        """A connection for ``server_name``: token-free with an auth slot, or ``headers`` (listing only)."""
        if headers is not None:
            connection = StreamableHttpConnection(url=self._url(server_name), headers=headers)
        elif server_name == CONSOLE_SERVER:
            connection = StreamableHttpConnection(
                url=self._url(server_name), auth=self._bearer_auth(self.console_client_id)
            )
        else:
            assert self.gateway is not None
            # The aggregate endpoint: the identity bearer (Gatana) in the auth slot; a
            # Nannos-held upstream credential is per server, so it is added per call.
            connection = StreamableHttpConnection(
                gateway_connection(self.gateway, None, bearer_auth_for=self._bearer_auth)
            )
        connection["timeout"] = self._timeout
        connection["sse_read_timeout"] = self._timeout
        return connection

    def _gateway_call(self, server_name: str, ref: ToolRef | None) -> Any:
        """What each call of a gateway tool adds around ``tools/call``; console tools: nothing."""
        if server_name == CONSOLE_SERVER:
            return None
        assert self.gateway is not None
        return gateway_call(
            self.gateway,
            ref.server if ref is not None else None,
            self.token_provider.get,
            upstream_headers=self._upstream_headers or default_upstream_headers(),
            user_ctx=self.token_provider,
        )

    # -- listing -------------------------------------------------------------------------
    async def _list_server_with_retry(
        self, server_name: str, http_client: httpx.AsyncClient
    ) -> ServerCatalogue:
        """``_list_server`` under the shared retry + concurrency policy.

        The policy itself (which failures are transient, how long to back off, and the
        process-wide cap on fetches held open at once) is
        ``agent_common.core.catalogue_ingest.fetch_with_retry``, shared with the
        orchestrator so the two cannot drift.

        What is NOT shared is what a failure means: the orchestrator tolerates a partial
        catalogue, and a scheduled run does not (fail-don't-degrade, ADR-0009), so the
        gather at the call site below has no ``return_exceptions``.

        Note the retried unit is the *whole* listing of one server, not the stateless POST
        alone: ``fetch_catalogue`` already answers a failed stateless attempt by falling
        back to the SDK session and only raises once both have failed. So a gateway 503
        reaches the policy as the SDK path's error, and one attempt is one full
        stateless-then-SDK cycle. The exception is a 401/403 on the stateless POST: it is
        raised at once as ``httpx.HTTPStatusError``, with no SDK attempt and no retry.
        """
        return await fetch_with_retry(
            lambda: self._list_server(server_name, http_client),
            server_slug=server_name,
            concurrency=_DISCOVERY_CONCURRENCY,
            max_attempts=_LIST_MAX_ATTEMPTS,
            initial_delay=_RETRY_BASE_DELAY_SECONDS,
        )

    async def _list_server(self, server_name: str, http_client: httpx.AsyncClient) -> ServerCatalogue:
        """``tools/list`` for one server via ``catalogue_ingest.fetch_catalogue`` (stateless → SDK).

        The listing itself needs the user's identity (the gateway filters the catalogue per
        user), so it asks the provider for it — the only place discovery touches a token.
        """
        headers = await self._identity(server_name)
        if server_name == GATEWAY_SERVER and self._listing_slugs:
            # The user's upstream credentials too, where the gateway needs them to list
            # (LiteLLM lists a delegated server only with the user's token for it).
            headers.update(
                await listing_upstream_headers(
                    self._listing_slugs,
                    self._upstream_headers or default_upstream_headers(),
                    self.token_provider,
                    taken=headers,
                )
            )
        listing = self._connection(server_name, headers=headers)
        catalogue = await fetch_catalogue(
            server_slug=server_name,
            url=self._url(server_name),
            headers=headers,
            http_client=http_client,
            session_factory=lambda: mcp_client(listing),
            stateless=self.stateless_list,
        )
        self.stats["source"][server_name] = catalogue.source
        return catalogue

    # -- resolution ----------------------------------------------------------------------
    async def resolve_all(self) -> list[BaseTool]:
        """Every tool this user is offered, across both servers.

        What an EMPTY whitelist means for a full-catalogue agent. The general-purpose
        agent is configured with no tool list at all, and in a conversation that means
        "everything" — the orchestrator hands it the whole registry as a lazy catalog.
        A scheduled run of the same agent used to read the empty list as "nothing" and
        run with no MCP tools whatsoever, so the agent would report that the tools it
        was asked to use do not exist. Same agent, same configuration, opposite
        capability depending on who started it.

        Returned lazily (:class:`LazyMcpTool`), so nothing decodes a schema until it is
        called: the caller passes these as a *catalog* the model searches, never as
        tools bound into the graph — binding a whole gateway is what OOM-killed the
        orchestrator before catalog mode existed.
        """
        return await self._resolve(None)

    async def resolve(self, wanted: Iterable[str]) -> list[BaseTool]:
        """Tools for ``wanted`` entries: one ``tools/list`` per server the whitelist needs.

        Entries are stored keys (``"<server>/<tool>"``) or console tool names. Always listed
        with this run's own token, so the run only ever binds tools this user is offered;
        entries no server lists are logged and skipped (the whitelist filter the runner
        always applied).
        """
        return await self._resolve(set(wanted))

    async def _slugs(self) -> list[str] | None:
        """The gateway's servers for this user, to split aggregate names; None if unknown."""
        assert self.gateway is not None
        try:
            return [s.slug for s in await self.gateway.list_servers(self.token_provider.get)]
        except Exception as exc:  # noqa: BLE001 - identity degrades, the catalogue does not
            logger.warning("Could not list the gateway's servers (%s); tools keep no (server, tool) identity", exc)
            return None

    def _ref_for(self, listed_name: str, slugs: list[str] | None, wanted_refs: dict[str, ToolRef]) -> ToolRef | None:
        if listed_name in wanted_refs:
            return wanted_refs[listed_name]
        if slugs is not None and self.gateway is not None:
            return self.gateway.tool_ref_from_aggregate(listed_name, slugs)
        return None

    async def _resolve(self, wanted: set[str] | None) -> list[BaseTool]:
        """Shared listing. ``wanted is None`` means "everything this user is offered"."""
        started = time.monotonic()
        entries = wanted if wanted is not None else set()
        list_everything = wanted is None
        self.stats = {"source": {}}
        gateway_entries = {e for e in entries if is_tool_key(e) or not is_console_tool(e)}
        servers_needed = [
            server
            for server, needed in (
                (GATEWAY_SERVER, self.gateway is not None and (list_everything or bool(gateway_entries))),
                (CONSOLE_SERVER, list_everything or any(not is_tool_key(e) and is_console_tool(e) for e in entries)),
            )
            if needed
        ]
        connections = {server: self._connection(server) for server in servers_needed}
        # A key names its server; the aggregate endpoint lists it under the gateway's own name
        # for it (Gatana: ``<server>_<tool>``), derived here at the edge.
        wanted_refs: dict[str, ToolRef] = {}
        if self.gateway is not None:
            for entry in gateway_entries:
                ref = ToolRef.try_parse(entry)
                if ref is not None:
                    wanted_refs[self.gateway.model_name(ref)] = ref

        # Exchange up front for every audience the run needs: discovery used to do this, and
        # a user token that is expired or revoked must fail the run here, not surface as a
        # run that "succeeded" without ever being able to call a tool.
        #
        # Doing it here also keeps the token work serialised ahead of the concurrent listing
        # below: by then every audience is memoised in the provider, so the gathered listings
        # only ever read it rather than racing to mint the same token twice.
        for server in connections:
            await self._identity(server)
        slugs = await self._slugs() if list_everything and GATEWAY_SERVER in connections else None
        self._listing_slugs = list(slugs or ()) or sorted({ref.server for ref in wanted_refs.values()})

        tools: list[BaseTool] = []
        # follow_redirects: console-backend's ``/mcp`` mount answers ``307 → /mcp/``.
        async with httpx.AsyncClient(timeout=self._timeout.total_seconds(), follow_redirects=True) as http_client:
            # Both servers at once. They are independent endpoints with their own audience
            # and their own token, so the sequential loop this replaced paid the slower of
            # the two plus the faster one on the run's critical path for nothing. Listing
            # was already measured as the largest contributor to time-to-first-token in the
            # orchestrator, which gathers for the same reason.
            #
            # ``return_exceptions`` here is about AWAITING, not about tolerating. A partial
            # catalogue is still not a smaller catalogue but a silently less capable run,
            # so the first failure is re-raised below and fail-don't-degrade (ADR-0009) is
            # unchanged.
            #
            # What it fixes is that a bare ``gather`` does not cancel the siblings when one
            # raises: the other listing kept running, outlived the ``async with`` that
            # closes the HTTP client under it, retried against a closed client, and ended
            # with nobody retrieving its exception ("Task exception was never retrieved").
            # Awaiting every task before propagating means none of them outlives the client.
            #
            # The cost is that a failure now waits for the slower listing instead of
            # returning at the faster one's error. With two tasks, each already bounded by
            # the same timeout and awaited together on the success path anyway, that is
            # cheaper than a TaskGroup — which cancels siblings but would wrap what
            # propagates in an ExceptionGroup, changing the error a caller reports.
            results = await asyncio.gather(
                *(self._list_server_with_retry(server, http_client) for server in connections),
                return_exceptions=True,
            )
            for result in results:
                if isinstance(result, BaseException):
                    raise result
            catalogues = dict(zip(connections, results, strict=True))
            for server, connection in connections.items():
                catalogue = catalogues[server]
                for entry in catalogue.tools.values():
                    ref = self._ref_for(entry.name, slugs, wanted_refs) if server == GATEWAY_SERVER else None
                    tools.append(
                        make_lazy_tool(
                            entry,
                            server_name=server,
                            connection=connection,
                            tool_ref=ref,
                            gateway_call=self._gateway_call(server, ref),
                        )
                    )

        unresolved: set[str] = set()
        if not list_everything:
            selected, unresolved = select_by_entries(entries, tools)
            tools = list(selected.values())
        self.stats["unresolved"] = sorted(unresolved)
        self.stats["seconds"] = round(time.monotonic() - started, 3)
        logger.info(
            "Resolved %d/%s MCP tools in %.3fs via tools/list (%s)%s",
            len(tools),
            "all" if list_everything else len(entries),
            self.stats["seconds"],
            ", ".join(f"{s}={src}" for s, src in self.stats["source"].items()) or "no listing",
            f"; not offered by any server: {sorted(unresolved)}" if unresolved else "",
        )
        return tools
