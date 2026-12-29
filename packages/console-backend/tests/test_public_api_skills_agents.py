"""Skills and agents on the public API (ADR-0019 amendment, 2026-12-08): what `nannos agents apply`
and `nannos skills sync` call, as a principal that holds only resource grants.

An agent's skills are governed by the agent's grants: a ``viewer`` reads the agent, its versions,
its activations and its own skills (private ones included); a ``maintainer`` or ``owner`` also
saves its config (own skills included), references other agents' published skills, sets their
mode, and submits a draft for approval. No grant, no access: reads are 403 or 404 as before.

The grants are a user's here; a service account's grants reach its user row the same way
(test_service_accounts).
"""

import os

os.environ.setdefault("ECS_CONTAINER_METADATA_URI", "true")

import pytest

from console_backend.config import config
from console_backend.models.sub_agent import SkillDefinition, SubAgentUpdate
from tests.test_skill_reference_modes import _agent
from tests.test_sub_agent_grant_read import _grant

CLI_OPERATIONS = {
    "console_list_sub_agents",
    "get_sub_agent",
    "list_sub_agent_versions",
    "list_sub_agent_permissions",
    "console_update_sub_agent",
    "submit_sub_agent_version",
    "search_skills",
    "get_skill",
    "list_skill_activations",
    "create_skill_activation",
    "delete_skill_activation",
    "console_list_models",
}


def _own(name: str, body: str, *, registry_id: str | None = None, visibility: str | None = None) -> dict:
    skill = {"name": name, "description": f"{name} skill", "body": body, "scope": "sub-agent"}
    if registry_id:
        skill["registry_id"] = registry_id
    if visibility:
        skill["visibility"] = visibility
    skill["files"] = [{"path": "references/notes.md", "content": f"notes of {name}"}]
    return skill


@pytest.mark.asyncio
async def test_the_cli_operations_are_public(client, app):
    offered = set((await client.get("/api/v1/config")).json()["publicApi"]["operations"])
    assert CLI_OPERATIONS <= offered


@pytest.mark.asyncio
async def test_a_maintainer_applies_an_owner_and_a_following_referrer(
    client_with_db, wired, pg_session, test_admin_user_db, test_user_model
):
    """The `agents apply` flow, end to end: own skills in one config save, a reference in the
    other agent's save, its mode through an activation, a publisher edit bumping the follower."""
    svc, _, _ = wired
    owner = await _agent(svc, pg_session, test_admin_user_db, "apply-owner")
    referrer = await _agent(svc, pg_session, test_admin_user_db, "apply-referrer")
    await pg_session.commit()
    for agent_id in (owner, referrer):
        await _grant(pg_session, test_user_model.id, agent_id, test_admin_user_db.id, "maintainer")

    saved = await client_with_db.patch(
        f"/api/v1/sub-agents/{owner}",
        json={"skills": [_own("kb-apply", "v1", visibility="public")], "change_summary": "nannos agents apply"},
    )
    assert saved.status_code == 200, saved.text
    # The save answers with bare references; a read resolves them.
    skill = (await client_with_db.get(f"/api/v1/sub-agents/{owner}")).json()["config_version"]["skills"][0]
    assert skill["mode"] is None and skill["visibility"] == "public"  # its own: no mode
    registry_id, first_hash = skill["registry_id"], skill["content_hash"]

    detail = await client_with_db.get(f"/api/v1/skills/registry/detail/{registry_id}")
    assert detail.status_code == 200, detail.text
    assert detail.json()["sub_agent_id"] == owner
    assert {f["path"] for f in detail.json()["files"]} == {"SKILL.md", "references/notes.md"}

    ref = {"name": "kb-apply", "registry_id": registry_id, "content_hash": first_hash}
    assert (await client_with_db.patch(f"/api/v1/sub-agents/{referrer}", json={"skills": [ref]})).status_code == 200
    versions_before = (await client_with_db.get(f"/api/v1/sub-agents/{referrer}/versions")).json()

    follow = await client_with_db.post(
        "/api/v1/skills/activations",
        json={"registry_id": registry_id, "sub_agent_id": referrer, "scope": "sub-agent", "mode": "following"},
    )
    assert follow.status_code == 201, follow.text
    assert follow.json() | {"id": 0} == {
        "id": 0,
        "skill": "kb-apply",
        "scope": "sub-agent",
        "mode": "following",
        "switched": False,
        "inline": None,
        "pending_approval": False,
    }
    # The reference was already in the config at the publisher's hash: no new version.
    assert len((await client_with_db.get(f"/api/v1/sub-agents/{referrer}/versions")).json()) == len(versions_before)

    activations = (await client_with_db.get(f"/api/v1/skills/activations/{referrer}")).json()["items"]
    assert [(a["registry_id"], a["mode"]) for a in activations] == [(registry_id, "following")]

    # The publisher's next save moves the follower without a call to it.
    edited = await client_with_db.patch(
        f"/api/v1/sub-agents/{owner}", json={"skills": [_own("kb-apply", "v2", registry_id=registry_id)]}
    )
    assert edited.status_code == 200, edited.text
    new_hash = (await client_with_db.get(f"/api/v1/sub-agents/{owner}")).json()["config_version"]["skills"][0][
        "content_hash"
    ]
    assert new_hash != first_hash
    followed = (await client_with_db.get(f"/api/v1/sub-agents/{referrer}")).json()["config_version"]["skills"][0]
    assert (followed["content_hash"], followed["mode"]) == (new_hash, "following")

    # Dropping the reference: a config save without it, then the activation row goes.
    assert (await client_with_db.patch(f"/api/v1/sub-agents/{referrer}", json={"skills": []})).status_code == 200
    dropped = await client_with_db.delete(f"/api/v1/skills/activations/{activations[0]['id']}")
    assert dropped.status_code == 204, dropped.text
    assert (await client_with_db.get(f"/api/v1/skills/activations/{referrer}")).json()["items"] == []


@pytest.mark.asyncio
async def test_a_viewer_reads_but_never_writes(client_with_db, wired, pg_session, test_admin_user_db, test_user_model):
    svc, _, _ = wired
    agent_id = await _agent(svc, pg_session, test_admin_user_db, "viewed-agent")
    await pg_session.commit()
    saved = await svc.update_sub_agent(
        pg_session,
        agent_id,
        SubAgentUpdate(skills=[SkillDefinition(name="private-kb", description="d", body="an own skill")]),
        test_admin_user_db,
    )
    registry_id = saved.config_version.skills[0].registry_id
    await pg_session.commit()

    # No grant: the agent, its versions, its activations and its private skill stay closed.
    assert (await client_with_db.get(f"/api/v1/sub-agents/{agent_id}/versions")).status_code == 403
    assert (await client_with_db.get(f"/api/v1/skills/activations/{agent_id}")).status_code == 404
    assert (await client_with_db.get(f"/api/v1/skills/registry/detail/{registry_id}")).status_code == 404

    await _grant(pg_session, test_user_model.id, agent_id, test_admin_user_db.id, "viewer")
    versions = await client_with_db.get(f"/api/v1/sub-agents/{agent_id}/versions")
    assert versions.status_code == 200, versions.text
    assert [v["version"] for v in versions.json()] == [2, 1]
    assert (await client_with_db.get(f"/api/v1/skills/activations/{agent_id}")).status_code == 200
    detail = await client_with_db.get(f"/api/v1/skills/registry/detail/{registry_id}")
    assert detail.status_code == 200 and detail.json()["visibility"] == "private"

    refused = await client_with_db.patch(f"/api/v1/sub-agents/{agent_id}", json={"system_prompt": "changed"})
    assert refused.status_code == 403
    activation = await client_with_db.post(
        "/api/v1/skills/activations",
        json={"registry_id": registry_id, "sub_agent_id": agent_id, "scope": "sub-agent"},
    )
    assert activation.status_code == 403


@pytest.mark.asyncio
async def test_a_maintainer_submits_the_draft_an_apply_left(
    client_with_db, wired, pg_session, test_admin_user_db, test_user_model
):
    svc, _, _ = wired
    agent_id = await _agent(svc, pg_session, test_admin_user_db, "draft-agent")
    await pg_session.commit()
    await _grant(pg_session, test_user_model.id, agent_id, test_admin_user_db.id, "maintainer")

    too_long = "x" * (config.auto_approve.max_system_prompt_length + 1)
    saved = await client_with_db.patch(f"/api/v1/sub-agents/{agent_id}", json={"system_prompt": too_long})
    assert saved.status_code == 200, saved.text
    body = saved.json()
    assert body["current_version"] == 2 and body["default_version"] == 1
    assert body["approval_blockers"]

    submitted = await client_with_db.post(
        f"/api/v1/sub-agents/{agent_id}/versions/2/submit", json={"change_summary": "prompt from the repo"}
    )
    assert submitted.status_code == 200, submitted.text
    version = (await client_with_db.get(f"/api/v1/sub-agents/{agent_id}", params={"version": 2})).json()
    assert version["config_version"]["status"] == "pending_approval"


@pytest.mark.asyncio
async def test_search_lists_public_skills_for_a_bearer_caller(client_with_db):
    """`nannos skills ls`: '*' lists what the caller may see (public, and their own private)."""
    listed = await client_with_db.get("/api/v1/skills/registry/search", params={"q": "*"})
    assert listed.status_code == 200, listed.text
    assert {"data", "total", "has_more"} <= set(listed.json())


@pytest.mark.asyncio
async def test_a_binary_skill_file_keeps_its_encoding(
    client_with_db, wired, pg_session, test_admin_user_db, test_user_model
):
    """A binary file is base64 text marked `encoding: base64` (as the GitHub import makes it):
    the registry keeps the marker, serves it, and counts it in the content hash, so agents
    decode the file instead of writing its base64 text."""
    svc, _, _ = wired
    agent_id = await _agent(svc, pg_session, test_admin_user_db, "binary-owner")
    await pg_session.commit()
    await _grant(pg_session, test_user_model.id, agent_id, test_admin_user_db.id, "maintainer")
    png = "iVBORw0KGgo="  # a PNG signature, base64

    async def save(encoding: str | None) -> dict:
        skill = _own("kb-binary", "Use the logo.")
        skill["files"] = [{"path": "assets/logo.png", "content": png, "encoding": encoding}]
        saved = await client_with_db.patch(f"/api/v1/sub-agents/{agent_id}", json={"skills": [skill]})
        assert saved.status_code == 200, saved.text
        return (await client_with_db.get(f"/api/v1/sub-agents/{agent_id}")).json()["config_version"]["skills"][0]

    as_binary = await save("base64")
    assert as_binary["files"] == [{"path": "assets/logo.png", "content": png, "encoding": "base64"}]
    detail = (await client_with_db.get(f"/api/v1/skills/registry/detail/{as_binary['registry_id']}")).json()
    assert {f["path"]: f["encoding"] for f in detail["files"]} == {"SKILL.md": None, "assets/logo.png": "base64"}

    as_text = await save(None)  # the same characters as a text file: other content
    assert as_text["content_hash"] != as_binary["content_hash"]
    assert as_text["files"][0].get("encoding") is None

    refused = await client_with_db.patch(
        f"/api/v1/sub-agents/{agent_id}",
        json={"skills": [{**_own("kb-binary", "x"), "files": [{"path": "a.bin", "content": png, "encoding": "rot13"}]}]},
    )
    assert refused.status_code == 422


def test_the_agent_skill_tools_carry_a_binary_files_encoding():
    """The agent tools (console_create_skill / console_update_skill) take files as McpSkillFile:
    without the marker there, a whole-set update would store a PNG's base64 as a text file."""
    from console_backend.models.skills_registry import McpSkillUpdate
    from console_backend.services.sub_agent_service import _skill_file_from_row

    update = McpSkillUpdate.model_validate(
        {
            "scope": "personal",
            "skill_name": "kb",
            "files": [{"path": "a.png", "content": "iVBORw0KGgo=", "encoding": "base64"}],
        }
    )
    assert update.files[0].encoding == "base64"
    with pytest.raises(ValueError):
        McpSkillUpdate.model_validate(
            {"scope": "personal", "skill_name": "kb", "files": [{"path": "a.png", "content": "x", "encoding": "rot13"}]}
        )
    # a stored row reads back with its marker, and a row without content reads as empty
    assert _skill_file_from_row({"path": "a.png", "content": "iVBORw0KGgo=", "encoding": "base64"}).encoding == "base64"
    assert _skill_file_from_row({"path": "notes.md"}).content == ""
