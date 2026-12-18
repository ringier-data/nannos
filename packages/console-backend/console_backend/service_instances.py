"""Service initialization and management for FastAPI app.state.

This module provides functions to initialize and cleanup services that are stored
in FastAPI's app.state instead of using module-level globals.

Services are stored in app.state during the lifespan startup and can be accessed
via helper functions throughout the application.
"""

import logging
import os
from typing import TYPE_CHECKING

from ringier_a2a_sdk.oauth.client import OidcOAuth2Client

from .catalog.token_service import CatalogTokenService
from .config import config
from .utils.jwt_validators import bearer_audience_mode
from .db.connection import get_async_session_factory, get_sync_session_factory
from .repositories.broker_client_repository import BrokerClientRepository
from .repositories.service_account_repository import ResourceGrantRepository, ServiceAccountRepository
from .services.service_account_service import ServiceAccountService
from .repositories.broker_login_request_repository import BrokerLoginRequestRepository
from .repositories.connection_repository import ConnectionServerRepository, UserConnectionRepository
from .repositories.bug_report_repository import BugReportRepository
from .repositories.catalog_repository import CatalogRepository
from .repositories.delivery_channel_repository import DeliveryChannelRepository
from .repositories.delivery_reachability_repository import DeliveryReachabilityRepository
from .repositories.embed_binding_repository import EmbedBindingRepository
from .repositories.feedback_repository import FeedbackRepository
from .repositories.budget_settings_repository import BudgetSettingsRepository
from .repositories.model_defaults_repository import ModelDefaultsRepository
from .repositories.rate_card_repository import RateCardRepository
from .repositories.scheduled_job_repository import ScheduledJobRepository
from .repositories.secrets_repository import SecretsRepository
from .repositories.skill_registry_repository import SkillRegistryRepository
from .repositories.sub_agent_repository import SubAgentRepository
from .repositories.tool_access_repository import GroupToolGrantRepository, UserGatewayKeyRepository
from .repositories.tool_risk_repository import ToolRiskRepository
from .repositories.tool_set_repository import ToolSetRepository
from .repositories.usage_repository import UsageRepository
from .repositories.user_group_repository import UserGroupRepository
from .repositories.user_repository import UserRepository
from .repositories.voice_session_repository import VoiceSessionRepository
from .services import SecretsService, SessionService, SocketSessionService, UserService
from .services.analytics_service import AnalyticsService
from .services.audit_service import AuditService
from .services.broker_service import BrokerService
from .services.connection_crypto import KmsEnvelopeCrypto
from .services.connection_oauth import UpstreamOAuthClient
from .services.connection_preflight import ConnectionPreflight
from .services.connection_service import ConnectionService
from .services.mcp_tool_client import set_upstream_credentials
from .services.bug_report_service import BugReportService
from .services.catalog_service import CatalogService
from .services.conversation_service import ConversationService
from .services.debug_agent_service import DebugAgentService
from .services.embed_binding_service import EmbedBindingService
from .services.feedback_service import FeedbackService
from .services.file_storage_service import FileStorageService
from .services.keycloak_admin_service import KeycloakAdminService
from .services.platform_admin_role_service import PlatformAdminRoleService
from .services.platform_admin_role_service import register as register_platform_admin_role_service
from .services.messages_service import MessagesService
from .services.notification_service import NotificationService
from .services.outbound_scim_endpoint_service import OutboundScimEndpointService
from .services.outbound_scim_push_service import OutboundScimPushService
from .services.playbook_service import PlaybookService
from .services.budget_service import BudgetService
from .services.model_defaults_service import ModelDefaultsService
from .services.model_gateway_service import ModelGatewayService
from .services.rate_card_service import RateCardService
from .services.scheduler_engine import SchedulerEngine
from .services.scheduler_service import SchedulerService
from .services.upstream_credentials import InProcessConnectionsProvider
from .services.scheduler_token_service import SchedulerTokenService
from .services.scim_service import ScimGroupService, ScimUserService
from .services.scim_token_service import ScimTokenService
from .services.skill_registry_service import SkillRegistryService
from .services.mcp_gateway_server_access_service import McpGatewayServerAccessService
from .services.litellm_key_client import LiteLLMKeyClient
from .services.sub_agent_service import SubAgentService
from .services.tool_access_service import ToolAccessService, key_lifetime
from .services.tool_gateways import LocalLiteLLMKeySource, set_litellm_key_source, set_litellm_user_servers
from .services.tool_risk_service import ToolRiskService
from .services.usage_service import UsageService
from .services.voice_session_service import VoiceSessionService
from .services.user_group_service import UserGroupService
from .services.user_settings_service import UserSettingsService
from .utils.orchestrator_cookie_cache import OrchestratorCookieCache

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from fastapi import FastAPI


async def initialize_services(app: "FastAPI") -> None:
    """Initialize all services and store them in app.state.

    Called during FastAPI lifespan startup.

    Args:
        app: The FastAPI application instance
    """
    # Initialize audit service first (required by repositories)
    app.state.audit_service = AuditService()

    # Initialize notification service first (required by user group service)
    app.state.notification_service = NotificationService()

    # Initialize repositories and inject audit service
    app.state.user_repository = UserRepository()
    app.state.user_repository.set_audit_service(app.state.audit_service)

    app.state.secrets_repository = SecretsRepository()
    app.state.secrets_repository.set_audit_service(app.state.audit_service)

    app.state.sub_agent_repository = SubAgentRepository()
    app.state.sub_agent_repository.set_audit_service(app.state.audit_service)

    app.state.user_group_repository = UserGroupRepository()
    app.state.user_group_repository.set_audit_service(app.state.audit_service)

    app.state.rate_card_repository = RateCardRepository()
    app.state.rate_card_repository.set_audit_service(app.state.audit_service)

    app.state.usage_repository = UsageRepository()

    app.state.skill_registry_repository = SkillRegistryRepository()
    app.state.skill_registry_repository.set_audit_service(app.state.audit_service)

    app.state.skill_registry_service = SkillRegistryService()
    app.state.skill_registry_service.set_repository(app.state.skill_registry_repository)

    app.state.tool_risk_repository = ToolRiskRepository()
    app.state.tool_risk_repository.set_audit_service(app.state.audit_service)

    app.state.tool_risk_service = ToolRiskService()
    app.state.tool_risk_service.set_repository(app.state.tool_risk_repository)

    # Initialize services with repositories
    app.state.user_settings_service = UserSettingsService()

    app.state.user_service = UserService()
    app.state.user_service.set_repository(app.state.user_repository)
    app.state.user_service.set_audit_service(app.state.audit_service)

    app.state.secrets_service = SecretsService()
    app.state.secrets_service.set_repository(app.state.secrets_repository)
    app.state.secrets_service.set_notification_service(app.state.notification_service)

    app.state.sub_agent_service = SubAgentService()
    app.state.sub_agent_service.set_repository(app.state.sub_agent_repository)
    app.state.sub_agent_service.set_notification_service(app.state.notification_service)
    app.state.sub_agent_service.set_skill_registry_service(app.state.skill_registry_service)
    # Embed bindings (ADR-0006): host-published sub-agent definitions, azp-bound activation.
    app.state.embed_binding_repository = EmbedBindingRepository()
    app.state.embed_binding_repository.set_audit_service(app.state.audit_service)
    app.state.embed_binding_service = EmbedBindingService(
        sub_agent_service=app.state.sub_agent_service,
        user_service=app.state.user_service,
        session_factory=get_async_session_factory(),
        repository=app.state.embed_binding_repository,
    )

    app.state.catalog_repository = CatalogRepository()
    app.state.catalog_repository.set_audit_service(app.state.audit_service)

    app.state.catalog_service = CatalogService()
    app.state.catalog_service.set_repository(app.state.catalog_repository)

    app.state.catalog_token_service = CatalogTokenService(
        kms_key_id=config.catalog.kms_key_id,
        client_id=config.catalog.google_oauth_client_id,
        client_secret=config.catalog.google_oauth_client_secret.get_secret_value(),
    )

    # Wire sync pipeline into catalog service (for reindex)
    if config.catalog.is_configured:
        from .catalog.adapters.google_drive import GoogleDriveAdapter
        from .catalog.sync import CatalogSyncPipeline

        _sync_pipeline = CatalogSyncPipeline(
            adapter=GoogleDriveAdapter(),
            db_session_factory=get_async_session_factory(),
        )
        app.state.catalog_service.set_sync_pipeline(_sync_pipeline)
        app.state.catalog_service.set_token_service(app.state.catalog_token_service)
        app.state.catalog_service.set_db_session_factory(get_sync_session_factory())
        app.state.catalog_service.set_socket_notification_manager(app.state.socket_notification_manager)

    app.state.user_group_service = UserGroupService()
    app.state.user_group_service.set_repository(app.state.user_group_repository)
    app.state.user_group_service.set_sub_agent_service(app.state.sub_agent_service)
    app.state.user_group_service.set_notification_service(app.state.notification_service)

    # Initialize SCIM services
    app.state.scim_token_service = ScimTokenService()
    app.state.scim_token_service.set_audit_service(app.state.audit_service)
    app.state.scim_user_service = ScimUserService()
    app.state.scim_user_service.set_user_service(app.state.user_service)
    app.state.scim_group_service = ScimGroupService()
    app.state.scim_group_service.set_user_group_service(app.state.user_group_service)

    # Initialize Keycloak Admin service for group synchronization (optional)
    keycloak_secret = config.keycloak_admin.admin_client_secret.get_secret_value()
    if config.keycloak_admin.admin_client_id and keycloak_secret:
        app.state.keycloak_admin_service = KeycloakAdminService(
            issuer=config.oidc.issuer,
            admin_client_id=config.keycloak_admin.admin_client_id,
            admin_client_secret=keycloak_secret,
            oidc_client_id=config.oidc.client_id,
            group_name_prefix=config.keycloak_admin.group_name_prefix,
            # Token-exchange targets whose groups mapper is checked too, keyed on the client ids the
            # exchanges use. A realm without one of them (e.g. no MCP gateway) is reported at INFO.
            exchange_client_ids=[
                config.orchestrator.client_id or "orchestrator",
                *([config.mcp_gateway.client_id] if config.mcp_gateway.client_id else []),
            ],
        )
        await app.state.keycloak_admin_service.check_group_mapper_configured()
        app.state.user_group_service.set_keycloak_service(app.state.keycloak_admin_service)
        # First login of a SCIM-provisioned user replaces their placeholder subject with the
        # real one; UserService then pushes the memberships granted before they had an account.
        app.state.user_service.set_keycloak_service(app.state.keycloak_admin_service)
    else:
        logger.warning("Keycloak Admin credentials not set — group sync disabled")
        app.state.keycloak_admin_service = None

    # The platform-admin realm role follows users.is_administrator (ADR-0019), when this
    # environment names its role.
    if app.state.keycloak_admin_service is not None and config.keycloak_admin.platform_admin_role:
        app.state.platform_admin_role_service = PlatformAdminRoleService(
            keycloak=app.state.keycloak_admin_service,
            role_name=config.keycloak_admin.platform_admin_role,
            session_factory=get_async_session_factory(),
        )
    else:
        if app.state.keycloak_admin_service is not None:
            logger.info("KEYCLOAK_PLATFORM_ADMIN_ROLE not set — platform-admin role sync disabled")
        app.state.platform_admin_role_service = None
    register_platform_admin_role_service(app.state.platform_admin_role_service)

    # Service accounts and resource grants (ADR-0019). Creating accounts needs the Keycloak
    # admin client; without it the routes answer 503 and existing accounts keep resolving.
    app.state.service_account_repository = ServiceAccountRepository()
    app.state.service_account_repository.set_audit_service(app.state.audit_service)
    app.state.resource_grant_repository = ResourceGrantRepository()
    app.state.resource_grant_repository.set_audit_service(app.state.audit_service)
    app.state.service_account_service = ServiceAccountService(
        accounts=app.state.service_account_repository,
        grants=app.state.resource_grant_repository,
        keycloak=app.state.keycloak_admin_service,
    )
    app.state.service_account_service.set_user_service(app.state.user_service)

    # Initialize outbound SCIM services (push provisioning to external IdPs)
    app.state.outbound_scim_endpoint_service = OutboundScimEndpointService()
    app.state.outbound_scim_endpoint_service.set_audit_service(app.state.audit_service)

    app.state.outbound_scim_push_service = OutboundScimPushService()
    app.state.outbound_scim_push_service.set_endpoint_service(app.state.outbound_scim_endpoint_service)
    app.state.outbound_scim_push_service.set_audit_service(app.state.audit_service)
    app.state.outbound_scim_push_service.set_db_session_factory(get_async_session_factory())

    # Inject outbound SCIM push service into services that trigger user/group changes
    app.state.scim_user_service.set_outbound_scim_push_service(app.state.outbound_scim_push_service)
    app.state.scim_group_service.set_outbound_scim_push_service(app.state.outbound_scim_push_service)
    app.state.user_group_service.set_outbound_scim_push_service(app.state.outbound_scim_push_service)

    # Initialize MCP gateway server access service
    app.state.mcp_gateway_server_access_service = McpGatewayServerAccessService()
    app.state.mcp_gateway_server_access_service.set_db_session_factory(get_async_session_factory())
    # Gatana's servers on the MCP Servers page, read with each admin's own Gatana login and
    # cached per admin (services/gatana_server_overview.py).
    from .services.gatana_server_overview import GatanaServerOverview

    app.state.gatana_server_overview = GatanaServerOverview(
        synced_teams=app.state.mcp_gateway_server_access_service.synced_teams
    )

    app.state.rate_card_service = RateCardService()
    app.state.rate_card_service.set_repository(app.state.rate_card_repository)

    # Model Gateway management client (runtime model registration)
    app.state.model_gateway_service = ModelGatewayService()
    # Sub-agent writes consult the gateway for live thinking-capability (created above,
    # before the gateway client existed — inject now).
    app.state.sub_agent_service.set_model_gateway_service(app.state.model_gateway_service)
    # Rate-card writes validate provider keys against the gateway's own provider routes.
    app.state.rate_card_service.model_gateway_service = app.state.model_gateway_service

    # Per-role default model aliases (graceful degradation). Writes go through the
    # audited repository so "set fleet default model" is recorded automatically.
    app.state.model_defaults_repository = ModelDefaultsRepository()
    app.state.model_defaults_repository.set_audit_service(app.state.audit_service)
    app.state.model_defaults_service = ModelDefaultsService()
    app.state.model_defaults_service.set_repository(app.state.model_defaults_repository)

    app.state.usage_service = UsageService()
    app.state.usage_service.set_repository(app.state.usage_repository)
    app.state.usage_service.set_rate_card_service(app.state.rate_card_service)

    # Budget Guard config + live spend/lock decision. Writes go through the audited
    # repository; status reuses usage_service for month-to-date global spend.
    app.state.budget_settings_repository = BudgetSettingsRepository()
    app.state.budget_settings_repository.set_audit_service(app.state.audit_service)
    app.state.budget_service = BudgetService()
    app.state.budget_service.set_repository(app.state.budget_settings_repository)
    app.state.budget_service.set_usage_service(app.state.usage_service)

    app.state.analytics_service = AnalyticsService()

    # Wire internal cost logger into sync pipeline (must be after usage_service init)
    if (
        config.catalog.is_configured
        and hasattr(app.state, "catalog_service")
        and app.state.catalog_service._sync_pipeline
    ):
        from .services.llm_cost_tracking import get_internal_cost_logger

        _internal_cost_logger = get_internal_cost_logger(
            usage_service=app.state.usage_service,
            db_session_factory=get_async_session_factory(),
        )
        app.state.catalog_service._sync_pipeline._cost_logger = _internal_cost_logger

    # Initialize PostgreSQL-backed or in-memory services depending on configuration
    use_in_memory = bool(os.getenv("USE_IN_MEMORY_STORE"))
    if not use_in_memory:
        app.state.session_service = SessionService()
        app.state.socket_session_service = SocketSessionService()
        app.state.conversation_service = ConversationService()
        app.state.messages_service = MessagesService(conversation_service=app.state.conversation_service)
    else:
        logger.warning(
            "USE_IN_MEMORY_STORE is set — using in-memory stores for sessions, "
            "conversations, and messages. Data will be lost on restart."
        )
        from .services.in_memory_conversation_service import InMemoryConversationService
        from .services.in_memory_messages_service import InMemoryMessagesService
        from .services.in_memory_session_service import InMemorySessionService
        from .services.in_memory_socket_session_service import InMemorySocketSessionService

        app.state.session_service = InMemorySessionService()
        app.state.socket_session_service = InMemorySocketSessionService()
        app.state.conversation_service = InMemoryConversationService()
        app.state.messages_service = InMemoryMessagesService(conversation_service=app.state.conversation_service)

    # Initialize file storage (uses IObjectStorageService abstraction)
    # Storage backend is determined by OBJECT_STORAGE_TYPE env var:
    # - "s3" (default): AWS S3
    # - "s3-compatible": MinIO, DigitalOcean Spaces, etc.
    # - "local": Local filesystem (development)
    app.state.file_storage_service = FileStorageService()
    logger.info("File storage initialized using %s backend", app.state.file_storage_service.storage_type)

    # Initialize OAuth service
    oidc_config = config.oidc
    app.state.oauth_service = OidcOAuth2Client(
        client_id=oidc_config.client_id,
        client_secret=oidc_config.client_secret.get_secret_value(),
        issuer=oidc_config.issuer,
    )

    # Initialize bug report repository and service
    app.state.bug_report_repository = BugReportRepository()
    app.state.bug_report_repository.set_audit_service(app.state.audit_service)

    app.state.bug_report_service = BugReportService()
    app.state.bug_report_service.set_repository(app.state.bug_report_repository)
    app.state.bug_report_service.set_notification_service(app.state.notification_service)

    # Initialize debug agent service (dispatches to agent-runner)
    app.state.debug_agent_service = DebugAgentService(
        bug_report_service=app.state.bug_report_service,
        db_session_factory=get_async_session_factory(),
        agent_runner_url=config.scheduler.agent_runner_url,
        oauth_service=app.state.oauth_service,
    )

    # Configure skill security service (assessor agent via agent-runner)
    from console_backend.services.skill_security_service import skill_security_service

    skill_security_service.configure(
        agent_runner_url=config.scheduler.agent_runner_url,
        oauth_service=app.state.oauth_service,
    )

    # Initialize voice session repository and service
    app.state.voice_session_repository = VoiceSessionRepository()
    app.state.voice_session_repository.set_audit_service(app.state.audit_service)
    app.state.voice_session_service = VoiceSessionService()
    app.state.voice_session_service.set_repository(app.state.voice_session_repository)

    # Initialize feedback repository and service
    app.state.feedback_repository = FeedbackRepository()

    app.state.feedback_service = FeedbackService()
    app.state.feedback_service.set_repository(app.state.feedback_repository)

    # Initialize delivery channel repository
    app.state.delivery_channel_repository = DeliveryChannelRepository()
    app.state.delivery_channel_repository.set_audit_service(app.state.audit_service)

    # Initialize scheduler services
    app.state.scheduled_job_repository = ScheduledJobRepository()
    app.state.scheduled_job_repository.set_audit_service(app.state.audit_service)

    app.state.scheduler_token_service = SchedulerTokenService(
        oidc_issuer=config.oidc.issuer,
        oidc_client_id=config.oidc.client_id,
        oidc_client_secret=config.oidc.client_secret.get_secret_value(),
    )

    app.state.scheduler_service = SchedulerService()
    app.state.scheduler_service.set_repository(app.state.scheduled_job_repository)
    app.state.scheduler_service.set_sub_agent_service(app.state.sub_agent_service)
    app.state.scheduler_service.set_delivery_channel_repository(app.state.delivery_channel_repository)
    app.state.delivery_reachability_repository = DeliveryReachabilityRepository()
    app.state.scheduler_service.set_reachability_repository(app.state.delivery_reachability_repository)
    app.state.scheduler_service.set_user_settings_service(app.state.user_settings_service)
    app.state.scheduler_service.set_notification_service(app.state.notification_service)
    # A subscription runs under its subscriber's vaulted offline token; the service holds
    # back (or refuses) subscriptions of users who have none yet.
    app.state.scheduler_service.set_token_service(app.state.scheduler_token_service)
    # Group membership changes drive default-job subscriptions (ADR-0010), as they do
    # default-agent activations.
    app.state.user_group_service.set_scheduler_service(app.state.scheduler_service)

    # Token broker: sign-in on behalf of registered clients, one offline token per user,
    # audience-scoped tokens minted from it (routers/broker_router.py).
    app.state.broker_client_repository = BrokerClientRepository()
    app.state.broker_client_repository.set_audit_service(app.state.audit_service)
    # Tool sets served by the MCP front door (routers/tool_set_router.py).
    app.state.tool_set_repository = ToolSetRepository()
    app.state.tool_set_repository.set_audit_service(app.state.audit_service)
    app.state.broker_service = BrokerService(
        client_repo=app.state.broker_client_repository,
        login_request_repo=BrokerLoginRequestRepository(),
        user_service=app.state.user_service,
        scheduler_token_service=app.state.scheduler_token_service,
    )

    _audience_log = logger.warning if bearer_audience_mode() == "report" else logger.info
    _audience_log(
        "Bearer audience: mode=%s%s; accepted audience %r; host tokens (scope nannos-embed-host) on the "
        "embed routes only",
        bearer_audience_mode().upper(),
        " (tokens for other audiences are ACCEPTED and only logged)" if bearer_audience_mode() == "report" else "",
        config.oidc.client_id,
    )

    # Nannos-held connections (ADR-0018 point 4): each user's upstream OAuth connection
    # to a tool server, encrypted with the vault's KMS key (routers/connection_router.py).
    app.state.connection_server_repository = ConnectionServerRepository()
    app.state.connection_server_repository.set_audit_service(app.state.audit_service)
    app.state.connection_service = ConnectionService(
        server_repo=app.state.connection_server_repository,
        connection_repo=UserConnectionRepository(),
        audit_service=app.state.audit_service,
        crypto=KmsEnvelopeCrypto(),
        oauth=UpstreamOAuthClient(
            timeout_seconds=config.connections.upstream_timeout_seconds, allow_http=config.is_local()
        ),
    )
    # A deleted user's connections are revoked and deleted with the account.
    app.state.user_service.set_connection_service(app.state.connection_service)

    async def _tell_sockets(user_id: str, server: str, event: str) -> None:
        # Every open window of the user: an authorization card waiting on ``server`` flips
        # and resumes its turn. Per replica, like the scheduler notices; a window whose
        # socket is elsewhere re-checks the connection when it is focused again.
        manager = getattr(app.state, "socket_notification_manager", None)
        if manager is None or event == "refreshed":
            return
        from .utils.socket_events import SocketEvents

        state = {"connected": "connected", "expired": "expired"}.get(event, "not_connected")
        await manager.emit_to_user(user_id, SocketEvents.CONNECTION_UPDATED, {"server": server, "state": state})

    app.state.connection_service.add_listener(_tell_sockets)
    # This backend's own tool calls (watch checks, the console's tool invoke) carry a
    # Nannos-held connection from that service directly, not over HTTP to itself.
    app.state.upstream_credentials = InProcessConnectionsProvider(
        connection_service=app.state.connection_service,
        session_factory=get_async_session_factory(),
        user_service=app.state.user_service,
    )
    if config.connections.enabled:
        set_upstream_credentials(app.state.upstream_credentials)

    # Nannos-owned tool access (ADR-0018 point 5) projected onto a LiteLLM key per user
    # (Amendment 1): group grants, the keys' lifecycle, the projector. The grants are admin
    # data either way; the keys exist only when TOOL_GATEWAYS lists litellm.
    from ringier_a2a_sdk.tools import parse_litellm_server_names

    app.state.group_tool_grant_repository = GroupToolGrantRepository()
    app.state.group_tool_grant_repository.set_audit_service(app.state.audit_service)
    app.state.litellm_key_client = LiteLLMKeyClient()
    # Parsed only where keys exist: a stray LITELLM_USER_KEY_DURATION must not stop a deployment
    # without LiteLLM from starting (where it does exist, a bad value stops it, by design).
    key_duration, key_renew_before = (
        key_lifetime(
            config.mcp_gateway.litellm_user_key_duration,
            config.mcp_gateway.litellm_user_key_renew_before,
            config.mcp_gateway.litellm_key_cache_seconds,
        )
        if config.mcp_gateway.litellm_enabled
        else (None, 0)
    )
    app.state.tool_access_service = ToolAccessService(
        grants=app.state.group_tool_grant_repository,
        keys=UserGatewayKeyRepository(),
        audit_service=app.state.audit_service,
        crypto=KmsEnvelopeCrypto(),
        proxy=app.state.litellm_key_client,
        server_names=parse_litellm_server_names(config.mcp_gateway.litellm_server_names),
        enabled=config.mcp_gateway.litellm_enabled,
        cache_seconds=config.mcp_gateway.litellm_key_cache_seconds,
        session_factory=get_async_session_factory(),
        key_duration_seconds=key_duration,
        key_renew_before_seconds=key_renew_before,
        max_min_ttl_seconds=config.mcp_gateway.litellm_user_key_max_min_ttl_seconds,
    )
    # A deleted or suspended user's key is revoked; membership changes re-project keys.
    app.state.user_service.set_tool_access_service(app.state.tool_access_service)
    app.state.user_group_service.set_tool_access_service(app.state.tool_access_service)
    if app.state.tool_access_service.enabled:
        set_litellm_key_source(
            LocalLiteLLMKeySource(
                resolve=app.state.tool_access_service.access_by_sub,
                cache_seconds=config.mcp_gateway.litellm_key_cache_seconds,
            )
        )
        # Gatana next to LiteLLM: which gateway serves a server for a user with no token at
        # hand (the scheduled-job pre-flight) is answered here, in process.
        set_litellm_user_servers(app.state.tool_access_service.servers_for_user)

    # Registering MCP servers at a gateway from the console (admin "MCP Servers" page):
    # the gateway's server-admin connector, the server's Nannos-held login and its grants.
    from .services.mcp_content_logging import McpContentLogging
    from .services.mcp_server_admin import LiteLLMServerAdmin, McpServerAdminService
    from .services.mcp_server_discovery import McpServerProber
    from .services.tool_gateways import registry as _tool_gateway_registry

    def _gateway_names() -> list[str]:
        try:
            return [g.name for g in _tool_gateway_registry()]
        except ValueError:  # a misconfigured TOOL_GATEWAYS is reported elsewhere
            return []

    app.state.mcp_server_admin_service = McpServerAdminService(
        connections=app.state.connection_service,
        tool_access=app.state.tool_access_service,
        connectors=(
            {
                "litellm": LiteLLMServerAdmin(
                    client=app.state.litellm_key_client,
                    server_names=parse_litellm_server_names(config.mcp_gateway.litellm_server_names),
                )
            }
            if config.mcp_gateway.litellm_enabled
            else {}
        ),
        gateway_names=_gateway_names,
        connections_enabled=lambda: bool(config.connections.enabled),
        caller_client_id=config.oidc.client_id,
        prober=McpServerProber(local=config.is_local()),
        content_logging=McpContentLogging(app.state.audit_service),
        resource_grants=app.state.resource_grant_repository,
    )

    # The tool-gateway service (the MCP front door, ADR-0018 Amendment 10): the front-door
    # token trade, and the gateway's tool-call log read for admins (only with TOOL_GATEWAY_URL).
    from .services.front_door_token_service import FrontDoorTokenService
    from .services.tool_call_log_client import ToolCallLogClient

    app.state.front_door_token_service = FrontDoorTokenService(
        user_service=app.state.user_service,
        token_service=app.state.scheduler_token_service,
        audit_service=app.state.audit_service,
    )
    app.state.tool_call_log_client = (
        ToolCallLogClient(
            base_url=config.tool_gateway.url,
            issuer=config.oidc.issuer,
            client_id=config.oidc.client_id,
            client_secret=config.oidc.client_secret.get_secret_value(),
            scope=config.tool_gateway.scope,
            timeout_seconds=config.tool_gateway.timeout_seconds,
        )
        if config.tool_gateway.url
        else None
    )

    app.state.scheduler_engine = SchedulerEngine(
        repo=app.state.scheduled_job_repository,
        delivery_channel_repo=app.state.delivery_channel_repository,
        token_service=app.state.scheduler_token_service,
        agent_runner_url=config.scheduler.agent_runner_url,
        db_session_factory=get_async_session_factory(),
        socket_notification_manager=app.state.socket_notification_manager,
        tick_interval_seconds=config.scheduler.tick_interval_seconds,
        claim_limit=config.scheduler.claim_limit,
        agent_access_check=app.state.scheduler_service.subscriber_can_run_agent,
    )
    # The other direction of the same pair: the service tells a newly auto-subscribed
    # member where their results will land, and the engine owns that dispatch (ADR-0010).
    app.state.scheduler_service.set_notice_sender(app.state.scheduler_engine.send_plain_notice)
    # Pre-flight for Nannos-held connections (ADR-0018 point 4): a job is refused, and a
    # run held, while its subscriber has not connected a server its tools need.
    app.state.scheduler_service.set_connection_preflight(ConnectionPreflight())
    app.state.scheduler_engine.set_connection_check(app.state.scheduler_service.missing_connections)

    # Initialize playbook service (connects to docstore database)
    from .db.docstore import get_docstore_session_factory

    app.state.playbook_service = PlaybookService()
    docstore_factory = get_docstore_session_factory()
    if docstore_factory:
        app.state.playbook_service.set_db_session_factory(docstore_factory)
    else:
        logger.warning("Docstore not configured — playbook management API will be unavailable")

    # Initialize skill activation service
    from .services.skill_activation_service import SkillActivationService

    app.state.skill_activation_service = SkillActivationService()
    app.state.skill_activation_service.set_playbook_service(app.state.playbook_service)
    app.state.skill_activation_service.set_sub_agent_service(app.state.sub_agent_service)
    app.state.skill_activation_service.set_user_service(app.state.user_service)
    # ADR-0011: a registry row's content change bumps every following referrer, in the
    # writer's transaction.
    app.state.skill_registry_service.set_content_changed_hook(
        app.state.skill_activation_service.bump_following_referrers
    )
    # ADR-0013: an own skill edited outside a config save writes the owner's config version.
    app.state.skill_registry_service.set_owner_edit_hook(app.state.sub_agent_service.bump_own_skill)

    # Initialize orchestrator cookie cache
    app.state.orchestrator_cookie_cache = OrchestratorCookieCache(
        session_service=app.state.session_service,
        ttl=60,  # 60 second cache TTL
        maxsize=10000,  # 10k max entries
    )


async def cleanup_services(app: "FastAPI") -> None:
    """Clean up service resources from app.state.

    Called during FastAPI lifespan shutdown.

    Args:
        app: The FastAPI application instance
    """
    if hasattr(app.state, "oauth_service") and app.state.oauth_service is not None:
        await app.state.oauth_service.close()

    if hasattr(app.state, "model_gateway_service") and app.state.model_gateway_service is not None:
        await app.state.model_gateway_service.aclose()


__all__ = [
    "cleanup_services",
    "initialize_services",
]
