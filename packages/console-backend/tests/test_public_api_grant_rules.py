"""Review round 1 of the agents-and-skills public API (ADR-0019 amendment): the rules a grant on
an agent follows beyond read/write/manage.

- A grant admits its own principal only (a session, a service account, a CLI person), never
  another client holding the user's token; a CLI call it admits is audited.
- It ends with the agent: deleting an agent deletes its grants, and a deleted agent is not found
  through one.
- Making an agent public or private is the owner's call.
- An agent's own skill follows its agent alone, not the ``owner_id`` of whoever saved it.
- A personal or group activation needs read access on the agent, and a group one membership.
"""

import os

os.environ.setdefault("ECS_CONTAINER_METADATA_URI", "true")

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text

import console_backend.dependencies as deps
from console_backend.models.sub_agent import SkillDefinition, SubAgentUpdate
from console_backend.request_context import current_request
from tests.test_skill_reference_modes import _agent
from tests.test_sub_agent_grant_read import _grant


@pytest.mark.asyncio
async def test_a_grant_admits_its_own_principal_only_and_audits_a_cli_person(
    monkeypatch, wired, pg_session, test_admin_user_db, test_user_model
):
    svc, _, _ = wired
    agent_id = await _agent(svc, pg_session, test_admin_user_db, "principal-agent")
    await _grant(pg_session, test_user_model.id, agent_id, test_admin_user_db.id, "maintainer")
    agent = await svc.get_sub_agent_by_id(pg_session, agent_id)

    request = SimpleNamespace(state=SimpleNamespace(cli_user=None, admin_channel=None))
    token = current_request.set(request)  # type: ignore[arg-type]
    try:
        # Another client's token for the same person (the broker's, a platform service's).
        monkeypatch.setattr(deps, "_grant_principal", AsyncMock(return_value=None))
        assert await svc.check_user_permission(pg_session, agent_id, test_user_model.id, "write") is False
        assert await svc.can_read(pg_session, agent, test_user_model.id) is False

        # The person's own CLI token: admitted, and marked for the CLI audit.
        request.state.cli_user = test_user_model
        monkeypatch.setattr(deps, "_grant_principal", AsyncMock(return_value=test_user_model))
        assert await svc.check_user_permission(pg_session, agent_id, test_user_model.id, "write") is True
        assert request.state.admin_channel == "cli"
    finally:
        current_request.reset(token)


@pytest.mark.asyncio
async def test_deleting_an_agent_ends_its_grants(
    client_with_db, wired, pg_session, test_admin_user_db, test_user_model
):
    svc, _, _ = wired
    agent_id = await _agent(svc, pg_session, test_admin_user_db, "deleted-agent")
    await _grant(pg_session, test_user_model.id, agent_id, test_admin_user_db.id, "viewer")
    assert (await client_with_db.get(f"/api/v1/sub-agents/{agent_id}/versions")).status_code == 200

    assert await svc.delete_sub_agent(pg_session, agent_id, actor=test_admin_user_db)
    left = await pg_session.execute(
        text("SELECT COUNT(*) FROM resource_grants WHERE resource_type = 'sub_agent' AND resource_id = :id"),
        {"id": str(agent_id)},
    )
    assert left.scalar_one() == 0
    assert (await client_with_db.get(f"/api/v1/sub-agents/{agent_id}/versions")).status_code == 404


@pytest.mark.asyncio
async def test_only_an_owner_makes_an_agent_public(
    client_with_db, wired, pg_session, test_admin_user_db, test_user_model
):
    svc, _, _ = wired
    agent_id = await _agent(svc, pg_session, test_admin_user_db, "visibility-agent")
    await _grant(pg_session, test_user_model.id, agent_id, test_admin_user_db.id, "maintainer")
    refused = await client_with_db.patch(f"/api/v1/sub-agents/{agent_id}", json={"is_public": True})
    assert refused.status_code == 403 and "owner" in refused.text

    await pg_session.execute(
        text("UPDATE resource_grants SET role = 'owner' WHERE resource_id = :id"), {"id": str(agent_id)}
    )
    await pg_session.commit()
    allowed = await client_with_db.patch(f"/api/v1/sub-agents/{agent_id}", json={"is_public": True})
    assert allowed.status_code == 200, allowed.text


@pytest.mark.asyncio
async def test_an_own_skill_follows_its_agent_not_who_saved_it(
    client_with_db, wired, pg_session, test_admin_user_db, test_user_model
):
    """A maintainer saved the agent's own skill (so owns its row); once the grant is gone the
    row's owner_id gives them nothing."""
    svc, _, _ = wired
    agent_id = await _agent(svc, pg_session, test_admin_user_db, "own-skill-agent")
    saved = await svc.update_sub_agent(
        pg_session,
        agent_id,
        SubAgentUpdate(skills=[SkillDefinition(name="kb", description="d", body="own")]),
        test_admin_user_db,
    )
    registry_id = saved.config_version.skills[0].registry_id
    await pg_session.execute(
        text("UPDATE skill_registry SET owner_id = :u WHERE id = :id"),
        {"u": test_user_model.id, "id": registry_id},
    )
    await pg_session.commit()
    assert (await client_with_db.get(f"/api/v1/skills/registry/detail/{registry_id}")).status_code == 404


@pytest.mark.asyncio
async def test_a_group_activation_needs_the_group_and_a_personal_one_the_agent(
    client_with_db, wired, pg_session, test_admin_user_db, test_user_model
):
    svc, _, _ = wired
    agent_id = await _agent(svc, pg_session, test_admin_user_db, "activation-agent")
    saved = await svc.update_sub_agent(
        pg_session,
        agent_id,
        SubAgentUpdate(skills=[SkillDefinition(name="pub", description="d", body="b", visibility="public")]),
        test_admin_user_db,
    )
    registry_id = saved.config_version.skills[0].registry_id
    gid = (
        await pg_session.execute(text("INSERT INTO user_groups (name) VALUES ('not-mine') RETURNING id"))
    ).scalar_one()
    await pg_session.commit()

    # The agent is not readable to the user: neither a personal nor a group activation.
    personal = await client_with_db.post(
        "/api/v1/skills/activations",
        json={"registry_id": registry_id, "sub_agent_id": agent_id, "scope": "personal"},
    )
    assert personal.status_code == 404
    # Readable now (a viewer grant), but the group is not the user's.
    await _grant(pg_session, test_user_model.id, agent_id, test_admin_user_db.id, "viewer")
    group = await client_with_db.post(
        "/api/v1/skills/activations",
        json={"registry_id": registry_id, "sub_agent_id": agent_id, "scope": "group", "group_id": gid},
    )
    assert group.status_code == 404


@pytest.mark.asyncio
async def test_another_agents_private_skill_cannot_be_referenced(
    client_with_db, wired, pg_session, test_admin_user_db, test_user_model
):
    """Reading another agent's own skill (a viewer grant) is not using it: a reference needs it
    published (ADR-0006/0011), whatever access the caller has to read it."""
    svc, _, _ = wired
    owner_agent = await _agent(svc, pg_session, test_admin_user_db, "private-owner")
    saved = await svc.update_sub_agent(
        pg_session,
        owner_agent,
        SubAgentUpdate(skills=[SkillDefinition(name="secret", description="d", body="b")]),
        test_admin_user_db,
    )
    registry_id = saved.config_version.skills[0].registry_id
    mine = await _agent(svc, pg_session, test_user_model, "my-agent")
    await _grant(pg_session, test_user_model.id, owner_agent, test_admin_user_db.id, "viewer")
    reference = await client_with_db.post(
        "/api/v1/skills/activations",
        json={"registry_id": registry_id, "sub_agent_id": mine, "scope": "sub-agent"},
    )
    assert reference.status_code == 404
