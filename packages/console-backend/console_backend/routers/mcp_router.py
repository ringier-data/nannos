"""MCP tools router: the tool catalogue a user sees across the tool gateways, plus console tools.

Every gateway tool is listed under its stored key ``"<server>/<tool>"`` (ADR-0018) — the
string an agent or the console writes into a whitelist or a watch — and console tools
under their own names.
"""

import asyncio
import json
import logging
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from ringier_a2a_sdk.auth.need_credentials import ENVELOPE_KEY, NeedCredentials, NeedCredentialsError
from ringier_a2a_sdk.tools import (
    CONSOLE_SERVER,
    GatewayConfigError,
    ToolGateway,
    ToolRef,
    is_console_tool_name,
    sanitize_tool_name,
)
from ringier_a2a_sdk.utils.schema_cleaning import clean_gemini_schema

from ..db.session import DbSession
from ..dependencies import require_auth, require_auth_or_bearer_token
from ..models.user import User
from ..services.mcp_tool_client import (
    GatewayError,
    GatewayTimeout,
    ToolNotFound,
    call_tool,
    parse_envelope,
    prepare_call,
    upstream_credentials,
)
from ..services.tool_gateways import memoized_token_source, registry
from ..utils.user_token import exchange_for_audience, get_user_subject_token

logger = logging.getLogger(__name__)

# Create router
router: APIRouter = APIRouter(prefix="/api/v1/mcp", tags=["mcp"])


class MCPTool(BaseModel):
    """MCP tool information."""

    name: str = Field(
        description=(
            "The tool's identity — the exact string to write wherever a tool is named (a sub-agent's "
            "`mcp_tools`, a watch's `check_tool`): '<server>/<tool>' for a gateway tool, the tool's "
            "own name for a console tool."
        )
    )
    description: str | None = None
    input_schema: dict | None = None  # JSON Schema for tool parameters
    output_schema: dict | None = None  # JSON Schema for tool output validation
    server: str | None = Field(
        default=None, description="Server slug the tool belongs to ('console' for console tools)."
    )
    tool: str | None = Field(default=None, description="The tool's own name on its server (for display).")


class MCPServerNeedsConnection(BaseModel):
    """A server whose logins Nannos holds and this user has not connected (or whose
    connection can no longer be used): its tools are listed only where its gateway lists
    them without the user's login. Connect at ``connect_url`` to see (and use) them."""

    server: str
    reason: str
    connect_url: str | None = None
    message: str | None = None
    #: For an agent: call this tool (``connect_<server>``) to ask the user to connect the
    #: server — it raises the in-task authorization card. Not a tool of the server.
    connect_tool: str | None = None


class MCPToolsResponse(BaseModel):
    """Response model for MCP tools list."""

    tools: list[MCPTool]
    #: Servers the user must connect before their tools can be listed or called.
    needs_connection: list[MCPServerNeedsConnection] = Field(default_factory=list)


class MCPToolInvokeRequest(BaseModel):
    """Request body for a one-off tool call made on the user's behalf."""

    tool_name: str = Field(
        ...,
        min_length=1,
        max_length=256,
        description="The tool's identity as listed: '<server>/<tool>', or a console tool's name.",
    )
    arguments: dict[str, Any] = Field(default_factory=dict)
    acknowledge_risk: bool = Field(
        default=False,
        description=(
            "Confirms the caller accepts that the tool may change data. Required when the "
            "tool has no risk score or scores above the read-only threshold."
        ),
    )


class MCPToolRisk(BaseModel):
    """Known risk of a tool, echoed so the caller can warn before re-sending."""

    base_score: float | None = None
    risk_factors: dict[str, Any] = Field(default_factory=dict)
    known: bool = False


class MCPToolInvokeResponse(BaseModel):
    """Result of a one-off tool call."""

    tool_name: str
    result: dict[str, Any]
    elapsed_ms: int
    is_error: bool = False
    truncated: bool = False
    risk: MCPToolRisk | None = None


class MCPServer(BaseModel):
    """MCP server information."""

    name: str
    description: str | None = None
    visibility: str | None = None


class MCPServersResponse(BaseModel):
    """Response model for MCP servers list."""

    servers: list[MCPServer]


class MCPToolsByServer(BaseModel):
    """Tools grouped by server."""

    server: str
    tools: list[str]  # Just tool names for compact listing


class MCPToolsByServerResponse(BaseModel):
    """Response model for tools grouped by server."""

    servers: list[MCPToolsByServer]


@router.get("/tools/search", response_model=MCPToolsResponse, tags=["MCP"], operation_id="console_grep_mcp_tools")
async def grep_mcp_tools(
    request: Request,
    query: str,
    user: User = Depends(require_auth_or_bearer_token),
    server_slug: str | None = None,
    top_k: int = 10,
) -> MCPToolsResponse:
    """Search/grep available MCP tools by name, description, and schema fields.

    A server under `needs_connection` must be connected by the user before its tools can be
    used or listed: call its `connect_tool` to ask the user to connect it.

    Lists the user's tools across every tool gateway, then performs full-text search with
    relevance scoring. Each result's `name` is the tool's key ('<server>/<tool>', or a
    console tool's own name) — the exact string to write into a sub-agent's `mcp_tools`
    or a watch's `check_tool`.

    Scoring algorithm:
    - Exact phrase match in name: +100 points
    - Exact phrase match in description: +50 points
    - Each word match in name: +10 points
    - Each word match in description: +5 points
    - Each word match in input/output schema: +2 points
    - Matches in server name: +3 points

    Args:
        query: Search term to filter tools (case-insensitive, searches across all fields)
        server_slug: Optional server slug to filter tools by specific server
        top_k: Maximum number of results to return (default: 5)

    Returns:
        List of matching MCP tools sorted by relevance score.

    Raises:
        401 Unauthorized: If token exchange fails
        503 Service Unavailable: If MCP gateway is unreachable
    """
    try:
        # Fetch all tools using the main list logic
        all_tools = await _list_mcp_tools(request, user, server_slug)
    except HTTPException:
        raise
    except httpx.HTTPStatusError as e:
        logger.error(f"MCP gateway returned HTTP error during grep: {e.response.status_code}: {e.response.text}")
        raise HTTPException(
            status_code=503,
            detail=f"MCP gateway returned error: HTTP {e.response.status_code}",
        )
    except (httpx.ConnectError, httpx.TimeoutException, httpx.RequestError) as e:
        logger.error(f"Network error fetching MCP tools during grep: {e}")
        raise HTTPException(
            status_code=503,
            detail=f"Cannot reach MCP gateway: {type(e).__name__}",
        )
    except Exception as e:
        logger.exception(f"Unexpected error fetching MCP tools during grep: {e}")
        raise HTTPException(
            status_code=503,
            detail=f"Failed to fetch MCP tools: {type(e).__name__}",
        )

    filtered_tools = rank_mcp_tools(all_tools.tools, query, top_k)

    logger.info(
        f"Grep MCP tools: query='{query}', server='{server_slug}', "
        f"found {len(filtered_tools)}/{len(all_tools.tools)} matches (top {top_k})"
    )

    return MCPToolsResponse(tools=filtered_tools, needs_connection=all_tools.needs_connection)


def rank_mcp_tools(tools: list[MCPTool], query: str, top_k: int) -> list[MCPTool]:
    """The `top_k` tools most relevant to `query`, best first; tools that match nothing are left out.

    Pure and side-effect free so it can serve any caller that has a catalogue and a
    sentence — the search endpoint above and the scheduled-job draft generator, which
    uses it to pick the handful of tools worth showing a model instead of the whole
    registry. Weights are documented on `grep_mcp_tools`.
    """
    # Tokenize query and filter stop words
    query_lower = query.lower().strip()
    stop_words = {"the", "a", "an", "of", "in", "on", "for", "with", "and", "or", "to", "from"}
    query_words = [word for word in query_lower.split() if word not in stop_words]

    # If all words were stop words, use the original query
    if not query_words:
        query_words = query_lower.split()

    # Score each tool (using list of tuples instead of dict since Pydantic models aren't hashable)
    tool_scores = []

    for tool in tools:
        score = 0

        # Prepare searchable text fields
        name_lower = tool.name.lower()
        description_lower = tool.description.lower() if tool.description else ""
        input_schema_str = json.dumps(tool.input_schema).lower() if tool.input_schema else ""
        output_schema_str = json.dumps(tool.output_schema).lower() if tool.output_schema else ""
        server_lower = tool.server.lower() if tool.server else ""

        # Exact phrase match (highest priority)
        if query_lower in name_lower:
            score += 100
        if query_lower in description_lower:
            score += 50

        # Individual word matches
        for word in query_words:
            # Name matches (high weight)
            if word in name_lower:
                # Bonus for word boundary matches (whole word)
                if f" {word} " in f" {name_lower} " or name_lower.startswith(word) or name_lower.endswith(word):
                    score += 15
                else:
                    score += 10

            # Description matches (medium weight)
            if word in description_lower:
                score += 5

            # Schema field matches (lower weight)
            if word in input_schema_str:
                score += 2
            if word in output_schema_str:
                score += 2

            # Server name matches
            if word in server_lower:
                score += 3

        # Only include tools with non-zero scores
        if score > 0:
            tool_scores.append((score, tool))

    # Sort by score (descending) and take top_k
    tool_scores.sort(key=lambda x: x[0], reverse=True)
    return [tool for score, tool in tool_scores[:top_k]]


def _get_console_mcp_tools(request: Request, user: User | None = None) -> list[MCPTool]:
    """Extract console backend's own MCP tools from FastAPI routes tagged 'MCP'.

    Introspects the app's routes to find endpoints tagged with 'MCP' and
    returns them as MCPTool objects. Excludes discovery endpoints (this router).
    Triage-only tools (e.g. set external link) are hidden from users without
    the ``triage`` or ``triage.admin`` capability on ``bug_reports``.
    """
    from ..authorization import check_capability

    # Tools that require triage capability to be visible
    triage_only_tools = {
        "console_set_bug_report_external_link",
    }

    from ..config import config
    from ..services.web_grounding import hidden_console_tools

    hidden_by_config = hidden_console_tools(config.web_grounding)

    has_triage = False
    if user is not None:
        has_triage = (
            user.is_administrator
            or check_capability(user.role.value, "bug_reports", "triage")
            or check_capability(user.role.value, "bug_reports", "triage.admin")
        )

    app = request.app
    # The input schemas come from the ConsoleMcp that serves these tools on /mcp, so
    # the arguments a form or a drafting model is offered are the ones a call is checked
    # against. Without them a console tool read as argument-less.
    served = getattr(app.state, "console_mcp", None)
    schemas = {tool.name: tool.input_schema for tool in served.tools} if served is not None else {}
    tools = []
    for route in app.routes:
        if not hasattr(route, "tags") or "MCP" not in route.tags:
            continue
        # Skip MCP discovery/search endpoints (this router's own endpoints)
        operation_id = getattr(route, "operation_id", None) or ""
        if operation_id in ("console_list_mcp_tools", "console_grep_mcp_tools", "console_list_mcp_servers"):
            continue
        name = operation_id or route.name or ""
        if not name:
            continue
        # Hide tools this deployment switched off (web grounding)
        if name in hidden_by_config:
            continue
        # Hide triage-only tools from users without triage capability
        if name in triage_only_tools and not has_triage:
            continue
        summary = getattr(route, "summary", None) or ""
        description = getattr(route, "description", None) or ""
        tools.append(
            MCPTool(
                name=name,
                description=f"{summary} {description}".strip() if summary or description else None,
                input_schema=clean_gemini_schema(schemas.get(name)),
                server=CONSOLE_SERVER,
                tool=name,
            )
        )
    return tools


async def _rpc_tools_list(url: str, headers: dict[str, str]) -> list[dict[str, Any]]:
    """One MCP ``tools/list`` over JSON-RPC; the raw tool dicts.

    Raises:
        httpx.HTTPError: the endpoint failed (mapped to 503/504 by the callers).
        HTTPException: 503, the reply was not a tools listing.
    """
    async with httpx.AsyncClient(timeout=10.0) as client:
        # MCP standard JSON-RPC request for tools/list. Gateways answer JSON or SSE, so
        # both are accepted.
        response = await client.post(
            url,
            headers={
                **headers,
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/list",
                "params": {},
            },
        )

        response.raise_for_status()

        try:
            data = parse_envelope(response, expect_id=1)
        except GatewayError as exc:
            # The parsing moved into the gateway client, which reports a domain error;
            # this listing has always answered 503 for an unreadable gateway reply.
            raise HTTPException(status_code=503, detail=str(exc)) from exc

        if "result" not in data or "tools" not in data["result"]:
            logger.error("Unexpected MCP response format from %s (keys: %s)", url, sorted(data))
            raise HTTPException(
                status_code=503,
                detail="Invalid response from MCP gateway",
            )
        return [t for t in data["result"]["tools"] if isinstance(t, dict) and t.get("name")]


def _to_mcp_tool(raw: dict[str, Any], ref: ToolRef | None) -> MCPTool:
    # Gateway tool schemas can carry JSON-Schema $ref/$defs (e.g. union types like
    # HttpStreamingTransportConfig). Gemini/Vertex rejects $ref/$defs, so inline them
    # here before the schema is echoed to the agent and reaches the model. clean_gemini_schema
    # is a no-op on schemas that have no $ref/$defs, so non-Gemini providers are unaffected.
    return MCPTool(
        name=ref.key if ref is not None else raw["name"],
        description=raw.get("description"),
        input_schema=clean_gemini_schema(raw.get("inputSchema")),
        output_schema=clean_gemini_schema(raw.get("outputSchema")),
        server=ref.server if ref is not None else (raw.get("server") or raw.get("serverName")),
        tool=ref.tool if ref is not None else None,
    )


#: Servers left out of a listing for want of the user's connection, by server slug.
NeedsConnection = dict[str, NeedCredentials]


async def _listing_upstream_headers(
    gateway: ToolGateway,
    servers: list[str],
    user_ctx: Any,
    taken: dict[str, str],
    needs: NeedsConnection | None,
) -> dict[str, str]:
    """The user's upstream credentials for LISTING ``servers`` (ADR-0018 Contract 4).

    A gateway that asks the upstream as the user to list its tools (LiteLLM) lists a server
    that wants a login for ``tools/list`` (GitHub's) only with the user's token for it, so a
    listing carries the same ``x-mcp-<name>-authorization`` a call does. Unlike a call, a
    listing never fails on a credential: a server the user has not connected is noted in
    ``needs`` and listed without; a credentials store that cannot answer lists without too.
    Headers the gateway set (``taken``) are never replaced. Gatana: nothing to add.
    """
    if user_ctx is None or not gateway.forwards_upstream_credentials or not servers:
        return {}
    provider = upstream_credentials()

    async def one(server: str) -> dict[str, str]:
        try:
            return await provider(server, user_ctx)
        except NeedCredentialsError as e:
            if needs is not None:
                needs[server] = e.need_credentials
        except Exception as e:  # noqa: BLE001 - a listing degrades, it never fails on a credential
            logger.info("Listing %s without the user's upstream credential (%s)", server, type(e).__name__)
        return {}

    blocked = {k.lower() for k in taken}
    extra: dict[str, str] = {}
    for headers in await asyncio.gather(*(one(server) for server in dict.fromkeys(servers))):
        for key, value in headers.items():
            if key.lower() not in blocked:
                extra[key] = value
    return extra


async def list_gateway_raw_tools(
    gateway: ToolGateway,
    token_source: Any,
    server_slug: str | None,
    *,
    user_ctx: Any = None,
    needs: NeedsConnection | None = None,
) -> list[tuple[dict[str, Any], ToolRef | None]]:
    """One gateway's tools for this user, as the raw ``tools/list`` entries with their identity.

    With a server filter, that server's endpoint is listed and every name belongs to it.
    Without one, a gateway with an aggregate endpoint (Gatana) is listed there — one
    request, as before — and each name is split into ``(server, tool)``: from the server
    the gateway names on the tool when it does, else against the gateway's server list,
    fetched only when some tool needs it (one more request). A per-server listing would
    need no split but costs a request per server. A gateway without an aggregate endpoint
    is listed per server.

    The raw entry keeps what the console's own model drops (``annotations``).

    ``user_ctx`` (the user the listing is for) adds the user's upstream credential for the
    servers whose logins Nannos holds (:func:`_listing_upstream_headers`); a server the user
    must connect first is noted in ``needs`` and, listed on its own, left out rather than
    failing the listing.
    """
    if server_slug is not None:
        endpoint = gateway.endpoint(server_slug)
        headers = {**endpoint.headers, **await gateway.auth_headers(server_slug, token_source)}
        found: NeedsConnection = {}
        headers.update(await _listing_upstream_headers(gateway, [server_slug], user_ctx, headers, found))
        if needs is not None:
            needs.update(found)
        try:
            raw_tools = await _rpc_tools_list(endpoint.url, headers)
        except httpx.HTTPStatusError:
            if server_slug in found:
                # The server wants the login the user has not given it: no tools, not an error.
                return []
            raise
        return [(raw, gateway.tool_ref(server_slug, raw["name"])) for raw in raw_tools]

    if gateway.has_aggregate_endpoint:
        endpoint = gateway.endpoint(None)
        headers = {**endpoint.headers, **await gateway.auth_headers(None, token_source)}
        slugs: list[str] | None = None
        if user_ctx is not None and gateway.forwards_upstream_credentials:
            # Every server of the user's on the one request carries its own credential header.
            slugs = [s.slug for s in await gateway.list_servers(token_source)]
            headers.update(await _listing_upstream_headers(gateway, slugs, user_ctx, headers, needs))
        raw_tools = await _rpc_tools_list(endpoint.url, headers)
        tools: list[tuple[dict[str, Any], ToolRef | None]] = []
        for raw in raw_tools:
            named = raw.get("server") or raw.get("serverName")
            if named:
                ref: ToolRef | None = gateway.tool_ref(str(named), raw["name"])
            else:
                if slugs is None:
                    slugs = [s.slug for s in await gateway.list_servers(token_source)]
                ref = gateway.tool_ref_from_aggregate(raw["name"], slugs)
                if ref is None:
                    # Listed under no server the gateway reports: shown, but with no key
                    # to store — it cannot be written into a whitelist.
                    logger.warning("Gateway %s listed a tool under no known server; left unsplit", gateway.name)
            tools.append((raw, ref))
        return tools

    servers = await gateway.list_servers(token_source)
    listings = await asyncio.gather(
        *(list_gateway_raw_tools(gateway, token_source, s.slug, user_ctx=user_ctx, needs=needs) for s in servers)
    )
    return [tool for listing in listings for tool in listing]


async def _list_gateway_tools(
    gateway: ToolGateway,
    token_source: Any,
    server_slug: str | None,
    *,
    user_ctx: Any = None,
    needs: NeedsConnection | None = None,
) -> list[MCPTool]:
    """One gateway's tools for this user, each under its stored key (see ``list_gateway_raw_tools``)."""
    listed = await list_gateway_raw_tools(gateway, token_source, server_slug, user_ctx=user_ctx, needs=needs)
    return [_to_mcp_tool(raw, ref) for raw, ref in listed]


def _needs_connection(needs: NeedsConnection) -> list[MCPServerNeedsConnection]:
    return [
        MCPServerNeedsConnection(
            server=server,
            reason=str(need.reason),
            connect_url=need.connect_url,
            message=need.user_message(),
            connect_tool=sanitize_tool_name(f"connect_{server}"),
        )
        for server, need in sorted(needs.items())
    ]


async def _list_mcp_tools(
    request: Request,
    user: User,
    server_slug: str | None = None,
) -> MCPToolsResponse:
    # When impersonating, return empty tools list since we don't have impersonated user's token
    # MCP tools are tied to the user's access token, not their user object
    if hasattr(request.state, "original_user") and request.state.original_user:
        logger.info(
            f"Admin {request.state.original_user.id} is impersonating {user.id}. "
            "Returning empty MCP tools list (impersonated user's token not available)"
        )
        return MCPToolsResponse(tools=[])

    # If filtering by "console" server, return only console backend's own MCP tools
    if server_slug == CONSOLE_SERVER:
        console_tools = _get_console_mcp_tools(request, user)
        return MCPToolsResponse(tools=console_tools)

    subject_token = await get_user_subject_token(request, user)
    token_source = memoized_token_source(_exchange_or_401(subject_token))

    gateways = registry()
    needs: NeedsConnection = {}
    if server_slug:
        gateway = gateways.gateway_for(server_slug)
        if gateway is None:
            listing = await gateways.list_servers(token_source)
            gateway = listing.servers[server_slug][0] if server_slug in listing.servers else None
        if gateway is None:
            raise HTTPException(status_code=404, detail=f"No tool gateway serves the server '{server_slug}'")
        logger.info(f"Fetching tools for server '{server_slug}' from the {gateway.name} gateway")
        tools = await _list_gateway_tools(gateway, token_source, server_slug, user_ctx=user, needs=needs)
    else:
        logger.info("Fetching all tools from %d tool gateway(s)", len(gateways.gateways))
        listings = await asyncio.gather(
            *(_list_gateway_tools(g, token_source, None, user_ctx=user, needs=needs) for g in gateways)
        )
        # A server two gateways serve is one server: the takeover rule picks its copy.
        preferred = await gateways.preferred_servers(token_source)
        kept = gateways.keep_owned(zip(gateways, listings), lambda t: t.server or None, preferred)
        tools = [tool for _gateway, tool in kept]

    logger.info(f"Fetched {len(tools)} MCP tools from the tool gateways")

    # Append console backend's own MCP tools (tagged "MCP" in FastAPI routes)
    # These are tool endpoints served by this backend (e.g., bug report management)
    if not server_slug:
        console_tools = _get_console_mcp_tools(request, user)
        if console_tools:
            tools.extend(console_tools)
            logger.info(f"Added {len(console_tools)} console backend MCP tools")

    return MCPToolsResponse(tools=tools, needs_connection=_needs_connection(needs))


def _failed_url(error: httpx.RequestError) -> str:
    try:
        return str(error.request.url.copy_with(query=None))
    except Exception:  # noqa: BLE001 - a hand-built error carries no request
        return "the configured URL"


def _exchange_or_401(subject_token: str):
    """An exchange for any audience a gateway asks for; a refusal is the user's 401."""

    async def exchange(audience: str) -> str:
        try:
            token = await exchange_for_audience(subject_token, audience)
        except ValueError as e:
            logger.error(f"Token exchange failed: {e}")
            raise HTTPException(status_code=401, detail=f"Token exchange failed: {e}")
        logger.info(f"Exchanged token for {audience} audience")
        return token

    return exchange


@router.get("/tools", response_model=MCPToolsResponse, operation_id="console_list_mcp_tools")
async def list_mcp_tools(
    request: Request,
    user: User = Depends(require_auth_or_bearer_token),
    server_slug: str | None = None,
) -> MCPToolsResponse:
    """List the MCP tools this user can reach, across every tool gateway, plus console tools.

    Each gateway tool is named by its key '<server>/<tool>' — the string to write into a
    sub-agent's `mcp_tools` or a watch's `check_tool`. Console tools keep their own names.
    A server under `needs_connection` must be connected by the user first: an agent calls its
    `connect_tool` to ask them.
    Filter to one server with `server_slug` (see console_list_mcp_servers).

    Returns:
        List of available MCP tools with names and descriptions.

    Raises:
        401 Unauthorized: If token exchange fails
        503 Service Unavailable: If MCP gateway is unreachable
    """
    try:
        return await _list_mcp_tools(request, user, server_slug)

    except HTTPException:
        # Re-raise HTTP exceptions (like 401 from missing token)
        raise
    except httpx.HTTPStatusError as e:
        logger.error(f"MCP gateway returned HTTP error: {e.response.status_code}: {e.response.text}")

        detail = f"MCP gateway returned error: HTTP {e.response.status_code}"

        raise HTTPException(
            status_code=503,
            detail=detail,
        )
    except httpx.ConnectError as e:
        logger.error(f"Cannot connect to MCP gateway: {e}")
        raise HTTPException(
            status_code=503,
            detail=f"Cannot connect to MCP gateway at {_failed_url(e)}. Gateway may be offline.",
        )
    except httpx.TimeoutException as e:
        logger.error(f"MCP gateway request timed out: {e}")
        raise HTTPException(
            status_code=504,
            detail="MCP gateway request timed out. Gateway may be overloaded.",
        )
    except httpx.RequestError as e:
        logger.error(f"Network error connecting to MCP gateway: {e}")
        raise HTTPException(
            status_code=503,
            detail=f"Network error connecting to MCP gateway: {type(e).__name__}",
        )
    except GatewayConfigError as e:
        logger.error(f"Tool gateway configuration error: {e}")
        raise HTTPException(status_code=500, detail=f"Tool gateway configuration error: {e}")
    except Exception as e:
        logger.exception(f"Unexpected error fetching MCP tools: {e}")
        # Check if it's a token exchange error
        if "token" in str(e).lower() or "exchange" in str(e).lower():
            raise HTTPException(
                status_code=401,
                detail=f"Token exchange failed: {str(e)}",
            )
        raise HTTPException(
            status_code=500,
            detail=f"Internal server error: {type(e).__name__}",
        )


#: Tools scoring at or above this are treated as capable of changing data, so an
#: unattended call needs the caller to acknowledge it first. The scale comes from the
#: scorer's own prompt in agent-common (0.0 read-only retrieval, 0.3 filtered reads,
#: 0.5 writes to the user's own data, 0.7 shared writes, 1.0 destructive), so the cut
#: sits between "reads" and "writes".
_READ_ONLY_RISK_CEILING = 0.4

#: HTTP methods that cannot change state. Gateway tools generated from an OpenAPI spec
#: carry their method at the start of the description ("GET /campaign/{id}/sync-status"),
#: which is a fact about the endpoint rather than a naming convention — enough to treat
#: the tool as read-only when nothing has scored it yet. Consulted only in that case:
#: a recorded score always wins, so this can never downgrade a known risk.
_READ_ONLY_HTTP_METHODS = ("GET ", "HEAD ", "OPTIONS ")


async def _risk_rows(risk_service: Any, db: Any, tool_name: str) -> list[dict[str, Any]]:
    """The risk scores recorded for a stored tool name.

    Scores are keyed (tool_name, server_slug), where a gateway tool's tool_name is its own
    (folded) name without the server prefix (migration 118). A key therefore looks up its
    tool part on its server; a console or legacy name is looked up as it is.
    """
    ref = None if is_console_tool_name(tool_name) else ToolRef.try_parse(tool_name)
    if ref is None:
        return await risk_service.get_scores_by_tool(db, tool_name)
    rows = await risk_service.get_scores_by_tool(db, sanitize_tool_name(ref.tool))
    keyed = [r for r in rows if r.get("server_slug") == ref.server]
    # A tool scored only through a sub-agent's own catalogue before migration 118 kept its
    # prefixed name under the gateway's slug (``crm_list_accounts`` / ``gatana``), which 118
    # could not split. It is the same tool: take those rows too, the caller weighs the worst.
    legacy = await risk_service.get_scores_by_tool(db, sanitize_tool_name(f"{ref.server}_{ref.tool}"))
    # Only rows a gateway's catalogue recorded (slug = the gateway's name): another server's
    # tool that happens to be called `<server>_<tool>` is not this tool.
    gateways = {g.name for g in registry()}
    return keyed + [r for r in legacy if r.get("server_slug") in gateways]


async def _describes_a_read(request: Request, user: User, tool_name: str) -> bool:
    """Whether the gateway describes this tool as a read-only HTTP endpoint."""
    try:
        listing = await _list_mcp_tools(request, user)
    except Exception:  # pragma: no cover - discovery must not block the call path
        logger.warning("Tool discovery failed while classifying %s", tool_name, exc_info=True)
        return False
    for tool in listing.tools:
        if tool.name != tool_name:
            continue
        description = (tool.description or "").lstrip()
        return description.upper().startswith(_READ_ONLY_HTTP_METHODS)
    return False


#: Serialized result size handed back to the browser. A tool that returns a large
#: page of records would otherwise stall the dialog rendering it.
_MAX_RESULT_BYTES = 64_000


@router.post("/tools/invoke", response_model=MCPToolInvokeResponse)
async def invoke_mcp_tool(
    body: MCPToolInvokeRequest,
    request: Request,
    db: DbSession,
    user: User = Depends(require_auth),
) -> MCPToolInvokeResponse:
    """Call one MCP tool once with the user's own credentials and return its response.

    This exists so a watch can be authored against a real payload instead of a guess:
    the scheduler UI runs the check, shows the response, and lets the user pick the
    value to watch out of it.

    The call is real — there is no dry-run at the MCP layer — so a tool that writes
    will write. Tools without a read-only risk score therefore require
    `acknowledge_risk`, answered with 428 until the caller sets it.

    Session auth only (no bearer): this is a UI affordance, and exposing arbitrary
    tool invocation to token holders would widen the orchestrator's reach for no gain.

    Raises:
        400: The tool is served by this backend rather than the gateway.
        428: The tool may change data and `acknowledge_risk` was not set.
        502/503/504: The gateway failed, was unreachable, or timed out.
    """
    tool_name = body.tool_name.strip()

    rows: list[dict[str, Any]] = []
    try:
        risk_service = request.app.state.tool_risk_service
        rows = await _risk_rows(risk_service, db, tool_name)
    except Exception:  # pragma: no cover - risk lookup must never block the call path
        logger.warning("Risk score lookup failed for %s; treating as unscored", tool_name, exc_info=True)

    scored = [r for r in rows if r.get("base_score") is not None]
    worst = max(scored, key=lambda r: r["base_score"]) if scored else None
    base_score = worst["base_score"] if worst else None
    risk = MCPToolRisk(
        base_score=base_score,
        risk_factors=(worst or {}).get("risk_factors") or {},
        known=worst is not None,
    )

    if base_score is not None:
        needs_ack = base_score >= _READ_ONLY_RISK_CEILING
        reason = f"is scored {base_score:.2f}, above the read-only threshold of {_READ_ONLY_RISK_CEILING}"
    else:
        # Nothing has scored this tool: the table is filled lazily by agent runs, so
        # most tools are absent. Fall back to what the gateway says the endpoint does.
        needs_ack = not await _describes_a_read(request, user, tool_name)
        reason = "has not been assessed yet, so it is not known to be read-only"

    if needs_ack and not body.acknowledge_risk:
        raise HTTPException(
            status_code=428,
            detail={
                # Surfaced verbatim in the scheduler dialog, so it says why rather than
                # naming a request field: an API caller has the 428 and the documented
                # flag already.
                "message": f"{tool_name} {reason}. Running it may change data.",
                "risk": risk.model_dump(),
            },
        )

    # Deliberately not a DB audit entry: audit_entity_type/audit_action are Postgres
    # enums and would need their own migration. Arguments are logged by key only —
    # values routinely carry ids, addresses and other user data.
    logger.info(
        "MCP tool invoke by %s: tool=%s arg_keys=%s risk=%s",
        user.id,
        tool_name,
        sorted(body.arguments.keys()),
        base_score,
    )

    # The audience follows the tool: a console tool is served by this backend and rejects
    # a gateway token, and vice versa; the gateway serving a key names its own audience.
    subject_token = await get_user_subject_token(request, user)
    try:
        prepared = await prepare_call(tool_name, subject_token, user_id=user.id)
    except ValueError as exc:
        raise HTTPException(status_code=401, detail=str(exc))

    try:
        # The same call the scheduler makes when it evaluates a watch, so the payload
        # previewed here is the one a condition will actually be evaluated against.
        call = await call_tool(
            prepared.token, tool_name, body.arguments, timeout=30.0, user_ctx=user, target=prepared.target
        )
    except NeedCredentialsError as exc:
        # The user must connect the tool's server (Nannos-held, ADR-0018): shown as the
        # tool's own refusal would be, with the connect link, so the dialog needs nothing new.
        return MCPToolInvokeResponse(
            tool_name=tool_name,
            result={ENVELOPE_KEY: exc.need_credentials.model_dump(mode="json", exclude_none=True)},
            elapsed_ms=0,
            is_error=True,
            truncated=False,
            risk=risk,
        )
    except ToolNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except GatewayTimeout as exc:
        # A timeout is about this call; anything else is the gateway being unwell.
        raise HTTPException(status_code=504, detail=str(exc))
    except GatewayError as exc:
        raise HTTPException(status_code=502, detail=str(exc))

    result = call.result

    truncated = False
    if len(json.dumps(result, default=str)) > _MAX_RESULT_BYTES:
        truncated = True
        result = {
            "_truncated": True,
            "_note": "The response was too large to show in full; narrow the tool arguments.",
            "keys": sorted(result.keys())[:100] if isinstance(result, dict) else [],
        }

    return MCPToolInvokeResponse(
        tool_name=tool_name,
        result=result,
        elapsed_ms=call.elapsed_ms,
        is_error=call.is_error,
        truncated=truncated,
        risk=risk,
    )


@router.get(
    "/servers",
    response_model=MCPServersResponse,
    tags=["MCP"],
    summary="List available MCP servers",
    description=(
        "Returns a list of available MCP servers (e.g., GitHub, Jira) with tool counts. "
        "Use this endpoint first to discover which servers are available, then use "
        "console_list_mcp_tools using the `server_slug` parameter to explore tools within a specific server."
    ),
    operation_id="console_list_mcp_servers",
)
async def list_mcp_servers(
    request: Request,
    user: User = Depends(require_auth_or_bearer_token),
) -> MCPServersResponse:
    """
    List the MCP servers this user can reach, across every tool gateway.

    Each server represents an integration (GitHub, Jira, etc.) and contains multiple tools
    for interacting with that service. Its `name` is the server part of the tool keys
    ('<server>/<tool>') that console_list_mcp_tools and console_grep_mcp_tools return.

    Returns:
        MCPServersResponse: the servers, plus the console backend as a virtual server
    """
    subject_token = await get_user_subject_token(request, user)
    token_source = memoized_token_source(_exchange_or_401(subject_token))

    try:
        listing = await registry().list_servers(token_source)
        if listing.failures:
            # One gateway down fails the listing, as the single-gateway listing always did:
            # a partial server list reads as "these are all the integrations you have".
            raise next(iter(listing.failures.values()))

        servers = [
            MCPServer(name=slug, description=server.description, visibility=server.visibility)
            for slug, (_gateway, server) in listing.servers.items()
            if server.enabled
        ]

        # Append console backend as a virtual MCP server
        servers.append(
            MCPServer(
                name=CONSOLE_SERVER,
                description="Console backend tools (bug reports, sub-agents)",
                visibility="organization",
            )
        )

        logger.info(f"Discovered {len(servers)} MCP servers from the tool gateways")

        return MCPServersResponse(servers=servers)

    except HTTPException:
        raise
    except httpx.HTTPStatusError as e:
        logger.error(f"MCP gateway returned HTTP error: {e.response.status_code}: {e.response.text}")
        raise HTTPException(status_code=503, detail=f"MCP gateway returned error: HTTP {e.response.status_code}")
    except GatewayConfigError as e:
        logger.error(f"Tool gateway configuration error: {e}")
        raise HTTPException(status_code=500, detail=f"Tool gateway configuration error: {e}")
    except Exception as e:
        logger.exception(f"Unexpected error fetching MCP servers: {e}")
        raise HTTPException(status_code=500, detail=f"Internal server error: {type(e).__name__}")
