"""The service's configuration, read once from the environment (:func:`load_config`).

Every variable, its default and its meaning is listed in ``docs/mcp-front-door.md``
("Configuration"). Secrets (``TOOL_GATEWAY_CLIENT_SECRET``, ``POSTGRES_PASSWORD``) are held
here and never logged.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from urllib.parse import quote, urlsplit

#: The channels a call is recorded under: an outside app through the front door, or one of
#: Nannos's own agents through the internal endpoint (ADR-0018 Amendment 11).
CHANNEL_FRONT_DOOR = "front_door"
CHANNEL_AGENT = "agent"


def _env(name: str, default: str = "") -> str:
    value = os.getenv(name)
    return value.strip() if value is not None and value.strip() else default


def _float(name: str, default: float) -> float:
    raw = _env(name)
    return float(raw) if raw else default


def _int(name: str, default: int) -> int:
    raw = _env(name)
    return int(raw) if raw else default


def _list(name: str, default: list[str]) -> list[str]:
    raw = _env(name)
    if not raw:
        return list(default)
    return [part.strip() for part in raw.replace(",", " ").split() if part.strip()]


@dataclass(frozen=True)
class PostgresConfig:
    host: str = "localhost"
    port: int = 5432
    db: str = "nannos"
    user: str = "tool_gateway"
    password: str = field(default="", repr=False)
    #: The schema of the tool-call log (its own; migrations create it).
    schema: str = "tool_gateway"
    # TLS is libpq's own environment, read by asyncpg itself: PGSSLMODE, PGSSLROOTCERT.

    @property
    def url(self) -> str:
        auth = quote(self.user, safe="")
        if self.password:
            auth += ":" + quote(self.password, safe="")
        return f"postgresql+asyncpg://{auth}@{self.host}:{self.port}/{quote(self.db, safe='')}"


@dataclass(frozen=True)
class Config:
    #: The identity provider's issuer: announced in the metadata, and what tokens are validated against.
    oidc_issuer: str = ""
    #: The canonical URL outside clients enter (``https://mcp.<env domain>/mcp``).
    resource_url: str = "http://mcp.localhost:8080/mcp"
    #: The ``aud`` a front-door token must carry, exactly (default: the resource URL).
    audience: str = ""
    #: ``scopes_supported`` and the challenge's ``scope`` (``offline_access`` is never announced).
    scopes: tuple[str, ...] = ("nannos-front-door",)
    listing_ttl_seconds: int = 60
    #: How long a tool set read at console-backend (its tools, and that the user may use it)
    #: is reused; a change to a set or its groups applies within this.
    tool_set_ttl_seconds: float = 60.0
    call_timeout_seconds: float = 120.0
    #: This service's own Keycloak client (confidential, client credentials, token exchange).
    client_id: str = "tool-gateway"
    client_secret: str = field(default="", repr=False)
    console_backend_url: str = ""
    console_backend_mcp_url: str = ""
    #: console-backend's client id: the audience of console APIs, console tools, the LiteLLM
    #: key route and the connections route.
    console_client_id: str = "agent-console"
    #: Where a user is sent to sign in to the console once (the vaulted sign-in).
    console_frontend_url: str = ""
    #: Clients whose client-credentials token may read the tool-call log.
    tool_calls_readers: tuple[str, ...] = ("agent-console",)
    #: The agents' clients (``azp``) whose users' tokens the internal endpoint serves
    #: (Amendment 11): a user's token exchanged for this service by one of them.
    agent_callers: tuple[str, ...] = ("orchestrator", "agent-runner", "voice-agent")
    #: How long a user's Nannos id, looked up at console-backend for an agent's token, is reused.
    agent_identity_ttl_seconds: float = 300.0
    retention_days: int = 90
    retention_interval_seconds: float = 3600.0
    postgres: PostgresConfig = field(default_factory=PostgresConfig)
    #: Extra hosts (besides any non-front-door host) are not restricted: /health and the
    #: internal API answer on every host but the front door's.
    port: int = 8080

    @property
    def front_door_audience(self) -> str:
        return self.audience or self.resource_url

    @property
    def front_door_host(self) -> str:
        return (urlsplit(self.resource_url).hostname or "").lower()

    @property
    def front_door_origin(self) -> str:
        parts = urlsplit(self.resource_url)
        return f"{parts.scheme}://{parts.netloc}"

    @property
    def front_door_path(self) -> str:
        return urlsplit(self.resource_url).path or "/"

    @property
    def announced_scopes(self) -> list[str]:
        return [s for s in self.scopes if s != "offline_access"]

    @property
    def console_mcp_url(self) -> str:
        if self.console_backend_mcp_url:
            return self.console_backend_mcp_url
        return f"{self.console_backend_url.rstrip('/')}/mcp/" if self.console_backend_url else ""

    @property
    def connections_page_url(self) -> str:
        return f"{self.console_frontend_url.rstrip('/')}/app/connections" if self.console_frontend_url else ""

    @property
    def console_sign_in_url(self) -> str:
        return f"{self.console_frontend_url.rstrip('/')}/api/v1/auth/login" if self.console_frontend_url else ""


def load_config() -> Config:
    """The configuration from the environment."""
    resource_url = _env("FRONT_DOOR_RESOURCE_URL", Config.resource_url)
    console_backend_url = _env("CONSOLE_BACKEND_URL")
    return Config(
        oidc_issuer=_env("OIDC_ISSUER").rstrip("/"),
        resource_url=resource_url,
        audience=_env("FRONT_DOOR_AUDIENCE"),
        scopes=tuple(_list("FRONT_DOOR_SCOPES", ["nannos-front-door"])),
        listing_ttl_seconds=_int("FRONT_DOOR_LISTING_TTL_SECONDS", 60),
        tool_set_ttl_seconds=_float("FRONT_DOOR_TOOL_SET_TTL_SECONDS", 60.0),
        call_timeout_seconds=_float("FRONT_DOOR_CALL_TIMEOUT_SECONDS", 120.0),
        client_id=_env("TOOL_GATEWAY_CLIENT_ID", "tool-gateway"),
        client_secret=_env("TOOL_GATEWAY_CLIENT_SECRET"),
        console_backend_url=console_backend_url,
        console_backend_mcp_url=_env("CONSOLE_BACKEND_MCP_URL"),
        console_client_id=_env("CONSOLE_BACKEND_CLIENT_ID", "agent-console"),
        # The connect links of Contract 2 use the same variable (ringier_a2a_sdk.auth.need_credentials).
        console_frontend_url=_env("CONSOLE_FRONTEND_URL", console_backend_url),
        tool_calls_readers=tuple(_list("TOOL_CALLS_READERS", ["agent-console"])),
        agent_callers=tuple(_list("TOOL_GATEWAY_AGENT_CALLERS", ["orchestrator", "agent-runner", "voice-agent"])),
        agent_identity_ttl_seconds=_float("TOOL_GATEWAY_AGENT_IDENTITY_TTL_SECONDS", 300.0),
        retention_days=_int("TOOL_CALL_RETENTION_DAYS", 90),
        retention_interval_seconds=_float("TOOL_CALL_RETENTION_INTERVAL_SECONDS", 3600.0),
        postgres=PostgresConfig(
            host=_env("POSTGRES_HOST", "localhost"),
            port=_int("POSTGRES_PORT", 5432),
            db=_env("POSTGRES_DB", "nannos"),
            user=_env("POSTGRES_USER", "tool_gateway"),
            password=os.getenv("POSTGRES_PASSWORD", ""),
            schema=_env("TOOL_GATEWAY_DB_SCHEMA", "tool_gateway"),
        ),
        port=_int("API_PORT", 8080),
    )
