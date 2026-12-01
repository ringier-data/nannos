"""Agent Runner A2A Server - Entry point for executing scheduled sub-agent jobs.

This service is called by the agent-console scheduler engine to execute
automated sub-agent jobs. It follows the same A2A pattern as the other A2A
agents (e.g. alloy-agent) for consistency and zero-trust security.
"""

import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import click
import httpx
import uvicorn
import yaml
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import (
    create_agent_card_routes,
    create_jsonrpc_routes,
)
from a2a.server.tasks import (
    BasePushNotificationSender,
    InMemoryPushNotificationConfigStore,
)
from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentSkill,
    OpenIdConnectSecurityScheme,
    SecurityRequirement,
    SecurityScheme,
    StringList,
)
from agent_common.a2a.local_server import set_local_task_store
from dotenv import load_dotenv
from langsmith.middleware import TracingMiddleware
from rcplus_alloy_common.logging import configure_existing_logger, configure_logger
from ringier_a2a_sdk.middleware import (
    JWTValidatorMiddleware,
    SubAgentIdMiddleware,
    UserContextFromRequestStateMiddleware,
)
from ringier_a2a_sdk.server.context_builder import AuthRequestContextBuilder
from ringier_a2a_sdk.server.executor import BaseAgentExecutor
from starlette.applications import Starlette

from agent import AgentRunner
from agent.task_store import create_task_store

# Load environment variables
load_dotenv()

# Configure logging early (before agent initialization)
logger = configure_logger("main")
configure_existing_logger(logging.getLogger("agent"))
configure_existing_logger(logging.getLogger("ringier_a2a_sdk"))
# Most of what a scheduled run now DOES happens inside agent-common — the sub-agent
# runnable, tool resolution, the PTC exposure, the auth interrupt. Without this its INFO
# logs never reach the handler and the service runs blind through its own hot path: only
# WARNING and above got through, which is why a run could report that a tool "does not
# exist" with nothing in the log to say what the sandbox had been given. The orchestrator
# has configured this logger all along (its main.py); agent-runner needed it once it
# started sharing that code (ADR-0009).
configure_existing_logger(logging.getLogger("agent_common"))

# Initialize agent globally for reload support
agent = AgentRunner()

#: Engine behind the A2A task store, disposed on shutdown. Module-level because the store
#: is built with the app (so both handlers share one) and closed by the lifespan.
_task_store_engine = None


@asynccontextmanager
async def lifespan(app) -> AsyncIterator[None]:
    """Lifespan context manager for the FastAPI application."""
    # Put LangGraph's interrupt/resume events on a handler that traces them.
    # Deliberately imported here, not at module top: the injected OTel
    # auto-instrumentation must already have wrapped LangChain, otherwise its
    # handler joins callback managers created later and re-introduces the
    # AttributeError noise. See agent_common.core.graph_telemetry.
    from agent_common.core.graph_telemetry import install_graph_lifecycle_telemetry
    from ringier_a2a_sdk.telemetry.span_filter import install_span_export_filter

    install_graph_lifecycle_telemetry()
    # Keep per-ASGI-message and transaction-bookkeeping spans out of the export.
    # Runs here, not at import: the injected auto-instrumentation must already
    # have built the tracer provider we wrap.
    install_span_export_filter()

    await agent.setup_checkpointer()
    await agent.ensure_store_setup()
    await agent.init_sandbox_pool()

    # Nannos-held connections (ADR-0018): servers whose TOOL_GATEWAYS entry says
    # connections_holder=nannos get the user's upstream token per call. Nothing is
    # installed otherwise, and calls carry no upstream headers (Gatana mode).
    from agent_common.core.nannos_connections import install_from_env

    from agent.core import _CONSOLE_BACKEND_CLIENT_ID, _CONSOLE_BACKEND_URL, _tool_gateways

    install_from_env(
        console_backend_url=_CONSOLE_BACKEND_URL,
        console_audience=_CONSOLE_BACKEND_CLIENT_ID,
        gateways=_tool_gateways,
    )

    # Prewarm the gateway model cache at startup (best-effort). The cold-path resolution does a
    # blocking urllib fetch; warming it here keeps that off the event loop on the first real
    # request (agent-runner has no other prewarm, unlike the orchestrator's create_app).
    try:
        from agent_common.core.model_factory import get_available_models

        available = get_available_models()
        if available:
            logger.info("Prewarmed gateway models: %s", ", ".join(available))
    except Exception as e:
        logger.debug("Could not prewarm gateway models at startup: %s", e)

    logger.info("Application startup complete")

    yield

    await agent.shutdown_sandbox_pool()
    await agent.teardown_checkpointer()
    await agent.close()
    if _task_store_engine is not None:
        await _task_store_engine.dispose()
    logger.info("Application shutdown - Agent Runner closed")


def create_app():
    """Create and configure the A2A FastAPI application."""

    # Agent capabilities
    capabilities = AgentCapabilities(streaming=True, push_notifications=True)

    # Agent skill definition
    skill = AgentSkill(
        id="execute-scheduled-job",
        name="Execute Scheduled Job",
        description="Execute an automated sub-agent job on behalf of a user",
        tags=["scheduler", "automation", "job-execution"],
        examples=[
            "Execute a watch job for a user",
            "Run a task job with sub-agent configuration",
        ],
    )

    # Configure OIDC authentication (validates scheduler service JWT)
    oidc_issuer = os.environ["OIDC_ISSUER"]
    oidc_scheme = OpenIdConnectSecurityScheme(
        open_id_connect_url=f"{oidc_issuer}/.well-known/openid-configuration",
        description="OIDC authentication — scheduler service token",
    )

    # Support both local dev and production deployment
    agent_base_url = os.getenv("AGENT_BASE_URL", "http://localhost:5005")

    # Agent card
    agent_card = AgentCard(
        name="Agent Runner",
        description=(
            "Internal service for executing scheduled automated sub-agent jobs. "
            "Called by the agent-console scheduler engine to perform watch "
            "condition evaluation, LangGraph agent execution, and push-notification "
            "delivery of results. Not intended for direct end-user interaction."
        ),
        supported_interfaces=[AgentInterface(url=agent_base_url, protocol_binding="JSONRPC")],
        version="1.0.0",
        default_input_modes=agent.SUPPORTED_CONTENT_TYPES,
        default_output_modes=agent.SUPPORTED_CONTENT_TYPES,
        capabilities=capabilities,
        skills=[skill],
        security_schemes={"agent-runner": SecurityScheme(open_id_connect_security_scheme=oidc_scheme)},
        security_requirements=[SecurityRequirement(schemes={"agent-runner": StringList(list=["openid"])})],
    )

    # Create push notification infrastructure so the framework delivers the
    # completed A2A task to the registered webhook automatically on completion.
    httpx_client = httpx.AsyncClient()
    push_config_store = InMemoryPushNotificationConfigStore()
    push_sender = BasePushNotificationSender(
        httpx_client=httpx_client,
        config_store=push_config_store,
    )

    # ONE durable task store, shared by the HTTP request handler and every in-process
    # sub-agent server in this process.
    #
    # Both halves matter and they are not the same task. The OUTER task is this
    # handler's: it is what a parked run leaves non-terminal, and what the owner's
    # authorization answer is addressed to by id. The INNER task is the sub-agent's,
    # inside LocalA2AServer. Making only one of them durable is a trap that looks fine
    # until a restart — the sub-agent's task is found, the outer one is gone, and the
    # resume dies on "Task ... not found" with the job stopped for good. agent-runner is
    # the service that gets OOMKilled, so that is the ordinary case, not the edge one.
    # See ADR-0009 decision 3.
    global _task_store_engine
    task_store, _task_store_engine = create_task_store()
    set_local_task_store(task_store)

    # Create request handler (A2A v1.0+ requires the agent_card)
    request_handler = DefaultRequestHandler(
        agent_executor=BaseAgentExecutor(agent=agent),
        task_store=task_store,
        agent_card=agent_card,
        push_config_store=push_config_store,
        push_sender=push_sender,
        request_context_builder=AuthRequestContextBuilder(),
    )

    # Build the Starlette app with A2A routes (A2A v1.0+ replaces A2AFastAPIApplication;
    # a2a-sdk no longer pulls FastAPI, and the route factories return Starlette routes).
    # agent-runner speaks native a2a-sdk v1.1.0 only — all its callers (the console-backend
    # scheduler engine, debug-agent, and skill-security services) dispatch via the a2a SDK
    # client (SendStreamingMessage), so no v0.3 backward-compat shim is needed here. (The
    # orchestrator still enables it for the external slack/google-chat/email clients.)
    app = Starlette(
        routes=[
            *create_agent_card_routes(agent_card),
            *create_jsonrpc_routes(request_handler, "/"),
        ],
        lifespan=lifespan,
    )

    # UserContextFromRequestStateMiddleware runs AFTER SubAgentId
    app.add_middleware(UserContextFromRequestStateMiddleware)

    # SubAgentIdMiddleware extracts sub_agent_id from request metadata for cost tracking
    app.add_middleware(SubAgentIdMiddleware)

    # JWTValidatorMiddleware validates the caller's JWT.
    # The scheduler (agent-console) exchanges the user token for agent-runner
    # audience, so expected_azp matches the scheduler's client ID.
    app.add_middleware(
        JWTValidatorMiddleware,
        issuer=oidc_issuer,
        expected_azp="agent-console",
    )

    # TracingMiddleware for LangSmith distributed tracing
    app.add_middleware(TracingMiddleware)

    return app


# Create app instance for uvicorn to import
app = create_app()


@click.command()
@click.option("--host", default="0.0.0.0", help="Host to bind the server to", show_default=True)
@click.option("--port", default=5005, help="Port to bind the server to", show_default=True, type=int)
@click.option("--reload", "reload", is_flag=True, default=False, help="Enable auto-reload for development")
def main(host: str, port: int, reload: bool) -> None:
    """Start the Agent Runner A2A Server."""
    log_conf_path = "log_conf.yml"
    with open(log_conf_path) as f:
        log_config = yaml.safe_load(f)

    if reload:
        uvicorn.run("main:app", host=host, port=port, log_config=log_config, access_log=False, reload=True)
    else:
        uvicorn.run(app, host=host, port=port, log_config=log_config, access_log=False)


if __name__ == "__main__":
    main()
