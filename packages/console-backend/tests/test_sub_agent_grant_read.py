"""``GET /sub-agents/{id}`` honours a resource grant (ADR-0019).

Found by QA on dev: a service account with a ``viewer`` grant on an agent got 403 reading
it, because the read only looked at ownership, groups and embed activations. Grants are for
managing an agent, so they let the holder read it by id but stay out of the listing, which
is also what a user may call.
"""

import os

os.environ.setdefault("ECS_CONTAINER_METADATA_URI", "true")

import pytest
from sqlalchemy import text

from tests.test_skill_reference_modes import _agent


async def _grant(db, principal_id: str, agent_id: int, created_by: str, role: str = "viewer") -> None:
    await db.execute(
        text(
            "INSERT INTO resource_grants (principal_type, principal_id, role, resource_type, resource_id, created_by) "
            "VALUES ('user', :p, :r, 'sub_agent', :a, :c)"
        ),
        {"p": principal_id, "r": role, "a": str(agent_id), "c": created_by},
    )
    await db.commit()


@pytest.mark.asyncio
async def test_a_grant_lets_its_holder_read_the_agent_by_id_only(
    client_with_db, wired, pg_session, test_admin_user_db, test_user_model
):
    svc, _, _ = wired
    agent_id = await _agent(svc, pg_session, test_admin_user_db, "granted-read")
    await pg_session.commit()

    denied = await client_with_db.get(f"/api/v1/sub-agents/{agent_id}")
    assert denied.status_code == 403

    await _grant(pg_session, test_user_model.id, agent_id, test_admin_user_db.id)
    read = await client_with_db.get(f"/api/v1/sub-agents/{agent_id}")
    assert read.status_code == 200, read.text
    assert read.json()["id"] == agent_id

    listing = await client_with_db.get("/api/v1/sub-agents")
    assert listing.status_code == 200
    assert agent_id not in {a["id"] for a in listing.json()["items"]}


@pytest.mark.asyncio
async def test_a_grant_on_another_agent_does_not_open_this_one(
    client_with_db, wired, pg_session, test_admin_user_db, test_user_model
):
    svc, _, _ = wired
    granted = await _agent(svc, pg_session, test_admin_user_db, "granted-one")
    other = await _agent(svc, pg_session, test_admin_user_db, "not-granted")
    await pg_session.commit()
    await _grant(pg_session, test_user_model.id, granted, test_admin_user_db.id)

    assert (await client_with_db.get(f"/api/v1/sub-agents/{other}")).status_code == 403
