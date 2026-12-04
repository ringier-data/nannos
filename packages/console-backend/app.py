import asyncio
import functools
import json
import logging
import os
import socket
import time
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from http.cookies import SimpleCookie
from typing import Any
from urllib.parse import urlparse, urlunparse
from uuid import uuid4

import bleach
import httpx
import socketio
import yaml
from a2a.client import A2ACardResolver, A2AClientError, A2AClientTimeoutError
from a2a.client.client import Client
from a2a.types import (
    CancelTaskRequest,
    Message,
    Part,
    Role,
    SendMessageRequest,
    TaskState,
)
from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi_mcp import FastApiMCP
from google.protobuf.json_format import MessageToDict, ParseDict
from google.protobuf.struct_pb2 import Value
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from opentelemetry import trace as otel_trace
from rcplus_alloy_common.logging import (
    configure_existing_logger,
    configure_logger,
)
from sqlalchemy import text as sa_text
from sqlalchemy.exc import IntegrityError
from starlette.middleware.sessions import SessionMiddleware
from starlette.types import Receive, Scope, Send

from console_backend.config import config
from console_backend.db import close_db, get_async_session_factory, init_db
from console_backend.db.docstore import close_docstore, init_docstore
from console_backend.dependencies import require_auth
from console_backend.exceptions import ConversationOwnershipError
from console_backend.middleware import OrchestratorAuth, ProxyHeadersMiddleware
from console_backend.middleware import SessionMiddleware as CustomSessionMiddleware
from console_backend.models.socket_session import SocketSession
from console_backend.utils.a2a_extensions import X_A2A_EXTENSIONS_HEADER
from console_backend.models.user import User
from console_backend.routers.admin_audit_router import router as admin_audit_router
from console_backend.routers.admin_budget_router import router as admin_budget_router
from console_backend.routers.admin_group_router import router as admin_group_router
from console_backend.routers.admin_mcp_gateway_server_access_router import (
    router as admin_mcp_gateway_server_access_router,
)
from console_backend.routers.admin_model_gateway_router import router as admin_model_gateway_router
from console_backend.routers.admin_system_status_router import router as admin_system_status_router
from console_backend.routers.admin_user_router import router as admin_user_router
from console_backend.routers.analytics_router import router as analytics_router
from console_backend.routers.auth_router import router as auth_router
from console_backend.routers.broker_client_router import router as broker_client_router
from console_backend.routers.broker_router import router as broker_router
from console_backend.routers.admin_connection_server_router import router as admin_connection_server_router
from console_backend.routers.connection_router import router as connection_router
from console_backend.routers.tool_gateway_router import router as tool_gateway_router
from console_backend.routers.admin_tool_access_router import router as admin_tool_access_router
from console_backend.routers.admin_mcp_server_router import router as admin_mcp_server_router
from console_backend.routers.bug_report_mcp_tools import router as bug_report_mcp_router
from console_backend.routers.bug_report_router import router as bug_report_router
from console_backend.routers.catalog_router import router as catalog_router
from console_backend.routers.conversation_router import router as conversation_router
from console_backend.routers.delivery_channel_router import router as delivery_channel_router
from console_backend.routers.feedback_router import router as feedback_router
from console_backend.routers.file_router import router as file_router
from console_backend.routers.group_router import router as group_router
from console_backend.routers.admin_front_door_router import router as admin_front_door_router
from console_backend.routers.front_door_mcp import FrontDoorMcp
from console_backend.routers.mcp_router import router as mcp_router
from console_backend.routers.message_router import router as message_router
from console_backend.routers.models_router import router as models_router
from console_backend.routers.notification_router import router as notification_router
from console_backend.routers.outbound_scim_router import router as outbound_scim_router
from console_backend.routers.playbook_router import router as playbook_router
from console_backend.routers.rate_card_router import router as rate_card_router
from console_backend.routers.scheduler_router import router as scheduler_router
from console_backend.routers.scim_router import router as scim_router
from console_backend.routers.scim_token_router import router as scim_token_router
from console_backend.routers.secrets_router import router as secrets_router
from console_backend.routers.skill_activations_router import router as skill_activations_router
from console_backend.routers.skills_registry_router import router as skills_registry_router
from console_backend.routers.sub_agent_router import router as sub_agent_router
from console_backend.routers.tool_risk_router import router as tool_risk_router
from console_backend.routers.usage_router import router as usage_router
from console_backend.routers.voice_agent_router import router as voice_agent_router
from console_backend.routers.web_grounding_mcp_tools import router as web_grounding_mcp_router
from console_backend.routers.web_search_mcp_tools import router as web_search_mcp_router
from console_backend.service_instances import cleanup_services, initialize_services
from console_backend.services.conversation_service import ConversationService
from console_backend.services.conversation_summary import maybe_summarize_conversation
from console_backend.services.embed_binding_service import candidate_client_ids
from console_backend.services.messages_service import MessagesService, _parse_task_state
from console_backend.services.socket_notification_manager import SocketNotificationManager
from console_backend.utils.connection_pool import connection_pool
from console_backend.utils.cookie_signer import verify_cookie
from console_backend.utils.fastapi_mcp_patch import apply_patch
from console_backend.utils.mcp_keepalive import with_progress_keepalive
from console_backend.utils.orchestrator_url import is_orchestrator_url, orchestrator_url
from console_backend.utils.socket_errors import (
    SocketError,
    create_error_response,
    create_success_response,
)
from console_backend.utils.socket_events import SocketEvents
from console_backend.utils.socketio_auth import require_auth as require_socket_auth
from console_backend.cors_origins import parse_origin_allowlist
from console_backend.validators import validate_agent_card, validate_message

# NOTE: Apply fastapi_mcp patch (waiting for https://github.com/tadata-org/fastapi_mcp/pull/156)
apply_patch()


logger = configure_logger("chat-inspector")
configure_existing_logger(logging.getLogger("console_backend"))


# ==============================================================================
# Constants
# ==============================================================================

STANDARD_HEADERS = {
    "host",
    "user-agent",
    "accept",
    "content-type",
    "content-length",
    "connection",
    "accept-encoding",
}

# Maximum text message size in bytes (100KB)
# Note: This limit only applies to text content, not file attachments or artifacts
# which use the Socket.IO max_http_buffer_size limit (10MB)
MAX_TEXT_MESSAGE_SIZE = 100_000


# ==============================================================================
# Graceful Shutdown
# ==============================================================================
def _has_connected_socket_clients() -> bool:
    """True when at least one Socket.IO client is connected on the default namespace."""
    rooms = getattr(sio.manager, "rooms", None) or {}
    return bool(rooms.get("/", {}).get(None))


async def shutdown_handler() -> None:
    """Handle graceful shutdown of the application."""
    logger.info("Initiating graceful shutdown...")

    try:
        # Notify connected clients and give them a moment to receive the message.
        # Skipped when nobody is connected: the grace period is only there for
        # clients, and paying it unconditionally made every lifespan-backed test
        # spend a fixed second in teardown.
        if _has_connected_socket_clients():
            await sio.emit(
                SocketEvents.SERVER_SHUTDOWN,
                {
                    "message": "Server is shutting down. Please reconnect in a moment.",
                },
            )
            await asyncio.sleep(1.0)

        # Clean up all connections
        await connection_pool.clear_all()

        logger.info("Graceful shutdown complete")
    except Exception as e:
        logger.error(f"Error during shutdown: {e}", exc_info=True)


# ── Agent URL sync at startup ────────────────────────────────────────────────
# Maps env var → agent name seeded in migration 040.
_REMOTE_AGENT_ENV_MAP: dict[str, str] = {
    "VOICE_AGENT_URL": "voice-agent",
}


async def _sync_remote_agent_urls() -> None:
    """Update agent_url for system-owned remote agents from environment variables.

    Called once during startup so that migration-seeded placeholder URLs are
    replaced with the real service URLs configured in the environment.
    """

    session_factory = get_async_session_factory()
    async with session_factory() as db:
        for env_var, agent_name in _REMOTE_AGENT_ENV_MAP.items():
            url = os.environ.get(env_var)
            if not url:
                logger.debug("Skipping agent URL sync for %s (env %s not set)", agent_name, env_var)
                continue
            result = await db.execute(
                sa_text("""
                    UPDATE sub_agent_config_versions cv
                    SET agent_url = :url
                    FROM sub_agents sa
                    WHERE cv.sub_agent_id = sa.id
                      AND sa.name = :name
                      AND sa.owner_user_id = 'system'
                      AND cv.version = sa.default_version
                      AND cv.agent_url IS DISTINCT FROM :url
                """),
                {"url": url, "name": agent_name},
            )
            if result.rowcount:
                logger.info("Synced agent_url for '%s' → %s", agent_name, url)
        await db.commit()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Lifespan context manager for startup and shutdown events."""
    # Startup
    logger.info("Application starting up...")

    # Sign-in links (scheduler refusals, held-subscription notices) and the catalog
    # connect callback are built from FRONTEND_URL. Its default is the local console, a
    # dead link anywhere else, so a deployment must say where its console is.
    if not config.is_local() and not os.getenv("FRONTEND_URL"):
        raise RuntimeError("FRONTEND_URL must be set to the console's public URL outside local development")

    # Keep per-ASGI-message and transaction-bookkeeping spans out of the trace
    # export. Runs here, not at import: the injected auto-instrumentation must
    # already have built the tracer provider we wrap.
    from ringier_a2a_sdk.telemetry.span_filter import install_span_export_filter

    install_span_export_filter()

    # Initialize PostgreSQL database connection
    await init_db()
    logger.info("PostgreSQL database initialized")

    # Initialize docstore connection (for playbook management)
    await init_docstore()

    # Sync system-owned remote agent URLs from environment variables
    await _sync_remote_agent_urls()

    # Initialize services and store in app.state
    await initialize_services(app)
    logger.info("Services initialized")

    # Start scheduler engine
    await app.state.scheduler_engine.start()

    # Start outbound SCIM nightly full-sync (if enabled)
    if config.outbound_scim.nightly_sync_enabled and hasattr(app.state, "outbound_scim_push_service"):
        app.state.outbound_scim_push_service.start_nightly_sync(
            hour_utc=config.outbound_scim.nightly_sync_hour_utc,
        )

    # Start internal cost logger for catalog sync cost tracking
    from console_backend.services.llm_cost_tracking import _internal_cost_logger

    if _internal_cost_logger is not None:
        await _internal_cost_logger.start()
        logger.info("Internal cost logger started")

    # Start connection pool cleanup task
    connection_pool.start_cleanup_task()
    logger.info("Connection pool cleanup task started")

    # Periodic sweep of expired StoredSessions. get_session refuses expired rows,
    # but only this physically removes them — without it, token-minted embedded
    # sessions (one per socket connect that misses a clean disconnect) accumulate.
    async def _session_sweep_loop() -> None:
        while True:
            try:
                await app.state.session_service.destroy_expired_sessions()
            except Exception:  # noqa: BLE001 — the sweep must never die
                logger.exception("Expired-session sweep failed")
            await asyncio.sleep(3600)

    app.state.session_sweep_task = asyncio.create_task(_session_sweep_loop())
    logger.info("Expired-session sweep task started")

    # Embed bindings (ADR-0006): keep bound sub-agents in sync with their hosts. The first
    # pass runs immediately so a fresh pod serves the current definition before the first
    # embedded turn; one bad host cannot kill the loop.
    async def _embed_sync_loop() -> None:
        while True:
            try:
                await app.state.embed_binding_service.sync_all()
            except Exception:  # noqa: BLE001 — the loop must never die
                logger.exception("Embed binding sync pass failed")
            await asyncio.sleep(config.embed_sync_interval_seconds)

    app.state.embed_sync_task = asyncio.create_task(_embed_sync_loop())
    logger.info("Embed binding sync task started")

    # LiteLLM tool keys (ADR-0018 Amendment 1): project committed policy changes, carry out
    # revocations, reconcile every key periodically. Only when TOOL_GATEWAYS lists litellm.
    tool_access = getattr(app.state, "tool_access_service", None)
    if tool_access is not None and tool_access.enabled:
        app.state.tool_access_task = asyncio.create_task(
            tool_access.run_forever(
                interval_seconds=config.mcp_gateway.litellm_projection_interval_seconds,
                reconcile_interval_seconds=config.mcp_gateway.litellm_reconcile_interval_seconds,
            )
        )
        logger.info("LiteLLM tool-key projector started")

    # Start the MCP StreamableHTTP session manager (streaming SSE transport mounted
    # at /mcp). Its run() context owns the background task that services /mcp requests.
    # A fresh instance is created here each startup because run() can only be entered
    # once per instance; the /mcp mount delegate reads it back off app.state.
    app.state.mcp_session_manager = StreamableHTTPSessionManager(
        app=mcp.server,
        json_response=False,  # SSE so intermediate keepalive notifications stream
        # Stateless: no Mcp-Session-Id required, so a bare `POST tools/list` (the
        # orchestrator's raw-bytes catalogue fast path) is served, and requests are not
        # pinned to one ECS task behind the ALB. Progress/keepalive notifications still
        # stream on the calling request's SSE response; we never push notifications
        # between requests, so nothing depends on session state.
        stateless=True,
    )
    app.state.mcp_sm_stack = AsyncExitStack()
    await app.state.mcp_sm_stack.enter_async_context(app.state.mcp_session_manager.run())
    logger.info("MCP StreamableHTTP session manager started")
    # The MCP front door for outside chat clients (ADR-0018 point 9), its own transport.
    app.state.front_door_session_manager = front_door_mcp.session_manager()
    await app.state.mcp_sm_stack.enter_async_context(app.state.front_door_session_manager.run())

    logger.info("Application startup complete")

    yield

    # Shutdown - called automatically when Uvicorn receives SIGTERM/SIGINT
    logger.info("Application shutting down...")
    if hasattr(app.state, "session_sweep_task"):
        app.state.session_sweep_task.cancel()
    if hasattr(app.state, "embed_sync_task"):
        app.state.embed_sync_task.cancel()
    if hasattr(app.state, "tool_access_task"):
        app.state.tool_access_task.cancel()
    if hasattr(app.state, "litellm_key_client"):
        await app.state.litellm_key_client.aclose()
    if hasattr(app.state, "mcp_sm_stack"):
        await app.state.mcp_sm_stack.aclose()
        logger.info("MCP StreamableHTTP session manager stopped")
    if hasattr(app.state, "scheduler_engine"):
        await app.state.scheduler_engine.stop()
        logger.info("Scheduler engine stopped")
    if hasattr(app.state, "outbound_scim_push_service"):
        await app.state.outbound_scim_push_service.stop_nightly_sync()
        logger.info("Outbound SCIM nightly sync stopped")
    if _internal_cost_logger is not None:
        await _internal_cost_logger.shutdown()
        logger.info("Internal cost logger stopped")
    await shutdown_handler()
    await cleanup_services(app)
    await close_docstore()
    await close_db()
    logger.info("Application shutdown complete")


app = FastAPI(
    lifespan=lifespan,
    docs_url="/api/v1/docs",
    redoc_url="/api/v1/redoc",
    openapi_url="/api/v1/openapi.json",
)


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """Log all unhandled exceptions that would otherwise produce a silent 500."""
    logger.error(
        "Unhandled exception on %s %s: %s",
        request.method,
        request.url.path,
        exc,
        exc_info=exc,
    )
    return JSONResponse(status_code=500, content={"detail": "Internal Server Error"})


# Add ProxyHeadersMiddleware to properly handle X-Forwarded-* headers from load balancers
# This ensures request.url_for generates URLs with the correct scheme (https) when behind a proxy
if not config.is_local():
    app.add_middleware(ProxyHeadersMiddleware)

# CORS origins — ONE list shared by the REST API (CORSMiddleware, here) and
# Socket.IO (cors_allowed_origins, below). The two used to be maintained
# separately and disagreed: deployed Socket.IO only accepted the console's own
# BASE_DOMAIN, so any embed-sdk host (Embedded Nannos, ADR-0004) was rejected
# with "not an accepted origin" before auth even ran.
#
# Composition:
#  - local: the localhost dev frontends (console backend/5173, cockpit 3000)
#  - deployed: the console's own domain (same-origin console-frontend needs no
#    CORS, but Socket.IO checks the Origin header on every handshake)
#  - ALL environments: + CORS_ALLOWED_CHAT_ORIGINS (from env; exact origins and
#    `*` wildcard patterns, see console_backend.cors_origins) for chat front-ends
#    such as the embed SDK in the cockpit, which connect cross-origin with bearer
#    tokens (ADR-0002/0004).
if config.is_local():
    # The backend's own port is overridable (CONSOLE_BACKEND_PORT) for when
    # something else already holds the default.
    _local_api_port = os.getenv("CONSOLE_BACKEND_PORT", "5001")
    cors_origins = [
        f"http://localhost:{_local_api_port}",
        f"http://127.0.0.1:{_local_api_port}",
        f"https://localhost:{_local_api_port}",
        f"https://127.0.0.1:{_local_api_port}",
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        # Embedded Nannos: the cockpit frontend (guinea-pig host) runs on :3000
        # and mounts the chat widget cross-origin against this backend.
        "http://localhost:3000",
        "http://127.0.0.1:3000",
    ]
else:
    cors_origins = [f"https://{os.environ['BASE_DOMAIN']}"]
chat_origins = parse_origin_allowlist(config.cors_allowed_chat_origins)
cors_origins += [o for o in chat_origins.exact if o not in cors_origins]


def _is_allowed_origin(origin: str | None, environ: dict[str, Any] | None = None) -> bool:
    """Single origin decision for both CORS layers: exact list or a wildcard pattern."""
    return bool(origin) and (origin in cors_origins or chat_origins.is_allowed(origin))


# REST CORS: registered in EVERY environment — the embed widget's REST legs
# (sub-agent lookup, conversations, feedback, uploads) are cross-origin wherever
# the host page lives, production included. Starlette echoes the REQUESTING origin
# back (never `*`), which credentials mode requires (the ALB affinity cookie rides
# on these requests) — so wildcard patterns are safe: they only widen which
# origins get echoed, e.g. per-PR cockpit environments.
app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_origin_regex=chat_origins.regex,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Add Starlette's SessionMiddleware for OAuth state management
# This is required by Authlib to store temporary OAuth state during login,
# and by the catalog Google OAuth connect flow.
app.add_middleware(
    SessionMiddleware,
    secret_key=config.secret_key,
    session_cookie=config.oauth_state_cookie_name,
    max_age=600,  # OAuth state expires in 10 minutes
    same_site="lax",
    https_only=not config.is_local(),
    path="/api/v1/",
)

# Add custom session middleware to load user from cookies
# Services are accessed from app.state (populated during lifespan startup)
app.add_middleware(CustomSessionMiddleware)

app.include_router(auth_router)
app.include_router(broker_router)
app.include_router(broker_client_router)
app.include_router(connection_router)
app.include_router(admin_connection_server_router)
app.include_router(tool_gateway_router)
app.include_router(admin_tool_access_router)
app.include_router(admin_mcp_server_router)
app.include_router(admin_front_door_router)
app.include_router(conversation_router)
app.include_router(message_router)
app.include_router(file_router)
app.include_router(mcp_router)
app.include_router(secrets_router)
app.include_router(sub_agent_router)
app.include_router(admin_user_router)
app.include_router(admin_group_router)
app.include_router(admin_mcp_gateway_server_access_router)
app.include_router(admin_audit_router)
app.include_router(group_router)
app.include_router(usage_router)
app.include_router(analytics_router)
app.include_router(rate_card_router)
app.include_router(admin_model_gateway_router)
app.include_router(admin_budget_router)
app.include_router(admin_system_status_router)
app.include_router(models_router)
app.include_router(notification_router)
# Scheduler router MUST be registered before FastApiMCP instantiation below
app.include_router(scheduler_router)
app.include_router(delivery_channel_router)
app.include_router(catalog_router)
# The MCP router goes first: both share the /api/v1/bug-reports prefix, and the REST
# router owns GET "/{report_id}", which would otherwise match "/mcp-list" and answer 404
# for a report id of "mcp-list". FastAPI resolves in registration order, and going first
# shadows nothing of the REST router because every MCP path is distinguished by a literal
# segment the REST paths do not have: "mcp-create"/"mcp-list" at the collection level, and
# a "mcp-"-prefixed tail on the item-level ones ("/{report_id}/mcp-status" cannot capture
# "/{report_id}/status").
app.include_router(bug_report_mcp_router)
app.include_router(bug_report_router)
# web_search MCP tool (console_web_search) — must be registered before FastApiMCP below.
app.include_router(web_search_mcp_router)
# Web grounding MCP tools (console_web_query / console_web_fetch), hidden unless enabled.
app.include_router(web_grounding_mcp_router)
app.include_router(feedback_router)
app.include_router(playbook_router)
app.include_router(skills_registry_router)
app.include_router(skill_activations_router)
app.include_router(tool_risk_router)
# SCIM token management (always available for admins)
app.include_router(scim_token_router)
# SCIM 2.0 provisioning endpoints
app.include_router(scim_router)
# Outbound SCIM endpoint management (push provisioning to external IdPs)
app.include_router(outbound_scim_router)
app.include_router(voice_agent_router)

# Socket.IO reuses the SAME `cors_origins` list built next to the CORSMiddleware
# registration above — keeping REST and socket origin policy in lockstep (they
# drifted apart before, which broke embed-sdk hosts on deployed environments).

# Create FastAPI-MCP server without auth_config
# Authentication is handled by individual tool endpoints via require_auth_or_bearer_token
# The MCP protocol handshake doesn't require authentication - only tool calls do
mcp = FastApiMCP(
    app,
    include_tags=["MCP"],
    # FastApiMCP only forwards allowlisted headers to the underlying route (default: authorization).
    # x-nannos-context carries the caller's cost-attribution (conversation_id, …) the orchestrator
    # stamps on each console MCP call — forward it so console_web_search / console_create_bug_report
    # can read it (see services.forwarded_attribution). Without this it's silently stripped.
    headers=["authorization", "x-nannos-context"],
)
# The console tool listing (mcp_router) reads each tool's input schema from here.
app.state.console_mcp = mcp

# Override list_tools handler to hide triage-only tools from users without triage capability.
# fastapi-mcp registers a static handler that returns all tools unconditionally.
# We re-register it to inspect the request's bearer token and filter accordingly.
_TRIAGE_ONLY_MCP_TOOLS = {
    "console_set_bug_report_external_link",
}


@mcp.server.list_tools()
async def _handle_list_tools() -> list:
    """Return MCP tools, hiding triage-only tools from users without triage capability."""
    from console_backend.config import config as app_config
    from console_backend.services.web_grounding import hidden_console_tools

    hidden = hidden_console_tools(app_config.web_grounding)
    all_tools = [t for t in mcp.tools if t.name not in hidden]
    try:
        ctx = mcp.server.request_context
        http_request = getattr(ctx, "request", None)
        if http_request is None:
            return all_tools

        auth_header = getattr(http_request, "headers", {}).get("authorization", "")
        if not auth_header.startswith("Bearer "):
            return all_tools

        token = auth_header.split(" ", 1)[1]
        from console_backend.utils.jwt_validators import validate_console_bearer

        # The same rule as every Bearer path (an MCP listing): a token refused there shows
        # nothing here beyond what any caller sees.
        payload = await validate_console_bearer(token, route="/mcp")
        sub = payload.get("sub")
        if not sub:
            return all_tools

        # Look up user role to check triage capability
        from console_backend.authorization import check_capability
        from console_backend.db import get_async_session_factory

        async with get_async_session_factory()() as db:
            result = await db.execute(
                sa_text("SELECT role, is_administrator FROM users WHERE sub = :sub"),
                {"sub": sub},
            )
            row = result.first()
            if row:
                user_role, is_admin = row[0], row[1]
                if is_admin:
                    return all_tools
                has_triage = check_capability(user_role, "bug_reports", "triage") or check_capability(
                    user_role, "bug_reports", "triage.admin"
                )
                if has_triage:
                    return all_tools

        # User lacks triage capability — hide triage-only tools
        return [t for t in all_tools if t.name not in _TRIAGE_ONLY_MCP_TOOLS]
    except Exception:
        # On any error (no context, invalid token, etc.), return all tools
        # The endpoint-level RBAC check is the real security gate
        logger.debug("MCP list_tools: could not determine user role, returning all tools", exc_info=True)
        return all_tools


# Wrap tool execution with a progress-notification keepalive so long-running tools
# (e.g. console_web_search) don't trip the ALB idle timeout → 504 on the /mcp connection.
# fastapi_mcp's handle_call_tool calls self._execute_api_tool; shadowing it on the instance
# routes every tool call through the keepalive. See utils.mcp_keepalive for why progress
# notifications (rather than raw whitespace) are the signal that reaches the ALB here.
#
# The shadow targets a *private* fastapi_mcp attribute; if a future upgrade renames or
# inlines it the keepalive would silently no-op and the /mcp 504s would return with no
# error. Fail loudly at import instead so the regression is caught on upgrade.
assert hasattr(mcp, "_execute_api_tool"), (
    "fastapi_mcp no longer exposes `_execute_api_tool`; the MCP keepalive shadow is broken "
    "and /mcp will 504 on long tool calls. Re-wire after the fastapi_mcp upgrade."
)
_original_execute_api_tool = mcp._execute_api_tool


async def _execute_api_tool_with_keepalive(*args: Any, **kwargs: Any) -> Any:
    return await with_progress_keepalive(_original_execute_api_tool(*args, **kwargs), mcp.server)


mcp._execute_api_tool = _execute_api_tool_with_keepalive


# Mount the MCP server over a *streaming* StreamableHTTP transport.
#
# We deliberately do NOT use mcp.mount_http(): fastapi_mcp's handle_fastapi_request
# buffers the whole ASGI response and returns it as one Response only after the tool
# call finishes — so the keepalive notifications above never reach the wire and the
# ALB still times out (→ 504 ExceptionGroup on /mcp). Mounting the SDK's session
# manager as a native ASGI app with json_response=False instead lets each progress/
# log notification flush as an SSE event as it is produced, keeping the connection
# alive.
#
# The StreamableHTTPSessionManager instance is created per-startup inside the lifespan
# (its run() context can only be entered once per instance — a module-level singleton
# would raise RuntimeError the second time the lifespan runs, e.g. every test after the
# first, or under `uvicorn --reload`). The delegate resolves the live manager off the
# app on each request via scope["app"], which Starlette sets to the root app.
async def _mcp_streamable_asgi(scope: Scope, receive: Receive, send: Send) -> None:
    session_manager: StreamableHTTPSessionManager = scope["app"].state.mcp_session_manager
    await session_manager.handle_request(scope, receive, send)


# The MCP front door for outside chat clients (ADR-0018 point 9) at /mcp/front-door, with
# its OAuth protected-resource metadata. Registered BEFORE the /mcp mount, which would
# otherwise take /mcp/front-door as one of its own paths.
front_door_mcp = FrontDoorMcp()
app.router.routes.extend(front_door_mcp.routes())
app.mount("/mcp", _mcp_streamable_asgi)
# Initialize Socket.IO server with optimized settings.
# NOTE: no cross-node client_manager (Redis/pub-sub) — conversation rooms, active_tasks,
# and the in-memory turn buffers are per-process. Stream resume and the one-turn-per-
# conversation guard therefore assume a client's reconnect lands on the SAME pod (session
# affinity). Scaling to multiple replicas without affinity + a cross-pod adapter would make
# a reconnect that lands elsewhere see an empty snapshot and could start a second turn on
# the same orchestrator thread. Cross-pod coordination is planned (Postgres lease-lock).
sio = socketio.AsyncServer(
    async_mode="asgi",
    # A callable, so wildcard patterns apply here too: engineio asks per handshake
    # and echoes only the requesting origin when we say yes.
    cors_allowed_origins=_is_allowed_origin,
    compression_threshold=1024,  # Compress messages larger than 1KB
    max_http_buffer_size=10_000_000,  # 10MB max payload size
)

# Attach a reference to app so Socket.IO handlers can access app.state
# This allows Socket.IO event handlers to access services, even though is an unconventional pattern
# this should be safe in our setup.
sio.app_instance = app  # type: ignore[attr-defined]

# Initialize Socket notification manager for real-time scheduler notifications
socket_notification_manager = SocketNotificationManager(sio)
# Store in app.state for access by services
app.state.socket_notification_manager = socket_notification_manager

# Track active send_message tasks for cancellation: "{sid}:{context_id}" → ActiveTaskInfo


@dataclass
class ActiveTaskInfo:
    """Tracks an active A2A streaming task."""

    asyncio_task: asyncio.Task[Any]
    a2a_client: Client | None = None
    a2a_task_id: str | None = None
    # The connection that started the turn. The turn is keyed by conversation (so it
    # survives that connection dropping and can be steered/cancelled from any later
    # connection), but its httpx/A2A client belongs to origin_sid's connection-pool
    # entry — so deferred cleanup must keep that entry alive until the task finishes.
    origin_sid: str | None = None


# Active turns keyed by conversation_id (== A2A context_id): a turn is owned by the
# conversation, not the connection, so a reconnected client can steer/cancel it and
# at most one turn runs per conversation (a concurrent send becomes steering).
active_tasks: dict[str, ActiveTaskInfo] = {}

# Buffer for accumulating streaming artifact chunks per conversation.
# Keyed by context_id. Chunks are assembled here and persisted as a
# single message when the completion status arrives.
# Intermediate output (with urn:nannos:a2a:intermediate-output:1.0 extensions) are NOT accumulated.
_streaming_buffers: dict[str, str] = {}

# The answer text this turn already persisted from the assembled streaming
# artifact, keyed by context_id. Read by _repeats_persisted_answer to drop a
# terminal status that merely re-sends the same answer. Cleared with the rest of
# the turn state.
_persisted_answer: dict[str, str] = {}

# Detached work that must outlive the turn that started it (conversation titling).
# asyncio keeps no strong reference to a bare create_task, so a task can be
# garbage-collected mid-flight; holding it here until it completes is the fix.
_background_tasks: set[asyncio.Task] = set()


def _spawn_background(coro, *, name: str) -> None:
    """Run a coroutine detached from the caller, keeping it alive to completion."""
    task = asyncio.create_task(coro, name=name)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


# Conversations whose titling task is running right now (see the trigger).
_titling_in_flight: set[str] = set()


async def _title_conversation(conversation_id: str, user_id: str, answer: str) -> None:
    """Name a conversation after the answer just given — detached from the turn."""
    try:
        await maybe_summarize_conversation(
            sio.app_instance.state.conversation_service,  # type: ignore[attr-defined]
            conversation_id,
            user_id,
            answer=answer,
            on_stored=_conversation_title_notifier(conversation_id),
        )
    finally:
        _titling_in_flight.discard(conversation_id)


def _answer_text_of(response_data: dict[str, Any]) -> str:
    """The assistant text carried by a turn-ending event, or ''.

    Covers the shape the streaming buffer does not: a final answer riding a
    status message (`status.message.parts`), which is how a fallback answer and a
    non-streamed reply arrive.
    """
    status = response_data.get("status")
    message = status.get("message") if isinstance(status, dict) else None
    parts = message.get("parts") if isinstance(message, dict) else None
    if not isinstance(parts, list):
        return ""
    return "\n".join(
        part["text"] for part in parts if isinstance(part, dict) and isinstance(part.get("text"), str)
    ).strip()


def _repeats_persisted_answer(response_data: dict[str, Any], context_id: str) -> bool:
    """Whether this status merely re-sends the answer this turn already stored.

    The A2A contract lets a terminal status carry the final answer, and a
    well-behaved agent leaves it out once the answer has streamed in full (see the
    orchestrator's _close_streaming_artifact_and_respond). But console-backend
    talks to agent cards it does not own, so the repeat still arrives — and it used
    to be stored as a second row under its own id, which made a reloaded
    conversation show one answer as two bubbles. Drop it here, the same way the
    live path already drops it on the wire.

    Only a PLAIN-TEXT message can be a repeat. A structured payload (a HITL
    approval, a client action) carries data parts or extensions that the widget
    needs to be restored on reload, so it is stored even when its description
    happens to echo the answer.
    """
    stored = _persisted_answer.get(context_id)
    if not stored or response_data.get("kind") != "status-update":
        return False
    status = response_data.get("status")
    message = status.get("message") if isinstance(status, dict) else None
    if not isinstance(message, dict) or message.get("extensions"):
        return False
    parts = message.get("parts")
    if not isinstance(parts, list) or not parts:
        return False
    if any(not (isinstance(part, dict) and isinstance(part.get("text"), str)) for part in parts):
        return False
    echoed = _answer_text_of(response_data)
    # Equal, or shorter and a prefix: adds nothing that is not already stored. A
    # text that EXTENDS what was stored is new content and must be kept.
    return bool(echoed) and stored.startswith(echoed)


def _conversation_title_notifier(conversation_id: str):
    """Push a freshly written title/summary to everyone viewing the conversation.

    The name lands a second or two after the answer, so without this push the
    panel would keep showing the first-message placeholder until its next list
    load. Room-targeted, so other tabs and surfaces update too.
    """

    async def notify(title: str, summary: str) -> None:
        await sio.emit(
            SocketEvents.CONVERSATION_UPDATED,
            {"conversationId": conversation_id, "title": title, "summary": summary},
            to=_conversation_room(conversation_id),
        )

    return notify

# Buffer for accumulating intermediate-output chunks (sub-agent thoughts) per conversation.
# Keyed by "{context_id}:{agent_name}". Persisted when the conversation turn ends
# (terminal status or main artifact last_chunk) so reasoning blocks survive page reload.
_intermediate_buffers: dict[str, str] = {}
# First-chunk arrival time per intermediate buffer key. Buffers are flushed at
# turn-end, but persisting them with this real start time (not turn-end) keeps
# reload ordering aligned with how the thoughts streamed live.
_intermediate_buffer_ts: dict[str, datetime] = {}

# Pending interactive prompt (HITL / feedback-request) per conversation, keyed by
# context_id. Captured when the orchestrator asks for input and cleared when the turn
# ends, so a client that (re)subscribes mid-turn can restore a prompt that arrived
# while it was disconnected — otherwise the turn would hang waiting on input the user
# never saw. Value is the raw agent_response payload of the prompt event.
_pending_interactions: dict[str, dict[str, Any]] = {}


_tracer = otel_trace.get_tracer("console-backend.chat")


def _describe_agent_response(response_data: dict) -> str:
    """One log line per agent event: ids, state and the SHAPE of its parts, never their content.

    The full JSON used to be logged here, which put tool arguments and form values the
    assistant handled (a phone number, a secret's name and description) in the log.
    """
    status = response_data.get("status") or {}
    message = status.get("message") or {}
    parts = list(message.get("parts") or [])
    for artifact in [response_data.get("artifact")] + list(response_data.get("artifacts") or []):
        if isinstance(artifact, dict):
            parts += list(artifact.get("parts") or [])
    kinds: dict[str, int] = {}
    text_chars = 0
    for part in parts:
        if not isinstance(part, dict):
            continue
        if "text" in part:
            kind = "text"
        elif "data" in part:
            kind = "data"
        else:
            kind = "file" if ("file" in part or "url" in part or "raw" in part) else "other"
        kinds[kind] = kinds.get(kind, 0) + 1
        if kind == "text":
            text_chars += len(part.get("text") or "")
    shape = ",".join(f"{k}:{n}" for k, n in sorted(kinds.items())) or "none"
    return (
        f"kind={response_data.get('kind')} id={response_data.get('id')} context={response_data.get('contextId')} "
        f"state={status.get('state')} parts={shape} text_chars={text_chars} "
        f"validation_errors={len(response_data.get('validation_errors') or [])}"
    )


def _xray_trace_id(span: otel_trace.Span) -> str | None:
    """OTel trace id in the form X-Ray search expects: ``1-<8 hex>-<24 hex>``.

    X-Ray splits the 128-bit id into a 32-bit epoch prefix and a 96-bit
    remainder; ``batch-get-traces`` and the console only accept that dashed
    form, so logging the raw 32-hex id would leave a manual conversion between
    a log line and the trace it points at.
    """
    context = span.get_span_context()
    if not context.trace_id:
        return None
    raw = format(context.trace_id, "032x")
    return f"1-{raw[:8]}-{raw[8:]}"


def _traced_chat_message(handler):  # type: ignore[no-untyped-def]
    """Start a NEW trace for every incoming chat message.

    Messages arrive as events on one long-lived socket.io connection, which HTTP
    auto-instrumentation cannot see — without this, a turn is invisible and the
    orchestrator's spans hang in a trace of their own. The span is a fresh root
    on purpose: parenting to the connection would merge every message of a
    session into one giant trace. It stays current for the whole handler (which
    awaits the full turn), so the auto-instrumented httpx call to the
    orchestrator becomes a child and carries the trace context downstream.
    Without the injected OTel agent (local dev, tests) this is a no-op.

    The [TRACE] log line is the durable half of this. A trace can go missing —
    the ids below ride in span METADATA, which X-Ray does not index (custom
    annotations need Transaction Search, currently off), so a conversation id
    cannot be searched for; and a root segment exported only when the turn ends
    is the first casualty when a span-heavy turn overruns the export pipeline.
    Emitting the pairing to logs makes conversation → trace a Logs Insights
    query that holds even when the segment never arrives:

        fields @timestamp, log
        | filter log like "<conversation-id>" and log like "[TRACE]"
        | sort @timestamp asc
    """

    @functools.wraps(handler)
    async def wrapper(sid: str, json_data: dict[str, Any]) -> Any:
        no_parent = otel_trace.set_span_in_context(otel_trace.INVALID_SPAN)
        # Attributes must be set at span CREATION: the sampler only sees these,
        # not ones added later. "nannos.chat" is the hook for the X-Ray sampling
        # rule that keeps every chat turn (the default rule keeps only ~5%, and
        # an unsampled root drops the orchestrator's whole trace with it).
        attributes: dict[str, str] = {"nannos.chat": "true"}
        conversation_id = ""
        message_id = ""
        if isinstance(json_data, dict):
            conversation_id = str(json_data.get("conversationId", ""))
            message_id = str(json_data.get("id", ""))
            attributes["nannos.conversation_id"] = conversation_id
            attributes["nannos.message_id"] = message_id
        event = handler.__name__.removeprefix("handle_")
        with _tracer.start_as_current_span(
            event,
            context=no_parent,
            kind=otel_trace.SpanKind.SERVER,
            attributes=attributes,
        ) as span:
            # Logged at the START of the turn on purpose: a turn that never
            # finishes (crash, disconnect, timeout) is exactly the one worth
            # finding, and an end-only line would not exist for it.
            trace_id = _xray_trace_id(span)
            logger.info(
                f"[TRACE] {event} start conversation={conversation_id or '-'} "
                f"message={message_id or '-'} trace_id={trace_id or 'unsampled'}"
            )
            started = time.monotonic()
            outcome = "ok"
            try:
                return await handler(sid, json_data)
            except BaseException as exc:  # noqa: BLE001 - re-raised; only labels the log line
                # BaseException, not Exception: a cancelled turn (client gone,
                # shutdown) is the common non-ok ending here.
                outcome = type(exc).__name__
                raise
            finally:
                logger.info(
                    f"[TRACE] {event} end conversation={conversation_id or '-'} "
                    f"message={message_id or '-'} trace_id={trace_id or 'unsampled'} "
                    f"outcome={outcome} duration_s={time.monotonic() - started:.3f}"
                )

    return wrapper


def _conversation_room(conversation_id: str) -> str:
    """Socket.IO room name carrying a conversation's live stream.

    Delivery is keyed by conversation_id (not the ephemeral connection), so a client
    that reconnects/reloads (new sid) resumes the stream by rejoining this room, and
    multiple tabs on the same conversation all receive it.
    """
    return f"conversation:{conversation_id}"


def _accumulate_reply_buffer(context_id: str, response_data: dict[str, Any]) -> int | None:
    """Append an orchestrator-reply artifact chunk to the resumable buffer; return the new length.

    Runs BEFORE the chunk is emitted so a client subscribing mid-stream gets a snapshot
    consistent with the live chunks: the returned offset (cumulative reply length) is
    attached to the emitted chunk as ``turnOffset``, and the client drops any chunk whose
    ``turnOffset`` is already covered by its snapshot. Only orchestrator content is
    buffered — intermediate (sub-agent) output is handled separately and is best-effort
    on resume. Returns None when the event is not a resumable reply chunk.
    """
    if not context_id or response_data.get("kind") != "artifact-update":
        return None
    artifact = response_data.get("artifact", {})
    if not isinstance(artifact, dict):
        return None
    if "urn:nannos:a2a:intermediate-output:1.0" in artifact.get("extensions", []):
        return None
    parts = artifact.get("parts", [])
    chunk_text = "".join(p.get("text", "") for p in parts if isinstance(p, dict) and p.get("text"))
    # Always update on an artifact chunk (even empty, e.g. the final last_chunk) so the
    # offset is defined for every emitted reply chunk.
    _streaming_buffers[context_id] = _streaming_buffers.get(context_id, "") + chunk_text
    return len(_streaming_buffers[context_id])


def _clear_turn_state(context_id: str, *, preserve_pending_interaction: bool = False) -> None:
    """Drop all in-memory turn state for a conversation.

    Called from the single turn exit point (handle_send_message's finally) so the state
    is cleared on EVERY termination path — normal completion, cancel, and error — not only
    the turn-ending event inside _process_a2a_response. Without this, a cancelled or
    errored turn leaves residue in these dicts and _has_active_turn reports the
    conversation as permanently in-flight (stale snapshot / stuck spinner on reload).

    preserve_pending_interaction: keep the pending HITL prompt. A turn that ends in
    input-required closes the A2A stream (LangGraph interrupt), so this teardown runs
    right after the prompt was captured — wiping it here would make the pendingHitl
    snapshot-restore impossible. The prompt is instead cleared when the user's answer
    starts the next turn (handle_send_message) or when a later turn ends without asking.
    """
    _streaming_buffers.pop(context_id, None)
    _persisted_answer.pop(context_id, None)
    if not preserve_pending_interaction:
        _pending_interactions.pop(context_id, None)
    prefix = f"{context_id}:"
    for key in [k for k in _intermediate_buffers if k.startswith(prefix)]:
        _intermediate_buffers.pop(key, None)
        _intermediate_buffer_ts.pop(key, None)


def _pending_input_required(context_id: str) -> bool:
    """Whether the stored pending interaction is an input-required (HITL) prompt.

    Feedback-requests are mid-stream events whose turn keeps running; only an
    input-required prompt legitimately outlives its turn's stream (the interrupt
    closes the stream while the conversation waits on the user's answer).
    """
    pending = _pending_interactions.get(context_id)
    if not pending:
        return False
    status = pending.get("status", {})
    state = _short_state_name(status.get("state")) if isinstance(status, dict) else None
    return state == "input-required"


# ==============================================================================
# Active Task Helpers
# ==============================================================================


# Map v1.0 protobuf TaskState names -> the short state strings that the backend's
# turn-ending / persistence control-flow is keyed against. The frontend handles raw
# v1.0 states natively (so we no longer rewrite the outbound payload); this is used
# only to normalize states for internal branching below.
_SHORT_STATE_NAMES: dict[str, str] = {
    "TASK_STATE_SUBMITTED": "submitted",
    "TASK_STATE_WORKING": "working",
    "TASK_STATE_COMPLETED": "completed",
    "TASK_STATE_FAILED": "failed",
    "TASK_STATE_CANCELED": "canceled",
    "TASK_STATE_INPUT_REQUIRED": "input-required",
    "TASK_STATE_REJECTED": "rejected",
    "TASK_STATE_AUTH_REQUIRED": "auth-required",
    "TASK_STATE_UNSPECIFIED": "unknown",
}


def _short_state_name(state: Any) -> Any:
    """Normalize a v1.0 ProtoJSON TaskState name to its short form."""
    return _SHORT_STATE_NAMES.get(state, state) if isinstance(state, str) else state


def _extract_a2a_task_id(stream_result: Any) -> str | None:
    """Extract the A2A task_id from a StreamResponse, if present.

    A2A v1.0+ yields StreamResponse objects whose `payload` oneof is one of
    {task, message, status_update, artifact_update}.
    """
    payload = stream_result.WhichOneof("payload")
    if payload is None:
        return None
    event = getattr(stream_result, payload)
    # status_update / artifact_update / message carry task_id; a Task carries id.
    if payload == "task":
        return event.id or None
    return event.task_id or None


async def _cancel_active_task(task_info: ActiveTaskInfo, key: str, reason: str) -> None:
    """Cancel an active task via A2A protocol + asyncio cancellation.

    Sends tasks/cancel to the orchestrator (best-effort) for clean shutdown,
    then cancels the local asyncio task for immediate cleanup.
    """
    # Send A2A cancel_task if we have a task_id (best-effort, fire-and-forget)
    if task_info.a2a_task_id and task_info.a2a_client:
        try:
            logger.info(f"Sending A2A cancel_task for key={key} task_id={task_info.a2a_task_id} ({reason})")
            await task_info.a2a_client.cancel_task(CancelTaskRequest(id=task_info.a2a_task_id))
        except Exception:
            logger.warning(f"A2A cancel_task failed for key={key}", exc_info=True)

    # Cancel local asyncio task for immediate UI feedback
    if not task_info.asyncio_task.done():
        task_info.asyncio_task.cancel()
        logger.info(f"Cancelled asyncio task: key={key} ({reason})")


async def _deferred_connection_cleanup(sid: str) -> None:
    """Wait for all tasks started by a disconnected socket to finish, then clean up its connection."""
    while True:
        running = [
            info.asyncio_task
            for info in active_tasks.values()
            if info.origin_sid == sid and not info.asyncio_task.done()
        ]
        if not running:
            break
        # Wait for any one task to complete, then re-check
        await asyncio.wait(running, return_when=asyncio.FIRST_COMPLETED)

    # All tasks finished — safe to tear down the connection
    await connection_pool.remove(sid)
    logger.info(f"Deferred connection cleanup complete for {sid}")


# ==============================================================================
# Socket.IO Event Helpers
# ==============================================================================


async def _emit_debug_log(sid: str, event_id: str, log_type: str, data: Any) -> None:
    """Helper to emit a structured debug log event to the client."""
    await sio.emit(SocketEvents.DEBUG_LOG, {"type": log_type, "data": data, "id": event_id}, to=sid)


async def _flush_intermediate_buffers(
    context_id: str,
    messages_service: Any,
    user_id: str,
    task_id: str = "",
) -> None:
    """Persist accumulated intermediate-output buffers for a conversation.

    Flushes all agent thought buffers matching the context_id prefix,
    saving each as an artifact-update message with the intermediate-output
    extension so the frontend can reconstruct reasoning blocks from history.
    """
    prefix = f"{context_id}:"
    keys_to_flush = [k for k in _intermediate_buffers if k.startswith(prefix)]
    for buf_key in keys_to_flush:
        content = _intermediate_buffers.pop(buf_key)
        first_chunk_ts = _intermediate_buffer_ts.pop(buf_key, None)
        if not content.strip():
            continue
        agent_name = buf_key.split(":", 1)[1] if ":" in buf_key else "unknown"
        logger.info(
            f"[STREAMING] Persisting intermediate output ({len(content)} chars) from {agent_name} "
            f"for context {context_id}"
        )
        # Build a synthetic artifact-update payload with the intermediate-output extension
        # so reconstructTimelineFromMessage can reconstruct the reasoning block
        synthetic_payload = json.dumps(
            {
                "kind": "artifact-update",
                "artifact": {
                    "parts": [{"kind": "text", "text": content}],
                    "extensions": ["urn:nannos:a2a:intermediate-output:1.0"],
                    "metadata": {"agent_name": agent_name},
                },
            }
        )
        await messages_service.insert_message(
            conversation_id=context_id,
            user_id=user_id,
            role="assistant",
            parts=[{"kind": "text", "text": content}],
            task_id=task_id,
            state=TaskState.TASK_STATE_COMPLETED,
            kind="artifact-update",
            raw_payload=synthetic_payload,
            metadata={"agent_name": agent_name},
            created_at=first_chunk_ts,
        )


def _assembled_answer_payload(text: str, kind: str, state: str | None) -> str:
    """A stored payload for an answer the backend ASSEMBLED from stream chunks.

    No single wire frame carries it — each frame held a fragment — so these rows
    used to be the only ones persisted with an empty `raw_payload`. That made
    them unnameable in the dev wire log: with nothing to read, it fell back to
    its catch-all "event", so the assembled answer and its echo did not read as
    the pair they were. Mirrors the synthetic payload
    _flush_intermediate_buffers writes for sub-agent thoughts.
    """
    payload: dict[str, Any] = {
        "kind": kind,
        "artifact": {"parts": [{"kind": "text", "text": text}]},
        # Marks a payload the backend built, so nobody mistakes it for a frame
        # the agent actually sent.
        "assembledByConsole": True,
    }
    if state:
        payload["status"] = {"state": state}
    return json.dumps(payload)


async def _process_a2a_response(
    client_event: Any,
    sid: str,
    request_id: str,
    context_id: str | None = None,
    user_id: str | None = None,
) -> None:
    """Processes a response from the A2A client, validates it, and emits events.

     This function handles the incoming StreamResponse object,
     correlating it with the original request using the session ID and request

    Args:
    client_event: The event or message received.
    sid: The session ID associated with the original request.
    request_id: The unique ID of the original request.
    context_id: The context ID (conversation ID) from the original message request.
    user_id: The owning user's id, captured at Turn start. Used for persistence so
        the Turn's reply is saved even after the originating socket session is gone.
    """
    # The response payload 'event' (Task, Message, etc.) may have its own 'id',
    # which can differ from the JSON-RPC request/response 'id'. We prioritize
    # the payload's ID for client-side correlation if it exists.
    # A2A v1.0+: unwrap the StreamResponse oneof to the concrete event, and derive
    # the `kind` discriminator the downstream pipeline expects (protobuf events have
    # no `kind` field — the StreamResponse payload name is the discriminator).
    _KIND_BY_PAYLOAD = {
        "status_update": "status-update",
        "artifact_update": "artifact-update",
        "task": "task",
        "message": "message",
    }
    payload = client_event.WhichOneof("payload")
    event = getattr(client_event, payload) if payload else client_event

    response_id = getattr(event, "id", "") or getattr(event, "task_id", "") or request_id

    response_data = MessageToDict(event)
    response_data["kind"] = _KIND_BY_PAYLOAD.get(payload, "unknown")
    response_data["id"] = response_id
    # Emit raw v1.0 ProtoJSON (TASK_STATE_* states, flat parts) to the client — the
    # frontend handles these natively. States are normalized inline below only where
    # the backend's own turn-ending / persistence control-flow needs to branch on them.

    validation_errors = validate_message(response_data)
    response_data["validation_errors"] = validation_errors

    logger.info("Agent response: %s", _describe_agent_response(response_data))

    effective_context_id = context_id or response_data.get("contextId")
    # Deliver to the conversation room (keyed by conversation_id) so a reconnected or
    # multi-tab client receives the stream; fall back to the originating socket only when
    # there is no conversation context to route by.
    emit_target = _conversation_room(effective_context_id) if effective_context_id else sid

    # Accumulate the resumable reply buffer BEFORE emitting and tag the chunk with its
    # cumulative offset, so a client subscribing mid-stream dedupes live chunks against its
    # snapshot (accumulate-then-emit ⇒ every emitted chunk is already in the buffer).
    turn_offset = _accumulate_reply_buffer(effective_context_id, response_data) if effective_context_id else None
    if turn_offset is not None:
        response_data["turnOffset"] = turn_offset

    # EMIT IMMEDIATELY for real-time streaming - do this BEFORE database access
    # Artifact chunks with append=true need to appear on the client immediately
    is_streaming_chunk = response_data.get("kind") == "artifact-update" and response_data.get("append")
    if is_streaming_chunk:
        logger.info(
            f"[STREAMING] Emitting artifact chunk immediately: target={emit_target}, "
            f"append={response_data.get('append')}, last_chunk={response_data.get('lastChunk')}, context={effective_context_id}"
        )
        await sio.emit(SocketEvents.AGENT_RESPONSE, response_data, to=emit_target)
        await _emit_debug_log(sid, response_id, "artifact_chunk", response_data)
        # Don't return yet - we still need to accumulate for persistence below

    if effective_context_id:
        try:
            # Persist under the Turn's captured user_id: identity is bound to
            # (user_id, conversation_id) at Turn start, NOT to the ephemeral socket
            # session — which is destroyed on disconnect. This lets a Turn that
            # outlives its originating connection still persist its reply.
            # Ownership was verified once at Turn start (handle_send_message's
            # get_or_create gate) and cannot change mid-turn, so no per-event
            # re-check here — this runs on EVERY streamed chunk and a DB round-trip
            # per chunk would delay the forwarding pipeline.
            if user_id:
                messages_service = sio.app_instance.state.messages_service  # type: ignore[attr-defined]

                # Detect work-plan events via extensions on the status message
                status_message = (response_data.get("status") or {}).get("message") or {}
                message_extensions = status_message.get("extensions", []) if isinstance(status_message, dict) else []
                is_work_plan = "urn:nannos:a2a:work-plan:1.0" in message_extensions
                is_feedback_request = "urn:nannos:a2a:feedback-request:1.0" in message_extensions
                is_artifact_update = response_data.get("kind") == "artifact-update"
                is_artifact_append = is_artifact_update and response_data.get("append")
                # Handle both camelCase and snake_case, check explicitly for boolean value
                # Don't use 'or' because False would fallback to checking second field
                last_chunk_value = response_data.get("lastChunk")
                if last_chunk_value is None:
                    last_chunk_value = response_data.get("last_chunk")
                is_last_chunk = last_chunk_value is True

                # Extract status object early for use in multiple checks below
                status_obj = response_data.get("status", {})
                status_state = _short_state_name(status_obj.get("state")) if isinstance(status_obj, dict) else None

                # Capture a pending interactive prompt (HITL / feedback-request) so a client
                # that (re)subscribes mid-turn can restore a prompt that arrived while it was
                # disconnected — otherwise the turn hangs on input the user never saw. Kept in
                # memory keyed by conversation; cleared when the turn ends without asking.
                #
                # A message-less input-required is NOT a prompt: it means the agent already
                # delivered its whole answer as a streamed artifact and merely ended the turn
                # in that state. Capturing it would make the conversation report itself
                # in-flight forever and hand a reconnecting client an empty payload to replay.
                if is_feedback_request or (status_state == "input-required" and status_message):
                    _pending_interactions[effective_context_id] = response_data

                # Orchestrator reply chunks are accumulated into _streaming_buffers earlier
                # (see _accumulate_reply_buffer, before the emit) so the resumable snapshot
                # and the live chunk offsets stay consistent. Here we only accumulate
                # intermediate output (sub-agent thoughts), which is persisted at turn end
                # so reasoning blocks survive page reload. The FIRST artifact chunk has
                # append=False (it creates the artifact); it is buffered the same way.
                if is_artifact_update:
                    artifact = response_data.get("artifact", {})
                    artifact_metadata = artifact.get("metadata", {}) if isinstance(artifact, dict) else {}
                    # Detect intermediate output via extensions array on the artifact
                    artifact_extensions = artifact.get("extensions", []) if isinstance(artifact, dict) else []
                    is_intermediate_output = "urn:nannos:a2a:intermediate-output:1.0" in artifact_extensions

                    if is_intermediate_output:
                        # Accumulate intermediate output for persistence at turn end
                        parts = artifact.get("parts", []) if isinstance(artifact, dict) else []
                        chunk_text = "".join(p.get("text", "") for p in parts if isinstance(p, dict) and p.get("text"))
                        if chunk_text:
                            agent_name = artifact_metadata.get("agent_name", "unknown")
                            buf_key = f"{effective_context_id}:{agent_name}"
                            # Stamp the first chunk's arrival time so the flushed message
                            # keeps the real start time (reload ordering matches live).
                            if buf_key not in _intermediate_buffers:
                                _intermediate_buffer_ts[buf_key] = datetime.now(tz=timezone.utc)
                            _intermediate_buffers[buf_key] = _intermediate_buffers.get(buf_key, "") + chunk_text
                            logger.info(
                                f"[STREAMING] Intermediate output chunk ({len(chunk_text)} chars) from {agent_name}, "
                                f"buffer: {len(_intermediate_buffers[buf_key])} chars"
                            )

                # ── Flush buffers when the conversation turn ends ──
                # A turn ends when: last_chunk arrives (normal streaming completion),
                # or a non-streaming status indicates no more artifacts are coming.
                _TURN_ENDING_STATES = ("completed", "failed", "canceled", "input-required")
                is_turn_ending = is_last_chunk or (not is_artifact_append and status_state in _TURN_ENDING_STATES)

                safety_net_saved = False
                if is_turn_ending:
                    task_id = response_data.get("taskId", "")

                    # Flush intermediate-output buffers (sub-agent thoughts) BEFORE
                    # the final response so DB ordering matches logical order.
                    await _flush_intermediate_buffers(
                        effective_context_id,
                        messages_service,
                        user_id,
                        task_id=task_id,
                    )

                    # Flush main streaming buffer if present.
                    accumulated = _streaming_buffers.pop(effective_context_id, None)
                    if accumulated is not None:
                        if accumulated.strip():
                            if is_last_chunk:
                                # Normal completion: save assembled artifact content
                                logger.info(
                                    f"[STREAMING] Saving accumulated artifact content ({len(accumulated)} chars) "
                                    f"for context {effective_context_id}"
                                )
                                saved_msg = await messages_service.insert_message(
                                    conversation_id=effective_context_id,
                                    user_id=user_id,
                                    role="assistant",
                                    parts=[{"kind": "text", "text": accumulated}],
                                    task_id=task_id,
                                    state=TaskState.TASK_STATE_COMPLETED,
                                    kind="artifact-update",
                                    raw_payload=_assembled_answer_payload(
                                        accumulated, "artifact-update", status_state
                                    ),
                                )
                                # Inject persisted message_id into response so frontend
                                # can associate its msg-* placeholder with the real DB ID
                                response_data["persistedMessageId"] = saved_msg.message_id
                            else:
                                # Safety net: last_chunk never arrived (e.g. input-required,
                                # unhandled error). Save what we had so content isn't lost.
                                logger.info(
                                    f"[STREAMING] Safety-net save ({len(accumulated)} chars, state={status_state}) "
                                    f"for context {effective_context_id}"
                                )
                                saved_msg = await messages_service.insert_message(
                                    conversation_id=effective_context_id,
                                    user_id=user_id,
                                    role="assistant",
                                    parts=[{"kind": "text", "text": accumulated}],
                                    task_id=task_id,
                                    state=_parse_task_state(status_state),
                                    kind="status-update",
                                    raw_payload=_assembled_answer_payload(
                                        accumulated, "status-update", status_state
                                    ),
                                )
                                response_data["persistedMessageId"] = saved_msg.message_id
                                # For HITL interrupts (input-required), don't block save_agent_response:
                                # the HITL event carries action_requests/review_configs/extensions in its
                                # raw payload that must be persisted so the widget can be restored on reload.
                                safety_net_saved = status_state != "input-required"
                            # Whichever branch stored it, remember the text: a terminal
                            # status that re-sends the same answer is dropped below
                            # instead of landing as a second copy.
                            _persisted_answer[effective_context_id] = accumulated.strip()
                        elif is_last_chunk:
                            logger.warning(
                                f"[STREAMING] last_chunk=True but accumulated content is empty "
                                f"for context {effective_context_id}"
                            )
                    elif is_last_chunk:
                        logger.warning(
                            f"[STREAMING] last_chunk=True but no buffer found for context {effective_context_id}. "
                            f"kind={response_data.get('kind')}, append={response_data.get('append')}"
                        )

                    # The turn ended: clear any pending interactive prompt unless it ended
                    # BY asking for input (input-required), in which case the prompt must
                    # persist for a mid-turn (re)subscribe to restore.
                    if status_state != "input-required" and not is_feedback_request:
                        _pending_interactions.pop(effective_context_id, None)

                # ── Persist non-streaming responses ──
                # Skip: work-plan (transient), artifact chunks (accumulated above),
                # bare completion signals (no content to save), safety-net (already saved).
                # A terminal status with no message carries nothing to store. Saving it
                # anyway produced a junk placeholder row ("Status: TASK_STATE_… at …",
                # see messages_service._parse_status_update) under a fresh uuid7, so it
                # was not even idempotent. input-required and auth-required belong here
                # too: an agent that already streamed its whole answer now ends the turn
                # on a bare status in those states as well.
                _TERMINAL_STATES = ("completed", "failed", "canceled", "input-required", "auth-required")
                is_bare_terminal_signal = (
                    response_data.get("kind") == "status-update"
                    and status_obj
                    and status_state in _TERMINAL_STATES
                    and not status_obj.get("message")
                )
                repeats_stored_answer = _repeats_persisted_answer(response_data, effective_context_id)
                if repeats_stored_answer:
                    logger.info(
                        "[STREAMING] Dropping status that repeats the stored answer "
                        "(state=%s) for context %s",
                        status_state,
                        effective_context_id,
                    )

                if (
                    not is_work_plan
                    and not is_feedback_request
                    and not is_artifact_update
                    and not is_bare_terminal_signal
                    and not safety_net_saved
                    and not repeats_stored_answer
                ):
                    await messages_service.save_agent_response(
                        response_data=response_data,
                        conversation_id=effective_context_id,
                        user_id=user_id,
                    )

                # ── Name the conversation after what it is about ──
                # The answer text is taken from THIS event, not read back from the
                # database: whichever way the turn ended, we already have it here.
                # 'input-required' is not an ending — the turn paused for an approval
                # and has no answer yet, so a later completed turn titles it instead.
                if is_turn_ending and status_state != "input-required":
                    answer_text = (accumulated or "").strip() or _answer_text_of(response_data)
                    # A turn can end twice on the wire (a last_chunk artifact, then a
                    # completed status). The DB flag stops the second RUN; this set stops
                    # a second concurrent gateway CALL before the first has written.
                    if answer_text and effective_context_id not in _titling_in_flight:
                        _titling_in_flight.add(effective_context_id)
                        _spawn_background(
                            _title_conversation(effective_context_id, user_id, answer_text),
                            name=f"title:{effective_context_id}",
                        )
        except Exception as db_error:
            # Log but don't fail the response if DB write fails
            logger.error(f"Failed to save agent response to DynamoDB: {db_error}", exc_info=True)
    else:
        logger.warning(
            f"Agent response for sid={sid} id={response_id} has no contextId - message will not be saved to database"
        )

    await _emit_debug_log(sid, response_id, "response", response_data)

    # Emit the response to the client (skip if already emitted as streaming chunk)
    if not is_streaming_chunk:
        logger.info(f"[BACKEND_RESPONSE] Emitting response: target={emit_target}, kind={response_data.get('kind')}")
        await sio.emit(SocketEvents.AGENT_RESPONSE, response_data, to=emit_target)
    else:
        logger.debug(
            f"[BACKEND_RESPONSE] Skipping double-emit for streaming chunk: sid={sid}, kind={response_data.get('kind')}, append={response_data.get('append')}"
        )


def get_card_resolver(client: httpx.AsyncClient, agent_card_url: str) -> A2ACardResolver:
    """Returns an A2ACardResolver for the given agent card URL."""
    parsed_url = urlparse(agent_card_url)
    base_url = f"{parsed_url.scheme}://{parsed_url.netloc}"
    path_with_query = urlunparse(("", "", parsed_url.path, "", parsed_url.query, ""))
    card_path = path_with_query.lstrip("/")
    if card_path:
        card_resolver = A2ACardResolver(client, base_url, agent_card_path=card_path)
    else:
        card_resolver = A2ACardResolver(client, base_url)

    return card_resolver


# ==============================================================================
# FastAPI Routes
# ==============================================================================


@app.get("/api/v1/health")
async def health_check() -> JSONResponse:
    """Health check endpoint with connection pool statistics."""
    pool_stats = connection_pool.get_stats()
    return JSONResponse(
        content={
            "status": "ok",
            "connection_pool": pool_stats,
        },
        status_code=200,
    )


# Pre-compute frontend config at module load — values come from env vars
# and never change during the process lifetime.
_frontend_config_response = config.frontend.build_response(
    oidc_issuer=config.oidc.issuer,
    orchestrator_base_domain=config.orchestrator.base_domain,
    external_skill_search=config.skills_registry.registry_api_key is not None,
)


@app.get("/api/v1/config")
async def get_frontend_config() -> JSONResponse:
    """Public endpoint serving runtime configuration for the frontend SPA."""
    return JSONResponse(
        content=_frontend_config_response,
        headers={"Cache-Control": "public, max-age=300"},
    )


@app.post("/api/internal/catalog-sync-progress")
async def catalog_sync_progress(request: Request) -> JSONResponse:
    """Internal webhook for the catalog-worker to relay sync progress via Socket.IO.

    Not routed through the Gateway — only reachable within the K8s cluster.
    No authentication required (internal service-to-service communication).
    """
    data = await request.json()
    user_id = data.get("user_id")
    if not user_id:
        return JSONResponse(content={"error": "user_id required"}, status_code=400)

    socket_mgr = getattr(request.app.state, "socket_notification_manager", None)
    if socket_mgr:
        await socket_mgr.emit_to_user(user_id, "catalog_sync_progress", data)

    return JSONResponse(content={"ok": True}, status_code=200)


@app.get("/api/v1/")
async def index() -> JSONResponse:
    """API root endpoint."""
    return JSONResponse(
        content={
            "name": "Console Backend API",
            "status": "running",
        },
        status_code=200,
    )


@app.post("/api/v1/agent-card")
async def get_agent_card(request: Request, user: User = Depends(require_auth)) -> JSONResponse:
    """Fetch and validate the agent card from a given URL.

    Requires authentication to prevent unauthorized use as an HTTP proxy.
    """
    # 1. Parse request and get sid. If this fails, we can't do much.
    try:
        request_data = await request.json()
        agent_url = request_data.get("url")
        sid = request_data.get("sid")

        if not agent_url or not sid:
            return JSONResponse(
                content={"error": "Agent URL and SID are required."},
                status_code=400,
            )
        if not is_orchestrator_url(agent_url):
            # Not a general-purpose fetcher (SSRF): the orchestrator's card only.
            return JSONResponse(content={"error": "Agent URL is not the configured orchestrator."}, status_code=400)
    except Exception:
        logger.warning("Failed to parse JSON from /api/v1/agent-card request.")
        return JSONResponse(content={"error": "Invalid request body."}, status_code=400)

    # 2. Log the request.
    await _emit_debug_log(
        sid,
        "http-agent-card",
        "request",
        {"endpoint": "/api/v1/agent-card", "payload": request_data},
    )

    # 3. Perform the main action and prepare response.
    try:
        # Agent cards are public and don't require authorization
        async with httpx.AsyncClient(timeout=30.0) as client:
            card_resolver = get_card_resolver(client, agent_url)
            logger.info(f"Fetching agent card for sid={sid} url={agent_url}")
            card = await card_resolver.get_agent_card()

        card_data = MessageToDict(card)
        validation_errors = validate_agent_card(card_data)
        response_data = {
            "card": card_data,
            "validation_errors": validation_errors,
        }
        response_status = 200

    except httpx.RequestError as e:
        logger.error(f"Failed to connect to agent at {agent_url}", exc_info=True)
        response_data = {"error": f"Failed to connect to agent: {e}"}
        response_status = 502  # Bad Gateway
    except Exception as e:
        logger.error("An internal server error occurred", exc_info=True)
        response_data = {"error": f"An internal server error occurred: {e}"}
        response_status = 500

    # 4. Log the response and return it.
    await _emit_debug_log(
        sid,
        "http-agent-card",
        "response",
        {"status": response_status, "payload": response_data},
    )
    return JSONResponse(content=response_data, status_code=response_status)


# ==============================================================================
# Socket.IO Event Handlers & Helpers
# ==============================================================================


async def _resolve_socket_user_via_cookie(environ: dict[str, Any]) -> str | None:
    """Resolve the user from the signed session cookie (same as the HTTP session
    middleware). Returns the StoredSession id to link the socket to, or None."""
    cookie_header = None
    headers = environ.get("asgi.scope", {}).get("headers", [])
    for header_name, header_value in headers:
        if header_name == b"cookie":
            cookie_header = header_value.decode("utf-8")
            break
    if not cookie_header:
        return None

    cookies = SimpleCookie()
    cookies.load(cookie_header)
    session_cookie = cookies.get(config.cookie_name)
    if not session_cookie:
        return None

    session_id = verify_cookie(session_cookie.value)
    if not session_id:
        return None

    stored_session = await sio.app_instance.state.session_service.get_session(session_id)  # type: ignore[attr-defined]
    if not stored_session:
        return None

    session_factory = get_async_session_factory()
    async with session_factory() as db:
        user = await sio.app_instance.state.user_service.get_user(db, stored_session.user_id)  # type: ignore[attr-defined]
    if not user:
        return None
    return session_id


@dataclass(frozen=True)
class _SocketTokenAuth:
    """Result of the socket bearer-token path: the socket-owned StoredSession, plus the
    sub-agent the token's ``azp`` is bound to (embed bindings, ADR-0006), if any."""

    http_session_id: str
    embedded_sub_agent_id: int | None = None


def _apply_embed_scope(metadata: dict[str, Any], socket_session: SocketSession) -> int | None:
    """Replace any client-sent execute-only target with the connection's bound sub-agent.

    The orchestrator runs ``executeOnlySubAgentId`` from the message metadata as the
    top-level graph (ADR-0004). Only console-backend may set it, from the azp binding
    made at connect (ADR-0006) — a page cannot pick a sub-agent it was not bound to.
    Returns the bound id, or None for console sessions and unbound tokens.
    """
    metadata.pop("executeOnlySubAgentId", None)
    metadata.pop("subAgentId", None)
    bound = getattr(socket_session, "embedded_sub_agent_id", None)
    if bound is not None:
        metadata["executeOnlySubAgentId"] = bound
    return bound


async def _resolve_socket_user_via_token(token: str) -> _SocketTokenAuth | None:
    """Embedded/cross-origin hosts (ADR-0002 Amendment 2 — browser leg): authenticate
    a socket from a nannos bearer token in the socket.io ``auth`` payload instead of
    the session cookie (which a different-origin host like the cockpit cannot carry).

    Validates the token against the nannos issuer's JWKS (same JWTValidator the HTTP
    bearer path uses), provisions/looks up the user by ``sub``, and creates a
    StoredSession holding the token — so the downstream OrchestratorAuth on-behalf-of
    exchange (StoredSession.access_token → orchestrator audience → Gatana) works
    unchanged. When the token's ``azp`` is bound to a sub-agent (embed bindings,
    ADR-0006) the user is activated for it here and the id travels back so the socket
    session can be stamped. Returns None on any failure.
    """
    from ringier_a2a_sdk.auth.jwt_validator import JWTValidationError

    from console_backend.services.user_service import EmailOwnedByAnotherUser
    from console_backend.dependencies import is_own_client_credentials
    from console_backend.utils.embed_host import SOCKET_ROUTE, is_embed_host_token
    from console_backend.utils.jwt_validators import bearer_accepted, get_jwt_validator, is_access_token

    validator = get_jwt_validator(issuer=config.oidc.issuer)
    try:
        claims = await validator.validate(token)
        if not is_access_token(claims):
            raise JWTValidationError(f"not an access token (typ {claims.get('typ')!r})")
    except JWTValidationError as e:
        logger.warning(f"Socket token auth rejected: {e}")
        return None
    except Exception as e:  # noqa: BLE001 — never let a validator surprise reject-close into a 500
        logger.warning(f"Socket token auth error: {e}")
        return None

    sub = claims.get("sub")
    if not sub:
        logger.warning("Socket token auth rejected: token has no 'sub' claim")
        return None

    session_factory = get_async_session_factory()
    async with session_factory() as db:
        # Embed binding (ADR-0006): azp → sub-agent, or aud → sub-agent for a token the
        # token broker minted for a host (candidate_client_ids). It decides which agent the
        # socket is scoped to; it does not decide whether the token is accepted.
        match = None
        embed_service = getattr(sio.app_instance.state, "embed_binding_service", None)  # type: ignore[attr-defined]
        candidates = candidate_client_ids(claims)
        # A host token (utils/embed_host) is confined to its host's bound agent; without a
        # resolved binding it is refused, never connected unbound.
        host_token = is_embed_host_token(claims)
        if embed_service is not None and candidates:
            try:
                match = await embed_service.bound_sub_agent_for_claims(claims, db)
            except Exception:  # noqa: BLE001 — judged unbound; the audience rule decides acceptance
                if host_token:
                    # A host token runs only its host's agent: no binding, no socket.
                    logger.exception(f"Embed binding lookup failed for host token {candidates!r}; refusing")
                    return None
                logger.exception(f"Embed binding lookup failed for {candidates!r}; treating it as unbound")
                # A failed statement aborts the transaction; the user lookup below needs it back.
                await db.rollback()
                match = None
        if host_token and match is None:
            logger.warning(f"Socket token auth rejected: host token for {candidates!r}, which has no embed binding")
            return None

        # The same Bearer rule as on REST (validate_console_bearer): the audience names the
        # console, and a host token is on an embed route (the socket is one). A binding grants
        # nothing here. Decided before any user row is written.
        if not bearer_accepted(claims, SOCKET_ROUTE):
            logger.warning(
                "Socket token auth rejected: audience %s not accepted (client %s)",
                claims.get("aud"),
                claims.get("azp"),
            )
            return None

        user = await sio.app_instance.state.user_service.get_user_by_sub(db, sub)  # type: ignore[attr-defined]
        if not user:
            try:
                user = await sio.app_instance.state.user_service.upsert_user(  # type: ignore[attr-defined]
                    db,
                    sub=sub,
                    email=claims.get("email", ""),
                    first_name=claims.get("given_name", ""),
                    last_name=claims.get("family_name", ""),
                    company_name=claims.get("company_name"),
                    email_verified=None
                    if is_own_client_credentials(claims, claims.get("azp") or claims.get("client_id"))
                    else claims.get("email_verified") is True,
                )
            except EmailOwnedByAnotherUser:
                logger.warning(
                    "Socket token auth rejected: its e-mail belongs to another user (sub %s); "
                    "a console browser sign-in links the account",
                    sub,
                )
                return None
            # upsert_user only executes the INSERT; without an explicit commit the
            # session close rolls it back and the StoredSession created below would
            # point at a user id that never landed (the HTTP paths get their commit
            # from get_db_session).
            await db.commit()

        # Activates the user on the spot so the orchestrator's /activated list contains the
        # agent on their very first turn.
        embedded_sub_agent_id: int | None = None
        if embed_service is not None and candidates:
            if match is not None:
                try:
                    embedded_sub_agent_id = await embed_service.bind_connection(db, user=user, azp=match[0])
                    if embedded_sub_agent_id is not None:
                        await db.commit()
                except Exception:  # noqa: BLE001 — an ordinary token connects unbound; a host token is refused below
                    logger.exception(
                        f"Embed binding failed for {candidates!r}; {'refusing' if host_token else 'connecting unbound'}"
                    )
                    embedded_sub_agent_id = None
            else:
                # Fails open by design: the user is authenticated, which is the gate.
                # But an unbound host page runs the full
                # orchestrator — make the misconfiguration (an azp
                # typo, a binding not yet created) visible here.
                logger.warning(
                    f"Embedded socket connect: none of {candidates!r} has an embed binding; "
                    "connecting unbound (full orchestrator, unscoped conversation list)"
                )

    if host_token and embedded_sub_agent_id is None:
        logger.warning(f"Socket token auth rejected: host token for {candidates!r} could not be bound")
        return None

    # Cache expiry from the token's own exp so OrchestratorAuth's refresh window is
    # accurate. No refresh_token: an embedded token is short-lived and re-minted by
    # the host's getToken()/federated-exchange endpoint, not refreshed server-side.
    # The session TTL is bounded to the token too (plus a grace window for in-flight
    # exchanges): the SDK reconnects with a fresh token before every expiry, minting
    # a NEW session each time — a long default TTL would accumulate one token-bearing
    # 30-day row per ~token-lifetime per open widget. Disconnect also destroys the
    # session (handle_disconnect); this bound covers ungraceful drops.
    exp = claims.get("exp")
    expires_in = max(1, int(exp - time.time())) if isinstance(exp, (int, float)) else 3600
    http_session_id = await sio.app_instance.state.session_service.create_session(  # type: ignore[attr-defined]
        user_id=user.id,
        refresh_token="",
        id_token="",
        access_token=token,
        access_token_expires_in=expires_in,
        session_ttl_seconds=expires_in + 300,
    )
    return _SocketTokenAuth(http_session_id=http_session_id, embedded_sub_agent_id=embedded_sub_agent_id)


async def _bind_console_assistant(user_id: str) -> int | None:
    """The console's own assistant (a cookie socket that asked for embed scope): bind it
    like an embedded host, through the binding whose client ids include the console's OIDC
    client. The console is the host, so its client id is the azp of its cookie session's
    token — the same identity fact the bearer path reads from the token (ADR-0006).

    Only an explicit opt-in binds: the console's main chat connects with the same cookie
    and must keep running the full orchestrator. Never raises — a binding problem
    connects the socket unbound, like the token path.
    """
    embed_service = getattr(sio.app_instance.state, "embed_binding_service", None)  # type: ignore[attr-defined]
    if embed_service is None:
        return None
    azp = config.oidc.client_id
    try:
        session_factory = get_async_session_factory()
        async with session_factory() as db:
            user = await sio.app_instance.state.user_service.get_user(db, user_id)  # type: ignore[attr-defined]
            if user is None:
                return None
            bound = await embed_service.bind_connection(db, user=user, azp=azp)
            if bound is None:
                logger.warning(
                    f"Console assistant socket asked for embed scope but client id {azp!r} has no "
                    "embed binding; connecting unbound (full orchestrator)"
                )
                return None
            await db.commit()
            return bound
    except Exception:  # noqa: BLE001 — a binding hiccup must not reject the login
        logger.exception(f"Console assistant embed binding failed for {azp!r}; connecting unbound")
        return None


# StoredSession ids minted per-connection by the token path, keyed by socket id, so
# handle_disconnect can delete them (the disconnect always lands on the replica that
# holds the socket, so process-local state suffices).
_socket_owned_sessions: dict[str, str] = {}


@sio.on(SocketEvents.CONNECT)  # type: ignore
async def handle_connect(sid: str, environ: dict[str, Any], auth: dict[str, Any] | None = None) -> bool:
    """Handle the 'connect' socket.io event with authentication.

    Two accepted credentials:
    - the signed session cookie (same-origin console — primary path); with
      ``auth = {"embedScope": true}`` it is the console's own embedded assistant and is
      bound like a host (``_bind_console_assistant``), and
    - a nannos bearer token in the socket.io ``auth`` payload (embedded/cross-origin
      hosts — see ADR-0002 Amendments 2 and 4). Accepted in EVERY environment: the
      token is validated against the nannos issuer's JWKS like the HTTP bearer paths
      the embed SDK already uses in production, and the handshake is additionally
      gated by the shared CORS origin allowlist (CORS_ALLOWED_CHAT_ORIGINS).

    Returns False to reject unauthenticated connections.
    """
    http_session_id = await _resolve_socket_user_via_cookie(environ)
    embedded_sub_agent_id: int | None = None
    wants_embed_scope = isinstance(auth, dict) and auth.get("embedScope") is True

    if not http_session_id:
        token = auth.get("token") if isinstance(auth, dict) else None
        if token:
            token_auth = await _resolve_socket_user_via_token(token)
            if token_auth:
                http_session_id = token_auth.http_session_id
                embedded_sub_agent_id = token_auth.embedded_sub_agent_id
                # This StoredSession exists only for this socket connection (the
                # cookie path's session is the user's browser login — never ours to
                # delete). Remember it so handle_disconnect can destroy it; the SDK
                # mints a fresh one on every reconnect.
                _socket_owned_sessions[sid] = http_session_id

    if not http_session_id:
        logger.warning(f"Socket.IO connection rejected for {sid}: no valid session cookie or bearer token")
        return False

    stored_session = await sio.app_instance.state.session_service.get_session(http_session_id)  # type: ignore[attr-defined]
    if not stored_session:
        logger.warning(f"Socket.IO connection rejected for {sid}: session vanished after auth")
        return False

    # The token path decided its binding from the token; a cookie socket only on request.
    if wants_embed_scope and sid not in _socket_owned_sessions:
        embedded_sub_agent_id = await _bind_console_assistant(stored_session.user_id)

    # Create socket session (links to the StoredSession that carries the access_token).
    await sio.app_instance.state.socket_session_service.create_session(  # type: ignore[attr-defined]
        socket_id=sid,
        user_id=stored_session.user_id,
        http_session_id=http_session_id,
        embedded_sub_agent_id=embedded_sub_agent_id,
    )

    # Register connection for scheduler notifications
    socket_notification_manager.register_connection(stored_session.user_id, sid)

    logger.debug(f"Socket.IO connection authenticated for {sid}: user={stored_session.user_id}")
    return True  # Accept the connection


@sio.on(SocketEvents.DISCONNECT)  # type: ignore
async def handle_disconnect(sid: str, reason: str | None = None) -> None:
    """Handle the 'disconnect' socket.io event with reconnection guidance."""
    logger.debug(f"Client disconnected: {sid} (reason: {reason})")

    # Do NOT cancel active agent tasks on disconnect.
    # The user may reconnect (network glitch, page refresh) and results are
    # persisted to DynamoDB regardless.  Explicit cancellation is handled by
    # handle_cancel_task.
    #
    # If tasks are still running we must keep the connection pool entry alive —
    # the httpx client backs the SSE stream the task is consuming.  We schedule
    # deferred cleanup so the connection is removed once all tasks finish.
    has_running_tasks = False
    for key in list(active_tasks.keys()):
        task_info = active_tasks.get(key)
        if task_info and task_info.origin_sid == sid:
            if not task_info.asyncio_task.done():
                has_running_tasks = True
            else:
                active_tasks.pop(key, None)

    # Get socket session to  unregister from notification manager
    socket_session = await sio.app_instance.state.socket_session_service.get_session(sid)  # type: ignore[attr-defined]
    if socket_session:
        socket_notification_manager.unregister_connection(socket_session.user_id, sid)

    # Clean up socket session from DynamoDB
    await sio.app_instance.state.socket_session_service.destroy_session(sid)  # type: ignore[attr-defined]

    # A token-authenticated (embedded) connection owns its StoredSession — destroy it
    # with the socket, or one token-bearing row leaks per reconnect cycle.
    owned_session_id = _socket_owned_sessions.pop(sid, None)
    if owned_session_id:
        await sio.app_instance.state.session_service.destroy_session(owned_session_id)  # type: ignore[attr-defined]

    # Clean up cached connections — defer if tasks are still streaming
    if has_running_tasks:
        logger.info(f"Deferring connection cleanup for {sid} — tasks still running")
        asyncio.create_task(_deferred_connection_cleanup(sid))
    else:
        await connection_pool.remove(sid)


async def _embedded_agent_info(socket_session: Any) -> dict[str, Any] | None:
    """What the panel should call the agent on a bound embedded surface (ADR-0006).

    The A2A card in the same handshake names the ORCHESTRATOR ("Orchestrator Agent"),
    which is the wrong label on a host page, and the SDK's own fallback reads the
    host's well-known index from the PAGE origin — which need not be the binding's
    base_url (an API host, a static server that 404s). console-backend already knows
    the answer from the binding, so it says it here.

    Returns None for console sessions and unbound tokens, and never raises: a missing
    label must not fail the handshake that carries it.
    """
    sub_agent_id = getattr(socket_session, "embedded_sub_agent_id", None)
    if sub_agent_id is None:
        return None
    embed_service = getattr(sio.app_instance.state, "embed_binding_service", None)  # type: ignore[attr-defined]
    if embed_service is None:
        return None
    try:
        session_factory = get_async_session_factory()
        async with session_factory() as db:
            binding = await embed_service.get_binding(db, int(sub_agent_id))
            if binding is None:
                return None
            published = binding.agent
            if published is None:
                # Bound but never synced (the host was unreachable on every attempt):
                # the row name is derived and hyphenated, but it beats "Orchestrator Agent".
                sub_agent = await sio.app_instance.state.sub_agent_service.get_sub_agent_by_id(  # type: ignore[attr-defined]
                    db, int(sub_agent_id)
                )
                name = getattr(sub_agent, "name", None)
                return {"subAgentId": str(sub_agent_id), "name": name} if name else None
            return {
                "subAgentId": str(sub_agent_id),
                "name": published.name,
                "description": published.description,
                "organization": published.organization,
                "revision": binding.revision,
            }
    except Exception:  # noqa: BLE001 — a label is not worth failing the handshake for
        logger.exception(
            f"Could not resolve the embedded agent label for sub-agent {sub_agent_id}"
        )
        return None


#: The only headers a console session may have forwarded to the orchestrator (lower-case).
#: X-A2A-Extensions is set by console-backend itself.
_CLIENT_HEADER_ALLOWLIST = frozenset({"x-playground-subagentconfig-hash"})
_CLIENT_HEADER_MAX_LEN = 256


def _allowed_custom_headers(raw: Any, *, token_socket: bool) -> dict[str, str]:
    """The client's ``customHeaders`` that may reach the orchestrator: none for a
    token-authenticated socket; for a console session only the allow-listed names, as short
    single-line strings. Everything else (Authorization, Cookie, Host, X-Forwarded-*, ...) is
    dropped."""
    if token_socket or not isinstance(raw, dict):
        return {}
    allowed: dict[str, str] = {}
    for name, value in raw.items():
        if (
            isinstance(name, str)
            and name.lower() in _CLIENT_HEADER_ALLOWLIST
            and isinstance(value, str)
            and len(value) <= _CLIENT_HEADER_MAX_LEN
            and "\r" not in value
            and "\n" not in value
        ):
            allowed[name] = value
    return allowed


@sio.on(SocketEvents.INITIALIZE_CLIENT)  # type: ignore
@require_socket_auth(sio)
async def handle_initialize_client(sid: str, data: dict[str, Any]) -> dict[str, Any] | None:
    """Handle the 'initialize_client' socket.io event.

    Fetches the agent card once and caches it in DynamoDB. Creates httpx and A2A
    clients and caches them in memory for reuse across messages.

    Args:
        sid: Socket.IO session ID
        data: Request data containing agent URL and optional custom headers

    Returns:
        Response dict sent to client's acknowledgment callback if present
    """
    # A token-authenticated socket (an embedded host, a CLI) talks to the configured
    # orchestrator whatever it asks for, and sends it no headers of its own. A console session
    # may name the orchestrator only, and send only the allow-listed headers.
    token_socket = sid in _socket_owned_sessions
    agent_card_url = orchestrator_url() if token_socket else data.get("url")
    custom_headers = _allowed_custom_headers(data.get("customHeaders"), token_socket=token_socket)

    # Console UI supports all extensions — always request them from the orchestrator.
    # The header is the on/off switch for extension emission; the list lives in one
    # module pinned against the repo-root a2a-extensions.json registry.
    custom_headers["X-A2A-Extensions"] = X_A2A_EXTENSIONS_HEADER

    if custom_headers:
        logger.info(f"Received custom headers for {sid}: {list(custom_headers.keys())}")

    if not agent_card_url:
        error_response = create_error_response(SocketError.INIT_URL_REQUIRED)
        await sio.emit(SocketEvents.CLIENT_INITIALIZED, error_response, to=sid)
        return error_response
    if not is_orchestrator_url(agent_card_url):
        logger.warning("initialize_client refused for %s: the URL is not the configured orchestrator", sid)
        error_response = create_error_response(SocketError.INIT_URL_NOT_ALLOWED)
        await sio.emit(SocketEvents.CLIENT_INITIALIZED, error_response, to=sid)
        return error_response

    httpx_client = None
    try:
        # Get socket session to access HTTP session for auth
        socket_session = await sio.app_instance.state.socket_session_service.get_session(sid)  # type: ignore[attr-defined]
        if not socket_session:
            error_response = create_error_response(SocketError.SESSION_NOT_FOUND)
            await sio.emit(SocketEvents.CLIENT_INITIALIZED, error_response, to=sid)
            return error_response

        # Get HTTP session for access token
        http_session = await sio.app_instance.state.session_service.get_session(socket_session.http_session_id)  # type: ignore[attr-defined]
        if not http_session:
            error_response = create_error_response(SocketError.SESSION_NOT_FOUND)
            await sio.emit(SocketEvents.CLIENT_INITIALIZED, error_response, to=sid)
            return error_response

        # Create httpx client with auth (reused for all messages)
        # Configure with optimized settings for persistent connections
        auth: OrchestratorAuth | None = None
        limits = httpx.Limits(
            max_connections=100,  # Total connections for this client
            max_keepalive_connections=20,  # Keep alive connections
            keepalive_expiry=30.0,  # Keep connections alive for 30s
        )

        if http_session.access_token:
            auth = OrchestratorAuth(
                user_token=http_session.access_token,
                session_id=socket_session.http_session_id,
                session_service=sio.app_instance.state.session_service,  # type: ignore[attr-defined]
                oauth_service=sio.app_instance.state.oauth_service,  # type: ignore[attr-defined]
                cookie_cache=sio.app_instance.state.orchestrator_cookie_cache,  # type: ignore[attr-defined]
                custom_headers=custom_headers,
                # The session's rotated refresh token also keeps the vaulted offline token fresh.
                scheduler_token_service=getattr(sio.app_instance.state, "scheduler_token_service", None),
            )
            httpx_client = httpx.AsyncClient(
                timeout=600.0,
                auth=auth,
                limits=limits,
                http2=True,  # Enable HTTP/2 for better multiplexing
            )
        else:
            logger.warning(f"Creating httpx client without auth for {sid}")
            httpx_client = httpx.AsyncClient(
                timeout=600.0,
                limits=limits,
                http2=True,
            )

        # Cache connection first - this will be used for A2A client creation
        connection_pool.set(sid, httpx_client, auth)

        # Create A2A client using connection pool (fetches agent card and caches client per connection)
        a2a_client = await connection_pool.get_or_create_a2a_client(sid, agent_card_url)
        logger.info(f"A2A client created: {a2a_client is not None}")

        # Get agent card information to send to client
        agent_info = None
        try:
            # Get agent card from connection pool (fetched on-demand)
            agent_card = await connection_pool.get_agent_card(sid, agent_card_url)
            if agent_card:
                logger.info(f"Agent card retrieved from cache: {agent_card.name}")
                # Convert card to dict and add URL
                agent_info = MessageToDict(agent_card)
                agent_info["url"] = agent_card_url
                logger.info(f"Agent card info extracted for {sid}: {agent_info.get('name', 'unknown')}")
            else:
                logger.warning(f"No agent card found in cache for {sid}")
        except Exception as card_error:
            logger.error(f"Failed to extract agent card info for {sid}: {card_error}", exc_info=True)

        try:
            # Store agent URL and custom headers in DynamoDB (for cache lookup and reconnection)
            await sio.app_instance.state.socket_session_service.initialize_client(  # type: ignore[attr-defined]
                socket_id=sid,
                agent_url=agent_card_url,
                custom_headers=custom_headers,
            )

            # Connection was already cached above for A2A client creation
            hostname = None
            try:
                hostname = socket.gethostname()
            except Exception:
                hostname = "unknown"
            instance_info = f"hostname={hostname}, pid={os.getpid()}"
            logger.info(f"Successfully cached connection for sid {sid} on instance {instance_info}")

            # `embeddedAgent`: which sub-agent THIS connection runs, named as its host
            # published it (ADR-0006). Absent on console sessions and unbound tokens.
            success_response = create_success_response(
                {"agent": agent_info, "embeddedAgent": await _embedded_agent_info(socket_session)}
            )
            await sio.emit(SocketEvents.CLIENT_INITIALIZED, success_response, to=sid)
            return success_response

        except Exception as db_error:
            # Rollback: Close clients if DynamoDB write failed
            logger.error(f"DynamoDB write failed for {sid}, rolling back: {db_error}", exc_info=True)
            await httpx_client.aclose()
            raise

    except Exception as e:
        # Clean up httpx client if initialization failed
        if httpx_client is not None:
            try:
                await httpx_client.aclose()
            except Exception as cleanup_error:
                logger.error(f"Error during cleanup: {cleanup_error}", exc_info=True)

        logger.error(f"Failed to initialize client for {sid}: {e}", exc_info=True)
        error_response = create_error_response(SocketError.INIT_FAILED)
        await sio.emit(SocketEvents.CLIENT_INITIALIZED, error_response, to=sid)
        return error_response


async def _save_user_message_to_db(
    messages_service: MessagesService,
    context_id: str,
    socket_session: SocketSession | None,
    message_text: str,
    file_attachments: list[dict[str, Any]],
    json_data: dict[str, Any],
    metadata: dict[str, Any],
    message_id: str,
) -> None:
    """Save user message to DynamoDB with conversation tracking.

    The conversation row must already exist: the caller (handle_send_message) creates
    and ownership-verifies it via its get_or_create gate before this runs.

    Args:
        messages_service: MessagesService instance
        context_id: Conversation context ID
        socket_session: Socket session with user_id (guaranteed non-None after validation)
        message_text: Message text content
        file_attachments: File attachments list
        json_data: Original message data for raw_payload
        metadata: Message metadata
        message_id: Message ID
    """
    try:
        if not socket_session or not socket_session.user_id:
            raise ValueError("Socket session or user ID is missing")

        # Build parts array: text part (if non-empty) + file parts (if any)
        parts = []

        if message_text.strip():
            parts.append({"kind": "text", "text": message_text})

        if file_attachments and isinstance(file_attachments, list):
            for attachment in file_attachments:
                if isinstance(attachment, dict) and "s3Url" in attachment:
                    parts.append(
                        {
                            "kind": "file",
                            "file": {
                                "uri": attachment["s3Url"],
                                "mime_type": attachment.get("mimeType"),
                                "name": attachment.get("name"),
                            },
                        }
                    )
                    logger.info(f"Added file attachment: {attachment.get('name')} ({attachment.get('mimeType')})")

        await messages_service.insert_message(
            conversation_id=context_id,
            user_id=socket_session.user_id,
            role="user",
            parts=parts,
            task_id="",
            state=TaskState.TASK_STATE_WORKING,
            raw_payload=json.dumps(json_data, default=str),
            metadata=metadata,
            message_id=message_id,
        )
        logger.info(f"Saved user message {message_id} to conversation {context_id}")
    except Exception as db_error:
        logger.error(f"Failed to save user message to DynamoDB: {db_error}", exc_info=True)


def _build_a2a_message_parts(
    message_text: str,
    file_attachments: list[dict[str, Any]],
    data_parts: list[dict[str, Any]] | None = None,
) -> list[Any]:
    """Build A2A message parts from text, file attachments, and optional data parts.

    Args:
        message_text: Message text content
        file_attachments: File attachments list
        data_parts: Optional structured data parts (e.g., HITL decisions)

    Returns:
        List of A2A message parts (TextPart, FilePart, and/or DataPart)
    """
    a2a_parts: list[Any] = []

    if message_text.strip():
        a2a_parts.append(Part(text=str(message_text)))

    if data_parts and isinstance(data_parts, list):
        for data in data_parts:
            if isinstance(data, dict):
                a2a_parts.append(Part(data=ParseDict(data, Value())))

    if file_attachments and isinstance(file_attachments, list):
        for attachment in file_attachments:
            if isinstance(attachment, dict) and "uri" in attachment:
                file_kwargs: dict[str, Any] = {"url": attachment["uri"]}
                if attachment.get("mimeType"):
                    file_kwargs["media_type"] = attachment["mimeType"]
                if attachment.get("name"):
                    file_kwargs["filename"] = attachment["name"]
                a2a_parts.append(Part(**file_kwargs))

    return a2a_parts


def _user_facing_send_error(err: A2AClientError) -> tuple[str, bool]:
    """Map an A2A client failure to a (user-presentable message, retryable) pair.

    The SDK's error strings embed transport internals (gRPC StreamReset dumps,
    raw httpx reprs) that must never reach the chat UI — an embedded widget
    shows them to end users, not operators. The full detail stays in the log
    (callers log with exc_info) and in the response's `error_details.detail`.

    Classification uses `__cause__`, which the SDK sets to the original httpx
    error: an HTTPStatusError carries the upstream status; any TransportError
    (connection reset mid-stream — e.g. the orchestrator being OOM-killed or
    redeployed — refused connections, protocol errors) is a transient outage.
    """
    cause = err.__cause__
    status = getattr(getattr(cause, "response", None), "status_code", None)
    if status in (401, 403):
        return ("You are no longer authorized. Please refresh the page and sign in again.", False)
    if (
        isinstance(err, A2AClientTimeoutError)
        or isinstance(cause, (httpx.TransportError, httpx.TimeoutException))
        or status in (502, 503, 504)
    ):
        return (
            "The assistant is temporarily unavailable — it may be restarting. "
            "Your conversation is saved; please try again in a moment.",
            True,
        )
    return ("Something went wrong while contacting the assistant. Please try again.", True)


async def _send_message_to_agent(
    a2a_client: Client | None,
    message: Message,
    sid: str,
    message_id: str,
    sio: socketio.AsyncServer,
    task_key: str | None = None,
    user_id: str | None = None,
) -> dict[str, Any] | None:
    """Send message to agent via A2A client and process stream response.

    Args:
        a2a_client: A2A client instance (guaranteed non-None after validation)
        message: Message to send
        sid: Socket.IO session ID
        message_id: Message ID
        sio: Socket.IO server
        task_key: Key in active_tasks to update with A2A task_id from stream
        user_id: Owning user's id, captured at Turn start; threaded to persistence
            so the reply is saved even if the originating socket session is gone.

    Returns:
        Success response or error response if HTTP error occurs
    """
    try:
        assert a2a_client is not None, "a2a_client must not be None"

        response_stream = a2a_client.send_message(SendMessageRequest(message=message))
        stream_item_count = 0
        a2a_task_id_captured = False
        async for stream_result in response_stream:
            stream_item_count += 1
            result_type = type(stream_result).__name__
            logger.info(f"[BACKEND_STREAM] Received item #{stream_item_count}: type={result_type}")

            # Capture A2A task_id from the first event that carries one
            if not a2a_task_id_captured and task_key:
                extracted_task_id = _extract_a2a_task_id(stream_result)
                if extracted_task_id:
                    task_info = active_tasks.get(task_key)
                    if task_info:
                        task_info.a2a_task_id = extracted_task_id
                        a2a_task_id_captured = True
                        logger.info(f"[BACKEND_STREAM] Captured A2A task_id={extracted_task_id} for {task_key}")

            # Log artifact-update events specifically (StreamResponse oneof payload)
            payload = stream_result.WhichOneof("payload")
            logger.info(f"[BACKEND_STREAM] Event payload: {payload}")
            if payload == "artifact_update":
                artifact = stream_result.artifact_update.artifact
                if artifact.HasField("metadata"):
                    logger.info(f"[BACKEND_STREAM] artifact-update metadata: {MessageToDict(artifact.metadata)}")

            await _process_a2a_response(stream_result, sid, message_id, message.context_id, user_id=user_id)

        logger.info(f"[BACKEND_STREAM] Stream complete - received {stream_item_count} total items")
        return create_success_response({"id": message_id})
    except A2AClientError as http_err:
        logger.error(f"Runtime error during message send: {http_err}", exc_info=True)
        user_message, retryable = _user_facing_send_error(http_err)
        error_response = create_error_response(
            SocketError.MSG_SEND_FAILED,
            message_override=user_message,
            details={"detail": str(http_err), "retryable": retryable},
        )
        error_response["id"] = message_id
        await sio.emit(SocketEvents.AGENT_RESPONSE, error_response, to=sid)
        return error_response


async def _send_steering_message_to_agent(
    a2a_client: Client | None,
    message: Message,
    sid: str,
    message_id: str,
    sio: socketio.AsyncServer,
) -> dict[str, Any] | None:
    """Send a steering message to an agent that is already processing.

    When the orchestrator has an active stream for the same context_id, its
    executor queues the message and returns an immediate acknowledgment.
    We drain that ack stream and notify the frontend that the steering
    message was accepted.

    Args:
        a2a_client: A2A client instance
        message: Steering message (same context_id as active task)
        sid: Socket.IO session ID
        message_id: Message ID

    Returns:
        Success response or error response
    """
    try:
        assert a2a_client is not None, "a2a_client must not be None"

        logger.info(f"[STEERING] Sending steering message for context_id={message.context_id}, message_id={message_id}")

        # Send the steering message — the executor will queue it and return
        # a single ack event (TaskStatusUpdateEvent).  Break after the first
        # event since the tapped child queue also receives parent events that
        # we must NOT consume here (they belong to the original stream).
        async for _ in a2a_client.send_message(SendMessageRequest(message=message)):
            break

        logger.info(f"[STEERING] Steering message accepted for context_id={message.context_id}")

        # Notify the frontend that the steering message was received
        await sio.emit(
            SocketEvents.AGENT_RESPONSE,
            {
                "id": message_id,
                "contextId": message.context_id,
                "steering": True,
                "status": {"state": "accepted"},
            },
            to=_conversation_room(message.context_id) if message.context_id else sid,
        )
        return create_success_response({"id": message_id, "steering": True})

    except A2AClientError as http_err:
        logger.error(f"[STEERING] Failed to send steering message: {http_err}", exc_info=True)
        user_message, retryable = _user_facing_send_error(http_err)
        error_response = create_error_response(
            SocketError.MSG_SEND_FAILED,
            message_override=user_message,
            details={"detail": str(http_err), "retryable": retryable, "steering": True},
        )
        error_response["id"] = message_id
        await sio.emit(SocketEvents.AGENT_RESPONSE, error_response, to=sid)
        return error_response


@sio.on(SocketEvents.SEND_MESSAGE)  # type: ignore
@require_socket_auth(sio)
@_traced_chat_message
async def handle_send_message(sid: str, json_data: dict[str, Any]) -> dict[str, Any] | None:
    """Handle the 'send_message' socket.io event.

    Uses connection pool for client management and message routing.

    Args:
        sid: Socket.IO session ID
        json_data: Message data with 'message' (string) and optional 'fileAttachments'

    Returns:
        Response dict sent to client's acknowledgment callback if present
    """
    message_id = json_data.get("id", str(uuid4()))

    try:
        socket_session: SocketSession = await sio.app_instance.state.socket_session_service.get_session(sid)  # type: ignore[attr-defined]
        if not socket_session:
            error_response = create_error_response(
                SocketError.SESSION_NOT_FOUND,
                details={"reason": "Client session not found. Please refresh and try again."},
            )
            error_response["id"] = message_id
            await sio.emit(SocketEvents.AGENT_RESPONSE, error_response, to=sid)
            return error_response

        # Validate and clean message input (text and attachments)
        message_text = bleach.clean(json_data.get("message", "") if isinstance(json_data.get("message"), str) else "")
        file_attachments = json_data.get("fileAttachments", [])
        has_text = bool(message_text.strip())
        has_files = bool(file_attachments and isinstance(file_attachments, list) and len(file_attachments) > 0)
        has_data_parts = bool(json_data.get("dataParts") and isinstance(json_data.get("dataParts"), list))

        if not has_text and not has_files and not has_data_parts:
            error_response = create_error_response(
                SocketError.MSG_SEND_FAILED,
                details={"reason": "Message must contain either text content or file attachments"},
            )
            error_response["id"] = message_id
            await sio.emit(SocketEvents.AGENT_RESPONSE, error_response, to=sid)
            return error_response

        if len(message_text) > MAX_TEXT_MESSAGE_SIZE:
            error_response = create_error_response(
                SocketError.MSG_SIZE_EXCEEDED,
                details={"max_size": MAX_TEXT_MESSAGE_SIZE, "actual_size": len(message_text)},
            )
            error_response["id"] = message_id
            await sio.emit(SocketEvents.AGENT_RESPONSE, error_response, to=sid)
            return error_response

        context_id = json_data.get("conversationId")

        # Require context_id for all messages
        if not context_id:
            error_response = create_error_response(
                SocketError.MSG_SEND_FAILED,
                details={"reason": "conversationId is required"},
            )
            error_response["id"] = message_id
            await sio.emit(SocketEvents.AGENT_RESPONSE, error_response, to=sid)
            return error_response

        metadata = json_data.get("metadata", {})
        if not isinstance(metadata, dict):
            metadata = {}

        if socket_session.user_id:
            metadata["user_id"] = socket_session.user_id
            otel_trace.get_current_span().set_attribute("enduser.id", socket_session.user_id)
        else:
            error_response = create_error_response(
                SocketError.SESSION_NOT_FOUND,
                details={"reason": "User ID not found in session. Please refresh and try again."},
            )
            error_response["id"] = message_id
            await sio.emit(SocketEvents.AGENT_RESPONSE, error_response, to=sid)
            return error_response

        # Get A2A client from connection pool (handles creation and recovery automatically)
        if not socket_session.agent_url:
            error_response = create_error_response(
                SocketError.INIT_NOT_INITIALIZED,
                details={"reason": "Client not initialized or agent URL missing"},
            )
            error_response["id"] = message_id
            await sio.emit(SocketEvents.AGENT_RESPONSE, error_response, to=sid)
            return error_response
        a2a_client = await connection_pool.get_or_create_a2a_client(sid, socket_session.agent_url)
        if not a2a_client:
            error_response = create_error_response(
                SocketError.INIT_NOT_INITIALIZED,
                details={"reason": "Connection not found. Please reinitialize the client."},
            )
            error_response["id"] = message_id
            await sio.emit(SocketEvents.AGENT_RESPONSE, error_response, to=sid)
            return error_response

        # Get services
        conversation_service: ConversationService = sio.app_instance.state.conversation_service  # type: ignore[attr-defined]
        messages_service: MessagesService = sio.app_instance.state.messages_service  # type: ignore[attr-defined]

        # Enforce conversation ownership BEFORE joining its stream room or forwarding to the
        # orchestrator. The sender must own the conversation, or it must be new (created here
        # under the sender). A conversation_id owned by another user surfaces as an
        # IntegrityError (PK conflict on insert — get_conversation filters by user, so the
        # foreign row is invisible and the create path collides) or a ConversationOwnershipError,
        # and we fail closed — otherwise a caller could join a victim's room and eavesdrop the
        # stream, or run a turn on the victim's orchestrator thread. Other exceptions (DB
        # outage, timeouts) are NOT ownership violations and propagate to the generic error
        # handler below so they surface as retryable server errors, not "Conversation not found".
        sub_agent_config_hash = metadata.get("subAgentConfigHash") if isinstance(metadata, dict) else None
        if sid in _socket_owned_sessions:
            # A token socket forwards no playground header (initialize_client), so its turns
            # never run a draft config: do not label the conversation as a playground run.
            sub_agent_config_hash = None
            if isinstance(metadata, dict):
                metadata.pop("subAgentConfigHash", None)
        # Embedded turns run execute-only against the sub-agent the CONNECTION is bound to
        # (token azp → embed binding, stamped on the socket session at connect; ADR-0006).
        # The client's own claim is dropped. The id is also stamped on the conversation so
        # the console can label it and render it read-only (its turns assume a live host
        # page with registered objects).
        embedded_sub_agent_id = _apply_embed_scope(metadata, socket_session)
        # Where the conversation STARTED (embed SDK metadata.pageContext) — stamped on
        # creation only, so the list can say "this one began on campaign 123".
        page_context = metadata.get("pageContext") if isinstance(metadata, dict) else None
        try:
            await conversation_service.get_or_create_conversation(
                conversation_id=context_id,
                user_id=socket_session.user_id,
                agent_url=socket_session.agent_url or "",
                message=message_text,
                sub_agent_config_hash=sub_agent_config_hash,
                embedded_sub_agent_id=str(embedded_sub_agent_id) if embedded_sub_agent_id is not None else None,
                page_context=page_context if isinstance(page_context, dict) else None,
            )
        except (ConversationOwnershipError, IntegrityError):
            logger.warning(
                f"send_message rejected: conversation {context_id} is not owned by user "
                f"{socket_session.user_id} (sid={sid})"
            )
            error_response = create_error_response(
                SocketError.MSG_SEND_FAILED, details={"reason": "Conversation not found"}
            )
            error_response["id"] = message_id
            await sio.emit(SocketEvents.AGENT_RESPONSE, error_response, to=sid)
            return error_response

        # Ownership confirmed — safe to join the conversation's stream room. Keeps delivery
        # working for this connection before it issues an explicit subscribe, and lets the
        # stream survive reconnects.
        await sio.enter_room(sid, _conversation_room(context_id))

        # Save message to database
        await _save_user_message_to_db(
            messages_service,
            context_id,
            socket_session,
            message_text,
            file_attachments,
            json_data,
            metadata,
            message_id,
        )

        # Build and send A2A message
        data_parts = json_data.get("dataParts")
        message = Message(
            role=Role.ROLE_USER,
            parts=_build_a2a_message_parts(message_text, file_attachments, data_parts),
            message_id=message_id,
            context_id=context_id,
            metadata=metadata,
        )

        # Turns are keyed by conversation, not connection, so a turn started on one
        # socket can be steered/cancelled after a reconnect (new sid).
        task_key = context_id

        # Steering: if there's already an active turn for this conversation (from this
        # or a previous connection), send as a steering message (continuous interaction
        # turn) instead of starting a second full stream.
        existing_task = active_tasks.get(task_key)
        if existing_task is not None and not existing_task.asyncio_task.done():
            logger.info(f"[STEERING] Active turn detected for conversation {task_key}, routing as steering message")
            return await _send_steering_message_to_agent(a2a_client, message, sid, message_id, sio)

        # This send is the user's response to any prompt the previous turn left pending
        # (input-required prompts survive their turn's teardown, see _clear_turn_state),
        # so drop it now — otherwise a mid-turn (re)subscribe would replay it.
        _pending_interactions.pop(context_id, None)

        send_task = asyncio.create_task(
            _send_message_to_agent(
                a2a_client, message, sid, message_id, sio, task_key=task_key, user_id=socket_session.user_id
            )
        )
        turn_info = ActiveTaskInfo(
            asyncio_task=send_task,
            a2a_client=a2a_client,
            origin_sid=sid,
        )
        active_tasks[task_key] = turn_info
        turn_cancelled = False
        try:
            return await send_task
        except asyncio.CancelledError:
            turn_cancelled = True
            logger.info(f"Send message task cancelled: context_id={context_id}")
            cancelled_response = {
                "id": message_id,
                "contextId": context_id,
                "status": {"state": "cancelled"},
            }
            await sio.emit(SocketEvents.AGENT_RESPONSE, cancelled_response, to=_conversation_room(context_id))
            return cancelled_response
        finally:
            # Single teardown point for the turn: clear task tracking AND all in-memory
            # turn state on every exit (completion, cancel, error) so the conversation
            # doesn't stay falsely "in-flight" (stale resume snapshot / stuck spinner).
            # Identity-checked: if another send already superseded this turn (our task was
            # done but this finally hadn't run yet), the state now belongs to the new turn
            # and must not be torn down by this stale handler. A missing entry (popped by
            # handle_cancel_task) still means the state is ours to clear.
            current = active_tasks.get(task_key)
            if current is turn_info or current is None:
                active_tasks.pop(task_key, None)
                # A turn that ended BY asking for input (LangGraph interrupt closes the
                # stream) must keep its prompt so a (re)subscribing client can restore it.
                _clear_turn_state(
                    context_id,
                    preserve_pending_interaction=not turn_cancelled and _pending_input_required(context_id),
                )

    except ValueError as e:
        # Validation errors - send specific error details
        error_response = create_error_response(
            SocketError.MSG_SEND_FAILED,
            details={"reason": str(e)},
        )
        error_response["id"] = message_id
        await sio.emit(SocketEvents.AGENT_RESPONSE, error_response, to=sid)
        return error_response

    except ConversationOwnershipError as e:
        logger.warning(f"Conversation ownership violation: sid={sid}, message_id={message_id}, error={e!s}")
        error_response = create_error_response(
            SocketError.MSG_SEND_FAILED,
            details={"reason": "Access denied: You do not have permission to access this conversation."},
        )
        error_response["id"] = message_id
        await sio.emit(SocketEvents.AGENT_RESPONSE, error_response, to=sid)
        return error_response

    except Exception as e:
        # Log error with structured fields
        log_extra = {
            "sid": sid,
            "message_id": message_id,
            "error_type": type(e).__name__,
        }

        # Extract upstream response details if available
        resp = getattr(e, "response", None) or getattr(getattr(e, "__cause__", None), "response", None)
        if resp and hasattr(resp, "status_code"):
            log_extra["status_code"] = resp.status_code
            log_extra["content_type"] = getattr(resp, "headers", {}).get("Content-Type")

            # Try to capture response body
            body = getattr(resp, "text", None) or getattr(resp, "content", None)
            if body:
                body_str = body[:1000] if isinstance(body, str) else str(body)[:1000]
                log_extra["body_preview"] = body_str
                # Also log body explicitly for visibility
                logger.error(f"Upstream error response body: {body_str}")

        logger.error("Failed to send message", extra=log_extra, exc_info=True)

        # Handle session expiration - requires reinitialization
        if "Session expired" in str(e) or "refresh access token" in str(e).lower():
            await connection_pool.remove(sid)
            error_response = create_error_response(
                SocketError.MSG_SEND_FAILED,
                details={"reason": "Your session has expired. Please refresh the page and log in again."},
            )
        else:
            # For other errors, return generic failure
            error_response = create_error_response(SocketError.MSG_SEND_FAILED)

        error_response["id"] = message_id
        await sio.emit(SocketEvents.AGENT_RESPONSE, error_response, to=sid)
        return error_response


async def _authorized_conversation(sid: str, conversation_id: str) -> Any | None:
    """Return the conversation iff the socket's authenticated user owns it, else None.

    Shared read-only ownership gate for handlers acting on an EXISTING conversation
    (subscribe, cancel). The send path uses get_or_create instead, since it may
    legitimately create a brand-new conversation under the sender.
    """
    socket_session = await sio.app_instance.state.socket_session_service.get_session(sid)  # type: ignore[attr-defined]
    if not socket_session or not socket_session.user_id:
        return None
    return await sio.app_instance.state.conversation_service.get_conversation(  # type: ignore[attr-defined]
        conversation_id=conversation_id,
        user_id=socket_session.user_id,
    )


@sio.on(SocketEvents.CANCEL_TASK)  # type: ignore
@require_socket_auth(sio)
async def handle_cancel_task(sid: str, json_data: dict[str, Any]) -> dict[str, Any] | None:
    """Handle the 'cancel_task' socket.io event.

    Cancels the active turn for the given conversation. The turn is keyed by
    conversation (not the connection), so a reconnected client can cancel a turn it
    started earlier — but only for a conversation it owns.
    """
    conversation_id = json_data.get("conversationId")
    if not conversation_id:
        return create_error_response(SocketError.MSG_SEND_FAILED, details={"reason": "Missing conversationId"})

    # Ownership check: cancel is keyed by conversation_id alone, so verify the caller
    # owns it — otherwise any authenticated user could cancel another user's turn.
    if not await _authorized_conversation(sid, conversation_id):
        logger.warning(f"Cancel rejected: conversation {conversation_id} not owned (sid={sid})")
        return create_error_response(SocketError.MSG_SEND_FAILED, details={"reason": "Conversation not found"})

    task_info = active_tasks.pop(conversation_id, None)
    if task_info:
        await _cancel_active_task(task_info, conversation_id, reason="user requested")
    else:
        logger.info(f"No active turn to cancel for conversation {conversation_id}")

    return create_success_response({"cancelled": task_info is not None})


def _has_active_turn(conversation_id: str) -> bool:
    """Whether a turn is currently streaming for this conversation on this pod."""
    return (
        conversation_id in active_tasks
        or conversation_id in _streaming_buffers
        or conversation_id in _pending_interactions
    )


@sio.on(SocketEvents.SUBSCRIBE_CONVERSATION)  # type: ignore
@require_socket_auth(sio)
async def handle_subscribe_conversation(sid: str, json_data: dict[str, Any]) -> dict[str, Any] | None:
    """Join the conversation's stream room and return a snapshot of any in-flight turn.

    Lets a client resume after a reconnect or page reload (new sid): it rejoins the room
    to receive live chunks, and the snapshot backfills the reply produced while it was
    away plus any pending interactive (HITL) prompt. Membership is gated on the same
    conversation-ownership check used on the persistence path.
    """
    conversation_id = json_data.get("conversationId")
    if not conversation_id:
        return create_error_response(SocketError.MSG_SEND_FAILED, details={"reason": "conversationId is required"})

    # Authorize: the subscriber must own the conversation.
    if not await _authorized_conversation(sid, conversation_id):
        logger.warning(f"Subscribe rejected: conversation {conversation_id} not owned (sid={sid})")
        return create_error_response(SocketError.MSG_SEND_FAILED, details={"reason": "Conversation not found"})

    # Enter the room BEFORE reading the snapshot: any reply chunk emitted after this point
    # is delivered live, and any chunk already accounted for is reflected in the snapshot
    # offset — so the client dedupes cleanly with no gap and no double-count.
    await sio.enter_room(sid, _conversation_room(conversation_id))

    reply = _streaming_buffers.get(conversation_id)
    pending = _pending_interactions.get(conversation_id)
    snapshot = {
        "conversationId": conversation_id,
        "inFlight": _has_active_turn(conversation_id),
        "offset": len(reply) if reply is not None else 0,
        "replyText": reply or "",
        "pendingHitl": pending,
    }
    await sio.emit(SocketEvents.CONVERSATION_SNAPSHOT, snapshot, to=sid)
    return create_success_response({"subscribed": True, "inFlight": snapshot["inFlight"]})


@sio.on(SocketEvents.UNSUBSCRIBE_CONVERSATION)  # type: ignore
@require_socket_auth(sio)
async def handle_unsubscribe_conversation(sid: str, json_data: dict[str, Any]) -> dict[str, Any] | None:
    """Leave a conversation's stream room (e.g. the user switched conversations)."""
    conversation_id = json_data.get("conversationId")
    if conversation_id:
        await sio.leave_room(sid, _conversation_room(conversation_id))
    return create_success_response({"unsubscribed": True})


# ==============================================================================
# Main Execution
# ==============================================================================

# Wrap FastAPI app with Socket.IO
# This creates a combined ASGI app that handles both HTTP and WebSocket
# The socketio_path sets the URL path where Socket.IO listens (default is 'socket.io')
asgi_app = socketio.ASGIApp(sio, other_asgi_app=app, socketio_path="/api/v1/socket.io")


if __name__ == "__main__":
    import uvicorn

    # NOTE: The 'reload=True' flag is for development purposes only.
    # In a production environment, use a proper process manager like Gunicorn.
    log_config = yaml.safe_load("log_conf.yml")
    # Run the combined ASGI app (Socket.IO + FastAPI)
    uvicorn.run(
        "app:asgi_app",
        host="127.0.0.1",
        port=int(os.getenv("CONSOLE_BACKEND_PORT", "5001")),
        reload=True,
        log_config=log_config,
        access_log=False,
    )
