"""Shared test fixtures and utilities."""

import asyncio
import fcntl
import json
import logging
import os
import queue
import random
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import asyncpg
import docker
import pytest
import pytest_asyncio
from aiomoto import mock_aws
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from console_backend.config import (
    Config,
    OidcConfig,
    OrchestratorConfig,
)
from console_backend.controllers.auth_controller import AuthController
from console_backend.db.session import get_db_session
from console_backend.dependencies import require_auth, require_auth_or_bearer_token
from console_backend.models.session import StoredSession
from console_backend.models.user import User, UserRole, UserStatus
from console_backend.repositories.secrets_repository import SecretsRepository
from console_backend.repositories.skill_registry_repository import SkillRegistryRepository
from console_backend.repositories.sub_agent_repository import SubAgentRepository
from console_backend.repositories.user_group_repository import UserGroupRepository
from console_backend.repositories.user_repository import UserRepository
from console_backend.services.audit_service import AuditService
from console_backend.services.notification_service import NotificationService
from console_backend.services.oauth_service import OAuthService
from console_backend.services.secrets_service import SecretsService
from console_backend.services.skill_activation_service import SkillActivationService
from console_backend.services.skill_registry_service import SkillRegistryService
from console_backend.services.sub_agent_service import SubAgentService
from console_backend.services.user_group_service import UserGroupService
from console_backend.services.user_service import UserService
from console_backend.services.user_settings_service import UserSettingsService

logger = logging.getLogger(__name__)


@pytest.fixture
def aws_mock():
    """Fixture that provides mocked AWS services (S3, SSM, etc.) for async tests.

    Uses aiomoto.mock_aws which supports both sync boto3 and async aiobotocore clients.
    """
    with mock_aws():
        yield


# Docker network cleanup fixture
@pytest.fixture(scope="session", autouse=True)
def cleanup_docker_networks():
    """Clean up Docker networks before and after test session to prevent address pool exhaustion.

    Only removes networks that match test patterns or are associated with test containers.
    """
    # Under pytest-xdist every worker runs session fixtures. One sweeper is enough,
    # and a sweep must not remove a network a sibling worker created moments ago
    # and has not attached its container to yet.
    worker = os.environ.get("PYTEST_XDIST_WORKER")
    if worker not in (None, "gw0"):
        yield
        return

    docker_client = docker.from_env()
    min_age = timedelta(minutes=2)

    def cleanup():
        """Remove unused Docker networks related to tests."""
        # A crashed or interrupted run never reaches _teardown_postgres, so its
        # container stays behind (Exited) and pins its network. Running ones may
        # belong to a concurrent run and are left alone.
        try:
            stale = {"label": _PG_LABEL, "status": ["exited", "dead"]}
            for container in docker_client.containers.list(all=True, filters=stale):
                container.remove(force=True, v=True)
                logger.debug(f"Removed stale test Postgres container: {container.name}")
        except Exception as e:
            logger.debug(f"Could not sweep stale test Postgres containers: {e}")

        try:
            # Get all networks
            networks = docker_client.networks.list()
            removed_count = 0

            # Test images we create containers from
            test_images = [
                "docker.rcplus.io/pgvector/pgvector:pg16",
            ]

            for network in networks:
                # Skip default networks
                if network.name in ["bridge", "host", "none"]:
                    continue

                # Only clean up networks that match our test patterns
                is_test_network = network.name.startswith("test-network-") or network.name.startswith(
                    "build-db-container-network"
                )

                if not is_test_network:
                    # Check if any containers in the network use our test images
                    try:
                        network.reload()
                        for container in network.containers:
                            if any(image_name in container.image.tags for image_name in test_images):
                                is_test_network = True
                                break
                    except Exception:
                        pass

                if not is_test_network:
                    continue

                # Remove if unused and not freshly created by a sibling worker
                try:
                    network.reload()  # Refresh network data
                    created = network.attrs.get("Created", "")
                    if created:
                        created_at = datetime.fromisoformat(created[:26].rstrip("Z")).replace(tzinfo=timezone.utc)
                        if datetime.now(timezone.utc) - created_at < min_age:
                            continue
                    if not network.containers:
                        network.remove()
                        removed_count += 1
                        logger.debug(f"Removed unused test Docker network: {network.name}")
                except docker.errors.NotFound:
                    # Network already removed
                    pass
                except Exception as e:
                    logger.debug(f"Could not remove network {network.name}: {e}")

            if removed_count > 0:
                logger.info(f"Cleaned up {removed_count} unused test Docker network(s)")
        except Exception as e:
            logger.warning(f"Failed to clean up Docker networks: {e}")

    # Clean up before tests
    cleanup()

    yield

    # Clean up after tests
    cleanup()


# Test configuration
@pytest.fixture
def test_config():
    """Create test configuration."""
    return Config(
        environment="local",  # Use 'local' so is_local() returns True for HTTP validation
        base_domain="localhost:9999",
        secret_key="test-secret-key",
        session_ttl_seconds=3600,
        oidc=OidcConfig(
            client_id="test_client_id",
            client_secret=SecretStr("test_client_secret"),
            scope="openid profile email",
        ),
        orchestrator=OrchestratorConfig(
            client_id="orchestrator_client_id",
        ),
    )


@pytest.fixture
def mock_config(test_config, monkeypatch):
    """Mock the global config by patching its attributes."""
    import console_backend.config as config_module

    # Patch config attributes directly on the real config object
    monkeypatch.setattr(config_module.config, "environment", test_config.environment)
    monkeypatch.setattr(config_module.config, "base_domain", test_config.base_domain)
    monkeypatch.setattr(config_module.config, "secret_key", test_config.secret_key)
    monkeypatch.setattr(config_module.config, "session_ttl_seconds", test_config.session_ttl_seconds)
    monkeypatch.setattr(config_module.config, "oidc", test_config.oidc)
    monkeypatch.setattr(config_module.config, "orchestrator", test_config.orchestrator)

    # Also patch the config imported by auth_controller
    import console_backend.controllers.auth_controller

    monkeypatch.setattr(console_backend.controllers.auth_controller, "config", test_config)

    # Patch services that import config
    import console_backend.services.session_service

    monkeypatch.setattr(console_backend.services.session_service, "config", test_config)

    return test_config


@pytest.fixture
def session_service():
    """Create a mock SessionService for tests."""
    service = MagicMock()
    service.create_session = AsyncMock(return_value="test-session-id")
    service.get_session = AsyncMock(return_value=None)
    service.destroy_session = AsyncMock()
    service.update_session = AsyncMock()
    service.get_orchestrator_cookie = AsyncMock(return_value=None)
    service.update_orchestrator_cookie = AsyncMock()
    service.clear_orchestrator_cookie = AsyncMock()
    return service


@pytest.fixture
def notification_service():
    """Create NotificationService mock for testing."""
    service = NotificationService()
    return service


@pytest.fixture
def user_service():
    """Create UserService instance with injected dependencies."""
    audit_service = AuditService()
    user_repo = UserRepository()
    user_repo.set_audit_service(audit_service)
    service = UserService()
    service.set_repository(user_repo)
    service.set_audit_service(audit_service)
    return service


@pytest.fixture
def secrets_service(notification_service):
    """Create SecretsService instance with injected dependencies."""
    audit_service = AuditService()
    secrets_repo = SecretsRepository()
    secrets_repo.set_audit_service(audit_service)
    service = SecretsService()
    service.set_repository(secrets_repo)
    service.set_notification_service(notification_service)
    return service


@pytest.fixture
def sub_agent_service():
    """Create SubAgentService instance with injected dependencies."""
    audit_service = AuditService()
    sub_agent_repo = SubAgentRepository()
    sub_agent_repo.set_audit_service(audit_service)
    skill_registry_service = SkillRegistryService()
    service = SubAgentService()
    service.set_repository(sub_agent_repo)
    service.set_skill_registry_service(skill_registry_service)
    return service


@pytest.fixture
def user_group_service(sub_agent_service: SubAgentService, notification_service: NotificationService):
    """Create UserGroupService instance with injected dependencies."""
    service = UserGroupService()
    user_group_repo = UserGroupRepository()
    service.set_repository(user_group_repo)
    service.set_sub_agent_service(sub_agent_service)
    service.set_notification_service(notification_service)
    audit_service = AuditService()
    user_group_repo.set_audit_service(audit_service)
    return service


@pytest.fixture
def user_settings_service():
    """Create UserSettingsService instance with injected dependencies."""
    service = UserSettingsService()
    return service


# Fixtures for repositories with DI
@pytest.fixture
def user_repository() -> UserRepository:
    repo = UserRepository()
    repo.set_audit_service(AuditService())
    return repo


@pytest.fixture
def sub_agent_repository() -> SubAgentRepository:
    repo = SubAgentRepository()
    repo.set_audit_service(AuditService())
    return repo


@pytest.fixture
def secrets_repository() -> SecretsRepository:
    repo = SecretsRepository()
    repo.set_audit_service(AuditService())
    return repo


# User fixtures
@pytest.fixture
def test_user() -> User:
    """Create a test user (member role) for use as actor in tests."""
    return User(
        id="test-user-id",
        sub="test-user-sub",
        email="test@example.com",
        first_name="Test",
        last_name="User",
        company_name="Test Company",
        is_administrator=False,
        role=UserRole.MEMBER,
        status=UserStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )


@pytest.fixture
def test_admin_user() -> User:
    """Create a test admin user for use as actor in tests."""
    return User(
        id="admin-user-id",
        sub="admin-user-sub",
        email="admin@example.com",
        first_name="Admin",
        last_name="User",
        company_name="Test Company",
        is_administrator=True,
        role=UserRole.ADMIN,
        status=UserStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )


@pytest.fixture
def test_approver_user() -> User:
    """Create a test approver user for use as actor in tests."""
    return User(
        id="test-approver-id",
        sub="test-approver-sub",
        email="approver@example.com",
        first_name="Test",
        last_name="Approver",
        company_name="Test Company",
        is_administrator=False,
        role=UserRole.APPROVER,
        status=UserStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )


@pytest_asyncio.fixture
async def test_user_db(pg_session: AsyncSession, test_user: User, user_repository: UserRepository) -> User:
    """Create test user in database."""
    await user_repository.create(
        db=pg_session,
        actor=test_user,
        fields={
            "id": test_user.id,
            "sub": test_user.sub,
            "email": test_user.email,
            "first_name": test_user.first_name,
            "last_name": test_user.last_name,
            "is_administrator": test_user.is_administrator,
            "role": test_user.role,
            "status": test_user.status,
            "created_at": datetime.now(timezone.utc),
            "updated_at": datetime.now(timezone.utc),
        },
        returning="id",
    )
    await pg_session.commit()
    return test_user


@pytest_asyncio.fixture
async def test_admin_user_db(pg_session: AsyncSession, test_admin_user: User, user_repository: UserRepository) -> User:
    """Create test user in database."""
    await user_repository.create(
        db=pg_session,
        actor=test_admin_user,
        fields={
            "id": test_admin_user.id,
            "sub": test_admin_user.sub,
            "email": test_admin_user.email,
            "first_name": test_admin_user.first_name,
            "last_name": test_admin_user.last_name,
            "is_administrator": test_admin_user.is_administrator,
            "role": test_admin_user.role,
            "status": test_admin_user.status,
            "created_at": datetime.now(timezone.utc),
            "updated_at": datetime.now(timezone.utc),
        },
        returning="id",
    )
    await pg_session.commit()
    return test_admin_user


@pytest_asyncio.fixture
async def test_approver_user_db(
    pg_session: AsyncSession, test_approver_user: User, user_repository: UserRepository
) -> User:
    """Create test user in database."""
    await user_repository.create(
        db=pg_session,
        actor=test_approver_user,
        fields={
            "id": test_approver_user.id,
            "sub": test_approver_user.sub,
            "email": test_approver_user.email,
            "first_name": test_approver_user.first_name,
            "last_name": test_approver_user.last_name,
            "is_administrator": test_approver_user.is_administrator,
            "role": test_approver_user.role,
            "status": test_approver_user.status,
            "created_at": datetime.now(timezone.utc),
            "updated_at": datetime.now(timezone.utc),
        },
        returning="id",
    )
    await pg_session.commit()
    return test_approver_user


@pytest_asyncio.fixture
async def add_user_to_db(pg_session):
    """Setup test environment with app and db."""

    async def _add_user(user: User):
        # add user to db
        await pg_session.execute(
            text("""
            INSERT INTO users (id, sub, email, first_name, last_name, is_administrator, role, status)
            VALUES (:id, :sub, :email, :first_name, :last_name, :is_administrator, :role, :status)
            """),
            {
                "id": user.id,
                "sub": user.sub,
                "email": user.email,
                "first_name": user.first_name,
                "last_name": user.last_name,
                "is_administrator": user.is_administrator,
                "role": user.role,
                "status": user.status,
            },
        )
        await pg_session.commit()

    return _add_user


# Oidc mock responses
@pytest.fixture
def oidc_token_response() -> dict[str, Any]:
    """Mock Oidc token response."""
    return {
        "access_token": "test_access_token",
        "id_token": "test_id_token",
        "refresh_token": "test_refresh_token",
        "token_type": "Bearer",
        "expires_in": 3600,
    }


@pytest.fixture
def oidc_userinfo_response() -> dict[str, Any]:
    """Mock Oidc userinfo response."""
    return {
        "sub": "test-user-id",
        "email": "test@example.com",
        "given_name": "Test",
        "family_name": "User",
        "company_name": "Test Company",
    }


@pytest.fixture
def oidc_token_exchange_response() -> dict[str, Any]:
    """Mock Oidc token exchange response."""
    return {
        "access_token": "exchanged_access_token",
        "token_type": "Bearer",
        "expires_in": 3600,
        "scope": "openid profile email",
        "issued_token_type": "urn:ietf:params:oauth:token-type:access_token",
    }


@pytest.fixture
def mock_httpx_client():
    """Create a mock httpx AsyncClient."""
    mock_client = AsyncMock()
    return mock_client


@pytest_asyncio.fixture
async def oauth_service(mock_config, mock_httpx_client):
    """Create OAuthService instance with mocked httpx client."""
    service = OAuthService(
        client_id=mock_config.oidc.client_id,
        client_secret=mock_config.oidc.client_secret,
        issuer=mock_config.oidc.issuer,
    )
    # Patch the _get_oauth_client method to return our mock
    service._get_oauth_client = AsyncMock(return_value=mock_httpx_client)
    yield service


@pytest.fixture(autouse=True)
def fresh_process_wide_clients():
    """Process-wide state a test may change, put back after every test.

    * The pooled ``httpx.AsyncClient`` singletons are built on first use, so one first
      built while a test had ``httpx.AsyncClient`` patched would keep the fake for every
      later test in the worker (whatever ran first decided, so failures moved with xdist's
      distribution).
    * This backend's Contract-4 provider and LiteLLM key source are installed globally.
    """
    from console_backend.services import llm_gateway, mcp_tool_client, tool_gateways

    clients = (mcp_tool_client._client, llm_gateway._client)
    yield
    for client in clients:
        client.reset()
    mcp_tool_client.set_upstream_credentials(None)
    tool_gateways.set_litellm_key_source(None)
    tool_gateways.set_litellm_user_servers(None)


@pytest.fixture(autouse=True)
def mock_oauth(mock_config, monkeypatch):
    """Mock the oauth.oidc client for all tests.

    This fixture runs automatically for all tests and ensures oauth.oidc
    is available before any controller code tries to access it.
    """
    import console_backend.controllers.auth_controller

    # Create a mock OAuth client
    mock_oidc_client = MagicMock()
    mock_oidc_client.authorize_redirect = AsyncMock()
    mock_oidc_client.authorize_access_token = AsyncMock()
    # Mock load_server_metadata as AsyncMock with proper server metadata
    mock_server_metadata = {
        "end_session_endpoint": "https://test.oidc.com/oauth2/v1/logout",
        "issuer": "https://test.oidc.com",
    }
    mock_oidc_client.load_server_metadata = AsyncMock(return_value=mock_server_metadata)
    mock_oidc_client.server_metadata = mock_server_metadata

    # Patch __getattr__ to return our mock when 'oidc' (console login) or 'broker' (token
    # broker login, same Keycloak client) is accessed
    original_getattr = console_backend.controllers.auth_controller.oauth.__class__.__getattr__

    def mock_getattr(self, key):
        if key in ("oidc", "broker"):
            return mock_oidc_client
        return original_getattr(self, key)

    monkeypatch.setattr(
        console_backend.controllers.auth_controller.oauth.__class__,
        "__getattr__",
        mock_getattr,
    )

    yield mock_oidc_client


@pytest_asyncio.fixture
async def auth_controller(session_service, user_service, mock_config):
    """Create AuthController instance with mocked session service."""
    controller = AuthController(session_service, user_service)
    yield controller


# Helper functions
@pytest.fixture
def create_mock_request():
    """Factory to create mock request objects."""

    def _create(
        cookies: dict[str, str] | None = None,
        query_params: dict[str, str] | None = None,
        user: User | None = None,
        session: StoredSession | None = None,
        session_id: str | None = None,
    ):
        request = MagicMock()
        request.cookies = MagicMock()
        request.cookies.get = MagicMock(side_effect=lambda k, default=None: (cookies or {}).get(k, default))
        request.query_params = MagicMock()
        request.query_params.get = MagicMock(side_effect=lambda k, default=None: (query_params or {}).get(k, default))

        # Use a simple object for state to allow attribute assignment
        class State:
            pass

        request.state = State()
        request.state.user = user
        request.state.session = session
        request.state.session_id = session_id

        # Mock session dict for Authlib
        request.session = {}

        # Mock url_for to return a proper URL string
        def mock_url_for(name, **path_params):
            if name == "index":
                return "https://localhost:9999/"
            return f"https://localhost:9999/{name}"

        request.url_for = MagicMock(side_effect=mock_url_for)

        # Mock app.state with services (for dependency injection)
        app = MagicMock()
        request.app = app

        return request

    return _create


@pytest.fixture
def create_mock_response():
    """Factory to create mock response objects."""

    def _create():
        response = MagicMock()
        response.set_cookie = MagicMock()
        response.delete_cookie = MagicMock()
        return response

    return _create


# PostgreSQL with Rambler migrations fixtures using template database approach
# This is much faster than recreating containers for each test:
# 1. Session-scoped: Start container, run migrations, mark DB as template
# 2. Function-scoped: Clone template DB for each test, drop after test
#
# Under pytest-xdist there is still exactly ONE container: the first worker to
# reach the fixture provisions it behind a file lock and records its coordinates
# in the xdist-shared temp dir, the other workers reuse it, and the controller
# removes it at session end (see pytest_sessionfinish). Per-test isolation is
# unchanged: every test clones its own database from the template, so workers
# never share a database, only the server.

_PG_IMAGE = "docker.rcplus.io/pgvector/pgvector:pg16"
_RAMBLER_IMAGE = "docker.rcplus.io/zhaowde/rambler:latest"
_PG_USER = "postgres"
_PG_PASSWORD = "password"
_PG_DATABASE = "console"
_PG_SCHEMA = "console"
_PG_PORT = 5432
_PG_SHARED_STATE = "postgres_template.json"
_PG_SHARED_LOCK = "postgres_template.lock"
_PG_LABEL = "nannos.console-backend.test-postgres"


def _xdist_shared_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Directory shared by all xdist workers of one run (the controller's basetemp)."""
    return tmp_path_factory.getbasetemp().parent


def _provision_postgres(client: docker.DockerClient, run_tag: str) -> dict[str, Any]:
    """Start a pgvector container, apply migrations, mark the database as a template.

    Returns the connection coordinates plus the container/network names, all JSON-safe.
    """
    network_name = f"test-network-{run_tag}"
    db_container_name = f"test-postgres-{run_tag}"

    tests_dir = os.path.dirname(os.path.abspath(__file__))
    package_root = os.path.abspath(os.path.join(tests_dir, ".."))
    migrations_dir = os.path.normpath(os.path.realpath(os.path.join(package_root, "sqlmigrations", "ddl")))

    info: dict[str, Any] = {
        "network": network_name,
        "container_name": db_container_name,
    }
    try:
        client.networks.create(network_name, driver="bridge")

        pg_container = client.containers.run(
            _PG_IMAGE,
            detach=True,
            name=db_container_name,
            network=network_name,
            environment={
                "POSTGRES_USER": _PG_USER,
                "POSTGRES_PASSWORD": _PG_PASSWORD,
                "POSTGRES_DB": _PG_DATABASE,
            },
            ports={f"{_PG_PORT}/tcp": None},  # None = Docker picks a free host port
            # The image declares the data dir as a VOLUME, so without this every run
            # leaves an anonymous volume behind. In RAM it is never created at all.
            tmpfs={"/var/lib/postgresql/data": ""},
            labels={_PG_LABEL: "true"},
            # Throwaway server: durability off so CREATE/DROP DATABASE checkpoints
            # hit the page cache, not the Docker VM disk. Every DROP DATABASE forces
            # a checkpoint, and with fsync on eight workers serialised on them.
            command=[
                "postgres",
                "-c",
                "fsync=off",
                "-c",
                "synchronous_commit=off",
                "-c",
                "full_page_writes=off",
                "-c",
                "max_connections=400",
            ],
        )

        # The published host port shows up in the container's attrs only once the
        # container is actually running, which can lag the run() call under load.
        host_port = None
        for _ in range(120):
            pg_container.reload()
            mapping = pg_container.ports.get(f"{_PG_PORT}/tcp") or []
            if mapping:
                host_port = int(mapping[0]["HostPort"])
                break
            time.sleep(0.5)
        if host_port is None:
            raise RuntimeError("PostgreSQL container never published its port")

        # Wait for PostgreSQL to be ready
        for i in range(60):
            try:
                exit_code, _ = pg_container.exec_run(f'psql -U {_PG_USER} -d {_PG_DATABASE} -c "SELECT 1"')
                if exit_code == 0:
                    logger.info(f"PostgreSQL ready after {i + 1} attempts")
                    break
            except Exception:
                pass
            time.sleep(0.5)
        else:
            raise RuntimeError("PostgreSQL failed to start")

        def psql(db: str, sql: str, what: str) -> None:
            exit_code, output = pg_container.exec_run(f'psql -U {_PG_USER} -d {db} -c "{sql}"')
            if exit_code != 0:
                raise RuntimeError(f"Failed to {what}: {output.decode()}")

        psql(
            _PG_DATABASE,
            f"ALTER USER {_PG_USER} SET search_path TO {_PG_SCHEMA}",
            "set search path",
        )
        psql(_PG_DATABASE, f"CREATE SCHEMA {_PG_SCHEMA}", "create schema")
        # pgvector extension (provisioning step - same as build-db-container.sh)
        psql(
            _PG_DATABASE,
            "CREATE EXTENSION IF NOT EXISTS vector",
            "create vector extension",
        )
        time.sleep(0.5)

        # Run Rambler migrations
        rambler_result = client.containers.run(
            _RAMBLER_IMAGE,
            remove=True,
            network=network_name,
            volumes={migrations_dir: {"bind": "/scripts", "mode": "ro"}},
            environment={
                "RAMBLER_DRIVER": "postgresql",
                "RAMBLER_PROTOCOL": "tcp",
                "RAMBLER_HOST": db_container_name,
                "RAMBLER_PORT": str(_PG_PORT),
                "RAMBLER_USER": _PG_USER,
                "RAMBLER_PASSWORD": _PG_PASSWORD,
                "RAMBLER_DATABASE": _PG_DATABASE,
                "RAMBLER_DIRECTORY": "/scripts",
                "RAMBLER_TABLE": "migrations",
                "RAMBLER_SCHEMA": _PG_SCHEMA,
            },
        )
        # docker-py returns no output when the daemon's logging driver is neither json-file
        # nor journald (e.g. Docker Desktop's "local"); a failed run raised already.
        logger.info(f"Rambler migrations applied: {(rambler_result or b'').decode()}")

        # Mark the database as a template for fast cloning (no sessions may be open on it)
        pg_container.exec_run(
            f"psql -U {_PG_USER} -d postgres -c "
            f"\"SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '{_PG_DATABASE}' AND pid <> pg_backend_pid()\""
        )
        psql(
            "postgres",
            f"ALTER DATABASE {_PG_DATABASE} WITH is_template = true",
            "set database as template",
        )
        logger.info(f"Database {_PG_DATABASE} marked as template")

        info.update(
            {
                "host": "localhost",
                "port": host_port,
                "user": _PG_USER,
                "password": _PG_PASSWORD,
                "template_database": _PG_DATABASE,
                "schema": _PG_SCHEMA,
            }
        )
        return info
    except Exception:
        _teardown_postgres(client, info)
        raise


def _teardown_postgres(client: docker.DockerClient, info: dict[str, Any]) -> None:
    """Remove the container and network described by `info`, ignoring anything already gone."""
    try:
        container = client.containers.get(info["container_name"])
        try:
            container.stop(timeout=1)
        except Exception:
            pass
        container.remove(force=True, v=True)
    except Exception:
        pass
    try:
        client.networks.get(info["network"]).remove()
    except Exception:
        pass


@pytest.fixture(scope="session")
def postgres_template(tmp_path_factory: pytest.TempPathFactory):
    """PostgreSQL container with the migrated 'console' database marked as a template.

    Runs once per test session and, under xdist, once per *run*: the coordinates
    are shared through the controller's temp dir so every worker clones from the
    same server.
    """
    client = docker.from_env()
    worker = os.environ.get("PYTEST_XDIST_WORKER")

    if worker is None:
        info = _provision_postgres(client, f"{os.getpid()}-{random.randint(1000, 9999)}")
        try:
            yield {**info, "container": client.containers.get(info["container_name"])}
        finally:
            _teardown_postgres(client, info)
        return

    shared = _xdist_shared_dir(tmp_path_factory)
    state_file = shared / _PG_SHARED_STATE
    with open(shared / _PG_SHARED_LOCK, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            if state_file.exists():
                info = json.loads(state_file.read_text())
            else:
                info = _provision_postgres(client, f"{worker}-{os.getpid()}")
                state_file.write_text(json.dumps(info))
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)

    # Teardown belongs to the controller: a worker cannot know it is the last one out.
    yield {**info, "container": client.containers.get(info["container_name"])}


def pytest_sessionfinish(session: pytest.Session) -> None:
    """On the xdist controller, remove the shared PostgreSQL container once all workers are done."""
    if os.environ.get("PYTEST_XDIST_WORKER") or not hasattr(session.config, "_tmp_path_factory"):
        return
    state_file = session.config._tmp_path_factory.getbasetemp() / _PG_SHARED_STATE
    if not state_file.exists():
        return
    _teardown_postgres(docker.from_env(), json.loads(state_file.read_text()))


# Counter for unique test database names (per process; the worker id keeps them
# distinct across xdist workers that share one server)
_test_db_counter = 0
_test_db_lock = threading.Lock()


def _get_test_db_name():
    """Generate a unique test database name."""
    global _test_db_counter
    with _test_db_lock:
        _test_db_counter += 1
    worker = os.environ.get("PYTEST_XDIST_WORKER", "main")
    return f"test_db_{worker}_{_test_db_counter}"


class _CloneFactory:
    """Per-process background thread that keeps ready-to-use clones of the template database.

    Cloning is off the test's critical path: the thread creates the next clones
    while the current test runs, opens one connection to each so PostgreSQL has
    built the relation cache (the first backend on a new database pays that), and
    drops released clones asynchronously. It owns one admin connection on its own
    event loop, so no per-test connect/disconnect to the maintenance database either.
    """

    def __init__(self, template: dict[str, Any], depth: int = 2) -> None:
        self._template = template
        self._depth = depth
        self._ready: queue.Queue[str | BaseException] = queue.Queue()
        self._released: queue.Queue[str | None] = queue.Queue()
        self._thread = threading.Thread(target=self._run, name="pg-clone-factory", daemon=True)
        self._thread.start()

    def acquire(self) -> str:
        item = self._ready.get(timeout=300)
        if isinstance(item, BaseException):
            raise RuntimeError("Clone factory failed") from item
        return item

    def release(self, name: str) -> None:
        self._released.put(name)

    def close(self) -> None:
        self._released.put(None)
        self._thread.join(timeout=120)

    def _run(self) -> None:
        asyncio.run(self._serve())

    async def _serve(self) -> None:
        t = self._template
        admin = await asyncpg.connect(
            host=t["host"],
            port=t["port"],
            user=t["user"],
            password=t["password"],
            database="postgres",
        )
        try:
            while True:
                while self._ready.qsize() < self._depth:
                    try:
                        self._ready.put(await self._create_clone(admin))
                    except Exception as e:  # noqa: BLE001 — surface it to the test instead of hanging acquire()
                        self._ready.put(e)
                        return
                try:
                    name = self._released.get(timeout=0.05)
                except queue.Empty:
                    continue
                if name is None:
                    break
                await admin.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
            # Session end: drop the clones nobody used.
            while not self._ready.empty():
                item = self._ready.get_nowait()
                if isinstance(item, str):
                    await admin.execute(f"DROP DATABASE IF EXISTS {item} WITH (FORCE)")
        finally:
            await admin.close()

    async def _create_clone(self, admin: asyncpg.Connection) -> str:
        t = self._template
        name = _get_test_db_name()
        await admin.execute(f"CREATE DATABASE {name} TEMPLATE {t['template_database']}")
        warm = await asyncpg.connect(
            host=t["host"],
            port=t["port"],
            user=t["user"],
            password=t["password"],
            database=name,
        )
        await warm.close()
        return name


@pytest.fixture(scope="session")
def _clone_factory(postgres_template):
    factory = _CloneFactory(postgres_template)
    yield factory
    factory.close()


@pytest.fixture(scope="function")
def postgres_with_migrations(postgres_template, _clone_factory):
    """Hand each test its own database cloned from the migrated template.

    The clone was created and warmed ahead of time by the session's clone factory,
    and is dropped in the background once the test releases it.
    """
    test_db_name = _clone_factory.acquire()

    dsn = (
        f"postgresql+asyncpg://{postgres_template['user']}:{postgres_template['password']}"
        f"@{postgres_template['host']}:{postgres_template['port']}/{test_db_name}"
    )

    yield {
        "host": postgres_template["host"],
        "port": postgres_template["port"],
        "user": postgres_template["user"],
        "password": postgres_template["password"],
        "database": test_db_name,
        "schema": postgres_template["schema"],
        "dsn": dsn,
    }

    _clone_factory.release(test_db_name)


@pytest_asyncio.fixture
async def pg_session(postgres_with_migrations):
    """Create an async SQLAlchemy session for the test database.

    Each test gets its own database cloned from the template,
    so no transaction rollback needed - the DB is dropped after the test.
    """
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.orm import sessionmaker

    engine = create_async_engine(
        postgres_with_migrations["dsn"],
        echo=False,
    )

    async_session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False, close_resets_only=False)

    async with async_session() as session:
        await session.execute(text(f"SET search_path TO {postgres_with_migrations['schema']}"))
        yield session

    await engine.dispose()


@pytest.fixture
def test_user_model():
    """Create a test user model for auth override."""
    return User(
        id="test-user-id",
        sub="test-user-id",
        email="test@example.com",
        first_name="Test",
        last_name="User",
        is_administrator=False,
        status=UserStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )


@pytest_asyncio.fixture
async def app(pg_session, test_user_model):
    """Create FastAPI app with real database and mocked auth."""

    from app import app

    yield app


@pytest_asyncio.fixture
async def app_with_db(app, pg_session, test_user_model):
    """Create FastAPI app with real database and mocked auth."""
    from fastapi import Request

    # Override get_db_session to use test database
    async def override_get_db():
        yield pg_session

    # Override require_auth to return test user, as a browser session does: the session
    # middleware sets request.state.user (a resource grant admits a session's user, ADR-0019).
    def override_require_auth(request: Request):
        request.state.user = test_user_model
        return test_user_model

    # Override require_auth_or_bearer_token to return test user
    async def override_require_auth_or_bearer_token(request: Request):
        request.state.user = test_user_model
        return test_user_model

    app.dependency_overrides[get_db_session] = override_get_db
    app.dependency_overrides[require_auth] = override_require_auth
    app.dependency_overrides[require_auth_or_bearer_token] = override_require_auth_or_bearer_token

    await pg_session.execute(
        text("""
            INSERT INTO users (id, sub, email, first_name, last_name, role)
            VALUES (:id, :sub, :email, :first_name, :last_name, :role)
        """),
        {
            "id": test_user_model.id,
            "sub": test_user_model.sub,
            "email": test_user_model.email,
            "first_name": test_user_model.first_name,
            "last_name": test_user_model.last_name,
            "role": test_user_model.role,
        },
    )
    # A default embedding model is the precondition for catalog create/indexing
    # (require_embeddings_configured). Seed one so catalog endpoints aren't gated off;
    # gate-negative behaviour is covered explicitly in test_catalog_router.
    await pg_session.execute(
        text(
            """
            INSERT INTO model_defaults (role, model_alias, updated_at)
            VALUES ('embedding', 'gemini-embedding-2', NOW()),
                   ('multimodal_embedding', 'gemini-embedding-2', NOW())
            ON CONFLICT (role) DO UPDATE
                SET model_alias = EXCLUDED.model_alias, updated_at = NOW()
            """
        )
    )
    await pg_session.commit()

    yield app

    # Cleanup: Remove the override after the test
    app.dependency_overrides.pop(get_db_session, None)
    app.dependency_overrides.pop(require_auth, None)
    app.dependency_overrides.pop(require_auth_or_bearer_token, None)


@pytest_asyncio.fixture()
async def client(app):
    """Mock the database using the pg_session."""
    from console_backend.db.connection import force_reset_db_state

    force_reset_db_state()
    async with LifespanManager(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(
            transport=transport,
            base_url="http://test",
        ) as client:
            # # Add default authentication headers for tests
            # client.headers.update(
            #     {
            #         "Authorization": "Bearer test-token",
            #     }
            # )
            yield client


@pytest_asyncio.fixture()
async def client_with_db(app_with_db):
    """Mock the database using the pg_session."""
    from console_backend.db.connection import force_reset_db_state

    force_reset_db_state()
    async with LifespanManager(app_with_db):
        transport = ASGITransport(app=app_with_db)
        async with AsyncClient(
            transport=transport,
            base_url="http://test",
        ) as client:
            # # Add default authentication headers for tests
            # client.headers.update(
            #     {
            #         "Authorization": "Bearer test-token",
            #     }
            # )
            yield client


@pytest_asyncio.fixture
async def pg_engine(postgres_with_migrations):
    """Create an async SQLAlchemy engine connected to the test PostgreSQL database."""
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(
        postgres_with_migrations["dsn"],
        echo=False,
    )

    yield engine

    await engine.dispose()


@pytest.fixture
def mock_request(client):
    """Create a mock FastAPI Request with app.state for router tests.

    This fixture is used by router tests that call endpoint functions directly,
    bypassing FastAPI's dependency injection. It provides a mock Request object
    with app.state containing initialized services.
    """

    request = MagicMock()

    # Mock app.state with services (for dependency injection)
    request.app = client._transport.app
    request.state = client._transport.app.state

    return request


# Helper functions
@pytest.fixture
def get_mock_request(client):
    """Factory to create mock request objects."""

    def _create(
        user: User | None = None,
    ):
        request = MagicMock()

        # Mock app.state with services (for dependency injection)
        request.app = client._transport.app
        request.state = client._transport.app.state
        request.state.user = user
        return request

    return _create


# --- Skill registry wiring shared by the ADR-0011 / ADR-0012 database tests ---


@pytest.fixture
def registry_service() -> SkillRegistryService:
    repo = SkillRegistryRepository()
    repo.set_audit_service(AuditService())
    service = SkillRegistryService()
    service.set_repository(repo)
    return service


@pytest.fixture
def wired(
    sub_agent_service: SubAgentService,
    registry_service: SkillRegistryService,
    user_service: UserService,
) -> tuple[SubAgentService, SkillRegistryService, SkillActivationService]:
    """The three services wired as service_instances.py wires them, hook included."""
    sub_agent_service.set_skill_registry_service(registry_service)
    activation = SkillActivationService()
    activation.set_sub_agent_service(sub_agent_service)
    activation.set_user_service(user_service)
    registry_service.set_content_changed_hook(activation.bump_following_referrers)
    registry_service.set_owner_edit_hook(sub_agent_service.bump_own_skill)
    return sub_agent_service, registry_service, activation
