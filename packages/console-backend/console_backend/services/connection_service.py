"""Nannos-held connections (ADR-0018 point 4, the ``nannos`` connections provider).

console-backend runs each user's OAuth flow against a tool server's authorization server,
keeps the refresh token (KMS-encrypted, like the vaulted offline tokens of ADR-0011), and
hands Nannos services short-lived access tokens. The refresh token never leaves.

The flow, per connect:

1. The signed-in user's browser opens ``GET /connections/{server}/authorize``.
   ``begin_connect`` resolves the server's OAuth client (a pre-registered one, or MCP OAuth
   discovery plus dynamic registration, cached per server), records the connect in flight
   (the OAuth state only as a hash; the PKCE verifier not at all, see ``_verifier``) and
   returns the upstream authorize URL.
2. The authorization server sends the browser to ``GET /connections/callback/{callback_id}``,
   the server's own redirect URI, keyed on its immutable callback id (one redirect URI per
   authorization server: the RFC 9700 mix-up defense, never broken by a rename).
   ``complete_connect`` consumes the connect once, refuses it when the path's id is not its
   server's, checks that the same console user is signed in, redeems the code with the
   verifier, and stores the connection.
3. A Nannos service asks ``POST /connections/{server}/access-token`` for the user.
   ``access_token`` returns the cached access token while it is valid, else refreshes it
   under a row lock (one refresh per user and server across replicas), storing a rotated
   refresh token in the same transaction. A connection that cannot be served is a
   ``NeedCredentials`` (Contract 2).

Logging: user ids and server slugs only. Never a token, a code, a state, a verifier, an
email or an upstream response body.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import logging
import os
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import unquote, parse_qsl, urlencode, urlsplit, urlunsplit

from ringier_a2a_sdk.auth.need_credentials import (
    HOLDER_NANNOS,
    NeedCredentials,
    NeedCredentialsReason,
)
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import config
from ..models.audit import AuditAction, AuditEntityType
from ..models.connection import (
    AccessTokenRequest,
    AccessTokenResponse,
    ConnectionServer,
    ConnectionServerCreate,
    ConnectionServerUpdate,
    ConnectionState,
    DisconnectResult,
    UserConnection,
    check_auth_method,
    is_callback_id,
    check_client_secret,
    default_auth_method,
    is_server_slug,
)
from ..models.user import User
from ..repositories.connection_repository import (
    ConnectionServerRepository,
    UserConnectionRepository,
)
from .audit_service import AuditService
from .connection_crypto import TokenCrypto
from .connection_oauth import (
    DiscoveryError,
    OAuthClientConfig,
    TokenSet,
    UpstreamOAuthClient,
    UpstreamOAuthError,
    safe_error_code,
)

logger = logging.getLogger(__name__)

#: Expired connects linger this long before the opportunistic purge removes them.
_PURGE_GRACE = timedelta(hours=1)
#: A forced refresh is skipped when the token was minted this recently: a concurrent
#: caller rejected the same old token and has already replaced it.
_FORCE_REFRESH_GRACE = timedelta(seconds=10)
_RETURN_TO_MAX_LENGTH = 2048
# The server fields discovery and dynamic registration are built from; a change to any of
# them makes the stored registration wrong. Not the token endpoint's auth method (a registered
# client carries its own; the server's own client reads it live from the server row), and
# not the scopes of a server with its own client (also read live).
_REGISTRATION_INPUTS = ("auth_mode", "resource_url", "client_id", "authorize_url", "token_url")


#: The refusal code for a server with no enabled connection server: Nannos does not hold
#: its logins, so callers call it without an upstream credential.
UNKNOWN_SERVER = "unknown_server"
#: Connecting cannot work as the server is set up (discovery or registration failed).
NOT_CONFIGURED = "not_configured"


class ConnectionRefusal(Exception):
    """A request that cannot be honoured, with the HTTP status to answer with. *code* is
    the short reason a browser leg passes back to the console page."""

    def __init__(self, status_code: int, detail: str, code: str = "error") -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail
        self.code = code


class NeedCredentialsRefusal(Exception):
    """The user's connection cannot serve this call: the 409 of the access-token route."""

    def __init__(self, body: NeedCredentials) -> None:
        super().__init__(body.reason.value)
        self.body = body


@dataclass(frozen=True)
class ConnectOutcome:
    """Where a finished (or failed) connect sends the browser."""

    server: str
    return_to: str
    user_id: str | None
    connected: bool
    error: str | None = None

    def redirect_url(self) -> str:
        params = {"connection": self.server, "connection_status": "connected" if self.connected else "error"}
        if self.error:
            params["connection_error"] = self.error
        return _with_query(self.return_to, params)


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _verifier(salt: bytes, state: str) -> str:
    """The PKCE verifier of a connect: HMAC-SHA256(salt, state), base64url (43 chars).

    Neither half is enough alone. The database holds the salt but only a hash of the
    state; the redirect through the browser carries the state but never the salt. So a
    copy of the table cannot redeem an intercepted code, and an intercepted redirect
    cannot either.
    """
    mac = hmac.new(salt, state.encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(mac).rstrip(b"=").decode("ascii")


def _with_query(url: str, params: dict[str, str]) -> str:
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k not in params]
    query.extend(params.items())
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def _expires_at(now: datetime, seconds: int | None) -> datetime | None:
    return now + timedelta(seconds=seconds) if seconds else None


#: What happened to one user's connection: ``connected``, ``refreshed``, ``expired``,
#: ``disconnected``. Told to listeners after the change is committed.
ConnectionListener = Callable[[str, str, str], Awaitable[None] | None]

#: How long one connection notice (a socket emit) may take.
_LISTENER_TIMEOUT_S = 5.0

#: A token handed out in process is reused until this long before it expires.
_CACHE_MARGIN = timedelta(seconds=60)


@dataclass
class _Cached:
    token: AccessTokenResponse
    expires_at: datetime


class ConnectionService:
    def __init__(
        self,
        *,
        server_repo: ConnectionServerRepository,
        connection_repo: UserConnectionRepository,
        audit_service: AuditService,
        crypto: TokenCrypto,
        oauth: UpstreamOAuthClient,
    ) -> None:
        self._servers = server_repo
        self._connections = connection_repo
        self._audit = audit_service
        self._crypto = crypto
        self._oauth = oauth
        self._listeners: list[ConnectionListener] = []
        self._notices: set[asyncio.Task] = set()
        #: Tokens handed to this process's own callers (the in-process provider, the front
        #: door), per (user, server, caller), until shortly before they expire. Never logged.
        self._handed: dict[tuple[str, str, str], _Cached] = {}

    # ------------------------------------------------------------------ change notices

    def add_listener(self, listener: ConnectionListener) -> None:
        """Be told ``(user_id, server, event)`` after a connection changes (committed)."""
        self._listeners.append(listener)

    async def _changed(self, user_id: str, slug: str, event: str) -> None:
        if event != "refreshed":
            # A refresh puts the new token in the cache itself; every other change makes
            # the cached tokens of this user on this server wrong.
            self._forget_handed(user_id, slug)
        for listener in list(self._listeners):
            try:
                result = listener(user_id, slug, event)
                if result is not None:
                    # A notice (a socket emit) never holds up the connect or disconnect that
                    # caused it: it runs on its own, bounded.
                    task = asyncio.create_task(asyncio.wait_for(result, _LISTENER_TIMEOUT_S))
                    self._notices.add(task)
                    task.add_done_callback(self._notice_done)
            except Exception as e:  # noqa: BLE001 - a notice must never undo a connect
                logger.warning("Connection listener failed for user %s, server %s: %s", user_id, slug, type(e).__name__)

    def _notice_done(self, task: asyncio.Task) -> None:
        self._notices.discard(task)
        if not task.cancelled() and task.exception() is not None:
            logger.warning("Connection notice failed: %s", type(task.exception()).__name__)

    def _forget_handed(self, user_id: str, slug: str) -> None:
        for key in [k for k in self._handed if k[0] == user_id and k[1] == slug]:
            del self._handed[key]

    # ------------------------------------------------------------------ URLs

    @staticmethod
    def redirect_uri(callback_id: str) -> str:
        """The OAuth redirect URI of the server with ``callback_id``: what every upstream
        registration allows. Keyed on the immutable id, never the name."""
        return f"{config.frontend_url}/api/v1/connections/callback/{callback_id}"

    @staticmethod
    def connect_url(server: str) -> str:
        """Where a user goes to connect a server (Contract 2's ``connect_url``)."""
        return f"{config.frontend_url}/api/v1/connections/{server}/authorize"

    @staticmethod
    def connections_page_url() -> str:
        return f"{config.frontend_url}/app/connections"

    @staticmethod
    def validate_return_to(value: str | None) -> str:
        """Where the browser may be sent after a connect: a page of the console itself.

        A path (``/app/...``) is taken relative to the console's public URL; an absolute
        URL must have exactly the console's origin. No other host, no scheme-relative
        ``//host``, no backslashes or control characters, nothing under ``/api/``.
        Missing means the Connections page. Raises ``ConnectionRefusal`` (400).
        """
        if value is None or value == "":
            return ConnectionService.connections_page_url()
        refusal = ConnectionRefusal(400, "return_to must be a page of this console", code="invalid_return_to")
        if (
            len(value) > _RETURN_TO_MAX_LENGTH
            or "\\" in value
            or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)
        ):
            raise refusal
        console = urlsplit(config.frontend_url)
        if value.startswith("/") and not value.startswith("//"):
            candidate = urlsplit(f"{config.frontend_url}{value}")
        else:
            candidate = urlsplit(value)
            if (
                candidate.scheme.lower() != console.scheme.lower()
                or (candidate.hostname or "").lower() != (console.hostname or "").lower()
                or candidate.port != console.port
                or candidate.username is not None
                or candidate.password is not None
            ):
                raise refusal
        base_path = console.path.rstrip("/")
        path = candidate.path or "/"
        # The browser resolves dot segments (and may decode escapes) before it requests the
        # path, so /app/../api/... would pass the checks below and land on an API route. The
        # checks run on the fully decoded path; a harmless escape (%20) passes.
        decoded = path
        for _ in range(3):
            unquoted = unquote(decoded)
            if unquoted == decoded:
                break
            decoded = unquoted
        else:
            raise refusal  # still encoded after three passes: nothing a page link produces
        if "\\" in decoded or any(segment in (".", "..") for segment in decoded.split("/")):
            raise refusal
        if decoded[len(base_path) :].startswith("/api/"):
            raise refusal
        if not path.startswith(f"{base_path}/") and path != base_path:
            raise refusal
        if path[len(base_path) :].startswith("/api/"):
            raise refusal
        return urlunsplit((console.scheme, console.netloc, path, candidate.query, candidate.fragment))

    # --------------------------------------------------------------- servers (admin)

    @staticmethod
    def _server_model(row: dict[str, Any]) -> ConnectionServer:
        return ConnectionServer(
            id=row["id"],
            server=row["server"],
            callback_id=row["callback_id"],
            redirect_uri=ConnectionService.redirect_uri(row["callback_id"]),
            display_name=row["display_name"],
            description=row["description"],
            auth_mode=row["auth_mode"],
            resource_url=row["resource_url"],
            client_id=row["client_id"],
            has_client_secret=row["client_secret_encrypted"] is not None,
            authorize_url=row["authorize_url"],
            token_url=row["token_url"],
            revocation_url=row["revocation_url"],
            token_endpoint_auth_method=row["token_endpoint_auth_method"],
            scopes=list(row["scopes"] or []),
            enabled=row["enabled"],
            registered_at=row.get("registered_at"),
            connection_count=int(row.get("connection_count") or 0),
            connected_count=int(row.get("connected_count") or 0),
            expired_count=int(row.get("expired_count") or 0),
            created_by=row["created_by"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    async def list_servers(self, db: AsyncSession) -> list[ConnectionServer]:
        return [self._server_model(row) for row in await self._servers.list_all(db)]

    async def get_server(self, db: AsyncSession, server_pk: int) -> ConnectionServer | None:
        row = await self._servers.get_by_id(db, server_pk)
        return self._server_model(row) if row else None

    async def create_server(self, db: AsyncSession, actor: User, body: ConnectionServerCreate) -> ConnectionServer:
        """Register a Nannos-held server. A taken slug or a body that does not satisfy its
        mode is a ValueError (naming fields, never values)."""
        body.check_mode_requirements()
        now = datetime.now(timezone.utc)
        if body.client_id:  # a client of its own (always for preregistered)
            check_auth_method(body.token_endpoint_auth_method, bool(body.client_secret))
        method = body.token_endpoint_auth_method or default_auth_method(bool(body.client_secret))
        fields: dict[str, Any] = {
            "server": body.server,
            "display_name": body.display_name,
            "description": body.description,
            "auth_mode": body.auth_mode,
            "resource_url": body.resource_url,
            "client_id": body.client_id,
            "client_secret_encrypted": await self._crypto.seal(body.client_secret) if body.client_secret else None,
            "authorize_url": body.authorize_url,
            "token_url": body.token_url,
            "revocation_url": body.revocation_url,
            "token_endpoint_auth_method": method,
            "scopes": body.scopes or [],
            "enabled": True if body.enabled is None else body.enabled,
            "created_by": actor.id,
            **({"callback_id": body.callback_id} if body.callback_id else {}),
            "created_at": now,
            "updated_at": now,
        }
        server_pk = await self._servers.create_server(db, actor, fields)
        row = await self._servers.get_by_id(db, server_pk)
        assert row is not None
        return self._server_model(row)

    async def update_server(
        self, db: AsyncSession, actor: User, server_pk: int, body: ConnectionServerUpdate
    ) -> ConnectionServer | None:
        """Partial update; None when the server does not exist. A change that leaves the
        server without what its mode needs is a ValueError."""
        row = await self._servers.get_by_id(db, server_pk)
        if row is None:
            return None
        check_client_secret(body.client_secret)
        fields: dict[str, Any] = {}
        reconnect: list[dict[str, Any]] = []
        if body.auth_mode is not None and body.auth_mode != row["auth_mode"]:
            reconnect = await self._mode_change(db, row, body)
            fields["auth_mode"] = body.auth_mode
        for attr in (
            "display_name",
            "resource_url",
            "client_id",
            "authorize_url",
            "token_url",
            "token_endpoint_auth_method",
            "scopes",
            "enabled",
        ):
            value = getattr(body, attr)
            if value is not None:
                fields[attr] = value
        for attr in ("description", "revocation_url"):
            if attr in body.model_fields_set:
                fields[attr] = getattr(body, attr)
        if "client_secret" in body.model_fields_set:
            fields["client_secret_encrypted"] = (
                await self._crypto.seal(body.client_secret) if body.client_secret else None
            )
        # The method follows the secret: refused when set against it, adjusted when it was
        # only left over (e.g. "none" from an mcp_oauth login now given a client and secret).
        has_secret = (
            bool(body.client_secret)
            if "client_secret" in body.model_fields_set
            else row["client_secret_encrypted"] is not None
        )
        mode = fields.get("auth_mode", row["auth_mode"])
        has_own_client = bool(fields.get("client_id", row["client_id"]))
        if mode == "preregistered" or has_own_client:
            if body.token_endpoint_auth_method is not None:
                check_auth_method(body.token_endpoint_auth_method, has_secret)
            else:
                stored = row["token_endpoint_auth_method"]
                if (stored == "none") == has_secret:
                    fields["token_endpoint_auth_method"] = default_auth_method(has_secret)
        if not fields:
            return self._server_model(row)
        # Discovery and dynamic registration depend on these alone. A label, description,
        # the enabled flag or the client secret (the registration carries its own client)
        # leave the stored registration valid, and dropping it would expire every user.
        own_client = bool(fields.get("client_id", row["client_id"]))
        inputs = _REGISTRATION_INPUTS if own_client else (*_REGISTRATION_INPUTS, "scopes")
        reaches_differently = any(attr in fields and fields[attr] != row[attr] for attr in inputs)
        if own_client and "scopes" in fields and bool(fields["scopes"]) != bool(row["scopes"]):
            # Clearing the scopes means "what the server advertises": the registration holds the
            # scopes it was made with, which would otherwise keep being asked for.
            reaches_differently = True
        fields["updated_at"] = datetime.now(timezone.utc)
        try:
            async with db.begin_nested():
                await self._servers.update_server(
                    db, actor, server_pk, fields, drop_registration=reaches_differently
                )
        except IntegrityError as e:
            raise ValueError("the change leaves the server without what its auth_mode requires") from e
        if "auth_mode" in fields:
            # Revoked with the old client (its registration is still stored), then the old
            # mode's discovered client is dropped: mcp_oauth discovers and registers anew.
            for connection in reconnect:
                await self._revoke(db, row, connection)
                await self._connections.delete(db, connection["user_id"], server_pk)
            await self._servers.drop_registration(db, server_pk)
            logger.info(
                "Connection server %s switched to %s; %d connection(s) must reconnect",
                row["server"],
                fields["auth_mode"],
                len(reconnect),
            )
        updated = await self._servers.get_by_id(db, server_pk)
        assert updated is not None
        return self._server_model(updated)

    async def _mode_change(
        self, db: AsyncSession, row: dict[str, Any], body: ConnectionServerUpdate
    ) -> list[dict[str, Any]]:
        """The connections a mode change invalidates (to revoke), or a refusal asking to confirm.

        A connection's tokens stay usable when the same OAuth client keeps talking to the same
        token endpoint: kept then. Otherwise every connected user must connect again, which
        needs ``confirm_reconnect``."""
        connections = await self._connections.list_for_server(db, row["id"])
        if not connections:
            return []
        registration = await self._servers.get_registration(db, row["id"])
        old_client = row["client_id"] or (registration or {}).get("client_id")
        old_token = row["token_url"] or (registration or {}).get("token_url")
        new_client = body.client_id if body.client_id is not None else row["client_id"]
        new_token = body.token_url if body.token_url is not None else row["token_url"]
        if body.auth_mode == "mcp_oauth" and body.client_id is None:
            new_client = None  # a client registered anew: tokens of the old one are useless
        if old_client and old_token and new_client == old_client and new_token == old_token:
            return []
        if not body.confirm_reconnect:
            raise ConnectionRefusal(
                409,
                f"{len(connections)} user(s) are connected with the current client; switching the "
                "OAuth mode means they must connect again. Confirm to switch.",
                code="reconnect_required",
            )
        return connections

    async def delete_server(self, db: AsyncSession, actor: User, server_pk: int) -> bool:
        """Stop holding a server's connections: every user's connection is revoked upstream
        (best effort) and deleted with it. False when the server does not exist."""
        return (await self.delete_server_counted(db, actor, server_pk)) is not None

    async def delete_server_counted(self, db: AsyncSession, actor: User, server_pk: int) -> tuple[int, int] | None:
        """:meth:`delete_server`, saying how many connections were deleted and how many of
        them the provider revoked. None when the server does not exist."""
        row = await self._servers.get_by_id(db, server_pk)
        if row is None:
            return None
        connections = await self._connections.list_for_server(db, server_pk)
        revoked = 0
        for connection in connections:
            if await self._revoke(db, row, connection):
                revoked += 1
        await self._servers.delete_server(db, actor, server_pk)
        for connection in connections:
            self._forget_handed(connection["user_id"], row["server"])
        logger.info("Connection server %s deleted with %d connection(s)", row["server"], len(connections))
        return len(connections), revoked

    async def reset_registration(self, db: AsyncSession, actor: User, server_pk: int) -> bool | None:
        """Drop the cached discovery and dynamic registration of a server; the next connect
        registers again. Connections made under the old client stop refreshing (expired).
        None when the server does not exist, else whether there was a registration."""
        row = await self._servers.get_by_id(db, server_pk)
        if row is None:
            return None
        dropped = await self._servers.drop_registration(db, server_pk)
        await self._audit.log_action(
            db=db,
            actor=actor,
            entity_type=AuditEntityType.CONNECTION_SERVER,
            entity_id=str(server_pk),
            action=AuditAction.UPDATE,
            changes={"registration": "reset", "had_registration": dropped},
        )
        return dropped

    # ------------------------------------------------------------- OAuth clients

    async def _client_config(self, db: AsyncSession, server: dict[str, Any], *, register: bool) -> OAuthClientConfig:
        """The OAuth client to run a flow for *server* with.

        Pre-registered: straight from the admin's row. MCP OAuth: from the cached
        registration, or, with *register*, discovered and registered now (and cached).
        An MCP server whose admin row names a client (an upstream without dynamic
        registration) uses discovery for the endpoints and that client.
        Raises ``ConnectionRefusal`` when there is no usable client.
        """
        slug = server["server"]
        redirect_uri = self.redirect_uri(server["callback_id"])
        admin_secret = (
            await self._crypto.unseal(bytes(server["client_secret_encrypted"]))
            if server["client_secret_encrypted"] is not None
            else None
        )
        if server["auth_mode"] == "preregistered":
            return OAuthClientConfig(
                client_id=server["client_id"],
                client_secret=admin_secret,
                auth_method=server["token_endpoint_auth_method"],
                authorize_url=server["authorize_url"],
                token_url=server["token_url"],
                revocation_url=server["revocation_url"],
                scopes=list(server["scopes"] or []),
                redirect_uri=redirect_uri,
            )

        registration = await self._servers.get_registration(db, server["id"])
        if registration is not None and registration["redirect_uri"] != redirect_uri:
            registration = None  # the console moved; its redirect URI is not registered
        if registration is None:
            if not register:
                raise ConnectionRefusal(409, f"Server {slug} has no OAuth registration", code="not_registered")
            registration = await self._discover_and_register(db, server, redirect_uri, admin_secret)

        if server["client_id"] and registration["client_id"] == server["client_id"]:
            client_secret, auth_method = admin_secret, server["token_endpoint_auth_method"]
        else:
            client_secret = (
                await self._crypto.unseal(bytes(registration["client_secret_encrypted"]))
                if registration["client_secret_encrypted"] is not None
                else None
            )
            auth_method = registration["token_endpoint_auth_method"]
        return OAuthClientConfig(
            client_id=registration["client_id"],
            client_secret=client_secret,
            auth_method=auth_method,
            authorize_url=registration["authorize_url"],
            token_url=registration["token_url"],
            revocation_url=registration["revocation_url"],
            scopes=list(server["scopes"] or registration["scopes"] or []),
            redirect_uri=redirect_uri,
            resource=registration["resource"],
        )

    async def configuration_problem(self, resource_url: str | None, client_id: str | None) -> str | None:
        """Why users could not connect an ``mcp_oauth`` server set up like this, or ``None``.

        Runs discovery (protected-resource metadata, then the authorization server's) as a
        connect would. Without a ``client_id`` the provider must offer dynamic client
        registration. Never raises; the reason is ours, safe to show an admin."""
        if not resource_url:
            return "No resource URL to discover the authorization server from."
        try:
            found = await self._oauth.discover(resource_url)
        except DiscoveryError as e:
            return str(e)
        if not client_id and not found.registration_endpoint:
            return "The provider doesn't support automatic client registration."
        return None

    async def _discover_and_register(
        self, db: AsyncSession, server: dict[str, Any], redirect_uri: str, admin_secret: str | None
    ) -> dict[str, Any]:
        slug = server["server"]
        try:
            found = await self._oauth.discover(server["resource_url"])
            scopes = list(server["scopes"] or found.scopes_supported)
            if server["client_id"]:
                client_id, client_secret, method = server["client_id"], None, server["token_endpoint_auth_method"]
            elif found.registration_endpoint:
                client_id, client_secret, method = await self._oauth.register(
                    found.registration_endpoint,
                    redirect_uri=redirect_uri,
                    client_name=config.connections.client_name,
                    scopes=scopes,
                )
            else:
                raise DiscoveryError(
                    "The authorization server offers no dynamic registration; register an OAuth client "
                    "with the upstream and set its client_id on the server"
                )
        except DiscoveryError as e:
            # A misconfiguration (no registration offered, no usable metadata), not an outage:
            # the user is told to ask an admin, the admin's Test shows this reason.
            logger.warning("Connection server %s: discovery failed: %s", slug, e)
            raise ConnectionRefusal(409, str(e), code=NOT_CONFIGURED) from None
        fields = {
            "issuer": found.issuer,
            "resource": found.resource,
            "authorize_url": found.authorize_url,
            "token_url": found.token_url,
            "revocation_url": found.revocation_url,
            "client_id": client_id,
            "client_secret_encrypted": await self._crypto.seal(client_secret) if client_secret else None,
            "token_endpoint_auth_method": method,
            "redirect_uri": redirect_uri,
            "scopes": scopes,
            "registered_at": datetime.now(timezone.utc),
        }
        await self._servers.save_registration(db, server["id"], fields)
        logger.info("Connection server %s: registered OAuth client via discovery", slug)
        return {**fields, "server_id": server["id"]}

    async def _config_for_connection(
        self, db: AsyncSession, server: dict[str, Any], oauth_client_id: str
    ) -> OAuthClientConfig | None:
        """The client a connection's tokens were issued to, or None when that client is no
        longer the server's (a new registration, a changed pre-registered client)."""
        try:
            cfg = await self._client_config(db, server, register=False)
        except ConnectionRefusal:
            return None
        return cfg if cfg.client_id == oauth_client_id else None

    # ---------------------------------------------------------------- connections

    async def _server_or_404(self, db: AsyncSession, slug: str, *, enabled_only: bool = True) -> dict[str, Any]:
        row = await self._servers.get_by_slug(db, slug) if is_server_slug(slug) else None
        if row is None or (enabled_only and not row["enabled"]):
            raise ConnectionRefusal(404, "No Nannos-held connections for this server", code=UNKNOWN_SERVER)
        return row

    async def list_connections(self, db: AsyncSession, user: User) -> list[UserConnection]:
        result = []
        for row in await self._connections.list_for_user(db, user.id):
            if row["state"] is None:
                state, connected_at, hint = ConnectionState.NOT_CONNECTED, None, None
            elif row["state"] == "expired":
                state, connected_at, hint = ConnectionState.EXPIRED, row["connected_at"], None
            else:
                state, connected_at = ConnectionState.CONNECTED, row["connected_at"]
                hint = row["refresh_expires_at"] or (None if row["has_refresh_token"] else row["access_expires_at"])
            result.append(
                UserConnection(
                    server=row["server"],
                    display_name=row["display_name"],
                    description=row["description"],
                    state=state,
                    holder="nannos",
                    connected_at=connected_at,
                    expires_hint=hint,
                )
            )
        return result

    async def begin_connect(self, db: AsyncSession, user: User, slug: str, return_to: str) -> str:
        """Record a connect for *user* and return the upstream URL to send the browser to.
        *return_to* must already be validated. The caller commits before redirecting."""
        server = await self._server_or_404(db, slug)
        cfg = await self._client_config(db, server, register=True)
        now = datetime.now(timezone.utc)
        await self._connections.purge_expired_logins(db, before=now - _PURGE_GRACE)
        state = secrets.token_urlsafe(32)
        salt = os.urandom(32)
        await self._connections.create_login(
            db,
            state_hash=_digest(state),
            user_id=user.id,
            server_id=server["id"],
            verifier_salt=salt,
            redirect_uri=cfg.redirect_uri,
            oauth_client_id=cfg.client_id,
            return_to=return_to,
            now=now,
            expires_at=now + timedelta(seconds=config.connections.login_request_ttl_seconds),
        )
        logger.info("Connect started: user %s, server %s", user.id, slug)
        return self._oauth.authorize_url(cfg, state=state, verifier=_verifier(salt, state))

    async def complete_connect(
        self,
        db: AsyncSession,
        *,
        callback_id: str,
        session_user: User | None,
        state: str | None,
        code: str | None,
        error: str | None,
    ) -> ConnectOutcome:
        """Finish a connect from the authorization server's redirect.

        Raises ``ConnectionRefusal`` only when the redirect belongs to no connect in flight
        (unknown, expired, used, or for another server): there is then nowhere safe to send
        the browser. Every other outcome goes back to the connect's ``return_to``.

        The connect is consumed first and committed, so a code is redeemed at most once.
        The browser must still be signed in to the console as the user who started it:
        otherwise anyone could start a connect and have someone else's browser finish it,
        attaching that person's upstream account to the starter's Nannos user.
        """
        now = datetime.now(timezone.utc)
        known = bool(state) and is_callback_id(callback_id)
        login = await self._connections.consume_login(db, _digest(state), now) if known and state else None
        await db.commit()
        server = await self._servers.get_by_id(db, login.server_id) if login else None
        # The mix-up defense (RFC 9700): a login comes back only on its own server's
        # redirect URI. One that arrives on another server's is consumed and refused.
        if login is None or server is None or server["callback_id"] != callback_id:
            raise ConnectionRefusal(
                400, "This connect link has expired or was already used. Start again from the console."
            )
        slug = server["server"]

        def failed(code_: str) -> ConnectOutcome:
            return ConnectOutcome(slug, login.return_to, login.user_id, connected=False, error=code_)

        if session_user is None or session_user.id != login.user_id:
            logger.warning("Connect callback for server %s refused: not the user who started it", slug)
            return failed("session_mismatch")
        if error:
            logger.info(
                "Connect for user %s, server %s ended upstream: %s", login.user_id, slug, safe_error_code(error)
            )
            return failed(safe_error_code(error))
        if not code or not server["enabled"]:
            return failed("invalid_request" if not code else "unknown_server")

        cfg = await self._config_for_connection(db, server, login.oauth_client_id)
        if cfg is None or cfg.redirect_uri != login.redirect_uri:
            return failed("not_registered")
        try:
            tokens = await self._oauth.exchange_code(cfg, code=code, verifier=_verifier(login.verifier_salt, state))
            await self._remember_auth_method(db, server, cfg, tokens)
        except UpstreamOAuthError as e:
            logger.warning(
                "Connect for user %s, server %s: code exchange failed (status %s, %s)",
                login.user_id,
                slug,
                e.status,
                e.error,
            )
            if e.error == "invalid_client" and not server["client_id"]:
                # The dynamically registered client is gone at the authorization server: drop it,
                # so starting the connect again registers a new one instead of reusing it.
                await self._servers.drop_registration(db, server["id"])
                await db.commit()
                return failed("registration_expired")
            return failed("exchange_failed")

        await self._store_connection(db, session_user, server, cfg, tokens, now)
        await db.commit()
        logger.info("Connected: user %s, server %s", login.user_id, slug)
        await self._changed(login.user_id, slug, "connected")
        return ConnectOutcome(slug, login.return_to, login.user_id, connected=True)

    async def _remember_auth_method(
        self, db: AsyncSession, server: dict[str, Any], cfg: OAuthClientConfig, tokens: TokenSet
    ) -> None:
        """The token endpoint took the other secret-based method: use it from now on, for
        exchanges and refreshes alike, on whichever client the config came from."""
        method = tokens.auth_method_switched_to
        if not method:
            return
        on_registration = False
        if server["auth_mode"] != "preregistered":
            registration = await self._servers.get_registration(db, server["id"])
            on_registration = bool(
                registration
                and registration["client_id"] == cfg.client_id
                and not (server["client_id"] and server["client_id"] == cfg.client_id)
            )
        await self._servers.set_token_auth_method(db, server["id"], method, registration=on_registration)
        logger.info(
            "Connection server %s: the token endpoint refused %s and took %s; using it from now on",
            server["server"],
            cfg.auth_method,
            method,
        )

    async def _store_connection(
        self,
        db: AsyncSession,
        user: User,
        server: dict[str, Any],
        cfg: OAuthClientConfig,
        tokens: TokenSet,
        now: datetime,
    ) -> None:
        await self._connections.upsert_connected(
            db,
            user_id=user.id,
            server_id=server["id"],
            oauth_client_id=cfg.client_id,
            refresh_blob=await self._crypto.seal(tokens.refresh_token) if tokens.refresh_token else None,
            access_blob=await self._crypto.seal(tokens.access_token),
            access_expires_at=_expires_at(now, tokens.expires_in),
            refresh_expires_at=_expires_at(now, tokens.refresh_expires_in),
            scopes=tokens.scopes if tokens.scopes is not None else list(cfg.scopes),
            now=now,
        )
        await self._audit.log_action(
            db=db,
            actor=user,
            entity_type=AuditEntityType.USER_CONNECTION,
            entity_id=f"{user.id}:{server['server']}",
            action=AuditAction.CONNECT,
            changes={"server": server["server"], "refresh_token": tokens.refresh_token is not None},
        )

    def _need(
        self, slug: str, reason: NeedCredentialsReason, tool: str | None, display_name: str | None = None
    ) -> NeedCredentialsRefusal:
        name = display_name or slug
        messages = {
            NeedCredentialsReason.NOT_CONNECTED: f"Connect your {name} account in Nannos to use this tool.",
            NeedCredentialsReason.EXPIRED: f"Your {name} connection has expired. Connect it again in Nannos.",
            NeedCredentialsReason.REJECTED: f"{name} no longer accepts your connection. Connect it again in Nannos.",
        }
        return NeedCredentialsRefusal(
            NeedCredentials(
                server=slug,
                tool=tool,
                reason=reason,
                connect_url=self.connect_url(slug),
                holder=HOLDER_NANNOS,
                message=messages[reason],
                display_name=display_name,
            )
        )

    @staticmethod
    def _usable(row: dict[str, Any], now: datetime, min_ttl: int) -> bool:
        if row["access_token_encrypted"] is None:
            return False
        expires = row["access_expires_at"]
        return expires is None or expires - now >= timedelta(seconds=min_ttl)

    async def _serve(
        self,
        db: AsyncSession,
        user: User,
        slug: str,
        row: dict[str, Any],
        caller: str,
        *,
        refreshed: bool,
        rotated: bool = False,
        access_token: str | None = None,
    ) -> AccessTokenResponse:
        token = (
            access_token
            if access_token is not None
            else await self._crypto.unseal(bytes(row["access_token_encrypted"]))
        )
        version = row.get("refreshed_at") or row.get("connected_at")
        if await self._first_handout(db, user.id, row["server_id"], caller, version):
            # Audited once per token version and caller: a repeated read of the same token
            # is no new fact (``user_connection_handouts``). A refresh is a new version.
            await self._audit.log_action(
                db=db,
                actor=user,
                entity_type=AuditEntityType.USER_CONNECTION,
                entity_id=f"{user.id}:{slug}",
                action=AuditAction.TOKEN_READ,
                changes={
                    "server": slug,
                    "caller": caller,
                    "refreshed": refreshed,
                    "rotated": rotated,
                    "token_version": version.isoformat() if version else None,
                },
            )
        await db.commit()
        expires_at = row["access_expires_at"]
        expires_in = max(0, int((expires_at - datetime.now(timezone.utc)).total_seconds())) if expires_at else None
        return AccessTokenResponse(
            access_token=token, expires_at=expires_at, expires_in=expires_in, scopes=list(row["scopes"] or [])
        )

    @staticmethod
    async def _first_handout(
        db: AsyncSession, user_id: str, server_id: int, caller: str, version: datetime | None
    ) -> bool:
        """Record that ``caller`` holds token ``version``; True when it did not already."""
        if version is None:
            return True
        result = await db.execute(
            text(
                "INSERT INTO user_connection_handouts (user_id, server_id, caller, token_version) "
                "VALUES (:user_id, :server_id, :caller, :version) "
                "ON CONFLICT (user_id, server_id, caller) DO UPDATE "
                "SET token_version = EXCLUDED.token_version, handed_at = NOW() "
                "WHERE user_connection_handouts.token_version IS DISTINCT FROM EXCLUDED.token_version "
                "RETURNING 1"
            ),
            {"user_id": user_id, "server_id": server_id, "caller": caller[:255], "version": version},
        )
        return result.first() is not None

    async def cached_access_token(
        self, db: AsyncSession, user: User, slug: str, body: AccessTokenRequest, caller: str
    ) -> AccessTokenResponse:
        """:meth:`access_token` for this process's own callers, reusing a token it handed out
        until shortly before it expires (per user, server and caller). ``force_refresh``
        always goes to the store. A disconnect, an expiry or a reconnect handled by this
        process drops the cached token; another replica's is noticed when the upstream
        refuses the token (refresh-and-retry), as for the agents' own caches."""
        key = (user.id, slug, caller)
        now = datetime.now(timezone.utc)
        margin = max(_CACHE_MARGIN, timedelta(seconds=body.min_ttl_seconds or 0))
        cached = self._handed.get(key)
        if not body.force_refresh and cached is not None and cached.expires_at - now >= margin:
            return cached.token
        token = await self.access_token(db, user, slug, body, caller)
        if token.expires_at is not None:
            self._handed[key] = _Cached(token=token, expires_at=token.expires_at)
        else:
            self._handed.pop(key, None)  # unknown lifetime: never reused
        return token

    async def _expire(self, db: AsyncSession, user: User, slug: str, server_id: int, now: datetime, why: str) -> None:
        await self._connections.mark_expired(db, user.id, server_id, now)
        await self._audit.log_action(
            db=db,
            actor=user,
            entity_type=AuditEntityType.USER_CONNECTION,
            entity_id=f"{user.id}:{slug}",
            action=AuditAction.UPDATE,
            changes={"server": slug, "state": "expired", "why": why},
        )
        await db.commit()
        logger.info("Connection of user %s to %s expired (%s)", user.id, slug, why)
        await self._changed(user.id, slug, "expired")

    async def access_token(
        self, db: AsyncSession, user: User, slug: str, body: AccessTokenRequest, caller: str
    ) -> AccessTokenResponse:
        """A valid upstream access token for *user* on *slug*, for the service *caller*.

        Raises ``NeedCredentialsRefusal`` when the user must connect (again), and
        ``ConnectionRefusal`` for an unknown server (404) or an authorization server that
        failed for a reason that says nothing about the grant (502: try again later).
        """
        server = await self._server_or_404(db, slug)
        now = datetime.now(timezone.utc)
        row = await self._connections.get(db, user.id, server["id"])
        if row is None:
            raise self._need(slug, NeedCredentialsReason.NOT_CONNECTED, body.tool, server["display_name"])
        if row["state"] == "expired":
            raise self._need(slug, NeedCredentialsReason.EXPIRED, body.tool, server["display_name"])
        if not body.force_refresh and self._usable(row, now, body.min_ttl_seconds):
            return await self._serve(db, user, slug, row, caller, refreshed=False)

        # One refresh per (user, server) across replicas: whoever holds the row lock
        # refreshes, the others wait here and then find its token.
        await db.commit()
        row = await self._connections.get(db, user.id, server["id"], for_update=True)
        now = datetime.now(timezone.utc)
        if row is None:
            await db.commit()
            raise self._need(slug, NeedCredentialsReason.NOT_CONNECTED, body.tool, server["display_name"])
        if row["state"] == "expired":
            await db.commit()
            raise self._need(slug, NeedCredentialsReason.EXPIRED, body.tool, server["display_name"])
        recently_refreshed = row["refreshed_at"] is not None and now - row["refreshed_at"] < _FORCE_REFRESH_GRACE
        if self._usable(row, now, body.min_ttl_seconds) and (not body.force_refresh or recently_refreshed):
            return await self._serve(db, user, slug, row, caller, refreshed=False)

        if row["refresh_token_encrypted"] is None:
            # Nothing to refresh with: the token ran out, or the tool server refused it.
            await self._expire(db, user, slug, server["id"], now, "no_refresh_token")
            reason = NeedCredentialsReason.REJECTED if body.force_refresh else NeedCredentialsReason.EXPIRED
            raise self._need(slug, reason, body.tool, server["display_name"])
        cfg = await self._config_for_connection(db, server, row["oauth_client_id"])
        if cfg is None:
            await self._expire(db, user, slug, server["id"], now, "client_replaced")
            raise self._need(slug, NeedCredentialsReason.EXPIRED, body.tool, server["display_name"])

        refresh_token = await self._crypto.unseal(bytes(row["refresh_token_encrypted"]))
        try:
            tokens = await self._oauth.refresh(cfg, refresh_token=refresh_token)
            await self._remember_auth_method(db, server, cfg, tokens)
        except UpstreamOAuthError as e:
            if e.invalid_grant:
                await self._expire(db, user, slug, server["id"], now, e.error)
                raise self._need(slug, NeedCredentialsReason.EXPIRED, body.tool, server["display_name"]) from None
            if e.error == "invalid_client" and not server["client_id"]:
                # A dynamically registered client the authorization server no longer knows: no
                # admin can fix it, so drop it (the next connect registers anew) and ask the user
                # to connect again, instead of failing every call with two token requests.
                await self._servers.drop_registration(db, server["id"])
                await self._expire(db, user, slug, server["id"], now, "client_replaced")
                raise self._need(slug, NeedCredentialsReason.EXPIRED, body.tool, server["display_name"]) from None
            # Anything else, invalid_client included, is the client's configuration or the
            # authorization server, not the user's grant: keep the refresh token, so the
            # connection works again once an admin corrects the client.
            await db.rollback()
            logger.warning("Refresh for user %s, server %s failed (status %s, %s)", user.id, slug, e.status, e.error)
            if e.error == "invalid_client":
                raise ConnectionRefusal(
                    502, f"The authorization server of {slug} refused the console's client; an admin must fix it"
                ) from None
            raise ConnectionRefusal(502, f"The authorization server of {slug} failed; try again later") from None

        rotated = tokens.refresh_token is not None and tokens.refresh_token != refresh_token
        access_expires_at = _expires_at(now, tokens.expires_in)
        await self._connections.save_refresh(
            db,
            user_id=user.id,
            server_id=server["id"],
            access_blob=await self._crypto.seal(tokens.access_token),
            access_expires_at=access_expires_at,
            refresh_blob=await self._crypto.seal(tokens.refresh_token) if rotated else None,
            refresh_expires_at=_expires_at(now, tokens.refresh_expires_in),
            scopes=tokens.scopes,
            now=now,
        )
        served = {
            **row,
            "access_expires_at": access_expires_at,
            "scopes": tokens.scopes or row["scopes"],
            "refreshed_at": now,
        }
        response = await self._serve(
            db, user, slug, served, caller, refreshed=True, rotated=rotated, access_token=tokens.access_token
        )
        await self._changed(user.id, slug, "refreshed")
        return response

    async def disconnect(self, db: AsyncSession, user: User, slug: str) -> DisconnectResult:
        """Delete the user's connection and revoke it upstream where the server supports
        revocation. The row goes first and is committed: a revocation that fails must not
        leave a connection the user asked to remove."""
        server = await self._server_or_404(db, slug, enabled_only=False)
        row = await self._connections.delete(db, user.id, server["id"])
        if row is None:
            raise ConnectionRefusal(404, "Not connected", code="not_connected")
        await self._audit.log_action(
            db=db,
            actor=user,
            entity_type=AuditEntityType.USER_CONNECTION,
            entity_id=f"{user.id}:{slug}",
            action=AuditAction.DISCONNECT,
            changes={"server": slug, "why": "user"},
        )
        await db.commit()
        await self._changed(user.id, slug, "disconnected")
        revoked = await self._revoke(db, server, row)
        logger.info("Disconnected: user %s, server %s (revoked=%s)", user.id, slug, revoked)
        return DisconnectResult(server=slug, revoked=revoked)

    async def forget_user(self, db: AsyncSession, actor: User, user_id: str) -> int:
        """A user's account is deleted: delete their connections in the caller's
        transaction, audit each, and revoke each upstream (best effort). Returns how many."""
        rows = await self._connections.delete_for_user(db, user_id)
        servers: dict[int, dict[str, Any] | None] = {}
        for row in rows:
            if row["server_id"] not in servers:
                servers[row["server_id"]] = await self._servers.get_by_id(db, row["server_id"])
            server = servers[row["server_id"]]
            slug = server["server"] if server else str(row["server_id"])
            await self._audit.log_action(
                db=db,
                actor=actor,
                entity_type=AuditEntityType.USER_CONNECTION,
                entity_id=f"{user_id}:{slug}",
                action=AuditAction.DISCONNECT,
                changes={"server": slug, "why": "user_deleted"},
            )
            if server is not None:
                await self._revoke(db, server, row)
            self._forget_handed(user_id, slug)
        if rows:
            logger.info("Deleted %d connection(s) of deleted user %s", len(rows), user_id)
        return len(rows)

    async def _revoke(self, db: AsyncSession, server: dict[str, Any], row: dict[str, Any]) -> bool | None:
        """Revoke a connection's grant upstream: the refresh token when there is one (which
        revokes the grant on most servers), else the access token. Never raises."""
        try:
            cfg = await self._config_for_connection(db, server, row["oauth_client_id"])
            if cfg is None or not cfg.revocation_url:
                return None
            if row["refresh_token_encrypted"] is not None:
                token, hint = await self._crypto.unseal(bytes(row["refresh_token_encrypted"])), "refresh_token"
            elif row["access_token_encrypted"] is not None:
                token, hint = await self._crypto.unseal(bytes(row["access_token_encrypted"])), "access_token"
            else:
                return None
            return await self._oauth.revoke(cfg, token=token, token_type_hint=hint)
        except Exception:  # noqa: BLE001 — revocation is best effort; the row is gone either way
            logger.warning("Revocation for user %s, server %s failed", row["user_id"], server["server"], exc_info=True)
            return False

    # ---------------------------------------------------------------- parked runs

    async def parked_runs_for(self, db: AsyncSession, user_id: str, slug: str) -> list[dict[str, Any]]:
        """The user's parked scheduled runs (ADR-0009) waiting for a connection to *slug*:
        the ask names the server as its service, or its authorize link is this server's
        connect URL (the ``connect_url`` of a ``holder="nannos"`` NeedCredentials)."""
        connect_path = urlsplit(self.connect_url(slug)).path
        waiting = []
        for run in await self._connections.parked_runs_of(db, user_id):
            payload = run["parked_payload"]
            requirement = payload.get("auth_requirement") if isinstance(payload, dict) else None
            if not isinstance(requirement, dict):
                continue
            urls = [
                m.get("auth_url")
                for m in requirement.get("auth_methods") or []
                if isinstance(m, dict) and isinstance(m.get("auth_url"), str)
            ]
            if requirement.get("service") == slug or any(urlsplit(u).path == connect_path for u in urls):
                waiting.append(run)
        return waiting
