"""Per-user entitlement version: the stamp the orchestrator keys its discovery cache on.

The contract is behavioural, not structural: the version must be stable while nothing
relevant changes, and must move for every kind of entitlement change the orchestrator
caches the result of — including the one that previously slipped through (activating a
sub-agent for the orchestrator).
"""

import pytest
from sqlalchemy import text

from console_backend.services.entitlement_version import (
    compute_user_stamps,
    touch_group_member_entitlements,
)


async def _entitlement_version(db, user_id: str) -> str | None:
    stamps = await compute_user_stamps(db, user_id)
    return stamps[0] if stamps else None


async def _settings_version(db, user_id: str) -> str | None:
    stamps = await compute_user_stamps(db, user_id)
    return stamps[1] if stamps else None


async def _create_group(pg_session, name: str) -> int:
    row = await pg_session.execute(
        text("INSERT INTO user_groups (name) VALUES (:name) RETURNING id"),
        {"name": name},
    )
    return row.scalar_one()


async def _create_sub_agent(pg_session, owner_id: str, name: str) -> int:
    row = await pg_session.execute(
        text(
            "INSERT INTO sub_agents (name, owner_user_id, type, default_version) "
            "VALUES (:name, :owner, 'local', 1) RETURNING id"
        ),
        {"name": name, "owner": owner_id},
    )
    return row.scalar_one()


@pytest.mark.asyncio
class TestComputeEntitlementVersion:
    async def test_stable_when_nothing_changes(self, pg_session, test_user_db):
        v1 = await _entitlement_version(pg_session, test_user_db.id)
        v2 = await _entitlement_version(pg_session, test_user_db.id)
        assert v1 is not None
        assert v1 == v2

    async def test_none_for_unknown_user(self, pg_session):
        assert await compute_user_stamps(pg_session, "no-such-user") is None

    async def test_moves_on_sub_agent_activation_and_deactivation(self, pg_session, test_user_db):
        sub_agent_id = await _create_sub_agent(pg_session, test_user_db.id, "demo-agent")
        before = await _entitlement_version(pg_session, test_user_db.id)

        await pg_session.execute(
            text("INSERT INTO user_sub_agent_activations (user_id, sub_agent_id) VALUES (:u, :s)"),
            {"u": test_user_db.id, "s": sub_agent_id},
        )
        activated = await _entitlement_version(pg_session, test_user_db.id)
        assert activated != before

        await pg_session.execute(
            text("DELETE FROM user_sub_agent_activations WHERE user_id = :u AND sub_agent_id = :s"),
            {"u": test_user_db.id, "s": sub_agent_id},
        )
        deactivated = await _entitlement_version(pg_session, test_user_db.id)
        assert deactivated != activated

    async def test_moves_when_activated_agent_gets_new_default_version(self, pg_session, test_user_db):
        sub_agent_id = await _create_sub_agent(pg_session, test_user_db.id, "versioned-agent")
        await pg_session.execute(
            text("INSERT INTO user_sub_agent_activations (user_id, sub_agent_id) VALUES (:u, :s)"),
            {"u": test_user_db.id, "s": sub_agent_id},
        )
        before = await _entitlement_version(pg_session, test_user_db.id)
        await pg_session.execute(
            text("UPDATE sub_agents SET default_version = 2 WHERE id = :s"),
            {"s": sub_agent_id},
        )
        assert await _entitlement_version(pg_session, test_user_db.id) != before

    async def test_moves_when_live_version_content_changes(self, pg_session, test_user_db):
        # The orchestrator runs the default version's content (tools, prompt); an in-place
        # change to it is a content-hash change, which must move the stamp.
        sub_agent_id = await _create_sub_agent(pg_session, test_user_db.id, "edited-agent")
        await pg_session.execute(
            text(
                "INSERT INTO sub_agent_config_versions (sub_agent_id, version, version_hash, description, status, system_prompt) "
                "VALUES (:s, 1, 'aaaaaaaaaaaa', 'd', 'approved', 'You are a demo agent.')"
            ),
            {"s": sub_agent_id},
        )
        await pg_session.execute(
            text("INSERT INTO user_sub_agent_activations (user_id, sub_agent_id) VALUES (:u, :s)"),
            {"u": test_user_db.id, "s": sub_agent_id},
        )
        before = await _entitlement_version(pg_session, test_user_db.id)
        await pg_session.execute(
            text("UPDATE sub_agent_config_versions SET version_hash = 'bbbbbbbbbbbb' WHERE sub_agent_id = :s"),
            {"s": sub_agent_id},
        )
        assert await _entitlement_version(pg_session, test_user_db.id) != before

    async def test_moves_when_system_public_agent_gets_new_version(self, pg_session, test_user_db):
        # Every user gets system-owned public agents without an activation row; a new
        # approved version of one must still move the stamp.
        await pg_session.execute(
            text(
                "INSERT INTO users (id, sub, email, first_name, last_name) VALUES ('system', 'system', 's@x', 's', 's') ON CONFLICT (id) DO NOTHING"
            )
        )
        row = await pg_session.execute(
            text(
                "INSERT INTO sub_agents (name, owner_user_id, type, default_version, is_public) "
                "VALUES ('sys-public', 'system', 'local', 1, TRUE) RETURNING id"
            )
        )
        sub_agent_id = row.scalar_one()
        before = await _entitlement_version(pg_session, test_user_db.id)
        await pg_session.execute(
            text("UPDATE sub_agents SET default_version = 2 WHERE id = :s"),
            {"s": sub_agent_id},
        )
        assert await _entitlement_version(pg_session, test_user_db.id) != before

    async def test_moves_on_group_share_and_unshare_of_agent_and_catalog(self, pg_session, test_user_db):
        group_id = await _create_group(pg_session, "share-group")
        await pg_session.execute(
            text("INSERT INTO user_group_members (user_id, user_group_id) VALUES (:u, :g)"),
            {"u": test_user_db.id, "g": group_id},
        )
        sub_agent_id = await _create_sub_agent(pg_session, test_user_db.id, "shared-agent")
        before = await _entitlement_version(pg_session, test_user_db.id)

        await pg_session.execute(
            text("INSERT INTO sub_agent_permissions (sub_agent_id, user_group_id) VALUES (:s, :g)"),
            {"s": sub_agent_id, "g": group_id},
        )
        shared = await _entitlement_version(pg_session, test_user_db.id)
        assert shared != before
        await pg_session.execute(
            text("DELETE FROM sub_agent_permissions WHERE sub_agent_id = :s AND user_group_id = :g"),
            {"s": sub_agent_id, "g": group_id},
        )
        unshared = await _entitlement_version(pg_session, test_user_db.id)
        assert unshared != shared

        row = await pg_session.execute(
            text(
                "INSERT INTO catalogs (name, owner_user_id, source_type) "
                "VALUES ('cat', :u, (SELECT enum_range(NULL::catalog_source_type))[1]) RETURNING id"
            ),
            {"u": test_user_db.id},
        )
        catalog_id = row.scalar_one()
        owned = await _entitlement_version(pg_session, test_user_db.id)
        assert owned != unshared
        await pg_session.execute(
            text("INSERT INTO catalog_permissions (catalog_id, user_group_id) VALUES (:c, :g)"),
            {"c": catalog_id, "g": group_id},
        )
        assert await _entitlement_version(pg_session, test_user_db.id) != owned

    async def test_stable_across_non_entitlement_writes(self, pg_session, test_user_db):
        # A login re-upsert or a timezone change must not move the entitlement version
        # (capability discovery); the settings version covers preferences.
        before = await _entitlement_version(pg_session, test_user_db.id)
        await pg_session.execute(
            text("UPDATE users SET updated_at = NOW() + interval '1 hour', first_name = 'Renamed' WHERE id = :u"),
            {"u": test_user_db.id},
        )
        await pg_session.execute(
            text("INSERT INTO user_settings (user_id, timezone) VALUES (:u, 'Europe/Rome')"),
            {"u": test_user_db.id},
        )
        assert await _entitlement_version(pg_session, test_user_db.id) == before

    async def test_moves_on_group_membership_and_group_default_agent(self, pg_session, test_user_db):
        group_id = await _create_group(pg_session, "ev-group")
        before = await _entitlement_version(pg_session, test_user_db.id)

        await pg_session.execute(
            text("INSERT INTO user_group_members (user_id, user_group_id) VALUES (:u, :g)"),
            {"u": test_user_db.id, "g": group_id},
        )
        joined = await _entitlement_version(pg_session, test_user_db.id)
        assert joined != before

        sub_agent_id = await _create_sub_agent(pg_session, test_user_db.id, "group-default")
        await pg_session.execute(
            text(
                "INSERT INTO user_group_default_agents (user_group_id, sub_agent_id, created_by_user_id) "
                "VALUES (:g, :s, :u)"
            ),
            {"g": group_id, "s": sub_agent_id, "u": test_user_db.id},
        )
        assert await _entitlement_version(pg_session, test_user_db.id) != joined

    async def test_moves_on_role_and_settings_change(self, pg_session, test_user_db):
        before = await _entitlement_version(pg_session, test_user_db.id)
        await pg_session.execute(
            text("UPDATE users SET role = 'approver' WHERE id = :u"),
            {"u": test_user_db.id},
        )
        role_changed = await _entitlement_version(pg_session, test_user_db.id)
        assert role_changed != before

        await pg_session.execute(
            text("INSERT INTO user_settings (user_id, mcp_tools) VALUES (:u, '[\"a_tool\"]'::jsonb)"),
            {"u": test_user_db.id},
        )
        assert await _entitlement_version(pg_session, test_user_db.id) != role_changed

    async def test_moves_when_a_connection_is_made_or_lapses_but_not_on_refresh(self, pg_session, test_user_db):
        """A connect stand-in must turn into the server's real tools on the next turn."""
        server_id = (
            await pg_session.execute(
                text(
                    "INSERT INTO connection_servers (server, display_name, auth_mode, resource_url, created_by) "
                    "VALUES ('demo', 'Demo', 'mcp_oauth', 'http://demo/mcp', :u) RETURNING id"
                ),
                {"u": test_user_db.id},
            )
        ).scalar_one()
        before = await _entitlement_version(pg_session, test_user_db.id)
        await pg_session.execute(
            text(
                "INSERT INTO user_connections (user_id, server_id, state, holder, oauth_client_id, connected_at) "
                "VALUES (:u, :s, 'connected', 'nannos', 'c', NOW())"
            ),
            {"u": test_user_db.id, "s": server_id},
        )
        connected = await _entitlement_version(pg_session, test_user_db.id)
        assert connected != before
        await pg_session.execute(text("UPDATE user_connections SET refreshed_at = NOW()"))
        assert await _entitlement_version(pg_session, test_user_db.id) == connected, "a refresh is no change"
        await pg_session.execute(text("UPDATE user_connections SET state = 'expired', expired_at = NOW()"))
        assert await _entitlement_version(pg_session, test_user_db.id) != connected

    async def test_touch_group_members_moves_only_members(self, pg_session, test_user_db, test_admin_user_db):
        group_id = await _create_group(pg_session, "touch-group")
        await pg_session.execute(
            text("INSERT INTO user_group_members (user_id, user_group_id) VALUES (:u, :g)"),
            {"u": test_user_db.id, "g": group_id},
        )
        member_before = await _entitlement_version(pg_session, test_user_db.id)
        outsider_before = await _entitlement_version(pg_session, test_admin_user_db.id)

        touched = await touch_group_member_entitlements(pg_session, group_id)

        assert touched == 1
        assert await _entitlement_version(pg_session, test_user_db.id) != member_before
        assert await _entitlement_version(pg_session, test_admin_user_db.id) == outsider_before


@pytest.mark.asyncio
class TestComputeSettingsVersion:
    """The cached user record's preferences: moves on any settings write, stable otherwise."""

    async def test_stable_when_nothing_changes(self, pg_session, test_user_db):
        assert await _settings_version(pg_session, test_user_db.id) == await _settings_version(
            pg_session, test_user_db.id
        )

    async def test_moves_on_first_save_and_on_preference_change(self, pg_session, test_user_db):
        never_saved = await _settings_version(pg_session, test_user_db.id)
        await pg_session.execute(
            text("INSERT INTO user_settings (user_id, preferred_model) VALUES (:u, 'model-a')"),
            {"u": test_user_db.id},
        )
        saved = await _settings_version(pg_session, test_user_db.id)
        assert saved != never_saved

        for column, value in (
            ("preferred_model", "'model-b'"),
            ("enable_thinking", "TRUE"),
            ("thinking_level", "'high'"),
            ("custom_prompt", "'be brief'"),
            ("language", "'de'"),
        ):
            await pg_session.execute(
                text(f"UPDATE user_settings SET {column} = {value} WHERE user_id = :u"),
                {"u": test_user_db.id},
            )
            changed = await _settings_version(pg_session, test_user_db.id)
            assert changed != saved, column
            saved = changed

    async def test_preference_change_leaves_entitlement_version_alone(self, pg_session, test_user_db):
        # The whole point of a separate stamp: a model switch must not evict discovery.
        await pg_session.execute(
            text("INSERT INTO user_settings (user_id) VALUES (:u)"),
            {"u": test_user_db.id},
        )
        before = await _entitlement_version(pg_session, test_user_db.id)
        await pg_session.execute(
            text("UPDATE user_settings SET preferred_model = 'model-b', enable_thinking = FALSE WHERE user_id = :u"),
            {"u": test_user_db.id},
        )
        assert await _entitlement_version(pg_session, test_user_db.id) == before

    async def test_scoped_to_the_user(self, pg_session, test_user_db, test_admin_user_db):
        outsider_before = await _settings_version(pg_session, test_admin_user_db.id)
        await pg_session.execute(
            text("INSERT INTO user_settings (user_id, preferred_model) VALUES (:u, 'model-a')"),
            {"u": test_user_db.id},
        )
        assert await _settings_version(pg_session, test_admin_user_db.id) == outsider_before


@pytest.mark.asyncio
class TestEntitlementVersionEndpoint:
    async def test_returns_opaque_version(self, client_with_db, pg_session, test_user_model):
        response = await client_with_db.get("/api/v1/auth/me/entitlement-version")
        assert response.status_code == 200
        version = response.json()["version"]
        assert isinstance(version, str) and version
        assert version == await _entitlement_version(pg_session, test_user_model.id)
        assert response.json()["settings_version"] == await _settings_version(pg_session, test_user_model.id)
