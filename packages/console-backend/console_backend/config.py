"""Configuration for the A2A Inspector application."""

import json
import logging
import os
from urllib.parse import urlencode, urlsplit

from pydantic import BaseModel, Field, SecretStr

_config_logger = logging.getLogger(__name__)


class OidcConfig(BaseModel):
    """OIDC configuration."""

    client_id: str = Field(default_factory=lambda: os.getenv("OIDC_CLIENT_ID", ""))
    client_secret: SecretStr = Field(default_factory=lambda: SecretStr(os.getenv("OIDC_CLIENT_SECRET", "")))
    issuer: str = Field(default_factory=lambda: os.getenv("OIDC_ISSUER", ""))
    scope: str = Field(default="openid profile email offline_access")
    #: ``enforce`` refuses a Bearer token whose audience is not accepted; ``report`` accepts
    #: it and logs the caller (client, audiences, route), to find callers before enforcing.
    bearer_audience_mode: str = Field(default_factory=lambda: os.getenv("OIDC_BEARER_AUDIENCE_MODE", "enforce"))
    #: The first-party CLI's client id (authorization code with PKCE). A person's token reaches
    #: an admin route only from this client, with the ``console:admin`` scope (ADR-0019).
    cli_client_id: str = Field(default_factory=lambda: os.getenv("OIDC_CLI_CLIENT_ID", "nannos-cli"))
    #: How long a CLI admin elevation lasts, from the sign-in (`auth_time`) that obtained the
    #: ``console:admin`` scope (ADR-0019). The identity provider cannot shorten the tokens of one
    #: optional scope, and refreshing keeps the scope for the whole session; this bounds it.
    cli_admin_max_age_seconds: int = Field(
        default_factory=lambda: int(os.getenv("OIDC_CLI_ADMIN_MAX_AGE_SECONDS", "900"))
    )


def _read_cors_allowed_chat_origins() -> list[str]:
    """CORS_ALLOWED_CHAT_ORIGINS, falling back to the pre-rename EMBED_ALLOWED_ORIGINS.

    The fallback bridges the image/gitops rollout gap and is logged so it gets
    cleaned up; remove it once every cluster substitutes the new name.
    """
    raw = os.getenv("CORS_ALLOWED_CHAT_ORIGINS")
    if raw is None and os.getenv("EMBED_ALLOWED_ORIGINS") is not None:
        _config_logger.warning("EMBED_ALLOWED_ORIGINS is deprecated; rename it to CORS_ALLOWED_CHAT_ORIGINS")
        raw = os.getenv("EMBED_ALLOWED_ORIGINS")
    return [o.strip() for o in (raw or "").split(",") if o.strip()]


class FederatedIdp(BaseModel):
    """A single external IdP trusted for cross-IdP token exchange (ADR-0002
    Amendment 2, browser leg). Its tokens are validated OFFLINE against the
    issuer's JWKS (no client credentials at the foreign IdP)."""

    name: str
    issuer: str
    # Expected audience/azp on the incoming foreign token (optional but recommended).
    audience: str | None = None


class FederationConfig(BaseModel):
    """Cross-IdP federation for the embedded browser leg. Populated from the
    ``FEDERATED_IDPS`` env var — a JSON array of ``{name, issuer, audience?}``.
    EMPTY by default, which leaves ``/api/v1/auth/federated-exchange`` inert; the
    endpoint only accepts issuers listed here (the trust allowlist)."""

    idps: list[FederatedIdp] = Field(default_factory=list)

    @staticmethod
    def _load_idps() -> list["FederatedIdp"]:
        raw = os.getenv("FEDERATED_IDPS", "").strip()
        if not raw:
            return []
        try:
            data = json.loads(raw)
            return [FederatedIdp(**item) for item in data]
        except Exception as exc:  # noqa: BLE001 — bad config must not crash boot
            _config_logger.error("Ignoring FEDERATED_IDPS: could not parse (%s)", exc)
            return []

    def issuer_map(self) -> dict[str, "FederatedIdp"]:
        return {idp.issuer: idp for idp in self.idps}


class FileStorageConfig(BaseModel):
    """S3 configuration for user-uploaded files including audio recordings."""

    bucket: str = Field(default_factory=lambda: os.getenv("FILES_S3_BUCKET", "dev-nannos-infrastructure-agents-files"))
    presigned_ttl_seconds: int = Field(default_factory=lambda: int(os.getenv("FILES_PRESIGNED_TTL_SECONDS", "3600")))
    prefix: str = Field(default_factory=lambda: os.getenv("FILES_S3_PREFIX", ""))


class PostgresConfig(BaseModel):
    """PostgreSQL database configuration."""

    host: str = Field(default_factory=lambda: os.getenv("POSTGRES_HOST", "localhost"))
    port: int = Field(default_factory=lambda: int(os.getenv("POSTGRES_PORT", "5432")))
    database: str = Field(default_factory=lambda: os.getenv("POSTGRES_DB", "console"))
    user: str = Field(default_factory=lambda: os.getenv("POSTGRES_USER", "postgres"))
    password: SecretStr = Field(default_factory=lambda: SecretStr(os.getenv("POSTGRES_PASSWORD", "password")))
    default_schema: str = Field(default_factory=lambda: os.getenv("POSTGRES_SCHEMA", "console"))

    @property
    def connection_url(self) -> str:
        """Build async PostgreSQL connection URL for SQLAlchemy."""
        return f"postgresql+asyncpg://{self.user}:{self.password.get_secret_value()}@{self.host}:{self.port}/{self.database}"

    @property
    def sync_connection_url(self) -> str:
        """Build sync PostgreSQL connection URL for SQLAlchemy."""
        return f"postgresql://{self.user}:{self.password.get_secret_value()}@{self.host}:{self.port}/{self.database}"


class DocstoreConfig(BaseModel):
    """Docstore (LangGraph store) database configuration.

    Connects to the orchestrator's docstore database for reading/writing
    playbook files directly from the store table.
    """

    host: str = Field(default_factory=lambda: os.getenv("DOCSTORE_HOST", os.getenv("POSTGRES_HOST", "localhost")))
    port: int = Field(default_factory=lambda: int(os.getenv("DOCSTORE_PORT", os.getenv("POSTGRES_PORT", "5432"))))
    database: str = Field(default_factory=lambda: os.getenv("DOCSTORE_DB", "docstore"))
    user: str = Field(default_factory=lambda: os.getenv("DOCSTORE_USER", os.getenv("POSTGRES_USER", "postgres")))
    password: SecretStr = Field(
        default_factory=lambda: SecretStr(os.getenv("DOCSTORE_PASSWORD", os.getenv("POSTGRES_PASSWORD", "password")))
    )

    @property
    def connection_url(self) -> str:
        """Build async PostgreSQL connection URL for SQLAlchemy."""
        return f"postgresql+asyncpg://{self.user}:{self.password.get_secret_value()}@{self.host}:{self.port}/{self.database}"

    @property
    def is_configured(self) -> bool:
        """Check if docstore connection is properly configured."""
        return bool(self.host and self.password.get_secret_value())


class OrchestratorConfig(BaseModel):
    """Orchestrator agent configuration for token exchange."""

    client_id: str = Field(default_factory=lambda: os.getenv("ORCHESTRATOR_CLIENT_ID", ""))
    base_domain: str = Field(default_factory=lambda: os.getenv("ORCHESTRATOR_BASE_DOMAIN", ""))
    environment: str = Field(
        default_factory=lambda: os.getenv("ORCHESTRATOR_ENVIRONMENT", os.getenv("ENVIRONMENT", "local"))
    )

    def is_local(self) -> bool:
        """Check if orchestrator is running locally."""
        return self.environment == "local"

    def is_dev(self) -> bool:
        """Check if orchestrator is in dev/staging environment."""
        return self.environment in ("dev", "stg")

    def is_production(self) -> bool:
        """Check if orchestrator is in production environment."""
        return self.environment == "prod"


class KeycloakAdminConfig(BaseModel):
    """Keycloak Admin API configuration for group synchronization."""

    admin_client_id: str = Field(default_factory=lambda: os.getenv("KEYCLOAK_ADMIN_CLIENT_ID", ""))
    admin_client_secret: SecretStr = Field(
        default_factory=lambda: SecretStr(os.getenv("KEYCLOAK_ADMIN_CLIENT_SECRET", ""))
    )
    group_name_prefix: str = Field(default_factory=lambda: os.getenv("KEYCLOAK_GROUP_NAME_PREFIX", ""))
    #: This environment's realm role, kept equal to its platform administrators (ADR-0019);
    #: Keycloak issues the `console:admin` scope only to holders of such a role. One per
    #: environment (`<env>-nannos-platform-admin`), because the realm is shared and the role is
    #: reconciled both ways. Provisioned by the Keycloak provisioner, never created here. Empty
    #: (the default): no role sync, so a stack that shares a realm (a local slot on the remote
    #: identity provider) never touches another environment's role.
    platform_admin_role: str = Field(default_factory=lambda: os.getenv("KEYCLOAK_PLATFORM_ADMIN_ROLE", ""))
    #: How often the role's members are reconciled with the administrators, both ways.
    platform_admin_reconcile_seconds: int = Field(
        default_factory=lambda: int(os.getenv("KEYCLOAK_PLATFORM_ADMIN_RECONCILE_SECONDS", "600"))
    )


class MCPGatewayConfig(BaseModel):
    """Tool gateways (ADR-0018): which gateways this deployment routes MCP tools through.

    ``url``/``client_id`` configure the Gatana gateway; ``gateways`` (``TOOL_GATEWAYS``)
    names the gateways in use (gatana, litellm, or both) and, when unset, is ``gatana`` when
    its URL is set. See ``ringier_a2a_sdk.tools.build_gateways``.
    """

    url: str = Field(
        default_factory=lambda: os.getenv("MCP_GATEWAY_URL", "https://nannos.gatana.nannos.ringier.ch/mcp")
    )
    client_id: str = Field(default_factory=lambda: os.getenv("MCP_GATEWAY_CLIENT_ID", "gatana"))
    gateways: str = Field(default_factory=lambda: os.getenv("TOOL_GATEWAYS", ""))
    #: Gatana's web UI, for links from the console (``GATANA_UI_URL``); unset: the origin of
    #: ``url`` when this deployment uses Gatana.
    ui_url_override: str = Field(default_factory=lambda: os.getenv("GATANA_UI_URL", "").rstrip("/"))

    @property
    def gatana_ui_url(self) -> str:
        """Gatana's web UI, or "" when this deployment routes no tools through Gatana."""
        uses_gatana = "gatana" in self.gateways if self.gateways.strip() else bool(self.url)
        if not uses_gatana:
            return ""
        if self.ui_url_override:
            return self.ui_url_override
        parts = urlsplit(self.url)
        return f"{parts.scheme}://{parts.netloc}" if parts.scheme and parts.netloc else ""

    # The LiteLLM tool gateway (ADR-0018 Amendment 1): one LiteLLM instance serves models (the
    # app key) and tools (a virtual key per user, minted with the master key the model gateway
    # config already holds). Its MCP base URL defaults to the model gateway's.
    litellm_mcp_url: str = Field(
        default_factory=lambda: os.getenv("LITELLM_MCP_URL") or os.getenv("LLM_GATEWAY_URL", "")
    )
    #: JSON object slug -> LiteLLM server name, for slugs whose default ("-" -> "_") is wrong.
    litellm_server_names: str = Field(default_factory=lambda: os.getenv("LITELLM_SERVER_NAMES", ""))
    #: How long a Nannos service may cache a user's key (the route says so with every key).
    litellm_key_cache_seconds: int = Field(default_factory=lambda: int(os.getenv("LITELLM_KEY_CACHE_SECONDS", "60")))
    #: How long a user's LiteLLM key lives at the proxy (``LITELLM_USER_KEY_DURATION``: ``30s``,
    #: ``15m``, ``1h``, ``1d``; ``never`` for a key without expiry). A key is renewed before it
    #: expires (:attr:`litellm_user_key_renew_before`), so no holder ever sends an expired one.
    litellm_user_key_duration: str = Field(default_factory=lambda: os.getenv("LITELLM_USER_KEY_DURATION", "1h"))
    #: A key with less than this left is replaced by a new one on its next hand-out; the old one
    #: stays valid until its own expiry, so a holder's cached copy or a call in flight never fails.
    litellm_user_key_renew_before: str = Field(
        default_factory=lambda: os.getenv("LITELLM_USER_KEY_RENEW_BEFORE", "10m")
    )
    #: The longest ``min_ttl_seconds`` a caller may ask a key to last (a voice call's longest
    #: duration); larger asks are clamped to it.
    litellm_user_key_max_min_ttl_seconds: int = Field(
        default_factory=lambda: int(os.getenv("LITELLM_USER_KEY_MAX_MIN_TTL_SECONDS", "7200"))
    )
    #: How often the projector writes marked keys and pending revocations to the proxy.
    litellm_projection_interval_seconds: float = Field(
        default_factory=lambda: float(os.getenv("LITELLM_PROJECTION_INTERVAL_SECONDS", "10"))
    )
    #: How often every key is recomputed (catches changes no code path marked).
    litellm_reconcile_interval_seconds: float = Field(
        default_factory=lambda: float(os.getenv("LITELLM_RECONCILE_INTERVAL_SECONDS", "900"))
    )
    #: Whether this console may change a group's access to Gatana servers. Every environment
    #: (dev, staging, prod) shares ONE Gatana organization, so such a write changes it for all
    #: of them: only the environment that owns the outbound SCIM sync to Gatana sets it
    #: (``GATANA_ACCESS_WRITABLE=true``). Off, the group page shows Gatana access read-only.
    gatana_access_writable: bool = Field(
        default_factory=lambda: os.getenv("GATANA_ACCESS_WRITABLE", "false").strip().lower() in ("1", "true", "yes")
    )

    @property
    def litellm_enabled(self) -> bool:
        """Whether ``TOOL_GATEWAYS`` lists the LiteLLM gateway (it is never inferred)."""
        from ringier_a2a_sdk.tools import GatewayConfigError, parse_tool_gateways

        try:
            return any(spec.name == "litellm" for spec in parse_tool_gateways(self.gateways))
        except GatewayConfigError:
            return False


class ModelGatewayConfig(BaseModel):
    """LiteLLM Model Gateway — admin/management access.

    console-backend is the sole writer of the proxy's /model/* management API and
    holds the master key (kept server-side, never exposed to the frontend).
    """

    url: str = Field(default_factory=lambda: os.getenv("LLM_GATEWAY_URL", "http://litellm-proxy.nannos.svc"))
    master_key: SecretStr = Field(default_factory=lambda: SecretStr(os.getenv("LITELLM_MASTER_KEY", "")))
    # Default Vertex AI *serving region* suggested for newly registered Vertex models — the region
    # the model is served from (e.g. the `eu` multi-region endpoint), NOT the GCP project's home
    # region (GCP_LOCATION) nor the project id (vertex_project). Mirrors the proxy's
    # DEFAULT_VERTEXAI_LOCATION so the console suggests the same region the proxy falls back to for
    # models that don't pin their own vertex_location. EU matches our data-residency posture; a
    # wrong region makes some models (e.g. gemini embeddings) 404. Override per deployment.
    default_vertex_location: str = Field(default_factory=lambda: os.getenv("DEFAULT_VERTEXAI_LOCATION", "eu"))
    # Default GCP project suggested for new Vertex models (the deployment's project id, from
    # GCP_PROJECT_ID). Only a UI placeholder hint — the proxy resolves the real project from its
    # pod credentials (ADC), so this is normally left blank. Empty when unset; never hardcode a
    # project id in code (it is deployment-specific).
    default_vertex_project: str = Field(default_factory=lambda: os.getenv("GCP_PROJECT_ID", ""))
    # Bedrock region a deployment falls back to when it pins no aws_region_name of its own: the
    # proxy pod's AWS_REGION, the same env this service reads for its own AWS clients. Nothing is
    # injected into the deployment (unlike vertex_location) — it is the UI's honest answer to "which
    # region will this model be called in", because Bedrock model availability is REGIONAL and a
    # model missing from that region fails registration with AWS's opaque "The provided model
    # identifier is invalid" (e.g. amazon.nova-2-multimodal-embeddings-v1:0 exists only in
    # us-east-1, verified 2026-08-05, while amazon.titan-embed-image-v1 is also in eu-central-1).
    # AWS_BEDROCK_REGION is the deployment's explicit Bedrock region (what the proxy's model configs
    # interpolate and what scripts/start-local.sh exports); AWS_REGION is the generic fallback this
    # service already uses for its own AWS clients. `or` rather than a getenv default because an env
    # var set to "" must fall through, not win — that produced a UI hint with a blank region.
    default_bedrock_region: str = Field(
        default_factory=lambda: os.getenv("AWS_BEDROCK_REGION") or os.getenv("AWS_REGION") or "eu-central-1"
    )
    # Regions the registration UI probes for Bedrock model availability (on top of the gateway's own,
    # which is always probed first). Each is one ListFoundationModels call, cached for hours, so keep
    # this to the regions this org would actually serve from. Requires bedrock:ListFoundationModels;
    # without it the UI just doesn't show availability (see bedrock_availability_service).
    bedrock_availability_regions: list[str] = Field(
        default_factory=lambda: [
            r.strip()
            for r in (os.getenv("BEDROCK_AVAILABILITY_REGIONS") or "eu-central-1,eu-west-1,us-east-1,us-west-2").split(
                ","
            )
            if r.strip()
        ]
    )


class SchedulerConfig(BaseModel):
    """Scheduler engine configuration."""

    tick_interval_seconds: int = Field(default_factory=lambda: int(os.getenv("SCHEDULER_TICK_INTERVAL_SECONDS", "30")))
    claim_limit: int = Field(default_factory=lambda: int(os.getenv("SCHEDULER_CLAIM_LIMIT", "10")))
    agent_runner_url: str = Field(default_factory=lambda: os.getenv("AGENT_RUNNER_URL", "http://localhost:5005"))


class OutboundScimConfig(BaseModel):
    """Outbound SCIM provisioning configuration."""

    nightly_sync_enabled: bool = Field(
        default_factory=lambda: os.getenv("OUTBOUND_SCIM_NIGHTLY_SYNC_ENABLED", "true").lower() == "true"
    )
    nightly_sync_hour_utc: int = Field(
        default_factory=lambda: int(os.getenv("OUTBOUND_SCIM_NIGHTLY_SYNC_HOUR_UTC", "2"))
    )


class AutoApproveConfig(BaseModel):
    """Auto-approve constraints for sub-agents."""

    max_system_prompt_length: int = Field(
        default_factory=lambda: int(os.getenv("AUTO_APPROVE_MAX_SYSTEM_PROMPT_LENGTH", "500"))
    )
    max_mcp_tools_count: int = Field(default_factory=lambda: int(os.getenv("AUTO_APPROVE_MAX_MCP_TOOLS_COUNT", "3")))


class TwilioVerifyConfig(BaseModel):
    """Twilio Verify configuration for phone number verification."""

    account_sid: str = Field(default_factory=lambda: os.getenv("TWILIO_ACCOUNT_SID", ""))
    api_key: str = Field(default_factory=lambda: os.getenv("TWILIO_VERIFY_API_KEY", ""))
    api_secret: SecretStr = Field(default_factory=lambda: SecretStr(os.getenv("TWILIO_VERIFY_API_SECRET", "")))
    verify_service_sid: str = Field(default_factory=lambda: os.getenv("TWILIO_VERIFY_SERVICE_SID", ""))

    @property
    def is_configured(self) -> bool:
        """Check if Twilio Verify is fully configured."""
        return bool(
            self.account_sid and self.api_key and self.api_secret.get_secret_value() and self.verify_service_sid
        )


class LangsmithConfig(BaseModel):
    """LangSmith configuration for frontend trace links."""

    organization_id: str = Field(default_factory=lambda: os.getenv("LANGSMITH_ORGANIZATION_ID", ""))
    project_id: str = Field(default_factory=lambda: os.getenv("LANGSMITH_PROJECT_ID", ""))


class FrontendConfig(BaseModel):
    """Configuration served to the frontend via GET /api/v1/config."""

    langsmith: LangsmithConfig = Field(default_factory=LangsmithConfig)
    auto_approve: AutoApproveConfig = Field(default_factory=AutoApproveConfig)

    def build_response(
        self,
        *,
        oidc_issuer: str,
        orchestrator_base_domain: str,
        external_skill_search: bool = False,
        gatana_ui_url: str = "",
        service_account_client_prefix: str = "sa-",
    ) -> dict:
        """Build the JSON response for GET /api/v1/config.

        Derives keycloak and orchestrator URLs from existing backend config
        so no additional env vars are needed.
        """
        # Derive keycloak base URL and realm from OIDC_ISSUER
        # e.g. "https://login.example.com/realms/nannos" → base="https://login.example.com", realm="nannos"
        keycloak_base_url = ""
        keycloak_realm = ""
        if "/realms/" in oidc_issuer:
            base, realm = oidc_issuer.rsplit("/realms/", 1)
            keycloak_base_url = base
            keycloak_realm = realm

        # Derive orchestrator URL with protocol detection (http for localhost, https otherwise)
        domain = orchestrator_base_domain
        if "localhost" in domain or "127.0.0.1" in domain:
            orchestrator_url = f"http://{domain}"
        else:
            orchestrator_url = f"https://{domain}"

        return {
            "orchestratorUrl": orchestrator_url,
            "keycloakBaseUrl": keycloak_base_url,
            "keycloakRealm": keycloak_realm,
            "langsmith": {
                "organizationId": self.langsmith.organization_id,
                "projectId": self.langsmith.project_id,
            },
            "autoApprove": {
                "maxSystemPromptLength": self.auto_approve.max_system_prompt_length,
                "maxMcpToolsCount": self.auto_approve.max_mcp_tools_count,
            },
            "features": {
                "externalSkillSearch": external_skill_search,
            },
            # Where the console links a Gatana-served tool call to (the Tool activity page);
            # empty when this deployment uses no Gatana.
            "gatanaUiUrl": gatana_ui_url,
            # What a service account's clientId starts with here (`sa-<environment prefix>`): the
            # create form shows it before the slug.
            "serviceAccountClientPrefix": service_account_client_prefix,
        }


class CatalogConfig(BaseModel):
    """Catalog system configuration."""

    google_oauth_client_id: str = Field(default_factory=lambda: os.getenv("GOOGLE_OAUTH_CLIENT_ID", ""))
    google_oauth_client_secret: SecretStr = Field(
        default_factory=lambda: SecretStr(os.getenv("GOOGLE_OAUTH_CLIENT_SECRET", ""))
    )
    google_oauth_redirect_uri: str = Field(
        default_factory=lambda: os.getenv(
            "GOOGLE_OAUTH_REDIRECT_URI", "http://localhost:5001/api/v1/catalogs/connect/callback"
        )
    )
    thumbnails_s3_bucket: str = Field(
        default_factory=lambda: os.getenv("CATALOG_THUMBNAILS_S3_BUCKET", "dev-nannos-catalog-thumbnails")
    )
    vector_bucket_name: str = Field(
        default_factory=lambda: os.getenv("CATALOG_VECTOR_BUCKET_NAME", "dev-nannos-catalog-vectors")
    )
    vector_store_backend: str = Field(default_factory=lambda: os.getenv("CATALOG_VECTOR_STORE_BACKEND", "s3_vectors"))
    kms_key_id: str = Field(
        default_factory=lambda: os.getenv(
            "CATALOG_TOKEN_KMS_KEY_ID", os.getenv("KMS_VAULT_KEY_ID", "alias/dev-nannos-sensitive-data-kms-key")
        )
    )
    sync_interval_seconds: int = Field(default_factory=lambda: int(os.getenv("CATALOG_SYNC_INTERVAL_SECONDS", "86400")))
    sync_tick_interval_seconds: int = Field(
        default_factory=lambda: int(os.getenv("CATALOG_SYNC_TICK_INTERVAL_SECONDS", "300"))
    )
    sync_max_concurrent: int = Field(default_factory=lambda: int(os.getenv("CATALOG_SYNC_MAX_CONCURRENT", "3")))
    auto_sync_enabled: bool = Field(
        default_factory=lambda: os.getenv("CATALOG_AUTO_SYNC_ENABLED", "true").lower() == "true"
    )

    @property
    def is_configured(self) -> bool:
        """Check if Google OAuth is fully configured for catalog connections."""
        return bool(self.google_oauth_client_id and self.google_oauth_client_secret.get_secret_value())


class SkillsRegistryConfig(BaseModel):
    """Configuration for skills sourcing (Git-first, registry-optional)."""

    # Git provider (primary source — always available)
    github_token: SecretStr | None = Field(
        default_factory=lambda: SecretStr(t) if (t := os.getenv("GITHUB_TOKEN")) else None
    )
    github_app_id: str | None = Field(default_factory=lambda: os.getenv("GITHUB_APP_ID"))
    github_app_private_key: SecretStr | None = Field(
        default_factory=lambda: SecretStr(t) if (t := os.getenv("GITHUB_APP_PRIVATE_KEY")) else None
    )
    github_api_base_url: str = Field(default_factory=lambda: os.getenv("GITHUB_API_BASE_URL", "https://api.github.com"))

    # Registry adapter (optional discovery/search layer)
    registry_url: str = Field(default_factory=lambda: os.getenv("SKILL_REGISTRY_URL", "https://skills.sh"))
    registry_api_key: SecretStr | None = Field(
        default_factory=lambda: SecretStr(t) if (t := os.getenv("SKILL_REGISTRY_API_KEY")) else None
    )


class VoiceAgentConfig(BaseModel):
    """Voice-agent service principal configuration."""

    client_id: str = Field(default_factory=lambda: os.getenv("VOICE_AGENT_CLIENT_ID", "voice-agent"))


class BrokerConfig(BaseModel):
    """Token broker (``/api/v1/auth/broker``): console-backend runs the login for chat
    clients and the cockpit BFF, vaults the offline token, and mints tokens for them.

    Which clients may use it is admin data (``/api/v1/admin/broker-clients``), not config.
    """

    enabled: bool = Field(default_factory=lambda: os.getenv("BROKER_ENABLED", "true").lower() == "true")
    #: How long a client has to redeem the one-time code it was handed.
    code_ttl_seconds: int = Field(default_factory=lambda: int(os.getenv("BROKER_CODE_TTL_SECONDS", "60")))
    #: How long a started login may take. Matches the OAuth-state session's 10 minutes.
    login_request_ttl_seconds: int = Field(
        default_factory=lambda: int(os.getenv("BROKER_LOGIN_REQUEST_TTL_SECONDS", "600"))
    )
    #: Audiences every client may have tokens minted for, in addition to its own client
    #: id: what each chat client needs (the orchestrator for chat and task recovery,
    #: console-backend for feedback and scheduled-run resumes). Comma-separated env.
    always_granted_audiences: list[str] = Field(
        default_factory=lambda: [
            a.strip()
            for a in os.getenv("BROKER_ALWAYS_GRANTED_AUDIENCES", "orchestrator,agent-console").split(",")
            if a.strip()
        ]
    )


def _default_connection_token_callers() -> list[str]:
    """The Nannos services whose calls carry tool credentials: the orchestrator (chat
    turns), agent-runner (scheduled runs), the voice agent and the tool-gateway (the MCP
    front door, ADR-0018 Amendment 10)."""
    raw = os.getenv("CONNECTIONS_TOKEN_CALLERS")
    if raw is not None:
        return [c.strip() for c in raw.split(",") if c.strip()]
    callers = [
        os.getenv("ORCHESTRATOR_CLIENT_ID", ""),
        "agent-runner",
        os.getenv("VOICE_AGENT_CLIENT_ID", "voice-agent"),
        "tool-gateway",
    ]
    return [c for c in dict.fromkeys(callers) if c]


class ConnectionsConfig(BaseModel):
    """Nannos-held connections (``/api/v1/connections``, ADR-0018 point 4): console-backend
    runs each user's OAuth flow against a tool server's authorization server, keeps the
    refresh token, and hands Nannos services short-lived access tokens.

    Which servers are Nannos-held is admin data (``/api/v1/admin/connection-servers``).
    """

    enabled: bool = Field(default_factory=lambda: os.getenv("CONNECTIONS_ENABLED", "true").lower() == "true")
    #: How long a started connect may take before its callback is refused.
    login_request_ttl_seconds: int = Field(
        default_factory=lambda: int(os.getenv("CONNECTIONS_LOGIN_REQUEST_TTL_SECONDS", "600"))
    )
    #: Timeout of every call to an upstream authorization server.
    upstream_timeout_seconds: float = Field(
        default_factory=lambda: float(os.getenv("CONNECTIONS_UPSTREAM_TIMEOUT_SECONDS", "15"))
    )
    #: The ``azp`` of the tokens allowed to call ``POST .../access-token``: the user's own
    #: token, exchanged for this backend's audience by one of these services. Comma-separated.
    token_callers: list[str] = Field(default_factory=_default_connection_token_callers)
    #: The name dynamic client registration gives the upstream for this deployment.
    client_name: str = Field(default_factory=lambda: os.getenv("CONNECTIONS_CLIENT_NAME", "Nannos"))


def _split_words(raw: str) -> list[str]:
    return [w for w in raw.replace(",", " ").split() if w]


class ToolGatewayConfig(BaseModel):
    """What console-backend does for the tool-gateway service, the MCP front door for outside
    chat clients (ADR-0018 Amendment 10): it trades an app's front-door token for the user's
    ``tool-gateway`` token, and reads the gateway's tool-call log for the console.

    Existing Keycloak clients keep their tokens: ``agent-console`` reaches the gateway's
    audience only through the optional client scope ``scope`` (an audience mapper), which
    console-backend names on exactly the two requests made for the gateway.
    """

    #: The gateway's base URL (``http://tool-gateway:8080``). Unset: the tool-call log is not
    #: served (``/api/v1/admin/tool-calls`` answers 404).
    url: str = Field(default_factory=lambda: os.getenv("TOOL_GATEWAY_URL", "").rstrip("/"))
    #: The audience a front-door token carries (``aud``, exactly). Console bearer paths refuse a
    #: token for it. Unset: ``FRONTEND_URL``'s scheme and port with ``mcp.`` before its host,
    #: path ``/mcp`` (the front door's resource URL).
    front_door_audience_override: str = Field(default_factory=lambda: os.getenv("FRONT_DOOR_AUDIENCE", ""))
    #: The URL outside apps enter (the tool-gateway's ``FRONT_DOOR_RESOURCE_URL``); tool sets
    #: are served under it. Unset: the same default as the audience's.
    front_door_resource_url_override: str = Field(
        default_factory=lambda: os.getenv("FRONT_DOOR_RESOURCE_URL", "").rstrip("/")
    )
    #: The ``azp`` of the client-credentials tokens allowed to trade a front-door token. A user
    #: token exchanged by one of these clients is also how a console tool recognises a call made
    #: for an outside app (``routers/catalog_mcp_tools._from_outside_app``).
    front_door_token_callers: list[str] = Field(
        default_factory=lambda: _split_words(os.getenv("FRONT_DOOR_TOKEN_CALLERS", "tool-gateway"))
    )
    #: The gateway's own client id: the audience of the user tokens minted for it.
    audience: str = Field(default_factory=lambda: os.getenv("TOOL_GATEWAY_AUDIENCE", "tool-gateway"))
    #: The optional client scope of ``agent-console`` that adds :attr:`audience` to a token.
    scope: str = Field(default_factory=lambda: os.getenv("TOOL_GATEWAY_SCOPE", "nannos-tool-gateway"))
    #: How long one read of the tool-call log may take.
    timeout_seconds: float = Field(default_factory=lambda: float(os.getenv("TOOL_GATEWAY_TIMEOUT_SECONDS", "15")))


def _env_bool(name: str, default: str) -> bool:
    return os.getenv(name, default).strip().lower() in ("1", "true", "yes", "on")


class WebGroundingConfig(BaseModel):
    """Structured web search + question-focused fetch (``console_web_query`` /
    ``console_web_fetch``, services/web_grounding). Off by default; ``console_web_search``
    (the grounded-model search) is unaffected unless ``hide_legacy_search`` is set.

    The search provider is chosen per deployment, like the other gateway features
    (ADR-0018): ``litellm`` = the model gateway's ``/v1/search/{tool}`` (backend and its key
    in the gateway's ``search_tools`` config), ``searxng`` = a self-hosted SearXNG.
    """

    enabled: bool = Field(default_factory=lambda: _env_bool("WEB_GROUNDING_ENABLED", "false"))
    #: Hide ``console_web_search`` from tool listings while the new tools are on, so an agent
    #: is not offered two search tools. The endpoint keeps answering stored whitelists.
    hide_legacy_search: bool = Field(default_factory=lambda: _env_bool("WEB_GROUNDING_HIDE_LEGACY_SEARCH", "false"))
    search_provider: str = Field(default_factory=lambda: os.getenv("WEB_SEARCH_PROVIDER", "litellm").strip().lower())
    #: ``search_tool_name`` in the gateway's ``search_tools`` config.
    search_tool: str = Field(default_factory=lambda: os.getenv("WEB_SEARCH_TOOL", "web-search"))
    #: The backend behind that tool (``brave``, ``perplexity``, ``exa_ai``, ``tavily``,
    #: ``searxng``, ``you_com``, …), so freshness/language map to the backend's own params.
    #: Empty = read it from the gateway's ``GET /v1/search/tools``.
    search_backend: str = Field(default_factory=lambda: os.getenv("WEB_SEARCH_BACKEND", "").strip().lower())
    searxng_url: str = Field(default_factory=lambda: os.getenv("WEB_SEARCH_SEARXNG_URL", "http://searxng:8080"))
    max_queries: int = Field(default_factory=lambda: int(os.getenv("WEB_SEARCH_MAX_QUERIES", "5")))
    max_results_per_query: int = Field(default_factory=lambda: int(os.getenv("WEB_SEARCH_MAX_RESULTS", "8")))
    #: Search results are cached per (query, filters) this long. 0 disables; set 0 for a
    #: backend whose terms forbid storing results.
    search_cache_ttl_seconds: int = Field(default_factory=lambda: int(os.getenv("WEB_SEARCH_CACHE_TTL_SECONDS", "600")))

    fetch_max_urls: int = Field(default_factory=lambda: int(os.getenv("WEB_FETCH_MAX_URLS", "8")))
    fetch_timeout_seconds: float = Field(default_factory=lambda: float(os.getenv("WEB_FETCH_TIMEOUT_SECONDS", "8")))
    fetch_max_bytes: int = Field(default_factory=lambda: int(os.getenv("WEB_FETCH_MAX_BYTES", "5000000")))
    fetch_default_chars: int = Field(default_factory=lambda: int(os.getenv("WEB_FETCH_DEFAULT_CHARS", "2500")))
    fetch_respect_robots: bool = Field(default_factory=lambda: _env_bool("WEB_FETCH_RESPECT_ROBOTS", "true"))
    fetch_cache_ttl_seconds: int = Field(default_factory=lambda: int(os.getenv("WEB_FETCH_CACHE_TTL_SECONDS", "900")))
    fetch_user_agent: str = Field(
        default_factory=lambda: os.getenv(
            "WEB_FETCH_USER_AGENT",
            "Mozilla/5.0 (compatible; Nannos-User/1.0; +https://github.com/ringier-data/nannos)",
        )
    )
    #: Product token matched against robots.txt ``User-agent`` lines.
    fetch_robots_token: str = Field(default_factory=lambda: os.getenv("WEB_FETCH_ROBOTS_TOKEN", "Nannos-User"))
    #: ``bm25`` (default, free) or ``embeddings`` (re-rank with the gateway's embedding model).
    fetch_rerank: str = Field(default_factory=lambda: os.getenv("WEB_FETCH_RERANK", "bm25").strip().lower())
    #: Embedding alias for the re-rank; empty = the admin's default ``embedding`` model.
    fetch_embedding_model: str = Field(default_factory=lambda: os.getenv("WEB_FETCH_EMBEDDING_MODEL", ""))


class Config(BaseModel):
    """Application configuration."""

    environment: str = Field(default_factory=lambda: os.getenv("ENVIRONMENT", "local"))
    base_domain: str = Field(default_factory=lambda: os.getenv("BASE_DOMAIN", "localhost:5001"))
    # Chat front-ends other than the console itself (the embed SDK inside the Alloy
    # cockpit, ADR-0004) run on their own origin and reach the REST API and Socket.IO
    # cross-origin with bearer tokens. Browsers allow that only if we name their
    # origin. Comma-separated; exact origins (scheme + host [+ port]) or wildcard
    # patterns where `*` matches one hostname-label fragment, e.g.:
    #   CORS_ALLOWED_CHAT_ORIGINS=https://riad.alloy.ch,https://pr-*-riad.d.alloy.ch
    # Parsed by console_backend.cors_origins; both CORS layers share the result.
    cors_allowed_chat_origins: list[str] = Field(default_factory=lambda: _read_cors_allowed_chat_origins())
    # How often bound sub-agents re-fetch their host-published definition (ADR-0006).
    # The host's Cache-Control also bounds each fetch; this is the loop cadence.
    embed_sync_interval_seconds: int = Field(
        default_factory=lambda: int(os.getenv("EMBED_SYNC_INTERVAL_SECONDS", "300"))
    )
    secret_key: str = Field(default_factory=lambda: os.getenv("SECRET_KEY", "change-me-in-production"))
    session_ttl_seconds: int = Field(default=2592000)  # 30 days
    # Both cookie names are overridable so local stacks side by side on `localhost` (ADR-0016) keep
    # separate sessions: browsers scope cookies by host, not port. The second carries Authlib's
    # OAuth state during a sign-in (Starlette's SessionMiddleware).
    cookie_name: str = Field(default_factory=lambda: os.getenv("SESSION_COOKIE_NAME", "a2a-chatui"))
    oauth_state_cookie_name: str = Field(default_factory=lambda: os.getenv("OAUTH_STATE_COOKIE_NAME", "session"))
    # Public URL of the console. Its /api is this backend (the ingress in deployments, the
    # Vite proxy locally), so links to the console's own login are built from it. The
    # default suits local development only; the API server refuses to start without
    # FRONTEND_URL anywhere else (app.lifespan).
    frontend_url: str = Field(default_factory=lambda: os.getenv("FRONTEND_URL", "http://localhost:5173").rstrip("/"))

    # The console's own embedded assistant: console-backend binds the sub-agent the console
    # publishes under FRONTEND_URL/.well-known/agent-skills/ to the console's OIDC client on
    # startup (ADR-0006, amendment 1). Off = no self-binding; the dock then runs unbound.
    console_assistant_enabled: bool = Field(
        default_factory=lambda: os.getenv("CONSOLE_ASSISTANT_ENABLED", "true").lower() not in ("0", "false", "no")
    )
    # Where that definition is read from. The console image pairs its nginx frontend
    # (listening on 8081, console-frontend/nginx.conf) with this backend in one pod, so
    # deployments read it from there: no DNS, load balancer or TLS, and always the
    # frontend this backend was deployed with. Local stacks run the frontend as a separate
    # dev server, so they read FRONTEND_URL. The binding records FRONTEND_URL either way.
    # Set CONSOLE_ASSISTANT_DEFINITION_URL for a deployment laid out differently.
    console_assistant_definition_url: str | None = Field(
        default_factory=lambda: (
            (os.getenv("CONSOLE_ASSISTANT_DEFINITION_URL") or "").rstrip("/")
            or (None if os.getenv("ENVIRONMENT", "local").lower() == "local" else "http://localhost:8081")
        )
    )

    oidc: OidcConfig = Field(default_factory=OidcConfig)
    federation: FederationConfig = Field(default_factory=lambda: FederationConfig(idps=FederationConfig._load_idps()))
    broker: BrokerConfig = Field(default_factory=BrokerConfig)
    connections: ConnectionsConfig = Field(default_factory=ConnectionsConfig)
    tool_gateway: ToolGatewayConfig = Field(default_factory=ToolGatewayConfig)
    postgres: PostgresConfig = Field(default_factory=PostgresConfig)
    voice_agent: VoiceAgentConfig = Field(default_factory=VoiceAgentConfig)
    docstore: DocstoreConfig = Field(default_factory=DocstoreConfig)
    orchestrator: OrchestratorConfig = Field(default_factory=OrchestratorConfig)
    keycloak_admin: KeycloakAdminConfig = Field(default_factory=KeycloakAdminConfig)
    mcp_gateway: MCPGatewayConfig = Field(default_factory=MCPGatewayConfig)
    model_gateway: ModelGatewayConfig = Field(default_factory=ModelGatewayConfig)
    file_storage: FileStorageConfig = Field(default_factory=FileStorageConfig)
    scheduler: SchedulerConfig = Field(default_factory=SchedulerConfig)
    outbound_scim: OutboundScimConfig = Field(default_factory=OutboundScimConfig)
    auto_approve: AutoApproveConfig = Field(default_factory=AutoApproveConfig)
    twilio_verify: TwilioVerifyConfig = Field(default_factory=TwilioVerifyConfig)
    catalog: CatalogConfig = Field(default_factory=CatalogConfig)
    frontend: FrontendConfig = Field(default_factory=FrontendConfig)
    skills_registry: SkillsRegistryConfig = Field(default_factory=SkillsRegistryConfig)
    web_grounding: WebGroundingConfig = Field(default_factory=WebGroundingConfig)

    def is_local(self) -> bool:
        return self.environment == "local"

    def is_dev(self) -> bool:
        return self.environment in ("dev", "stg")

    def is_production(self) -> bool:
        return self.environment == "prod"

    @property
    def front_door_resource_url(self) -> str:
        """Where the tool-gateway serves the front door: ``FRONT_DOOR_RESOURCE_URL``. Unset, the
        tokens' audience when that is a URL (a deployment that sets ``FRONT_DOOR_AUDIENCE`` sets
        it to the resource URL unless it chose an audience of another kind), else the same
        default as the audience's, ``https://mcp.<console host>/mcp``."""
        if self.tool_gateway.front_door_resource_url_override:
            return self.tool_gateway.front_door_resource_url_override
        audience = self.tool_gateway.front_door_audience_override.rstrip("/")
        if audience.startswith(("https://", "http://")):
            return audience
        console = urlsplit(self.frontend_url)
        return f"{console.scheme}://mcp.{console.netloc}/mcp"

    @property
    def front_door_audience(self) -> str:
        """The ``aud`` of a front-door token (``ToolGatewayConfig.front_door_audience_override``,
        else the front door's default resource URL, ``https://mcp.<console host>/mcp``)."""
        if self.tool_gateway.front_door_audience_override:
            return self.tool_gateway.front_door_audience_override
        console = urlsplit(self.frontend_url)
        return f"{console.scheme}://mcp.{console.netloc}/mcp"

    @property
    def console_sign_in_url(self) -> str:
        """A link that signs the user in to the console and lands them on its home page.

        Signing in once is what vaults the offline token scheduled jobs run with, so this
        is the link a user who is not yet scheduler-ready is given.
        """
        home = f"{self.frontend_url}/"
        return f"{self.frontend_url}/api/v1/auth/login?{urlencode({'redirectTo': home})}"


# Global config instance
config = Config()
