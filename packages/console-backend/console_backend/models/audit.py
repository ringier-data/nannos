"""Pydantic models for audit logs."""

from datetime import datetime, timezone
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class AuditEntityType(str, Enum):
    """Audit entity type enum."""

    USER = "user"
    GROUP = "group"
    SUB_AGENT = "sub_agent"
    SESSION = "session"  # For session-related events like admin mode activation
    SECRET = "secret"  # For secrets management operations
    RATE_CARD = "rate_card"  # For LLM pricing rate cards
    SCHEDULED_JOB = "scheduled_job"  # A scheduled job DEFINITION (pre-split rows read as their definition)
    SCHEDULED_JOB_SUBSCRIPTION = "scheduled_job_subscription"  # One user's subscription to a definition
    DELIVERY_CHANNEL = "delivery_channel"  # For delivery channel registration/management
    CATALOG = "catalog"  # For catalog management operations
    BUG_REPORT = "bug_report"  # For bug report operations
    SCIM_TOKEN = "scim_token"  # For SCIM token management operations
    OUTBOUND_SCIM_ENDPOINT = "outbound_scim_endpoint"  # For outbound SCIM endpoint management
    SKILL = "skill"  # For skill registry operations
    TOOL_RISK_SCORE = "tool_risk_score"  # For tool risk score operations
    MODEL_DEFAULT = "model_default"  # For fleet default model (role → alias) changes
    BUDGET_SETTING = "budget_setting"  # For Budget Guard configuration changes
    VOICE_SESSION = "voice_session"  # For voice call session lifecycle
    BROKER_CLIENT = "broker_client"  # For token-broker client registrations
    CONNECTION_SERVER = "connection_server"  # A server whose user connections Nannos holds (ADR-0018)
    USER_CONNECTION = "user_connection"  # One user's upstream connection to such a server
    TOOL_SERVER_GRANT = "tool_server_grant"  # A group's grant of a tool server (ADR-0018 point 5)
    GATEWAY_KEY = "gateway_key"  # A user's LiteLLM tool-gateway key (ADR-0018 Amendment 1)
    MCP_CONTENT_LOGGING = "mcp_content_logging"  # A server's tool-call content-logging session (ADR-0018 Amendment 3)
    # Retired with ADR-0018 Amendment 8 (per-client profiles); kept so records written before
    # it still read (a dev database has one; PostgreSQL cannot drop an enum value). Not written.
    FRONT_DOOR_PROFILE = "front_door_profile"
    # An outside chat client (its OAuth client id) of the MCP front door: a user token minted
    # for the tool-gateway on its behalf (Amendment 10); earlier dev records are its tool calls.
    FRONT_DOOR_CLIENT = "front_door_client"
    SERVICE_ACCOUNT = "service_account"  # Service accounts (ADR-0019)
    RESOURCE_GRANT = "resource_grant"  # Resource-scoped role grants (ADR-0019)
    API_REQUEST = "api_request"  # A service account's write, or a CLI admin call (ADR-0019)
    TOOL_SET = "tool_set"  # A tool set served by the MCP front door (ADR-0018 Amendment 12)


class AuditAction(str, Enum):
    """Audit action enum."""

    CREATE = "create"
    UPDATE = "update"
    DELETE = "delete"
    APPROVE = "approve"
    REJECT = "reject"
    ASSIGN = "assign"
    UNASSIGN = "unassign"
    ADMIN_MODE_ACTIVATED = "admin_mode_activated"
    SUBMIT_FOR_APPROVAL = "submit_for_approval"
    ACTIVATE = "activate"
    DEACTIVATE = "deactivate"
    SET_DEFAULT = "set_default"
    REVERT = "revert"
    PERMISSION_UPDATE = "permission_update"
    IMPERSONATION_START = "impersonation_start"
    IMPERSONATION_END = "impersonation_end"
    REVOKE = "revoke"
    # Shared scheduled jobs (ADR-0010): definition-level stop/restart, the
    # subscriber relationship, and a writer clearing every trigger override.
    SUSPEND = "suspend"
    UNSUSPEND = "unsuspend"
    SUBSCRIBE = "subscribe"
    UNSUBSCRIBE = "unsubscribe"
    RESET_OVERRIDES = "reset_overrides"
    # Nannos-held connections (ADR-0018): a user connected or disconnected an upstream
    # account, and an upstream access token was handed to a Nannos service.
    CONNECT = "connect"
    DISCONNECT = "disconnect"
    TOKEN_READ = "token_read"
    # A token minted for a front-door client's user (ADR-0018 Amendment 10): a new token, not a
    # stored one read, so not `token_read`.
    TOKEN_ISSUE = "token_issue"
    # A user's tool-gateway key was replaced by a new one (ADR-0018 Amendment 1).
    ROTATE = "rotate"
    # MCP front door (ADR-0018 point 9): one tool call by an outside chat client. No longer
    # written (the tool-gateway keeps its own tool-call log, Amendment 10); kept for old records.
    TOOL_CALL = "tool_call"
    READ = "read"  # A read through the admin API with a CLI admin token (ADR-0019)


class AuditLog(BaseModel):
    """Audit log entry."""

    id: int
    actor_sub: str
    entity_type: AuditEntityType
    entity_id: str
    action: AuditAction
    changes: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    # The actor as the users table knows them now (set by the list query; empty when the
    # subject has no user row, e.g. a platform service).
    actor_id: str | None = None
    actor_name: str | None = None
    actor_email: str | None = None
    actor_is_service_account: bool | None = None

    class Config:
        from_attributes = True


class AuditLogPage(BaseModel):
    """One page of the audit log, newest first."""

    items: list[AuditLog]
    next_cursor: str | None = Field(
        default=None, description="Pass as ``cursor`` for the next (older) page; null on the last page."
    )


class AuditEntityTypeFacet(BaseModel):
    value: AuditEntityType
    count: int


class AuditActionFacet(BaseModel):
    value: AuditAction
    count: int


class AuditActorFacet(BaseModel):
    """One actor of the matching entries, named as the users table knows them now (all empty
    when the subject has no user row, e.g. a platform service)."""

    sub: str
    count: int
    user_id: str | None = None
    name: str | None = None
    email: str | None = None
    is_service_account: bool | None = None


class AuditLogFacets(BaseModel):
    """What the audit log holds under a set of filters, for the page's filter lists.

    Each facet ignores its own filter (the entity types are counted under every filter but
    ``entity_type``, and so on), so a list offers the values it can switch to; ``total``
    counts the entries matching every filter. Sorted by count, most first; actors capped.
    """

    entity_types: list[AuditEntityTypeFacet]
    actions: list[AuditActionFacet]
    actors: list[AuditActorFacet]
    total: int
