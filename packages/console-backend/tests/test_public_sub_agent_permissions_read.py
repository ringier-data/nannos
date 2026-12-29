"""The sub-agent group-permissions read is a public operation (ADR-0019 amendment, 2026-12-30).

The CLI gives an agent's own tool set the groups that have access to the agent, so it reads
``GET /sub-agents/{id}/permissions`` with a person's CLI token. Who may read is unchanged: the
owner, an administrator in admin mode (a browser session only), or anyone who may write the
agent, a ``maintainer`` or ``owner`` grant included; a ``viewer`` grant is refused. Changing
them (``PUT``) stays session or service account only.

These requests carry a real (unsigned) CLI person's Bearer token through the app's middlewares
and the real ``require_auth_or_bearer_token``; only the token's signature check is replaced.
"""

import os

os.environ.setdefault("ECS_CONTAINER_METADATA_URI", "true")

from unittest.mock import AsyncMock

import jwt
import pytest
import pytest_asyncio
from fastapi import Request
from sqlalchemy import text

import console_backend.dependencies as deps
import console_backend.middleware.bearer_principal_middleware as bearer_middleware
from console_backend.config import config
from console_backend.dependencies import (
    require_auth_or_bearer_token,
    require_session_or_service_account,
)
from console_backend.public_api import PUBLIC_TAG
from tests.test_skill_reference_modes import _agent
from tests.test_sub_agent_grant_read import _grant


def _cli_claims(sub: str) -> dict:
    return {
        "sub": sub,
        "azp": "nannos-cli",
        "sid": "s-1",
        "typ": "Bearer",
        "scope": "openid profile email",
        "preferred_username": "person",
        "aud": ["agent-console"],
    }


@pytest_asyncio.fixture
async def cli(client_with_db, app_with_db, monkeypatch, test_user_model):
    """The test client calling as ``test_user_model`` from the CLI: no session, the person's
    CLI token (``azp`` the CLI client, ``aud`` the console)."""
    monkeypatch.setattr(config.oidc, "client_id", "agent-console")
    monkeypatch.setattr(config.oidc, "cli_client_id", "nannos-cli")
    monkeypatch.setattr(config.oidc, "bearer_audience_mode", "enforce")
    claims = _cli_claims(test_user_model.sub)
    monkeypatch.setattr(deps, "validate_console_bearer", AsyncMock(return_value=claims))
    audited = AsyncMock()
    monkeypatch.setattr(bearer_middleware, "_audit_cli_call", audited)
    # The real dependency, not the session the shared fixture simulates.
    app_with_db.dependency_overrides.pop(require_auth_or_bearer_token, None)
    client_with_db.headers["Authorization"] = f"Bearer {jwt.encode(claims, 'x' * 32, algorithm='HS256')}"
    client_with_db.audited = audited
    yield client_with_db
    client_with_db.headers.pop("Authorization", None)


async def _shared_with(db, agent_id: int, *groups: tuple[str, list[str]]) -> None:
    for name, permissions in groups:
        gid = (
            await db.execute(text("INSERT INTO user_groups (name) VALUES (:n) RETURNING id"), {"n": name})
        ).scalar_one()
        await db.execute(
            text("INSERT INTO sub_agent_permissions (user_group_id, sub_agent_id, permissions) VALUES (:g, :a, :p)"),
            {"g": gid, "a": agent_id, "p": permissions},
        )
    await db.commit()


@pytest.mark.asyncio
async def test_the_owner_reads_the_groups_with_a_cli_token(cli, wired, pg_session, test_user_model):
    svc, _, _ = wired
    agent_id = await _agent(svc, pg_session, test_user_model, "cli-owned")
    await _shared_with(pg_session, agent_id, ("readers", ["read"]), ("editors", ["read", "write"]))

    listed = await cli.get(f"/api/v1/sub-agents/{agent_id}/permissions")
    assert listed.status_code == 200, listed.text
    assert listed.headers["X-Total-Count"] == "2"
    assert [(p["user_group_name"], p["permissions"]) for p in listed.json()] == [
        ("editors", ["read", "write"]),
        ("readers", ["read"]),
    ]

    paged = await cli.get(f"/api/v1/sub-agents/{agent_id}/permissions", params={"limit": 1, "page": 2})
    assert paged.headers["X-Total-Count"] == "2"
    assert [p["user_group_name"] for p in paged.json()] == ["readers"]


@pytest.mark.asyncio
async def test_a_maintainer_grant_reads_and_a_viewer_grant_does_not(
    cli, wired, pg_session, test_admin_user_db, test_user_model
):
    svc, _, _ = wired
    agent_id = await _agent(svc, pg_session, test_admin_user_db, "cli-granted")
    await _shared_with(pg_session, agent_id, ("team", ["read"]))
    path = f"/api/v1/sub-agents/{agent_id}/permissions"

    nothing = await cli.get(path)
    assert nothing.status_code == 403

    await _grant(pg_session, test_user_model.id, agent_id, test_admin_user_db.id, "viewer")
    assert (await cli.get(path)).status_code == 403  # reading who has access is gated like a write

    await pg_session.execute(
        text("UPDATE resource_grants SET role = 'maintainer' WHERE resource_id = :id"),
        {"id": str(agent_id)},
    )
    await pg_session.commit()
    cli.audited.reset_mock()
    read = await cli.get(path)
    assert read.status_code == 200, read.text
    assert [p["user_group_name"] for p in read.json()] == ["team"]
    cli.audited.assert_awaited_once()  # a call a grant admitted from the CLI is audited


@pytest.mark.asyncio
async def test_a_missing_agent_is_404_with_a_cli_token(cli):
    assert (await cli.get("/api/v1/sub-agents/987654/permissions")).status_code == 404


@pytest.mark.asyncio
async def test_changing_them_stays_session_or_service_account_only(
    cli, app_with_db, wired, pg_session, test_user_model
):
    """Only the owner decides who may use an agent, and no other client's token reaches the
    write: the agent's own owner calling from the CLI is refused before any check."""
    svc, _, _ = wired
    agent_id = await _agent(svc, pg_session, test_user_model, "cli-not-writable")
    path = f"/api/v1/sub-agents/{agent_id}/permissions"

    refused = await cli.put(path, json={"group_permissions": []})
    assert refused.status_code == 401

    # The same owner from a browser session still changes them.
    def session(request: Request):
        request.state.user = test_user_model
        return require_session_or_service_account(request)

    app_with_db.dependency_overrides[require_session_or_service_account] = session
    try:
        del cli.headers["Authorization"]
        changed = await cli.put(path, json={"group_permissions": []})
        assert changed.status_code == 204, changed.text
    finally:
        app_with_db.dependency_overrides.pop(require_session_or_service_account, None)


def test_the_read_is_public_and_bearer_capable_and_the_write_is_not(app):
    """Pinned on the routes themselves: the read's dependency admits a Bearer person, the
    write's does not."""
    routes = {
        method: route
        for route in app.routes
        if getattr(route, "path", "") == "/api/v1/sub-agents/{sub_agent_id}/permissions"
        for method in route.methods
    }
    read, write = routes["GET"], routes["PUT"]

    def calls(dependant) -> set:
        found = set()
        for dep in dependant.dependencies:
            found.add(dep.call)
            found |= calls(dep)
        return found

    assert read.operation_id == "list_sub_agent_permissions" and PUBLIC_TAG in read.tags
    assert require_auth_or_bearer_token in calls(read.dependant)
    assert require_session_or_service_account not in calls(read.dependant)
    assert require_session_or_service_account in calls(write.dependant)
    assert require_auth_or_bearer_token not in calls(write.dependant)
    assert PUBLIC_TAG not in (write.tags or [])
