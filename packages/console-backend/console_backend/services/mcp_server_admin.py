"""Register MCP servers at a tool gateway from the console (ADR-0018).

One admin action registers a server end to end:

1. at the gateway that serves it, through that gateway's **server-admin connector**
   (:class:`ServerAdminConnector`, optional per gateway — today LiteLLM's);
2. optionally its per-user login, held by Nannos: a connection server of the same name.
   Holder-as-data: Nannos holds a server's logins exactly when that connection server
   exists, so no configuration or restart is involved;
3. the groups that may use it (group tool grants, projected onto users' LiteLLM keys).

The gateway call is outside the database transaction, so every write is ordered to leave
nothing behind when a later step fails: the gateway server is created first and deleted
again if the Nannos side fails; on delete, the Nannos side goes first (grants and login
withdrawn and committed), then the gateway server, so a retry still finds it.

Never logged or returned: a shared key's header values, an OAuth client secret, a
gateway response body. Errors name fields, not values.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from ringier_a2a_sdk.tools import CONSOLE_SERVER
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.connection import (
    AccessTokenRequest,
    ConnectionServer,
    ConnectionServerCreate,
    ConnectionServerUpdate,
    default_auth_method,
    new_callback_id,
)
from ..models.mcp_server_admin import (
    ContentLoggingHours,
    GatewayMcpServer,
    GatewayMcpServerContentLogging,
    GatewayMcpServerCreate,
    GatewayMcpServerDiscoveredLogin,
    GatewayMcpServerDiscovery,
    GatewayMcpServerDiscoveryStep,
    GatewayMcpServerGrant,
    GatewayMcpServerGrantView,
    GatewayMcpServerList,
    GatewayMcpServerLogin,
    GatewayMcpServerLoginView,
    GatewayMcpServerRedirectUri,
    GatewayMcpServerRemoval,
    GatewayMcpServerTestResult,
    GatewayMcpServerTool,
    GatewayMcpServerToolList,
    GatewayMcpServerUpdate,
    McpServerAuth,
    ToolGatewayInfo,
)
from ..models.service_account import ResourceType
from ..models.user import User
from ..repositories.service_account_repository import ResourceGrantRepository
from .connection_service import (
    ConnectionRefusal,
    ConnectionService,
    NeedCredentialsRefusal,
)
from .litellm_key_client import LiteLLMKeyClient, LiteLLMProxyError
from .mcp_content_logging import McpContentLogging
from .mcp_server_discovery import DiscoveryRefused, McpServerProber
from .tool_access_service import ToolAccessService

logger = logging.getLogger(__name__)


class McpServerAdminError(Exception):
    """A refused admin action, with the HTTP status to answer and a message that names
    fields or names, never submitted values."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


# --------------------------------------------------------------------- connectors


@dataclass(frozen=True)
class GatewayServerRecord:
    """A server as its gateway reports it, in Nannos's vocabulary."""

    gateway: str
    name: str
    server_id: str | None
    url: str | None
    transport: str | None
    delegated: bool
    shared_header_names: tuple[str, ...]
    display_name: str | None
    description: str | None
    from_config: bool
    updated_at: datetime | None = None
    #: The gateway's own name for how the server authenticates (LiteLLM's ``auth_type``), kept
    #: as reported: Nannos's three-way ``auth`` view cannot tell every credential apart.
    auth_type: str | None = None


@dataclass(frozen=True)
class GatewayServerSpec:
    """What a connector writes. ``shared_headers`` ``None`` keeps the stored ones on update."""

    name: str
    display_name: str | None
    description: str | None
    url: str | None
    transport: str | None
    delegated: bool | None
    shared_headers: dict[str, str] | None = None


class ServerAdminConnector(Protocol):
    """The optional server-admin capability of a gateway connector."""

    gateway: str

    async def list(self) -> list[GatewayServerRecord]: ...

    async def create(self, spec: GatewayServerSpec) -> GatewayServerRecord: ...

    async def update(self, record: GatewayServerRecord, spec: GatewayServerSpec) -> GatewayServerRecord: ...

    async def delete(self, record: GatewayServerRecord) -> None: ...

    async def list_tools(
        self, record: GatewayServerRecord, upstream_headers: dict[str, str]
    ) -> list[GatewayMcpServerTool]: ...

    def upstream_credential_headers(self, name: str, token: str) -> dict[str, str]: ...


def _default_slug(litellm_name: str) -> str:
    return litellm_name.replace("_", "-")


def _default_litellm_name(name: str) -> str:
    return name.replace("-", "_")


@dataclass
class LiteLLMServerAdmin:
    """LiteLLM's server admin: ``/v1/mcp/server`` with the proxy-admin key. Registered
    servers are stored in the proxy's database (no config change, no restart). Names fold
    ``-`` to ``_`` (LiteLLM refuses ``-``); explicit ``LITELLM_SERVER_NAMES`` win.

    LiteLLM accepts a database server under a config-file server's name and silently
    serves the config-file one, so :meth:`McpServerAdminService.create` refuses any name
    already taken at the proxy."""

    client: LiteLLMKeyClient
    server_names: dict[str, str] = field(default_factory=dict)
    gateway: str = "litellm"

    def litellm_name(self, name: str) -> str:
        return self.server_names.get(name) or _default_litellm_name(name)

    def slug(self, litellm_name: str) -> str:
        for slug, explicit in self.server_names.items():
            if explicit == litellm_name:
                return slug
        return _default_slug(litellm_name)

    def _record(self, row: dict[str, Any]) -> GatewayServerRecord | None:
        litellm_name = row.get("server_name") or row.get("alias")
        if not isinstance(litellm_name, str) or not litellm_name:
            return None
        info = row.get("mcp_info") if isinstance(row.get("mcp_info"), dict) else {}
        headers = row.get("static_headers") if isinstance(row.get("static_headers"), dict) else {}
        updated = row.get("updated_at")
        try:
            updated_at = datetime.fromisoformat(updated) if isinstance(updated, str) else None
        except ValueError:
            updated_at = None
        return GatewayServerRecord(
            gateway=self.gateway,
            name=self.slug(litellm_name),
            server_id=row.get("server_id") if isinstance(row.get("server_id"), str) else None,
            url=row.get("url") if isinstance(row.get("url"), str) else None,
            transport=row.get("transport") if isinstance(row.get("transport"), str) else None,
            delegated=row.get("auth_type") == "oauth_delegate",
            shared_header_names=tuple(sorted(str(k) for k in headers)),
            display_name=info.get("display_name") if isinstance(info.get("display_name"), str) else None,
            description=row.get("description") if isinstance(row.get("description"), str) else None,
            from_config=bool(row.get("is_config")),
            updated_at=updated_at,
            auth_type=row.get("auth_type") if isinstance(row.get("auth_type"), str) else None,
        )

    async def list(self) -> list[GatewayServerRecord]:
        data = await self.client.admin_request("GET", "/v1/mcp/server")
        rows = data if isinstance(data, list) else (data.get("data") or data.get("servers") or [])
        records = [self._record(r) for r in rows if isinstance(r, dict)]
        return [r for r in records if r is not None]

    def _body(self, spec: GatewayServerSpec, *, partial: bool) -> dict[str, Any]:
        body: dict[str, Any] = {}
        if not partial:
            body["server_name"] = self.litellm_name(spec.name)
        if spec.url is not None or not partial:
            body["url"] = spec.url
        if spec.transport is not None or not partial:
            body["transport"] = spec.transport or "http"
        if spec.delegated is not None or not partial:
            body["auth_type"] = "oauth_delegate" if spec.delegated else None
        if spec.description is not None or not partial:
            body["description"] = spec.description
        if spec.display_name is not None or not partial:
            body["mcp_info"] = {"display_name": spec.display_name}
        if spec.shared_headers is not None:
            # ``{}`` clears them: the proxy's column refuses null (Prisma MissingRequiredValueError).
            body["static_headers"] = dict(spec.shared_headers)
        return body

    async def create(self, spec: GatewayServerSpec) -> GatewayServerRecord:
        data = await self.client.admin_request("POST", "/v1/mcp/server", self._body(spec, partial=False))
        record = self._record(data) if isinstance(data, dict) else None
        if record is None or record.server_id is None:
            raise LiteLLMProxyError("LiteLLM /v1/mcp/server returned no server id")
        return record

    async def update(self, record: GatewayServerRecord, spec: GatewayServerSpec) -> GatewayServerRecord:
        body = {"server_id": record.server_id, **self._body(spec, partial=True)}
        data = await self.client.admin_request("PUT", "/v1/mcp/server", body)
        updated = self._record(data) if isinstance(data, dict) else None
        return updated or record

    async def delete(self, record: GatewayServerRecord) -> None:
        try:
            await self.client.admin_request("DELETE", f"/v1/mcp/server/{record.server_id}")
        except LiteLLMProxyError as e:
            if e.status_code != 404:  # already gone: a retried delete
                raise

    async def list_tools(
        self, record: GatewayServerRecord, upstream_headers: dict[str, str]
    ) -> list[GatewayMcpServerTool]:
        data = await self.client.admin_request(
            "GET",
            f"/mcp-rest/tools/list?server_id={record.server_id}&include_disabled_tools=true",
            headers=upstream_headers,
        )
        error = data.get("error") if isinstance(data, dict) else None
        if error:
            raise LiteLLMProxyError("the server did not list its tools")
        tools = data.get("tools") if isinstance(data, dict) else None
        listed: list[GatewayMcpServerTool] = []
        prefix = self.litellm_name(record.name) + "-"
        for tool in tools if isinstance(tools, list) else []:
            if isinstance(tool, dict) and isinstance(tool.get("name"), str):
                name = tool["name"].removeprefix(prefix)
                description = tool.get("description") if isinstance(tool.get("description"), str) else None
                listed.append(GatewayMcpServerTool(name=name, description=description))
        return listed

    def upstream_credential_headers(self, name: str, token: str) -> dict[str, str]:
        return {f"x-mcp-{self.litellm_name(name)}-authorization": f"Bearer {token}"}


# --------------------------------------------------------------------- the service


def _auth_of(record: GatewayServerRecord, login: ConnectionServer | None) -> McpServerAuth:
    if record.delegated or login is not None:
        return "user_login"
    return "shared_key" if record.shared_header_names else "none"


def _login_changes(sent: GatewayMcpServerLogin, stored: ConnectionServer | None) -> bool:
    """Whether a ``login`` in an update changes the stored one (ADR-0019: a value equal to the
    stored one is not a change). A client secret is write-only, so sending one is a change;
    the redirect URI's ``callback_id`` is read only on creation."""
    if stored is None or sent.client_secret is not None:
        return True
    # Every field the body names counts, an explicit null included: clearing the revocation URL
    # (or any other) is a change, not an omission.
    for field in (
        "auth_mode",
        "resource_url",
        "client_id",
        "authorize_url",
        "token_url",
        "revocation_url",
        "token_endpoint_auth_method",
    ):
        if field in sent.model_fields_set and getattr(sent, field) != getattr(stored, field):
            return True
    return "scopes" in sent.model_fields_set and list(sent.scopes or []) != list(stored.scopes)


def _sends_credential(record: GatewayServerRecord, login: ConnectionServer | None) -> bool:
    """Whether the gateway sends a credential to the server's URL. Fails closed: any auth type
    the gateway reports other than none counts (a bearer token, an API key, basic auth set up
    at the gateway itself read as ``none`` in Nannos's ``auth`` view)."""
    return _auth_of(record, login) != "none" or (record.auth_type or "none").lower() != "none"


def _login_view(server: ConnectionServer) -> GatewayMcpServerLoginView:
    return GatewayMcpServerLoginView(
        connection_server_id=server.id,
        redirect_uri=server.redirect_uri,
        auth_mode=server.auth_mode,
        enabled=server.enabled,
        resource_url=server.resource_url,
        client_id=server.client_id,
        has_client_secret=server.has_client_secret,
        authorize_url=server.authorize_url,
        token_url=server.token_url,
        revocation_url=server.revocation_url,
        token_endpoint_auth_method=server.token_endpoint_auth_method,
        scopes=list(server.scopes),
        connected_users=server.connected_count,
        expired_users=server.expired_count,
    )


def _check_shared_headers(headers: dict[str, str] | None, *, required: bool) -> None:
    """Names the field only: a header value is a secret."""
    if headers is None:
        if required:
            raise McpServerAdminError(422, "shared_headers: required when auth is shared_key")
        return
    if required and not headers:
        raise McpServerAdminError(422, "shared_headers: name at least one header")
    for name, value in headers.items():
        if not isinstance(name, str) or not name.strip() or any(c.isspace() or c == ":" for c in name):
            raise McpServerAdminError(422, "shared_headers: each header name must be one token")
        if not isinstance(value, str) or not value or "\n" in value or "\r" in value or len(value) > 4096:
            raise McpServerAdminError(
                422,
                f"shared_headers.{name}: the value must be 1 to 4096 characters on one line",
            )


def _check_maintainer_change(
    record: GatewayServerRecord, login: ConnectionServer | None, body: GatewayMcpServerUpdate
) -> None:
    """What a ``maintainer`` may not change (ADR-0019): where a server's credentials come from
    or go. Changing ``auth``, the shared key or the per-user login would swap the credential
    every user of the server calls with, and re-pointing the URL of a server that sends a
    credential (a shared key, or each user's own sign-in) would hand that credential to whoever
    answers at the new URL. Both are the ``owner``'s; 403, naming the field."""
    refused = [
        field
        for field, changed in (
            ("auth", body.auth is not None and body.auth != _auth_of(record, login)),
            ("shared_headers", body.shared_headers is not None),
            ("login", body.login is not None and _login_changes(body.login, login)),
            ("confirm_reconnect", body.confirm_reconnect),
        )
        if changed
    ]
    if refused:
        raise McpServerAdminError(
            403, f"{', '.join(refused)}: changing how a server signs in needs the owner role on it"
        )
    if body.url is not None and body.url != record.url and _sends_credential(record, login):
        raise McpServerAdminError(
            403,
            "url: this server sends a credential (a shared key or users' own sign-ins); "
            "re-pointing it needs the owner role on it",
        )



#: Names no server may take: ``console`` names console-backend's own tools (every agent drops a
#: gateway server of that name), and the fixed path segments under ``/api/v1/admin/mcp-servers``
#: would shadow, or be shadowed by, ``/{name}`` (``GET /gatana-servers`` is declared first).
RESERVED_SERVER_NAMES = frozenset({CONSOLE_SERVER, "gatana-servers", "discover", "redirect-uri"})

class McpServerAdminService:
    def __init__(
        self,
        *,
        connections: ConnectionService,
        tool_access: ToolAccessService,
        connectors: dict[str, ServerAdminConnector],
        gateway_names: Callable[[], list[str]],
        connections_enabled: Callable[[], bool],
        caller_client_id: str,
        prober: McpServerProber | None = None,
        content_logging: McpContentLogging | None = None,
        resource_grants: ResourceGrantRepository | None = None,
    ) -> None:
        self._connections = connections
        self._tool_access = tool_access
        self._connectors = connectors
        self._gateway_names = gateway_names
        self._connections_enabled = connections_enabled
        self._caller = caller_client_id
        self._prober = prober
        self._content_logging = content_logging
        self._resource_grants = resource_grants

    # ------------------------------------------------------------------ reads

    def gateways(self) -> list[ToolGatewayInfo]:
        names = self._gateway_names()
        return [ToolGatewayInfo(name=n, supports_admin=n in self._connectors) for n in names]

    def _connector(self, gateway: str) -> ServerAdminConnector:
        connector = self._connectors.get(gateway)
        if connector is None or gateway not in self._gateway_names():
            raise McpServerAdminError(
                422,
                f"gateway: servers cannot be registered at '{gateway}' from the console",
            )
        return connector

    async def _gateway_records(self) -> list[GatewayServerRecord]:
        records: list[GatewayServerRecord] = []
        for name in self._gateway_names():
            connector = self._connectors.get(name)
            if connector is None:
                continue
            try:
                records.extend(await connector.list())
            except LiteLLMProxyError as e:
                raise McpServerAdminError(502, f"The {name} gateway could not be read: {e}") from None
        return records

    async def _logins(self, db: AsyncSession) -> dict[str, ConnectionServer]:
        return {s.server: s for s in await self._connections.list_servers(db)}

    async def _grants(self, db: AsyncSession) -> dict[str, list[GatewayMcpServerGrantView]]:
        rows = await db.execute(
            text(
                "SELECT g.server, g.group_id, g.tools, ug.name AS group_name, "
                "(SELECT COUNT(*) FROM user_group_members m WHERE m.user_group_id = g.group_id) AS member_count "
                "FROM group_tool_grants g "
                "LEFT JOIN user_groups ug ON ug.id = g.group_id ORDER BY g.server, ug.name"
            )
        )
        grants: dict[str, list[GatewayMcpServerGrantView]] = {}
        for row in rows.mappings().all():
            grants.setdefault(row["server"], []).append(
                GatewayMcpServerGrantView(
                    group_id=row["group_id"],
                    group_name=row["group_name"],
                    tools=list(row["tools"]) if row["tools"] is not None else None,
                    member_count=row["member_count"] or 0,
                )
            )
        return grants

    def _logs_content(self, record: GatewayServerRecord) -> bool:
        """Whether this server's tool-call content can be logged on demand: only on LiteLLM,
        whose proxy runs Nannos's logging callback (ADR-0018 Amendment 3)."""
        return self._content_logging is not None and record.gateway == "litellm"

    async def _sessions(self, db: AsyncSession) -> dict[str, GatewayMcpServerContentLogging]:
        if self._content_logging is None:
            return {}
        return {server: session for server, (_gw, session) in (await self._content_logging.active(db)).items()}

    def _view(
        self,
        record: GatewayServerRecord,
        logins: dict[str, ConnectionServer],
        grants: dict[str, list[GatewayMcpServerGrantView]],
        sessions: dict[str, GatewayMcpServerContentLogging] | None = None,
    ) -> GatewayMcpServer:
        login = logins.get(record.name)
        logs_content = self._logs_content(record)
        return GatewayMcpServer(
            name=record.name,
            gateway=record.gateway,
            source="config" if record.from_config else "console",
            editable=not record.from_config,
            display_name=record.display_name or (login.display_name if login else None),
            description=record.description,
            url=record.url,
            transport=record.transport,
            auth=_auth_of(record, login),
            shared_header_names=list(record.shared_header_names),
            login=_login_view(login) if login else None,
            grants=grants.get(record.name, []),
            gateway_server_id=record.server_id,
            updated_at=record.updated_at,
            content_logging_supported=logs_content,
            content_logging=(sessions or {}).get(record.name) if logs_content else None,
        )

    async def list(self, db: AsyncSession) -> GatewayMcpServerList:
        records = await self._gateway_records()
        logins, grants, sessions = await self._logins(db), await self._grants(db), await self._sessions(db)
        servers = sorted(
            (self._view(r, logins, grants, sessions) for r in records),
            key=lambda s: (s.gateway, s.name),
        )
        return GatewayMcpServerList(gateways=self.gateways(), servers=servers)

    async def _find(self, name: str) -> GatewayServerRecord:
        matches = [r for r in await self._gateway_records() if r.name == name]
        if not matches:
            raise McpServerAdminError(404, f"No server '{name}' is registered at a gateway")
        # A config-file server wins at the proxy over a same-named registration.
        return next((r for r in matches if r.from_config), matches[0])

    async def get(self, db: AsyncSession, name: str) -> GatewayMcpServer:
        record = await self._find(name)
        return self._view(record, await self._logins(db), await self._grants(db), await self._sessions(db))

    # ------------------------------------------------------------------ content logging

    async def enable_content_logging(
        self, db: AsyncSession, actor: User, name: str, hours: ContentLoggingHours
    ) -> GatewayMcpServer:
        """Log ``name``'s tool-call arguments and results (PII and secrets masked) for
        ``hours``; then metadata only again. Config-file servers too: the session is Nannos
        data, not a change to the server's definition."""
        record = await self._find(name)
        if self._content_logging is None or not self._logs_content(record):
            raise McpServerAdminError(
                422,
                f"gateway: tool-call content of '{name}' can only be logged on LiteLLM",
            )
        await self._content_logging.enable(db, actor, name, record.gateway, hours)
        await db.commit()
        return await self.get(db, name)

    async def disable_content_logging(self, db: AsyncSession, actor: User, name: str) -> GatewayMcpServer:
        """End ``name``'s content-logging session now (a no-op when none runs)."""
        record = await self._find(name)
        if self._content_logging is not None:
            await self._content_logging.disable(db, actor, name)
            await db.commit()
        return self._view(record, await self._logins(db), await self._grants(db), await self._sessions(db))

    async def content_logging_sessions(self, db: AsyncSession) -> list[tuple[str, datetime]]:
        """``(LiteLLM server name, until)`` of every running session, for the proxy."""
        if self._content_logging is None:
            return []
        connector = self._connectors.get("litellm")
        sessions: list[tuple[str, datetime]] = []
        for server, (gateway, session) in (await self._content_logging.active(db)).items():
            if gateway != "litellm" or connector is None:
                continue
            litellm_name = getattr(connector, "litellm_name", _default_litellm_name)(server)
            sessions.append((litellm_name, session.until))
        return sorted(sessions)

    async def discover(self, url: str) -> GatewayMcpServerDiscovery:
        """Probe ``url`` and suggest the form's fields. Registers nothing."""
        if self._prober is None:
            raise McpServerAdminError(503, "Discovery is not available")
        try:
            found = await self._prober.discover(url)
        except DiscoveryRefused as e:
            raise McpServerAdminError(422, str(e)) from None
        login = None
        if found.auth == "user_login" and (found.authorize_url or found.authorization_server):
            login = GatewayMcpServerDiscoveredLogin(
                auth_mode="mcp_oauth" if found.registration_supported else "preregistered",
                resource_url=found.resource_url,
                resource_name=found.resource_name,
                authorization_server=found.authorization_server,
                authorize_url=found.authorize_url,
                token_url=found.token_url,
                revocation_url=found.revocation_url,
                token_endpoint_auth_methods=found.token_endpoint_auth_methods,
                registration_supported=found.registration_supported,
                scopes_supported=found.scopes_supported,
                suggested_token_endpoint_auth_method=(
                    None
                    if found.registration_supported
                    else default_auth_method(True, found.token_endpoint_auth_methods or None)
                ),
            )
        return GatewayMcpServerDiscovery(
            url=found.url,
            transport=found.transport if found.transport in ("http", "sse") else None,  # type: ignore[arg-type]
            server_name=found.server_name,
            server_title=found.server_title,
            suggested_name=found.suggested_name,
            suggested_display_name=found.suggested_display_name,
            auth=found.auth,  # type: ignore[arg-type]
            note=found.note,
            login=login,
            tools=found.tools,
            steps=[GatewayMcpServerDiscoveryStep(step=s.step, ok=s.ok, detail=s.detail) for s in found.steps],
        )

    # ------------------------------------------------------------------ writes

    async def _check_groups(self, db: AsyncSession, grants: list[GatewayMcpServerGrant]) -> None:
        ids = sorted({g.group_id for g in grants})
        if not ids:
            return
        found = await db.execute(
            text("SELECT id FROM user_groups WHERE id = ANY(:ids) AND deleted_at IS NULL"),
            {"ids": ids},
        )
        missing = sorted(set(ids) - {row[0] for row in found.all()})
        if missing:
            raise McpServerAdminError(422, f"grants: unknown group(s) {', '.join(str(i) for i in missing)}")

    def _check_login(self, auth: McpServerAuth, login: GatewayMcpServerLogin | None) -> None:
        if auth == "user_login":
            if login is None:
                raise McpServerAdminError(422, "login: required when auth is user_login")
            if not self._connections_enabled():
                raise McpServerAdminError(
                    422,
                    "auth: per-user logins need Nannos-held connections, which are off on this deployment",
                )
        elif login is not None:
            raise McpServerAdminError(422, "login: only for auth user_login")

    def _login_create(
        self,
        name: str,
        display_name: str,
        description: str | None,
        login: GatewayMcpServerLogin,
    ):
        body = ConnectionServerCreate(
            server=name,
            display_name=display_name,
            description=description,
            auth_mode=login.auth_mode,
            resource_url=login.resource_url,
            client_id=login.client_id,
            client_secret=login.client_secret,
            authorize_url=login.authorize_url,
            token_url=login.token_url,
            revocation_url=login.revocation_url,
            token_endpoint_auth_method=login.token_endpoint_auth_method,
            scopes=login.scopes,
            callback_id=login.callback_id,
        )
        try:
            body.check_mode_requirements()
        except ValueError as e:
            raise McpServerAdminError(422, f"login: {e}") from None
        return body

    @staticmethod
    def reserve_redirect_uri() -> GatewayMcpServerRedirectUri:
        """A redirect URI for a login that does not exist yet (the Add server wizard, an edit
        that turns per-user sign-in on). Nothing is stored: the id becomes the login's when
        it is sent with it, and a provider registration made with the URI then matches.
        Unused ids cost nothing."""
        callback_id = new_callback_id()
        return GatewayMcpServerRedirectUri(
            callback_id=callback_id, redirect_uri=ConnectionService.redirect_uri(callback_id)
        )

    @staticmethod
    def _with_callback_id(login: GatewayMcpServerLogin) -> GatewayMcpServerLogin:
        """``login`` with the id its redirect URI will have: the reserved one, else a new one."""
        return login if login.callback_id else login.model_copy(update={"callback_id": new_callback_id()})

    async def _check_registration(
        self, login: GatewayMcpServerLogin, current_resource_url: str | None, redirect_uri: str
    ) -> None:
        """An ``mcp_oauth`` login is checked at save, as a connect would: discovery, and
        without a client of its own, dynamic registration at the provider."""
        if login.auth_mode != "mcp_oauth" or login.client_id:
            return
        problem = await self._connections.configuration_problem(login.resource_url or current_resource_url, None)
        if problem:
            raise McpServerAdminError(
                422,
                f"login.auth_mode: {problem} Register an OAuth app at the provider with the redirect URI "
                f"{redirect_uri}, then choose a client registered at the provider and enter it.",
            )

    async def create(self, db: AsyncSession, actor: User, body: GatewayMcpServerCreate) -> GatewayMcpServer:
        if body.name in RESERVED_SERVER_NAMES:
            raise McpServerAdminError(
                422, f"name: '{body.name}' is reserved by Nannos (its own tools or a path of this API); choose another"
            )
        connector = self._connector(body.gateway)
        self._check_login(body.auth, body.login)
        _check_shared_headers(body.shared_headers, required=body.auth == "shared_key")
        if body.auth != "shared_key" and body.shared_headers:
            raise McpServerAdminError(422, "shared_headers: only for auth shared_key")
        await self._check_groups(db, body.grants)
        if body.login is not None:
            body = body.model_copy(update={"login": self._with_callback_id(body.login)})
            assert body.login is not None and body.login.callback_id is not None
            await self._check_registration(body.login, None, ConnectionService.redirect_uri(body.login.callback_id))
        login_body = (
            self._login_create(body.name, body.display_name, body.description, body.login)
            if body.login is not None
            else None
        )
        taken = {r.name for r in await self._gateway_records()}
        if body.name in taken:
            raise McpServerAdminError(409, f"name: a server '{body.name}' is already served by a gateway")
        logins = await self._logins(db)
        if body.name in logins and body.auth == "user_login":
            raise McpServerAdminError(409, f"name: a login is already registered for '{body.name}'")
        if body.name in logins and body.auth != "user_login":
            # A leftover connection server would make Nannos treat the new server as Nannos-held.
            raise McpServerAdminError(
                409,
                f"name: a per-user login is still registered for '{body.name}'; remove it or choose user_login",
            )

        spec = GatewayServerSpec(
            name=body.name,
            display_name=body.display_name,
            description=body.description,
            url=body.url,
            transport=body.transport,
            delegated=body.auth == "user_login",
            shared_headers=body.shared_headers if body.auth == "shared_key" else None,
        )
        try:
            record = await connector.create(spec)
        except LiteLLMProxyError as e:
            raise McpServerAdminError(502, f"The {body.gateway} gateway refused the server: {e}") from None
        try:
            if login_body is not None:
                await self._connections.create_server(db, actor, login_body)
            # Roles left on this name by a server that left its gateway some other way than a
            # console removal (refused there and finished at the gateway, a config-file server
            # dropped): a new server of the same name does not inherit who managed that one.
            if self._resource_grants is not None:
                await self._resource_grants.delete_for_resource(db, actor, ResourceType.MCP_SERVER, body.name)
            for grant in body.grants:
                await self._tool_access.put_grant(db, actor, grant.group_id, body.name, grant.tools)
            await db.commit()
        except Exception as e:
            await db.rollback()
            await self._undo_create(connector, record)
            if isinstance(e, ValueError):
                raise McpServerAdminError(409, str(e)) from None
            raise
        await self._tool_access.after_commit()
        self._forget_served(connector)
        logger.info("MCP server %s registered at %s by %s", body.name, body.gateway, actor.id)
        return self._view(record, await self._logins(db), await self._grants(db))

    async def _undo_create(self, connector: ServerAdminConnector, record: GatewayServerRecord) -> None:
        try:
            await connector.delete(record)
        except LiteLLMProxyError:
            logger.error(
                "Could not remove server %s from %s after a failed registration",
                record.name,
                record.gateway,
            )

    @staticmethod
    def _forget_served(connector: ServerAdminConnector) -> None:
        # Who may reach which server is cached per user for routing: a change applies now.
        from .tool_gateways import owners

        owners.clear()
        client = getattr(connector, "client", None)
        forget = getattr(client, "forget_served_servers", None)
        if callable(forget):
            forget()

    async def update(
        self, db: AsyncSession, actor: User, name: str, body: GatewayMcpServerUpdate, *, owner: bool = True
    ) -> GatewayMcpServer:
        """Change a server. ``owner`` false is a ``maintainer`` (ADR-0019): it may not change
        where the server's credentials come from or go (``_check_maintainer_change``)."""
        if body.grants is not None:
            raise McpServerAdminError(
                422,
                "grants: access is not changed by an update; use PUT/DELETE "
                "/api/v1/admin/mcp-servers/{name}/access/{group_id}",
            )
        record = await self._find(name)
        if record.from_config:
            raise McpServerAdminError(
                409,
                f"'{name}' comes from the gateway's configuration file; change it there",
            )
        connector = self._connector(record.gateway)
        logins = await self._logins(db)
        current_login = logins.get(name)
        if not owner:
            _check_maintainer_change(record, current_login, body)
        auth = body.auth or _auth_of(record, current_login)
        if body.auth is not None and body.auth != "user_login" and body.login is not None:
            raise McpServerAdminError(422, "login: only for auth user_login")
        # Only when auth *becomes* user_login: a delegated server whose login was removed (or
        # was registered outside the console) can still have its description edited.
        if body.auth == "user_login" and current_login is None and body.login is None:
            raise McpServerAdminError(422, "login: required when auth becomes user_login")
        # A delegated server with no login held here (removed, or registered outside the
        # console) has nothing to check until a login is sent.
        if auth == "user_login" and (body.login is not None or current_login is not None):
            self._check_login(auth, body.login or GatewayMcpServerLogin(auth_mode=current_login.auth_mode))  # type: ignore[union-attr]
        if body.shared_headers is not None:
            _check_shared_headers(body.shared_headers, required=auth == "shared_key")
        if auth == "shared_key" and not record.shared_header_names and body.shared_headers is None:
            raise McpServerAdminError(422, "shared_headers: required when auth becomes shared_key")
        if auth == "user_login" and body.login is not None:
            if current_login is None:
                body = body.model_copy(update={"login": self._with_callback_id(body.login)})
            assert body.login is not None
            await self._check_registration(
                body.login,
                current_login.resource_url if current_login else None,
                current_login.redirect_uri
                if current_login
                else ConnectionService.redirect_uri(body.login.callback_id or ""),
            )
        shared_headers = body.shared_headers
        if auth != "shared_key" and record.shared_header_names:
            shared_headers = {}  # leaving shared_key clears the stored headers
        spec = GatewayServerSpec(
            name=name,
            display_name=body.display_name,
            description=body.description,
            url=body.url,
            transport=body.transport,
            delegated=(auth == "user_login") if body.auth is not None else None,
            shared_headers=shared_headers if auth == "shared_key" or shared_headers == {} else None,
        )
        previous = GatewayServerSpec(
            name=name,
            display_name=record.display_name,
            description=record.description,
            url=record.url,
            transport=record.transport,
            delegated=record.delegated,
        )
        try:
            updated = await connector.update(record, spec)
        except LiteLLMProxyError as e:
            raise McpServerAdminError(502, f"The {record.gateway} gateway refused the change: {e}") from None
        try:
            await self._update_login(db, actor, name, auth, current_login, body)
            await db.commit()
        except Exception as e:
            await db.rollback()
            try:
                await connector.update(updated, previous)
            except LiteLLMProxyError:
                logger.error(
                    "Could not restore server %s at %s after a failed change",
                    name,
                    record.gateway,
                )
            if isinstance(e, McpServerAdminError):
                raise
            if isinstance(e, ValueError):
                raise McpServerAdminError(409, str(e)) from None
            raise
        await self._tool_access.after_commit()
        self._forget_served(connector)
        logger.info("MCP server %s changed at %s by %s", name, record.gateway, actor.id)
        return self._view(updated, await self._logins(db), await self._grants(db))

    async def _update_login(
        self,
        db: AsyncSession,
        actor: User,
        name: str,
        auth: McpServerAuth,
        current: ConnectionServer | None,
        body: GatewayMcpServerUpdate,
    ) -> None:
        if auth != "user_login":
            if current is not None:
                await self._connections.delete_server(db, actor, current.id)
            return
        if current is None:
            if body.login is None:
                return  # no login held here and none sent: nothing to change
            display = body.display_name or name
            await self._connections.create_server(
                db,
                actor,
                self._login_create(name, display, body.description, body.login),
            )
            return
        fields: dict[str, Any] = {}
        if body.display_name is not None:
            fields["display_name"] = body.display_name
        if body.description is not None:
            fields["description"] = body.description
        if body.login is not None:
            # The redirect URI's id is the login's from its creation on: never updated.
            login = body.login.model_dump(exclude_unset=True, exclude={"auth_mode", "callback_id"})
            if body.login.client_secret is None:
                login.pop("client_secret", None)  # omitted keeps the stored secret
            fields.update(login)
            if body.login.auth_mode != current.auth_mode:
                fields["auth_mode"] = body.login.auth_mode
                fields["confirm_reconnect"] = body.confirm_reconnect
        if fields:
            try:
                await self._connections.update_server(db, actor, current.id, ConnectionServerUpdate(**fields))
            except ConnectionRefusal as e:
                raise McpServerAdminError(e.status_code, f"login.auth_mode: {e.detail}") from None
            except ValueError as e:
                raise McpServerAdminError(422, f"login: {e}") from None

    async def _replace_grants(
        self, db: AsyncSession, actor: User, name: str, grants: list[GatewayMcpServerGrant]
    ) -> None:
        wanted = {g.group_id: g.tools for g in grants}
        current = await db.execute(
            text("SELECT group_id FROM group_tool_grants WHERE server = :server"),
            {"server": name},
        )
        for (group_id,) in current.all():
            if group_id not in wanted:
                await self._tool_access.delete_grant(db, actor, group_id, name)
        for group_id, tools in wanted.items():
            await self._tool_access.put_grant(db, actor, group_id, name, tools)

    async def delete(self, db: AsyncSession, actor: User, name: str) -> GatewayMcpServerRemoval:
        record = await self._find(name)
        if record.from_config:
            raise McpServerAdminError(
                409,
                f"'{name}' comes from the gateway's configuration file; remove it there",
            )
        connector = self._connector(record.gateway)
        # Nannos first: a gateway failure afterwards leaves a server nobody is granted, and a
        # retry still finds it at the gateway (the Nannos steps are then no-ops).
        removal = GatewayMcpServerRemoval(groups_withdrawn=len((await self._grants(db)).get(name, [])))
        login = (await self._logins(db)).get(name)
        if login is not None:
            counted = await self._connections.delete_server_counted(db, actor, login.id)
            if counted is not None:
                removal.signins_deleted, removal.signins_revoked = counted
        await self._replace_grants(db, actor, name, [])
        if self._content_logging is not None:
            await self._content_logging.forget(db, name)
        await db.execute(text("DELETE FROM mcp_server_tools WHERE server = :server"), {"server": name})
        await db.commit()
        await self._tool_access.after_commit()
        try:
            await connector.delete(record)
        except LiteLLMProxyError as e:
            # Access and sign-ins are gone; the gateway kept the server. A retry finds it.
            removal.gateway_removed = False
            removal.gateway_error = f"The {record.gateway} gateway refused the removal: {e}"
            return removal
        self._forget_served(connector)
        await self._forget_roles(db, actor, name)
        logger.info("MCP server %s removed from %s by %s", name, record.gateway, actor.id)
        return removal

    async def _forget_roles(self, db: AsyncSession, actor: User, name: str) -> None:
        """The roles granted on a removed server (not those on ``*``): a later server of the same
        name must not inherit who may manage this one. Only once the gateway removed it, so an
        owner whose removal the gateway refused can still retry."""
        if self._resource_grants is None:
            return
        await self._resource_grants.delete_for_resource(db, actor, ResourceType.MCP_SERVER, name)
        await db.commit()

    # ------------------------------------------------------------------ who may use it

    async def grant_access(
        self, db: AsyncSession, actor: User, name: str, group_id: int, tools: list[str] | None
    ) -> GatewayMcpServerGrantView:
        """Let ``group_id`` use the server: every tool (``tools`` None) or those listed, replacing
        what the group had. Only a server a gateway serves (a config-file one too)."""
        await self._find(name)
        await self._check_groups(db, [GatewayMcpServerGrant(group_id=group_id)])
        try:
            await self._tool_access.put_grant(db, actor, group_id, name, tools)
        except ValueError as e:
            raise McpServerAdminError(409, str(e)) from None
        await db.commit()
        await self._tool_access.after_commit()
        granted = next((g for g in (await self._grants(db)).get(name, []) if g.group_id == group_id), None)
        if granted is None:  # withdrawn between the commit and this read
            raise McpServerAdminError(409, f"the grant of group {group_id} on '{name}' was changed meanwhile; read it again")
        return granted

    async def withdraw_access(self, db: AsyncSession, actor: User, name: str, group_id: int) -> None:
        """Withdraw ``group_id``'s use of the server; 404 when it had none."""
        if not await self._tool_access.delete_grant(db, actor, group_id, name):
            raise McpServerAdminError(404, f"Group {group_id} may not use '{name}'")
        await db.commit()
        await self._tool_access.after_commit()

    # ------------------------------------------------------------------ tool list

    async def cached_tools(self, db: AsyncSession, name: str) -> GatewayMcpServerToolList:
        """The server's last listed tools (Test, the Add run) and when; empty until listed."""
        await self._find(name)
        row = (
            await db.execute(text("SELECT tools, listed_at FROM mcp_server_tools WHERE server = :s"), {"s": name})
        ).first()
        if row is None:
            return GatewayMcpServerToolList()
        return GatewayMcpServerToolList(
            tools=[GatewayMcpServerTool(**t) for t in row[0] if isinstance(t, dict)], listed_at=row[1]
        )

    @staticmethod
    async def _remember_tools(db: AsyncSession, name: str, tools: list[GatewayMcpServerTool]) -> None:
        import json

        await db.execute(
            text(
                "INSERT INTO mcp_server_tools (server, tools, listed_at) VALUES (:s, CAST(:t AS JSONB), NOW()) "
                "ON CONFLICT (server) DO UPDATE SET tools = EXCLUDED.tools, listed_at = EXCLUDED.listed_at"
            ),
            {"s": name, "t": json.dumps([t.model_dump() for t in tools])},
        )
        await db.commit()

    # ------------------------------------------------------------------ test

    async def test(self, db: AsyncSession, actor: User, name: str) -> GatewayMcpServerTestResult:
        """List the server's tools through its gateway, as the testing admin: a server with
        per-user logins is listed with the admin's own connection, or says to connect."""
        started = time.perf_counter()
        record = await self._find(name)
        connector = self._connectors.get(record.gateway)
        if connector is None:
            raise McpServerAdminError(422, f"gateway: '{record.gateway}' cannot be tested from the console")
        headers: dict[str, str] = {}
        login = (await self._logins(db)).get(name)
        if login is not None and login.auth_mode == "mcp_oauth" and not login.client_id:
            problem = await self._connections.configuration_problem(login.resource_url, None)
            if problem:
                return GatewayMcpServerTestResult(
                    ok=False,
                    error=(
                        f"Users can't connect: {problem} Register an OAuth app at the provider with the redirect "
                        f"URI {login.redirect_uri} and switch the login to a client registered at the provider."
                    ),
                    elapsed_ms=int((time.perf_counter() - started) * 1000),
                )
        if login is not None:
            try:
                served = await self._connections.access_token(db, actor, name, AccessTokenRequest(), self._caller)
            except NeedCredentialsRefusal:
                return GatewayMcpServerTestResult(
                    ok=False,
                    needs_login=True,
                    connect_url=ConnectionService.connect_url(name),
                    error="Connect your own account to this server to test it.",
                    elapsed_ms=int((time.perf_counter() - started) * 1000),
                )
            except ConnectionRefusal as e:
                return GatewayMcpServerTestResult(ok=False, error=f"The login could not be used: {e.detail}")
            await db.commit()  # the token hand-out is audited
            headers = connector.upstream_credential_headers(name, served.access_token)
        try:
            tools = await connector.list_tools(record, headers)
        except LiteLLMProxyError as e:
            return GatewayMcpServerTestResult(
                ok=False,
                error=str(e),
                elapsed_ms=int((time.perf_counter() - started) * 1000),
            )
        await self._remember_tools(db, name, tools)
        return GatewayMcpServerTestResult(ok=True, tools=tools, elapsed_ms=int((time.perf_counter() - started) * 1000))
