"""Shared fixtures: a signing key the identity provider is mocked with, and a real PostgreSQL
(a throwaway container, migrated with the package's own rambler migrations, as console-backend's
tests do)."""

from __future__ import annotations

import json
import os
import random
import time
from pathlib import Path
from typing import Any

import docker
import jwt
import pytest
import pytest_asyncio
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt import PyJWKSet
from jwt.algorithms import RSAAlgorithm
from sqlalchemy import text

from tool_gateway import identity
from tool_gateway.config import PostgresConfig
from tool_gateway.tool_calls import ToolCallLog, make_engine

ISSUER = "https://idp.example.test/realms/nannos"

_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_JWK = {**json.loads(RSAAlgorithm.to_jwk(_KEY.public_key())), "kid": "test-key", "use": "sig", "alg": "RS256"}


class _JwkClient:
    def __init__(self) -> None:
        self._set = PyJWKSet.from_dict({"keys": [_JWK]})

    def get_signing_key_from_jwt(self, token: str):
        return self._set[jwt.get_unverified_header(token)["kid"]]


class _Fetcher:
    async def get_jwk_client(self) -> _JwkClient:
        return _JwkClient()


def sign(claims: dict[str, Any]) -> str:
    """A token signed by the mocked identity provider."""
    now = int(time.time())
    full = {"iss": ISSUER, "iat": now, "exp": now + 300, **claims}
    return jwt.encode(
        {k: v for k, v in full.items() if v is not None}, _KEY, algorithm="RS256", headers={"kid": "test-key"}
    )


@pytest.fixture(autouse=True)
def mocked_idp():
    identity.validators.clear()
    identity.validators.fetchers[ISSUER] = _Fetcher()
    yield
    identity.validators.clear()


# ------------------------------------------------------------------------ PostgreSQL

_PG_IMAGE = os.getenv("TEST_PG_IMAGE", "docker.rcplus.io/postgres:16")
_RAMBLER_IMAGE = os.getenv("TEST_RAMBLER_IMAGE", "docker.rcplus.io/zhaowde/rambler:latest")
_PG_PASSWORD = "password"
_PG_DB = "nannos"
_SCHEMA = "tool_gateway"


@pytest.fixture(scope="session")
def postgres():
    """A PostgreSQL container with the tool-call log migrated into its own schema."""
    client = docker.from_env()
    tag = f"{os.getpid()}-{random.randint(1000, 9999)}"
    network = client.networks.create(f"tool-gateway-test-{tag}", driver="bridge")
    container = client.containers.run(
        _PG_IMAGE,
        detach=True,
        name=f"tool-gateway-test-pg-{tag}",
        network=network.name,
        environment={"POSTGRES_PASSWORD": _PG_PASSWORD, "POSTGRES_DB": _PG_DB},
        ports={"5432/tcp": None},
        tmpfs={"/var/lib/postgresql/data": ""},
        command=["postgres", "-c", "fsync=off", "-c", "synchronous_commit=off"],
    )
    try:
        host_port = None
        for _ in range(120):
            container.reload()
            mapping = container.ports.get("5432/tcp") or []
            if mapping:
                host_port = int(mapping[0]["HostPort"])
                break
            time.sleep(0.5)
        assert host_port is not None, "PostgreSQL never published its port"
        for _ in range(120):
            code, _ = container.exec_run(f"psql -U postgres -d {_PG_DB} -c 'SELECT 1'")
            if code == 0:
                break
            time.sleep(0.5)
        else:
            raise RuntimeError("PostgreSQL did not start")
        # What migrate.sh does before rambler: the schema must exist.
        code, out = container.exec_run(f"psql -U postgres -d {_PG_DB} -c 'CREATE SCHEMA IF NOT EXISTS {_SCHEMA}'")
        assert code == 0, out
        ddl = Path(__file__).resolve().parents[1] / "sqlmigrations" / "ddl"
        client.containers.run(
            _RAMBLER_IMAGE,
            remove=True,
            network=network.name,
            volumes={str(ddl): {"bind": "/scripts", "mode": "ro"}},
            environment={
                "RAMBLER_DRIVER": "postgresql",
                "RAMBLER_PROTOCOL": "tcp",
                "RAMBLER_HOST": container.name,
                "RAMBLER_PORT": "5432",
                "RAMBLER_USER": "postgres",
                "RAMBLER_PASSWORD": _PG_PASSWORD,
                "RAMBLER_DATABASE": _PG_DB,
                "RAMBLER_DIRECTORY": "/scripts",
                "RAMBLER_TABLE": "migrations",
                "RAMBLER_SCHEMA": _SCHEMA,
                "RAMBLER_SSLMODE": "disable",
            },
        )
        yield PostgresConfig(
            host="localhost", port=host_port, db=_PG_DB, user="postgres", password=_PG_PASSWORD, schema=_SCHEMA
        )
    finally:
        try:
            container.remove(force=True, v=True)
        finally:
            network.remove()


@pytest_asyncio.fixture
async def tool_call_log(postgres):
    """The real log on an empty table."""
    log = ToolCallLog(make_engine(postgres))
    async with log.engine.begin() as conn:
        await conn.execute(text(f"TRUNCATE {_SCHEMA}.tool_calls"))
    yield log
    await log.engine.dispose()
