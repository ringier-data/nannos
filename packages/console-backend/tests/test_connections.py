"""Nannos-held connections (ADR-0018 point 4, Contract 3).

The connections service runs against the test database; the upstream authorization
server is mocked with respx (or, for the lock test, a fake client that counts refreshes).
Encryption is a transparent fake here, except in the test that checks the KMS envelope
layout against the vault's own.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from datetime import datetime, timedelta, timezone
from functools import partial
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import pytest_asyncio
import respx
from fastapi import BackgroundTasks, HTTPException
from ringier_a2a_sdk.auth import JWTValidationError
from ringier_a2a_sdk.auth.need_credentials import NeedCredentialsReason
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

import console_backend.routers.connection_router as router
import console_backend.services.scheduler_token_service as vault
import console_backend.utils.jwt_validators as jwt_validators
from console_backend.config import config
from console_backend.models.connection import (
    AccessTokenRequest,
    ConnectionServerCreate,
    ConnectionServerUpdate,
    ConnectionState,
)
from console_backend.models.user import User, UserRole, UserStatus
from console_backend.repositories.connection_repository import (
    ConnectionServerRepository,
    UserConnectionRepository,
)
from console_backend.repositories.scheduled_job_repository import ScheduledJobRepository
from console_backend.services.audit_service import AuditService
from console_backend.services.connection_crypto import KmsEnvelopeCrypto
from console_backend.services.connection_oauth import (
    TokenSet,
    UpstreamOAuthClient,
    pkce_challenge,
)
from console_backend.services.connection_service import (
    ConnectionRefusal,
    ConnectionService,
    NeedCredentialsRefusal,
)
from console_backend.services.scheduler_engine import SchedulerEngine
from console_backend.services.scheduler_service import SchedulerService
from tests.scheduler_helpers import seed_job, seed_run

CONSOLE = "https://console.example.test"
AS = "https://as.example.test"
MCP = "https://mcp.example.test/mcp"
GITHUB_CALLBACK_ID = "cs_" + "0123456789abcdef" * 2
CALLBACK = f"{CONSOLE}/api/v1/connections/callback/{GITHUB_CALLBACK_ID}"


class FakeCrypto:
    """Transparent stand-in for KMS: what is stored is recognisably sealed."""

    async def seal(self, plaintext: str) -> bytes:
        return b"sealed:" + plaintext.encode()

    async def unseal(self, blob: bytes) -> str:
        assert blob.startswith(b"sealed:")
        return blob[len(b"sealed:") :].decode()


@pytest.fixture(autouse=True)
def console_url(monkeypatch):
    monkeypatch.setattr(config, "frontend_url", CONSOLE)


def _make_service(oauth: UpstreamOAuthClient | None = None) -> ConnectionService:
    audit = AuditService()
    repo = ConnectionServerRepository()
    repo.set_audit_service(audit)
    return ConnectionService(
        server_repo=repo,
        connection_repo=UserConnectionRepository(),
        audit_service=audit,
        crypto=FakeCrypto(),
        oauth=oauth or UpstreamOAuthClient(),
    )


@pytest.fixture
def service() -> ConnectionService:
    return _make_service()


async def _add_user(db: AsyncSession, suffix: str) -> User:
    user = User(
        id=f"conn-user-{suffix}",
        sub=f"conn-sub-{suffix}",
        email=f"conn-{suffix}@example.test",
        first_name="C",
        last_name="U",
        is_administrator=False,
        role=UserRole.MEMBER,
        status=UserStatus.ACTIVE,
    )
    await db.execute(
        text(
            "INSERT INTO users (id, sub, email, first_name, last_name, is_administrator, role, status) "
            "VALUES (:id, :sub, :email, 'C', 'U', false, 'member', 'active')"
        ),
        {"id": user.id, "sub": user.sub, "email": user.email},
    )
    await db.commit()
    return user


@pytest_asyncio.fixture
async def user(pg_session) -> User:
    return await _add_user(pg_session, "a")


@pytest_asyncio.fixture
async def github(service, pg_session, test_admin_user_db):
    server = await service.create_server(
        pg_session,
        test_admin_user_db,
        ConnectionServerCreate(
            server="github",
            display_name="GitHub",
            auth_mode="preregistered",
            client_id="nannos-client",
            client_secret="s3cret-client",
            authorize_url=f"{AS}/authorize",
            token_url=f"{AS}/token",
            revocation_url=f"{AS}/revoke",
            scopes=["repo"],
            callback_id=GITHUB_CALLBACK_ID,
        ),
    )
    await pg_session.commit()
    return server


TOKENS = {"access_token": "at-1", "refresh_token": "rt-1", "expires_in": 3600, "token_type": "Bearer"}


async def _start(service, db, user, server="github", return_to=None) -> tuple[str, dict[str, list[str]]]:
    url = await service.begin_connect(db, user, server, service.validate_return_to(return_to))
    await db.commit()
    return url, parse_qs(urlsplit(url).query)


async def _connect(service, db, user, *, token_body=None, server="github"):
    url, params = await _start(service, db, user, server)
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(f"{AS}/token").respond(200, json=token_body or TOKENS)
        outcome = await service.complete_connect(
            db, callback_id=await _cb(db, server), session_user=user, state=params["state"][0], code="the-code", error=None
        )
    return params, outcome, route


async def _cb(db, server: str) -> str:
    """The callback id of ``server``: what its redirect URI is keyed on."""
    result = await db.execute(text("SELECT callback_id FROM connection_servers WHERE server = :s"), {"s": server})
    return result.scalar_one()


async def _connection(db, user_id: str) -> dict | None:
    result = await db.execute(text("SELECT * FROM user_connections WHERE user_id = :u"), {"u": user_id})
    row = result.mappings().first()
    return dict(row) if row else None


async def _audits(db, action: str) -> list[dict]:
    result = await db.execute(
        text("SELECT * FROM audit_logs WHERE entity_type = 'user_connection' AND action = :a ORDER BY id"),
        {"a": action},
    )
    return [dict(r) for r in result.mappings().all()]


# ----------------------------------------------------------------------- return_to


class TestReturnTo:
    def test_missing_means_the_connections_page(self):
        assert ConnectionService.validate_return_to(None) == f"{CONSOLE}/app/connections"

    @pytest.mark.parametrize(
        ("given", "expected"),
        [
            ("/app/scheduler/5?tab=runs", f"{CONSOLE}/app/scheduler/5?tab=runs"),
            (f"{CONSOLE}/app/connections#top", f"{CONSOLE}/app/connections#top"),
            ("https://CONSOLE.example.test/app", f"{CONSOLE}/app"),
            ("/app/skills/my%20skill", f"{CONSOLE}/app/skills/my%20skill"),  # a harmless escape
        ],
    )
    def test_a_page_of_this_console_is_accepted(self, given, expected):
        assert ConnectionService.validate_return_to(given) == expected

    @pytest.mark.parametrize(
        "given",
        [
            "https://evil.test/app",
            "//evil.test/app",
            "/\\evil.test",
            "javascript:alert(1)",
            "http://console.example.test/app",  # scheme downgrade
            "https://console.example.test.evil.test/app",
            "https://console.example.test:444/app",
            "https://user@console.example.test/app",
            "/api/v1/connections/github/authorize",  # a loop
            f"{CONSOLE}/api/v1/auth/logout",
            "/app/../api/v1/auth/logout",  # the browser resolves dot segments
            "/./api/v1/auth/logout",
            "/app/%2e%2e/api/v1/auth/logout",
            "/app/%252e%252e/api/v1/auth/logout",  # double-encoded
            "/app%2F..%2Fapi/v1/auth/logout",
            "/app\n/x",
            "app/relative",
            "/" + "a" * 3000,
        ],
    )
    def test_anything_else_is_refused(self, given):
        with pytest.raises(ConnectionRefusal) as exc:
            ConnectionService.validate_return_to(given)
        assert exc.value.status_code == 400


# ------------------------------------------------------------------- admin data


class TestServerAdmin:
    @pytest.mark.asyncio
    async def test_the_client_secret_is_sealed_write_only_and_redacted_from_the_audit(
        self, service, pg_session, github
    ):
        assert github.has_client_secret
        assert "s3cret" not in github.model_dump_json()
        row = (await pg_session.execute(text("SELECT client_secret_encrypted FROM connection_servers"))).first()
        assert bytes(row[0]) == b"sealed:s3cret-client"
        audit = (
            await pg_session.execute(
                text(
                    "SELECT changes::text FROM audit_logs WHERE entity_type = 'connection_server' AND action = 'create'"
                )
            )
        ).scalar_one()
        assert "s3cret" not in audit and "REDACTED" in audit

    @pytest.mark.asyncio
    async def test_a_body_missing_what_its_mode_needs_names_the_fields(self, service, pg_session, test_admin_user_db):
        with pytest.raises(ValueError, match="token_url"):
            await service.create_server(
                pg_session,
                test_admin_user_db,
                ConnectionServerCreate(
                    server="x",
                    display_name="X",
                    auth_mode="preregistered",
                    client_id="c",
                    client_secret="s",
                    authorize_url=f"{AS}/a",
                ),
            )

    @pytest.mark.asyncio
    async def test_a_rejected_secret_is_never_repeated(self, service, pg_session, test_admin_user_db):
        secret = "leak-" + "x" * 5000
        with pytest.raises(ValueError) as exc:
            await service.create_server(
                pg_session,
                test_admin_user_db,
                ConnectionServerCreate(
                    server="x", display_name="X", auth_mode="mcp_oauth", resource_url=MCP, client_secret=secret
                ),
            )
        assert "leak-" not in str(exc.value)

    @pytest.mark.asyncio
    async def test_a_taken_slug_is_refused(self, service, pg_session, test_admin_user_db, github):
        with pytest.raises(ValueError, match="already registered"):
            await service.create_server(
                pg_session,
                test_admin_user_db,
                ConnectionServerCreate(server="github", display_name="Again", auth_mode="mcp_oauth", resource_url=MCP),
            )

    @pytest.mark.asyncio
    async def test_only_a_change_to_how_the_server_is_reached_drops_the_registration(
        self, service, pg_session, test_admin_user_db, github
    ):
        """Users' refreshes run on the stored registration, so dropping it expires every
        connection: a label, description or enable flag must keep it."""
        servers = service._servers
        registration = {
            "authorize_url": f"{AS}/authorize",
            "token_url": f"{AS}/token",
            "client_id": "registered",
            "redirect_uri": CALLBACK,
        }
        await servers.save_registration(pg_session, github.id, registration)
        await service.update_server(
            pg_session,
            test_admin_user_db,
            github.id,
            ConnectionServerUpdate(display_name="GitHub (work)", description="Repos", enabled=True),
        )
        assert await servers.get_registration(pg_session, github.id) is not None
        # A secret change flips the auth method automatically: the server's own client reads both
        # live, so the registration stays (it was the very edit that fixes a wrong secret).
        await service.update_server(
            pg_session, test_admin_user_db, github.id, ConnectionServerUpdate(client_secret=None)
        )
        assert await servers.get_registration(pg_session, github.id) is not None
        # Clearing the scopes ("what the server advertises") must not keep the frozen ones.
        await service.update_server(pg_session, test_admin_user_db, github.id, ConnectionServerUpdate(scopes=[]))
        assert await servers.get_registration(pg_session, github.id) is None
        await servers.save_registration(pg_session, github.id, registration)
        await service.update_server(
            pg_session, test_admin_user_db, github.id, ConnectionServerUpdate(token_url=f"{AS}/token2")
        )
        assert await servers.get_registration(pg_session, github.id) is None

    @pytest.mark.asyncio
    async def test_an_update_can_clear_the_secret_and_drops_the_registration(
        self, service, pg_session, test_admin_user_db, github
    ):
        updated = await service.update_server(
            pg_session,
            test_admin_user_db,
            github.id,
            ConnectionServerUpdate(client_secret=None, token_endpoint_auth_method="none"),
        )
        assert updated is not None and not updated.has_client_secret
        with pytest.raises(ValueError, match="auth_mode"):
            await service.update_server(
                pg_session, test_admin_user_db, github.id, ConnectionServerUpdate(auth_mode="mcp_oauth")
            )


# ---------------------------------------------------------------- connect flow


class TestConnectFlow:
    @pytest.mark.asyncio
    async def test_authorize_sends_the_user_upstream_with_pkce_and_stores_no_secret_of_the_flow(
        self, service, pg_session, github, user
    ):
        url, params = await _start(service, pg_session, user)

        assert url.startswith(f"{AS}/authorize?")
        assert params["client_id"] == ["nannos-client"]
        assert params["redirect_uri"] == [CALLBACK]
        assert params["response_type"] == ["code"]
        assert params["code_challenge_method"] == ["S256"]
        assert params["scope"] == ["repo"]
        assert "resource" not in params  # a pre-registered (non-MCP) server
        state = params["state"][0]
        row = (await pg_session.execute(text("SELECT * FROM connection_login_requests"))).mappings().one()
        assert row["state_hash"] != state and state not in str(dict(row))

    @pytest.mark.asyncio
    async def test_the_callback_redeems_the_code_with_the_verifier_and_stores_the_connection(
        self, service, pg_session, github, user
    ):
        params, outcome, route = await _connect(service, pg_session, user)

        assert outcome.connected
        assert outcome.redirect_url() == f"{CONSOLE}/app/connections?connection=github&connection_status=connected"
        form = parse_qs(route.calls.last.request.content.decode())
        assert form["grant_type"] == ["authorization_code"]
        assert form["code"] == ["the-code"]
        assert form["redirect_uri"] == [CALLBACK]
        # No method set: RFC 8414's default for a client with a secret, HTTP Basic.
        expected = "Basic " + base64.b64encode(b"nannos-client:s3cret-client").decode()
        assert route.calls.last.request.headers["authorization"] == expected and "client_secret" not in form
        # The verifier sent now is the one the challenge was made from.
        assert pkce_challenge(form["code_verifier"][0]) == params["code_challenge"][0]
        verifier = form["code_verifier"][0]
        logins = (await pg_session.execute(text("SELECT * FROM connection_login_requests"))).mappings().all()
        assert all(verifier not in str(dict(r)) for r in logins)

        row = await _connection(pg_session, user.id)
        assert row["state"] == "connected" and row["holder"] == "nannos"
        assert bytes(row["refresh_token_encrypted"]) == b"sealed:rt-1"
        assert bytes(row["access_token_encrypted"]) == b"sealed:at-1"
        assert row["access_expires_at"] > datetime.now(timezone.utc) + timedelta(minutes=59)
        [audit] = await _audits(pg_session, "connect")
        assert audit["entity_id"] == f"{user.id}:github" and "at-1" not in str(audit["changes"])

        [listed] = await service.list_connections(pg_session, user)
        assert (listed.server, listed.state, listed.holder) == ("github", ConnectionState.CONNECTED, "nannos")

    @pytest.mark.asyncio
    async def test_a_state_is_good_for_one_callback(self, service, pg_session, github, user):
        params, outcome, _ = await _connect(service, pg_session, user)
        assert outcome.connected
        with pytest.raises(ConnectionRefusal) as exc:
            await service.complete_connect(
                pg_session, callback_id=await _cb(pg_session, "github"), session_user=user, state=params["state"][0], code="again", error=None
            )
        assert exc.value.status_code == 400

    @pytest.mark.asyncio
    @pytest.mark.parametrize("state", [None, "made-up"])
    async def test_an_unknown_state_is_refused(self, service, pg_session, github, user, state):
        with pytest.raises(ConnectionRefusal) as exc:
            await service.complete_connect(
                pg_session, callback_id=await _cb(pg_session, "github"), session_user=user, state=state, code="c", error=None
            )
        assert exc.value.status_code == 400

    @pytest.mark.asyncio
    async def test_an_expired_connect_is_refused(self, service, pg_session, github, user):
        _, params = await _start(service, pg_session, user)
        await pg_session.execute(text("UPDATE connection_login_requests SET expires_at = NOW() - INTERVAL '1 second'"))
        await pg_session.commit()
        with pytest.raises(ConnectionRefusal):
            await service.complete_connect(
                pg_session, callback_id=await _cb(pg_session, "github"), session_user=user, state=params["state"][0], code="c", error=None
            )

    @pytest.mark.asyncio
    async def test_someone_elses_browser_cannot_finish_my_connect(self, service, pg_session, github, user):
        """Login CSRF the other way round: the starter must not get the finisher's account."""
        other = await _add_user(pg_session, "other")
        _, params = await _start(service, pg_session, user)
        with respx.mock(assert_all_called=False) as mock:
            token = mock.post(f"{AS}/token")
            outcome = await service.complete_connect(
                pg_session, callback_id=await _cb(pg_session, "github"), session_user=other, state=params["state"][0], code="c", error=None
            )
            assert not token.called
        assert not outcome.connected and outcome.error == "session_mismatch"
        assert await _connection(pg_session, user.id) is None
        assert await _connection(pg_session, other.id) is None
        # And the state is spent.
        with pytest.raises(ConnectionRefusal):
            await service.complete_connect(
                pg_session, callback_id=await _cb(pg_session, "github"), session_user=user, state=params["state"][0], code="c", error=None
            )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("error", "reported"), [("access_denied", "access_denied"), ("<b>pwn</b>", "other")])
    async def test_an_upstream_error_goes_back_to_the_page_as_a_known_code(
        self, service, pg_session, github, user, error, reported
    ):
        _, params = await _start(service, pg_session, user)
        with respx.mock(assert_all_called=False) as mock:
            token = mock.post(f"{AS}/token")
            outcome = await service.complete_connect(
                pg_session, callback_id=await _cb(pg_session, "github"), session_user=user, state=params["state"][0], code=None, error=error
            )
        assert not token.called
        assert parse_qs(urlsplit(outcome.redirect_url()).query)["connection_error"] == [reported]

    @pytest.mark.asyncio
    async def test_a_failed_code_exchange_stores_nothing(self, service, pg_session, github, user):
        _, params = await _start(service, pg_session, user)
        with respx.mock(assert_all_called=False) as mock:
            mock.post(f"{AS}/token").respond(400, json={"error": "invalid_grant", "error_description": "secret stuff"})
            outcome = await service.complete_connect(
                pg_session, callback_id=await _cb(pg_session, "github"), session_user=user, state=params["state"][0], code="c", error=None
            )
        assert outcome.error == "exchange_failed"
        assert await _connection(pg_session, user.id) is None

    @pytest.mark.asyncio
    async def test_an_unknown_or_disabled_server_cannot_be_connected(self, service, pg_session, user):
        with pytest.raises(ConnectionRefusal) as exc:
            await service.begin_connect(pg_session, user, "nope", f"{CONSOLE}/app/connections")
        assert exc.value.status_code == 404


class TestCallbackId:
    """The redirect URI is keyed on an immutable, opaque id, not the server's name (RFC 9700
    mix-up defense without breaking provider registrations on a rename)."""

    @pytest.mark.asyncio
    async def test_a_new_server_gets_a_random_id_and_its_redirect_uri(self, service, pg_session, test_admin_user_db):
        server = await service.create_server(
            pg_session,
            test_admin_user_db,
            ConnectionServerCreate(server="tracker", display_name="Tracker", auth_mode="mcp_oauth", resource_url=MCP),
        )
        assert server.callback_id.startswith("cs_") and len(server.callback_id) == 35
        assert "tracker" not in server.callback_id
        assert server.redirect_uri == f"{CONSOLE}/api/v1/connections/callback/{server.callback_id}"

    @pytest.mark.asyncio
    async def test_a_reserved_id_is_kept_and_never_changes(self, service, pg_session, github):
        assert github.callback_id == GITHUB_CALLBACK_ID and github.redirect_uri == CALLBACK
        with pytest.raises(Exception, match="immutable"):
            async with pg_session.begin_nested():
                await pg_session.execute(
                    text("UPDATE connection_servers SET callback_id = :id WHERE server = 'github'"),
                    {"id": "cs_" + "f" * 32},
                )

    @pytest.mark.asyncio
    async def test_a_login_coming_back_on_another_servers_uri_is_refused(
        self, service, pg_session, github, user, test_admin_user_db
    ):
        other = await service.create_server(
            pg_session,
            test_admin_user_db,
            ConnectionServerCreate(server="tracker", display_name="Tracker", auth_mode="mcp_oauth", resource_url=MCP),
        )
        await pg_session.commit()
        _, params = await _start(service, pg_session, user)  # a GitHub login...
        with respx.mock(assert_all_called=False) as mock:
            token = mock.post(f"{AS}/token")
            with pytest.raises(ConnectionRefusal) as exc:  # ...arriving on the tracker's URI
                await service.complete_connect(
                    pg_session, callback_id=other.callback_id, session_user=user, state=params["state"][0], code="c", error=None
                )
            assert not token.called
        assert exc.value.status_code == 400
        assert await _connection(pg_session, user.id) is None

    @pytest.mark.asyncio
    async def test_a_malformed_id_is_refused_without_consuming_anything(self, service, pg_session, github, user):
        _, params = await _start(service, pg_session, user)
        with pytest.raises(ConnectionRefusal):
            await service.complete_connect(
                pg_session, callback_id="github", session_user=user, state=params["state"][0], code="c", error=None
            )
        # The login is still in flight: the right URI can finish it.
        with respx.mock(assert_all_called=False) as mock:
            mock.post(f"{AS}/token").respond(200, json=TOKENS)
            outcome = await service.complete_connect(
                pg_session, callback_id=GITHUB_CALLBACK_ID, session_user=user, state=params["state"][0], code="c", error=None
            )
        assert outcome.connected and outcome.server == "github"

    def test_the_route_is_keyed_on_the_id_and_the_name_route_is_gone(self):
        paths = {(route.path, tuple(sorted(route.methods))) for route in router.router.routes}
        assert ("/api/v1/connections/callback/{callback_id}", ("GET",)) in paths
        assert all(not path.endswith("/{server}/callback") for path, _ in paths)


class TestMcpOAuthDiscovery:
    @pytest_asyncio.fixture
    async def mcp_server(self, service, pg_session, test_admin_user_db):
        server = await service.create_server(
            pg_session,
            test_admin_user_db,
            ConnectionServerCreate(server="tracker", display_name="Tracker", auth_mode="mcp_oauth", resource_url=MCP),
        )
        await pg_session.commit()
        return server

    @staticmethod
    def _mock_upstream(mock, *, s256=True, registration=True):
        mock.get("https://mcp.example.test/.well-known/oauth-protected-resource/mcp").respond(
            200, json={"resource": MCP, "authorization_servers": [AS], "scopes_supported": ["read"]}
        )
        metadata = {
            "issuer": AS,
            "authorization_endpoint": f"{AS}/authorize",
            "token_endpoint": f"{AS}/token",
            "revocation_endpoint": f"{AS}/revoke",
            "code_challenge_methods_supported": ["S256"] if s256 else ["plain"],
        }
        if registration:
            metadata["registration_endpoint"] = f"{AS}/register"
        mock.get(f"{AS}/.well-known/oauth-authorization-server").respond(200, json=metadata)
        return mock.post(f"{AS}/register").respond(
            201,
            json={
                "client_id": "dyn-1",
                "client_secret": "dyn-secret",
                "token_endpoint_auth_method": "client_secret_post",
            },
        )

    @pytest.mark.asyncio
    async def test_discovery_registers_once_and_the_flow_carries_the_resource(
        self, service, pg_session, mcp_server, user
    ):
        with respx.mock(assert_all_called=False) as mock:
            register = self._mock_upstream(mock)
            url, params = await _start(service, pg_session, user, "tracker")
            await _start(service, pg_session, user, "tracker")

        assert register.call_count == 1
        body = json.loads(register.calls.last.request.content)
        assert body["redirect_uris"] == [f"{CONSOLE}/api/v1/connections/callback/{await _cb(pg_session, 'tracker')}"]
        assert body["token_endpoint_auth_method"] == "client_secret_post"
        assert params["client_id"] == ["dyn-1"]
        assert params["resource"] == [MCP]
        assert params["scope"] == ["read"]
        reg = (await pg_session.execute(text("SELECT * FROM connection_server_registrations"))).mappings().one()
        assert bytes(reg["client_secret_encrypted"]) == b"sealed:dyn-secret"

        with respx.mock(assert_all_called=False) as mock:
            token = mock.post(f"{AS}/token").respond(200, json=TOKENS)
            outcome = await service.complete_connect(
                pg_session, callback_id=await _cb(pg_session, "tracker"), session_user=user, state=params["state"][0], code="c", error=None
            )
        assert outcome.connected
        form = parse_qs(token.calls.last.request.content.decode())
        assert form["resource"] == [MCP] and form["client_id"] == ["dyn-1"]

    @pytest.mark.asyncio
    async def test_an_authorization_server_without_s256_is_refused(self, service, pg_session, mcp_server, user):
        with respx.mock(assert_all_called=False) as mock:
            self._mock_upstream(mock, s256=False)
            with pytest.raises(ConnectionRefusal) as exc:
                await service.begin_connect(pg_session, user, "tracker", f"{CONSOLE}/app/connections")
        # A misconfiguration, not an outage: the user is told to ask an admin.
        assert (exc.value.status_code, exc.value.code) == (409, "not_configured") and "S256" in exc.value.detail

    @pytest.mark.asyncio
    async def test_a_provider_without_registration_is_not_configured_not_unavailable(
        self, service, pg_session, mcp_server, user
    ):
        with respx.mock(assert_all_called=False) as mock:
            self._mock_upstream(mock, registration=False)
            with pytest.raises(ConnectionRefusal) as exc:
                await service.begin_connect(pg_session, user, "tracker", f"{CONSOLE}/app/connections")
        assert exc.value.code == "not_configured" and "dynamic registration" in exc.value.detail

    @pytest.mark.asyncio
    async def test_the_configuration_check_names_the_missing_registration(self, service):
        with respx.mock(assert_all_called=False) as mock:
            self._mock_upstream(mock, registration=False)
            problem = await service.configuration_problem(MCP, None)
            assert problem is not None and "automatic client registration" in problem
            assert await service.configuration_problem(MCP, "my-client") is None
        with respx.mock(assert_all_called=False) as mock:
            self._mock_upstream(mock)
            assert await service.configuration_problem(MCP, None) is None


    @pytest.mark.asyncio
    async def test_no_dynamic_registration_and_no_client_says_what_to_do(self, service, pg_session, mcp_server, user):
        with respx.mock(assert_all_called=False) as mock:
            self._mock_upstream(mock, registration=False)
            with pytest.raises(ConnectionRefusal) as exc:
                await service.begin_connect(pg_session, user, "tracker", f"{CONSOLE}/app/connections")
        assert "client_id" in exc.value.detail


# ---------------------------------------------------------------- access tokens


class TestAccessToken:
    @pytest_asyncio.fixture
    async def connected(self, service, pg_session, github, user):
        _, outcome, _ = await _connect(service, pg_session, user)
        assert outcome.connected
        return user

    async def _expire_access(self, db, seconds_left: int = 30) -> None:
        await db.execute(
            text(
                "UPDATE user_connections SET access_expires_at = NOW() + make_interval(secs => :s), refreshed_at = NOW() - INTERVAL '1 hour'"
            ),
            {"s": seconds_left},
        )
        await db.commit()

    @pytest.mark.asyncio
    async def test_a_valid_cached_token_is_served_without_calling_upstream_and_audited(
        self, service, pg_session, connected
    ):
        with respx.mock(assert_all_called=False) as mock:  # no routes: any upstream call fails the test
            result = await service.access_token(pg_session, connected, "github", AccessTokenRequest(), "orchestrator")
            assert not mock.calls
        assert result.access_token == "at-1" and result.expires_in and result.expires_in > 3500
        [audit] = await _audits(pg_session, "token_read")
        assert audit["changes"]["caller"] == "orchestrator" and audit["changes"]["refreshed"] is False
        assert "at-1" not in str(audit["changes"])

    @pytest.mark.asyncio
    async def test_a_server_counts_its_connected_and_expired_users(self, service, pg_session, connected):
        [server] = await service.list_servers(pg_session)
        assert (server.connection_count, server.connected_count, server.expired_count) == (1, 1, 0)
        await pg_session.execute(text("UPDATE user_connections SET state = 'expired', expired_at = NOW()"))
        await pg_session.commit()
        [server] = await service.list_servers(pg_session)
        assert (server.connected_count, server.expired_count) == (0, 1)

    @pytest.mark.asyncio
    async def test_a_token_is_audited_once_per_version_and_caller(self, service, pg_session, connected):
        """Repeated reads of the same token by the same caller are no new fact; another
        caller, or a new version after a refresh, is."""
        for _ in range(3):
            await service.access_token(pg_session, connected, "github", AccessTokenRequest(), "orchestrator")
        await service.access_token(pg_session, connected, "github", AccessTokenRequest(), "agent-runner")
        audits = await _audits(pg_session, "token_read")
        assert [a["changes"]["caller"] for a in audits] == ["orchestrator", "agent-runner"]
        assert audits[0]["changes"]["token_version"] == audits[1]["changes"]["token_version"]

        await self._expire_access(pg_session)
        with respx.mock(assert_all_called=False) as mock:
            mock.post(f"{AS}/token").respond(200, json={"access_token": "at-2", "expires_in": 600})
            await service.access_token(pg_session, connected, "github", AccessTokenRequest(), "orchestrator")
        await service.access_token(pg_session, connected, "github", AccessTokenRequest(), "orchestrator")
        audits = await _audits(pg_session, "token_read")
        assert len(audits) == 3, "the refreshed token is a new version: audited once"
        assert audits[2]["changes"]["refreshed"] is True
        assert audits[2]["changes"]["token_version"] != audits[0]["changes"]["token_version"]

    @pytest.mark.asyncio
    async def test_the_in_process_cache_reuses_a_token_until_the_connection_changes(
        self, service, pg_session, connected
    ):
        events: list[tuple[str, str, str]] = []
        service.add_listener(lambda user_id, server, event: events.append((user_id, server, event)))
        first = await service.cached_access_token(pg_session, connected, "github", AccessTokenRequest(), "console")
        await pg_session.execute(text("DELETE FROM user_connection_handouts"))
        await pg_session.commit()
        again = await service.cached_access_token(pg_session, connected, "github", AccessTokenRequest(), "console")
        assert again is first
        rows = await pg_session.execute(text("SELECT COUNT(*) FROM user_connection_handouts"))
        assert rows.scalar_one() == 0, "served from the cache: the store was not asked"

        with respx.mock(assert_all_called=False):
            await service.disconnect(pg_session, connected, "github")
        assert events == [(connected.id, "github", "disconnected")]
        with pytest.raises(NeedCredentialsRefusal):
            await service.cached_access_token(pg_session, connected, "github", AccessTokenRequest(), "console")

    @pytest.mark.asyncio
    async def test_a_forced_refresh_bypasses_the_cache(self, service, pg_session, connected):
        await service.cached_access_token(pg_session, connected, "github", AccessTokenRequest(), "console")
        await self._expire_access(pg_session, seconds_left=3600)
        with respx.mock(assert_all_called=False) as mock:
            mock.post(f"{AS}/token").respond(200, json={"access_token": "at-2", "expires_in": 600})
            fresh = await service.cached_access_token(
                pg_session, connected, "github", AccessTokenRequest(force_refresh=True), "console"
            )
        assert fresh.access_token == "at-2"
        cached = await service.cached_access_token(pg_session, connected, "github", AccessTokenRequest(), "console")
        assert cached.access_token == "at-2"

    @pytest.mark.asyncio
    async def test_a_token_about_to_expire_is_refreshed_and_a_rotated_refresh_token_stored(
        self, service, pg_session, connected
    ):
        await self._expire_access(pg_session)
        with respx.mock(assert_all_called=False) as mock:
            route = mock.post(f"{AS}/token").respond(
                200, json={"access_token": "at-2", "refresh_token": "rt-2", "expires_in": 600}
            )
            result = await service.access_token(pg_session, connected, "github", AccessTokenRequest(), "agent-runner")
        form = parse_qs(route.calls.last.request.content.decode())
        assert form["grant_type"] == ["refresh_token"] and form["refresh_token"] == ["rt-1"]
        assert result.access_token == "at-2"
        row = await _connection(pg_session, connected.id)
        assert bytes(row["refresh_token_encrypted"]) == b"sealed:rt-2"
        assert bytes(row["access_token_encrypted"]) == b"sealed:at-2"
        [audit] = await _audits(pg_session, "token_read")
        assert audit["changes"]["refreshed"] is True and audit["changes"]["rotated"] is True

    @pytest.mark.asyncio
    async def test_a_refresh_without_rotation_keeps_the_refresh_token(self, service, pg_session, connected):
        await self._expire_access(pg_session)
        with respx.mock(assert_all_called=False) as mock:
            mock.post(f"{AS}/token").respond(200, json={"access_token": "at-2", "expires_in": 600})
            await service.access_token(pg_session, connected, "github", AccessTokenRequest(), "orchestrator")
        row = await _connection(pg_session, connected.id)
        assert bytes(row["refresh_token_encrypted"]) == b"sealed:rt-1"

    @pytest.mark.asyncio
    async def test_a_refused_refresh_token_expires_the_connection_with_a_need_credentials(
        self, service, pg_session, connected
    ):
        await self._expire_access(pg_session)
        with respx.mock(assert_all_called=False) as mock:
            mock.post(f"{AS}/token").respond(400, json={"error": "invalid_grant"})
            with pytest.raises(NeedCredentialsRefusal) as exc:
                await service.access_token(
                    pg_session, connected, "github", AccessTokenRequest(tool="list_repos"), "orchestrator"
                )
        assert exc.value.body.model_dump(mode="json") == {
            "server": "github",
            "tool": "list_repos",
            "reason": "expired",
            "connect_url": f"{CONSOLE}/api/v1/connections/github/authorize",
            "holder": "nannos",
            "message": "Your GitHub connection has expired. Connect it again in Nannos.",
            "display_name": "GitHub",
        }
        row = await _connection(pg_session, connected.id)
        assert row["state"] == "expired" and row["refresh_token_encrypted"] is None
        assert row["access_token_encrypted"] is None
        [listed] = await service.list_connections(pg_session, connected)
        assert listed.state == ConnectionState.EXPIRED
        with respx.mock(assert_all_called=False) as mock:  # expired: answered without asking upstream again
            with pytest.raises(NeedCredentialsRefusal) as again:
                await service.access_token(pg_session, connected, "github", AccessTokenRequest(), "orchestrator")
            assert not mock.calls
        assert again.value.body.reason == NeedCredentialsReason.EXPIRED

    @pytest.mark.asyncio
    async def test_a_dead_registered_client_is_dropped_and_the_user_asked_to_connect_again(
        self, service, pg_session, connected
    ):
        """A dynamically registered client the authorization server forgot: no admin can fix it,
        so the registration goes (the next connect registers anew) and the user reconnects."""
        server = await service._servers.get_by_slug(pg_session, "github")
        await pg_session.execute(
            text(
                "UPDATE connection_servers SET auth_mode = 'mcp_oauth', resource_url = :mcp, client_id = NULL, "
                "client_secret_encrypted = NULL, token_endpoint_auth_method = 'none' WHERE id = :id"
            ),
            {"mcp": MCP, "id": server["id"]},
        )
        await service._servers.save_registration(
            pg_session,
            server["id"],
            {"authorize_url": f"{AS}/authorize", "token_url": f"{AS}/token", "client_id": "nannos-client", "redirect_uri": CALLBACK},
        )
        await pg_session.commit()
        await self._expire_access(pg_session)
        with respx.mock(assert_all_called=False) as mock:
            mock.post(f"{AS}/token").respond(401, json={"error": "invalid_client"})
            with pytest.raises(NeedCredentialsRefusal) as exc:
                await service.access_token(pg_session, connected, "github", AccessTokenRequest(), "orchestrator")
        assert exc.value.body.reason == NeedCredentialsReason.EXPIRED
        assert await service._servers.get_registration(pg_session, server["id"]) is None

    @pytest.mark.asyncio
    async def test_a_dead_registered_client_is_reset_when_a_user_connects(self, service, pg_session, github, user):
        """The authorization server forgot the registered client before any refresh: the
        connect that hits it resets the registration, so starting again registers anew."""
        server = await service._servers.get_by_slug(pg_session, "github")
        await pg_session.execute(
            text(
                "UPDATE connection_servers SET auth_mode = 'mcp_oauth', resource_url = :mcp, client_id = NULL, "
                "client_secret_encrypted = NULL, token_endpoint_auth_method = 'none' WHERE id = :id"
            ),
            {"mcp": MCP, "id": server["id"]},
        )
        await service._servers.save_registration(
            pg_session,
            server["id"],
            {"authorize_url": f"{AS}/authorize", "token_url": f"{AS}/token", "client_id": "gone", "redirect_uri": CALLBACK},
        )
        await pg_session.commit()
        _, params = await _start(service, pg_session, user)
        with respx.mock(assert_all_called=False) as mock:
            mock.post(f"{AS}/token").respond(401, json={"error": "invalid_client"})
            outcome = await service.complete_connect(
                pg_session, callback_id=await _cb(pg_session, "github"), session_user=user,
                state=params["state"][0], code="c", error=None,
            )  # fmt: skip
        assert not outcome.connected
        assert await service._servers.get_registration(pg_session, server["id"]) is None

    @pytest.mark.asyncio
    async def test_a_refused_client_is_a_502_and_keeps_the_users_grant(self, service, pg_session, connected):
        """invalid_client is the client's configuration (a wrong secret), not the user's grant:
        once an admin fixes the client, the connection must work without reconnecting."""
        await self._expire_access(pg_session)
        with respx.mock(assert_all_called=False) as mock:
            mock.post(f"{AS}/token").respond(401, json={"error": "invalid_client"})
            with pytest.raises(ConnectionRefusal) as exc:
                await service.access_token(pg_session, connected, "github", AccessTokenRequest(), "orchestrator")
        assert exc.value.status_code == 502
        row = await _connection(pg_session, connected.id)
        assert row["state"] != "expired"
        assert bytes(row["refresh_token_encrypted"]) == b"sealed:rt-1"

    @pytest.mark.asyncio
    async def test_an_upstream_outage_is_a_502_and_keeps_the_connection(self, service, pg_session, connected):
        await self._expire_access(pg_session)
        with respx.mock(assert_all_called=False) as mock:
            mock.post(f"{AS}/token").respond(503, json={"error": "temporarily_unavailable"})
            with pytest.raises(ConnectionRefusal) as exc:
                await service.access_token(pg_session, connected, "github", AccessTokenRequest(), "orchestrator")
        assert exc.value.status_code == 502
        row = await _connection(pg_session, connected.id)
        assert row["state"] == "connected" and bytes(row["refresh_token_encrypted"]) == b"sealed:rt-1"

    @pytest.mark.asyncio
    async def test_not_connected_is_a_need_credentials_with_the_connect_url(self, service, pg_session, github, user):
        with pytest.raises(NeedCredentialsRefusal) as exc:
            await service.access_token(pg_session, user, "github", AccessTokenRequest(tool="t"), "orchestrator")
        body = exc.value.body
        assert (body.reason, body.holder, body.tool) == (NeedCredentialsReason.NOT_CONNECTED, "nannos", "t")
        assert body.connect_url == f"{CONSOLE}/api/v1/connections/github/authorize"

    @pytest.mark.asyncio
    async def test_a_rejected_token_without_a_refresh_token_is_rejected(self, service, pg_session, github, user):
        _, outcome, _ = await _connect(
            service, pg_session, user, token_body={"access_token": "only", "token_type": "bearer"}
        )
        assert outcome.connected
        await pg_session.execute(text("UPDATE user_connections SET refreshed_at = NOW() - INTERVAL '1 hour'"))
        await pg_session.commit()
        with pytest.raises(NeedCredentialsRefusal) as exc:
            await service.access_token(
                pg_session, user, "github", AccessTokenRequest(force_refresh=True), "orchestrator"
            )
        assert exc.value.body.reason == NeedCredentialsReason.REJECTED

    @pytest.mark.asyncio
    async def test_a_forced_refresh_right_after_another_serves_the_fresh_token(self, service, pg_session, connected):
        with respx.mock(assert_all_called=False) as mock:
            result = await service.access_token(
                pg_session, connected, "github", AccessTokenRequest(force_refresh=True), "orchestrator"
            )
            assert not mock.calls  # connected seconds ago: that token is already the fresh one
        assert result.access_token == "at-1"

    @pytest.mark.asyncio
    async def test_an_unknown_server_is_a_404(self, service, pg_session, user):
        with pytest.raises(ConnectionRefusal) as exc:
            await service.access_token(pg_session, user, "nope", AccessTokenRequest(), "orchestrator")
        assert exc.value.status_code == 404


class _CountingOAuth(UpstreamOAuthClient):
    def __init__(self) -> None:
        super().__init__()
        self.refreshes = 0

    async def refresh(self, cfg, *, refresh_token):
        self.refreshes += 1
        await asyncio.sleep(0.3)  # long enough for the other caller to queue on the lock
        return TokenSet(
            access_token=f"fresh-{self.refreshes}",
            refresh_token=f"rt-{self.refreshes + 1}",
            expires_in=600,
            refresh_expires_in=None,
            scopes=None,
        )


class TestOneRefreshAcrossReplicas:
    @pytest.mark.asyncio
    async def test_concurrent_callers_share_one_refresh(self, pg_session, postgres_with_migrations, test_admin_user_db):
        oauth = _CountingOAuth()
        service = _make_service(oauth)
        user = await _add_user(pg_session, "lock")
        await service.create_server(
            pg_session,
            test_admin_user_db,
            ConnectionServerCreate(
                server="github",
                display_name="GitHub",
                auth_mode="preregistered",
                client_id="c",
                client_secret="s",
                authorize_url=f"{AS}/a",
                token_url=f"{AS}/token",
            ),
        )
        server_id = (await pg_session.execute(text("SELECT id FROM connection_servers"))).scalar_one()
        await UserConnectionRepository().upsert_connected(
            pg_session,
            user_id=user.id,
            server_id=server_id,
            oauth_client_id="c",
            refresh_blob=b"sealed:rt-1",
            access_blob=b"sealed:old",
            access_expires_at=datetime.now(timezone.utc) - timedelta(minutes=1),
            refresh_expires_at=None,
            scopes=[],
            now=datetime.now(timezone.utc) - timedelta(hours=1),
        )
        await pg_session.commit()

        # Two replicas: two connections, two transactions.
        engine = create_async_engine(postgres_with_migrations["dsn"])
        factory = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        try:
            async with factory() as s1, factory() as s2:
                for s in (s1, s2):
                    await s.execute(text(f"SET search_path TO {postgres_with_migrations['schema']}"))
                    await s.commit()
                results = await asyncio.gather(
                    service.access_token(s1, user, "github", AccessTokenRequest(), "orchestrator"),
                    service.access_token(s2, user, "github", AccessTokenRequest(), "agent-runner"),
                )
        finally:
            await engine.dispose()

        assert oauth.refreshes == 1
        assert {r.access_token for r in results} == {"fresh-1"}
        row = await _connection(pg_session, user.id)
        assert bytes(row["refresh_token_encrypted"]) == b"sealed:rt-2"


# ------------------------------------------------------------------ disconnect


class TestDisconnect:
    @pytest.mark.asyncio
    async def test_disconnect_revokes_upstream_and_deletes(self, service, pg_session, github, user):
        await _connect(service, pg_session, user)
        with respx.mock(assert_all_called=False) as mock:
            revoke = mock.post(f"{AS}/revoke").respond(200)
            result = await service.disconnect(pg_session, user, "github")
        assert result.revoked is True
        form = parse_qs(revoke.calls.last.request.content.decode())
        assert form["token"] == ["rt-1"] and form["token_type_hint"] == ["refresh_token"]
        assert await _connection(pg_session, user.id) is None
        [audit] = await _audits(pg_session, "disconnect")
        assert audit["changes"]["why"] == "user"

    @pytest.mark.asyncio
    async def test_a_failed_revocation_still_disconnects(self, service, pg_session, github, user):
        await _connect(service, pg_session, user)
        with respx.mock(assert_all_called=False) as mock:
            mock.post(f"{AS}/revoke").mock(side_effect=httpx.ConnectError("down"))
            result = await service.disconnect(pg_session, user, "github")
        assert result.revoked is False
        assert await _connection(pg_session, user.id) is None

    @pytest.mark.asyncio
    async def test_without_a_revocation_endpoint_revoked_is_null(
        self, service, pg_session, github, user, test_admin_user_db
    ):
        await service.update_server(
            pg_session, test_admin_user_db, github.id, ConnectionServerUpdate(revocation_url=None)
        )
        await pg_session.commit()
        await _connect(service, pg_session, user)
        result = await service.disconnect(pg_session, user, "github")
        assert result.revoked is None

    @pytest.mark.asyncio
    async def test_disconnecting_what_is_not_connected_is_a_404(self, service, pg_session, github, user):
        with pytest.raises(ConnectionRefusal) as exc:
            await service.disconnect(pg_session, user, "github")
        assert exc.value.status_code == 404


class TestUserDeletion:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("path", ["single", "bulk"])
    async def test_deleting_a_user_revokes_and_deletes_their_connections(
        self, service, pg_session, github, user, user_service, test_admin_user_db, path
    ):
        from console_backend.models.user import BulkUserOperation

        user_service.set_connection_service(service)
        await _connect(service, pg_session, user)
        with respx.mock(assert_all_called=False) as mock:
            revoke = mock.post(f"{AS}/revoke").respond(200)
            if path == "single":
                await user_service.update_user_status(pg_session, user.id, test_admin_user_db, UserStatus.DELETED)
            else:
                [result] = await user_service.bulk_update_users(
                    pg_session, test_admin_user_db, [BulkUserOperation(user_id=user.id, action="delete")]
                )
                assert result.success
            await pg_session.commit()
        assert revoke.called
        assert await _connection(pg_session, user.id) is None
        [audit] = await _audits(pg_session, "disconnect")
        assert audit["changes"]["why"] == "user_deleted" and audit["actor_sub"] == test_admin_user_db.sub

    @pytest.mark.asyncio
    async def test_a_hard_deleted_user_takes_their_connections_along(self, service, pg_session, github, user):
        await _connect(service, pg_session, user)
        await pg_session.execute(text("DELETE FROM audit_logs"))
        await pg_session.execute(text("DELETE FROM users WHERE id = :id"), {"id": user.id})
        await pg_session.commit()
        assert await _connection(pg_session, user.id) is None


# ------------------------------------------------------------------ parked runs


class TestParkedRunsResumeOnConnect:
    @staticmethod
    async def _park(db, job_id: int, payload: dict) -> int:
        run_id = await seed_run(db, job_id, status="auth_required", completed_at="NOW()")
        await db.execute(
            text(
                "UPDATE scheduled_job_runs SET parked_task_id = :t, parked_payload = CAST(:p AS jsonb) WHERE id = :id"
            ),
            {"t": f"task-{run_id}", "p": json.dumps(payload), "id": run_id},
        )
        return run_id

    @staticmethod
    def _ask(service_name: str, auth_url: str = "") -> dict:
        method = {"method": "oauth2", **({"auth_url": auth_url} if auth_url else {})}
        return {"requires_auth": True, "auth_requirement": {"service": service_name, "auth_methods": [method]}}

    @pytest.mark.asyncio
    async def test_the_runs_waiting_for_this_server_are_resumed_approved(self, service, pg_session, user_service):
        job_id = await seed_job(pg_session, "parked")
        by_service = await self._park(pg_session, job_id, self._ask("github"))
        by_link = await self._park(
            pg_session, job_id, self._ask("", f"{CONSOLE}/api/v1/connections/github/authorize?return_to=x")
        )
        other = await self._park(pg_session, job_id, self._ask("slack"))
        await pg_session.commit()

        waiting = await service.parked_runs_for(pg_session, "sched-user-parked", "github")
        assert [r["run_id"] for r in waiting] == [by_service, by_link]

        repo = ScheduledJobRepository()
        repo.set_audit_service(AuditService())
        scheduler = SchedulerService()
        scheduler.set_repository(repo)
        engine = MagicMock()
        engine._repo = repo
        engine.claim_parked_resume = partial(SchedulerEngine.claim_parked_resume, engine)
        request = MagicMock()
        request.app.state.scheduler_service = scheduler
        request.app.state.scheduler_engine = engine
        tasks = BackgroundTasks()
        owner = await user_service.get_user(pg_session, "sched-user-parked")

        await router._release_parked_runs(request, pg_session, service, owner, "github", tasks)

        assert [(t.args[1].id, t.args[2]) for t in tasks.tasks] == [(by_service, "approved"), (by_link, "approved")]
        parked = await pg_session.execute(
            text("SELECT id FROM scheduled_job_runs WHERE parked_task_id IS NOT NULL ORDER BY id")
        )
        assert [r[0] for r in parked] == [other]
        resumed = await pg_session.execute(text("SELECT COUNT(*) FROM scheduled_job_runs WHERE trigger = 'resumed'"))
        assert resumed.scalar() == 2


    @pytest.mark.asyncio
    async def test_a_litellm_path_park_is_released_by_its_server(self, service, pg_session, monkeypatch):
        """A watch check behind LiteLLM refuses with a bare upstream-auth error. The ask it
        parks on names the server slug as its service (from the stored ``<server>/<tool>``
        key), so connecting that server releases it, whatever its link says."""
        from console_backend.services.watch_evaluator import need_credentials_ask

        monkeypatch.delenv("TOOL_GATEWAYS", raising=False)
        monkeypatch.setenv("NEED_CREDENTIALS_CONNECT_URL_TEMPLATE", "{console_url}/elsewhere/{server}")
        refusal = {"output": "Error: upstream authentication required (HTTP 401)"}
        ask = need_credentials_ask("github/search_issues", refusal, is_error=True)
        assert ask["auth_requirement"]["service"] == "github"
        job_id = await seed_job(pg_session, "parked")
        parked = await self._park(pg_session, job_id, ask)
        await self._park(pg_session, job_id, need_credentials_ask("slack/post", refusal, is_error=True))
        await pg_session.commit()

        waiting = await service.parked_runs_for(pg_session, "sched-user-parked", "github")
        assert [r["run_id"] for r in waiting] == [parked]


# ------------------------------------------------------------------ HTTP layer


def _claims(**overrides) -> dict:
    claims = {
        "sub": "conn-sub-a",
        "azp": "orchestrator",
        "aud": [config.oidc.client_id],
        "preferred_username": "someone",
        "sid": "s",
    }
    return claims | overrides


class TestAccessTokenCaller:
    @pytest.fixture(autouse=True)
    def callers(self, monkeypatch):
        monkeypatch.setattr(config.connections, "token_callers", ["orchestrator", "agent-runner"])

    def _validator(self, monkeypatch, claims=None, error=None):
        validator = MagicMock()

        async def validate(_):
            if error:
                raise error
            return claims

        validator.validate = validate
        # The route reads the claims through the one Bearer rule (validate_console_bearer).
        monkeypatch.setattr(jwt_validators, "get_jwt_validator", MagicMock(return_value=validator))

    def _request(self, user_service, auth="Bearer t"):
        request = MagicMock()
        request.headers = {"Authorization": auth} if auth else {}
        request.app.state.user_service = user_service
        return request

    @pytest.mark.asyncio
    async def test_a_users_token_exchanged_by_a_nannos_service_names_both(
        self, monkeypatch, pg_session, user, user_service
    ):
        self._validator(monkeypatch, _claims())
        caller = await router.require_connection_caller(self._request(user_service), pg_session)
        assert (caller.user.id, caller.client_id) == (user.id, "orchestrator")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "overrides",
        [
            {"azp": "agent-console"},  # a console browser session
            {"azp": "slack-client"},
            {"preferred_username": "service-account-orchestrator"},  # the service's own token
            {"sub": "nobody"},
        ],
    )
    async def test_anything_else_is_403(self, monkeypatch, pg_session, user, user_service, overrides):
        # Built at run time: the audience is the console's client id as configured for the test.
        self._validator(monkeypatch, _claims(**overrides))
        with pytest.raises(HTTPException) as exc:
            await router.require_connection_caller(self._request(user_service), pg_session)
        assert exc.value.status_code == 403

    @pytest.mark.asyncio
    async def test_a_token_meant_for_another_service_is_refused_in_either_audience_mode(
        self, monkeypatch, pg_session, user, user_service
    ):
        """Enforce: not authenticated here (401, the Bearer rule). Report: the Bearer rule lets
        it through, and this route still refuses it (403): it needs this backend's audience."""
        self._validator(monkeypatch, _claims(aud=["orchestrator"]))
        for mode, status in (("enforce", 401), ("report", 403)):
            monkeypatch.setattr(config.oidc, "bearer_audience_mode", mode)
            with pytest.raises(HTTPException) as exc:
                await router.require_connection_caller(self._request(user_service), pg_session)
            assert exc.value.status_code == status, mode

    @pytest.mark.asyncio
    async def test_no_or_a_bad_token_is_401(self, monkeypatch, pg_session, user_service):
        with pytest.raises(HTTPException) as exc:
            await router.require_connection_caller(self._request(user_service, auth=None), pg_session)
        assert exc.value.status_code == 401
        self._validator(monkeypatch, error=JWTValidationError("bad"))
        with pytest.raises(HTTPException) as exc:
            await router.require_connection_caller(self._request(user_service), pg_session)
        assert exc.value.status_code == 401


class TestRoutes:
    def _request(self, service, user=None, original_user=None):
        request = MagicMock()
        request.app.state.connection_service = service
        request.state.user = user
        request.state.original_user = original_user
        return request

    @pytest.mark.asyncio
    async def test_the_access_token_route_answers_409_with_the_need_credentials_body(
        self, service, pg_session, github, user
    ):
        response = await router.access_token(
            "github",
            self._request(service),
            pg_session,
            AccessTokenRequest(tool="t"),
            router.ConnectionCaller(user=user, client_id="orchestrator"),
        )
        assert response.status_code == 409
        assert response.headers["cache-control"] == "no-store"
        assert set(json.loads(response.body)) == {
            "server",
            "tool",
            "reason",
            "connect_url",
            "holder",
            "message",
            "display_name",
        }

    @pytest.mark.asyncio
    async def test_authorize_without_a_session_signs_in_first_and_comes_back(self, service, pg_session):
        response = await router.authorize("github", self._request(service), pg_session, return_to="/app/x")
        location = urlsplit(response.headers["location"])
        assert location.path == "/api/v1/auth/login"
        back = parse_qs(location.query)["redirectTo"][0]
        assert back.startswith(f"{CONSOLE}/api/v1/connections/github/authorize?return_to=")

    @pytest.mark.asyncio
    async def test_authorize_refuses_a_foreign_return_to(self, service, pg_session, user):
        with pytest.raises(HTTPException) as exc:
            await router.authorize("github", self._request(service, user), pg_session, return_to="https://evil.test/")
        assert exc.value.status_code == 400

    @pytest.mark.asyncio
    async def test_no_connecting_while_impersonating(self, service, pg_session, github, user, test_admin_user_db):
        response = await router.authorize(
            "github", self._request(service, user, original_user=test_admin_user_db), pg_session, return_to=None
        )
        assert "connection_error=impersonation" in response.headers["location"]
        assert (await pg_session.execute(text("SELECT COUNT(*) FROM connection_login_requests"))).scalar() == 0

    @pytest.mark.asyncio
    async def test_authorize_sends_a_signed_in_user_upstream(self, service, pg_session, github, user):
        response = await router.authorize("github", self._request(service, user), pg_session, return_to=None)
        assert response.status_code == 303 and response.headers["location"].startswith(f"{AS}/authorize?")


# ------------------------------------------------------------------- hygiene


class TestNothingSecretIsLogged:
    @pytest.mark.asyncio
    async def test_a_whole_lifecycle_logs_no_token_code_state_or_secret(
        self, service, pg_session, github, user, caplog
    ):
        caplog.set_level(logging.DEBUG)
        params, outcome, route = await _connect(service, pg_session, user)
        verifier = parse_qs(route.calls.last.request.content.decode())["code_verifier"][0]
        await pg_session.execute(text("UPDATE user_connections SET access_expires_at = NOW()"))
        await pg_session.commit()
        with respx.mock(assert_all_called=False) as mock:
            mock.post(f"{AS}/token").respond(400, json={"error": "invalid_grant", "error_description": "rt-1 is dead"})
            with pytest.raises(NeedCredentialsRefusal):
                await service.access_token(pg_session, user, "github", AccessTokenRequest(), "orchestrator")
        for secret in ("at-1", "rt-1", "the-code", params["state"][0], verifier, "s3cret-client", user.email):
            assert secret not in caplog.text


class TestKmsEnvelope:
    @pytest.mark.asyncio
    async def test_the_blob_layout_is_the_vaults(self, monkeypatch):
        class _Kms:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return False

            async def generate_data_key(self, **_):
                return {"Plaintext": b"k" * 32, "CiphertextBlob": b"wrapped-dek"}

            async def decrypt(self, **_):
                return {"Plaintext": b"k" * 32}

        monkeypatch.setattr(vault, "_get_kms_client", lambda: _Kms())
        blob = await KmsEnvelopeCrypto().seal("refresh-token")
        assert b"refresh-token" not in blob
        assert await KmsEnvelopeCrypto().unseal(blob) == "refresh-token"
        # The vault reads the same layout.
        tokens = vault.SchedulerTokenService("https://issuer", "c", "s")
        assert await tokens._decrypt_blob(blob) == "refresh-token"


_PREREGISTERED = {
    "auth_mode": "preregistered",
    "client_id": "nannos-client",
    "client_secret": "s3cret",
    "authorize_url": f"{AS}/authorize",
    "token_url": f"{AS}/token",
}

class TestModeChange:
    """Switching a login's OAuth mode keeps connections when the client and token endpoint
    stay the same, and otherwise needs a confirmation that users must reconnect."""

    @pytest_asyncio.fixture
    async def tracker(self, service, pg_session, test_admin_user_db):
        server = await service.create_server(
            pg_session,
            test_admin_user_db,
            ConnectionServerCreate(server="tracker", display_name="Tracker", auth_mode="mcp_oauth", resource_url=MCP),
        )
        await pg_session.commit()
        return server

    @pytest.mark.asyncio
    async def test_without_connections_the_mode_just_changes(self, service, pg_session, test_admin_user_db, tracker):
        updated = await service.update_server(
            pg_session, test_admin_user_db, tracker.id, ConnectionServerUpdate(**_PREREGISTERED)
        )
        assert updated.auth_mode == "preregistered" and updated.client_id == "nannos-client"

    @pytest.mark.asyncio
    async def test_connections_of_another_client_need_a_confirmation(
        self, service, pg_session, test_admin_user_db, github, user
    ):
        await _connect(service, pg_session, user)
        change = {"auth_mode": "mcp_oauth", "resource_url": MCP}
        with pytest.raises(ConnectionRefusal) as exc:
            await service.update_server(pg_session, test_admin_user_db, github.id, ConnectionServerUpdate(**change))
        assert (exc.value.status_code, exc.value.code) == (409, "reconnect_required")
        assert await _connection(pg_session, user.id) is not None
        with respx.mock(assert_all_called=False) as mock:
            revoke = mock.post(f"{AS}/revoke").respond(200)
            updated = await service.update_server(
                pg_session, test_admin_user_db, github.id, ConnectionServerUpdate(**change, confirm_reconnect=True)
            )
        assert updated.auth_mode == "mcp_oauth"
        assert revoke.called and await _connection(pg_session, user.id) is None

    @pytest.mark.asyncio
    async def test_the_same_client_and_token_endpoint_keep_connections(
        self, service, pg_session, test_admin_user_db, github, user
    ):
        """mcp_oauth with the existing client id: the tokens stay usable, nobody reconnects."""
        await _connect(service, pg_session, user)
        updated = await service.update_server(
            pg_session,
            test_admin_user_db,
            github.id,
            ConnectionServerUpdate(auth_mode="mcp_oauth", resource_url=MCP, client_id="nannos-client"),
        )
        assert updated.auth_mode == "mcp_oauth" and await _connection(pg_session, user.id) is not None


class TestTokenEndpointAuthMethod:
    """Which client authentication the token endpoint gets: a default that follows the
    secret, settings that contradict it refused, and one fallback between the two
    secret-based methods when the endpoint refuses the configured one."""

    def test_the_default_follows_the_secret_and_the_providers_metadata(self):
        from console_backend.models.connection import default_auth_method

        assert default_auth_method(False) == "none"
        assert default_auth_method(True) == "client_secret_basic"  # RFC 8414's default
        assert default_auth_method(True, ["client_secret_post"]) == "client_secret_post"
        assert default_auth_method(True, ["client_secret_basic", "private_key_jwt"]) == "client_secret_basic"
        assert default_auth_method(True, ["none"]) == "client_secret_basic"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method", "secret", "field_error"),
        [("none", "s3cret", "none is for a public client"), ("client_secret_post", None, "needs a client secret")],
    )
    async def test_settings_that_contradict_the_secret_are_refused(
        self, service, pg_session, test_admin_user_db, method, secret, field_error
    ):
        body = ConnectionServerCreate(
            server="crm",
            display_name="CRM",
            auth_mode="preregistered",
            client_id="c",
            client_secret=secret,
            authorize_url=f"{AS}/authorize",
            token_url=f"{AS}/token",
            token_endpoint_auth_method=method,
        )
        with pytest.raises(ValueError) as exc:
            await service.create_server(pg_session, test_admin_user_db, body)
        assert str(exc.value).startswith("token_endpoint_auth_method:") and field_error in str(exc.value)
        assert "s3cret" not in str(exc.value)

    @pytest.mark.asyncio
    async def test_a_leftover_none_is_adjusted_when_a_client_and_secret_arrive(
        self, service, pg_session, test_admin_user_db
    ):
        """An mcp_oauth login (method "none") switched to a pre-registered client with a secret."""
        server = await service.create_server(
            pg_session,
            test_admin_user_db,
            ConnectionServerCreate(server="gh", display_name="GH", auth_mode="mcp_oauth", resource_url=MCP),
        )
        assert server.token_endpoint_auth_method == "none"
        updated = await service.update_server(
            pg_session,
            test_admin_user_db,
            server.id,
            ConnectionServerUpdate(**_PREREGISTERED),
        )
        assert updated.token_endpoint_auth_method == "client_secret_basic"
        with pytest.raises(ValueError, match="token_endpoint_auth_method: none is for a public client"):
            await service.update_server(
                pg_session, test_admin_user_db, server.id, ConnectionServerUpdate(token_endpoint_auth_method="none")
            )

    @staticmethod
    def _basic_refused(error: str, status: int):
        def answer(request: httpx.Request) -> httpx.Response:
            if request.headers.get("authorization", "").startswith("Basic "):
                return httpx.Response(status, json={"error": error})
            return httpx.Response(200, json=TOKENS)

        return answer

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("error", "status"),
        [("invalid_client", 401), ("incorrect_client_credentials", 200)],  # RFC 6749, and GitHub's 200
    )
    async def test_a_refused_basic_is_retried_once_in_the_body_and_remembered(
        self, service, pg_session, github, user, error, status
    ):
        url, params = await _start(service, pg_session, user)
        with respx.mock(assert_all_called=False) as mock:
            route = mock.post(f"{AS}/token").mock(side_effect=self._basic_refused(error, status))
            outcome = await service.complete_connect(
                pg_session, callback_id=await _cb(pg_session, "github"), session_user=user, state=params["state"][0], code="c", error=None
            )
        assert outcome.connected and route.call_count == 2
        retried = parse_qs(route.calls.last.request.content.decode())
        assert retried["client_secret"] == ["s3cret-client"] and "authorization" not in route.calls.last.request.headers
        stored = await pg_session.execute(
            text("SELECT token_endpoint_auth_method FROM connection_servers WHERE server = 'github'")
        )
        assert stored.scalar_one() == "client_secret_post"

    @pytest.mark.asyncio
    async def test_a_refresh_after_the_switch_uses_the_remembered_method(self, service, pg_session, github, user):
        url, params = await _start(service, pg_session, user)
        with respx.mock(assert_all_called=False) as mock:
            mock.post(f"{AS}/token").mock(side_effect=self._basic_refused("invalid_client", 401))
            await service.complete_connect(
                pg_session, callback_id=await _cb(pg_session, "github"), session_user=user, state=params["state"][0], code="c", error=None
            )
        await pg_session.commit()
        await pg_session.execute(
            text("UPDATE user_connections SET access_expires_at = NOW(), refreshed_at = NOW() - INTERVAL '1 hour'")
        )
        await pg_session.commit()
        with respx.mock(assert_all_called=False) as mock:
            route = mock.post(f"{AS}/token").respond(200, json={"access_token": "at-2", "expires_in": 600})
            await service.access_token(pg_session, user, "github", AccessTokenRequest(), "orchestrator")
        assert route.call_count == 1 and "client_secret" in parse_qs(route.calls.last.request.content.decode())

    @pytest.mark.asyncio
    async def test_other_errors_are_not_retried(self, service, pg_session, github, user):
        url, params = await _start(service, pg_session, user)
        with respx.mock(assert_all_called=False) as mock:
            route = mock.post(f"{AS}/token").respond(400, json={"error": "invalid_grant"})
            outcome = await service.complete_connect(
                pg_session, callback_id=await _cb(pg_session, "github"), session_user=user, state=params["state"][0], code="c", error=None
            )
        assert not outcome.connected and route.call_count == 1


@pytest.mark.asyncio
async def test_the_connections_page_lists_only_granted_servers(service, pg_session, github, user, monkeypatch):
    """A server no group grants is not offered; one the user still holds stays, to be removed."""
    from types import SimpleNamespace

    from console_backend.routers.connection_router import list_connections

    monkeypatch.setattr(config.connections, "enabled", True)

    class _Access:
        def __init__(self, granted):
            self.granted = granted

        async def granted_servers(self, db, user_id):
            return self.granted

    def request(granted):
        state = SimpleNamespace(connection_service=service, tool_access_service=_Access(granted))
        return SimpleNamespace(app=SimpleNamespace(state=state))

    assert [c.server for c in await list_connections(request({"github"}), pg_session, user)] == ["github"]
    assert await list_connections(request(set()), pg_session, user) == []
    await _connect(service, pg_session, user)
    [held] = await list_connections(request(set()), pg_session, user)
    assert held.server == "github" and held.available is False
    assert [c.server for c in await list_connections(request(None), pg_session, user)] == ["github"]
