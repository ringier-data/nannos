"""A write that changes nothing is not written and not audited.

The embedded panel activates its agent on every open and the chat clients re-register their
delivery channels on every boot, with values the rows already hold. Each used to land as an
"Activate"/"Update" entry in the audit log that changed nothing.
"""

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from console_backend.models.delivery_channel import DeliveryChannelCreate
from console_backend.models.sub_agent import ActivationSource
from console_backend.models.user import User
from console_backend.repositories.delivery_channel_repository import DeliveryChannelRepository
from console_backend.repositories.sub_agent_repository import SubAgentRepository
from console_backend.services.audit_service import AuditService


async def _audit_count(db: AsyncSession, entity_type: str, entity_id: str, action: str) -> int:
    result = await db.execute(
        text("SELECT count(*) FROM audit_logs WHERE entity_type = :t AND entity_id = :i AND action = :a"),
        {"t": entity_type, "i": entity_id, "a": action},
    )
    return int(result.scalar_one())


@pytest_asyncio.fixture
async def agent(pg_session: AsyncSession) -> int:
    await pg_session.execute(
        text("""
            INSERT INTO users (id, sub, email, first_name, last_name, role) VALUES
                ('noop-owner', 'noop-owner', 'noop-owner@test.com', 'O', 'Wner', 'member'),
                ('noop-user', 'noop-user', 'noop-user@test.com', 'U', 'Ser', 'member')
        """)
    )
    await pg_session.execute(
        text("""
            INSERT INTO sub_agents (id, name, type, owner_user_id, current_version, default_version)
            VALUES (991, 'Noop Agent', 'remote', 'noop-owner', 1, 1)
        """)
    )
    await pg_session.execute(
        text("""
            INSERT INTO sub_agent_config_versions
                (sub_agent_id, version, version_hash, status, description, change_summary, system_prompt)
            VALUES (991, 1, 'h991', 'approved', 'd', 'c', 'p')
        """)
    )
    await pg_session.execute(text("INSERT INTO user_groups (id, name) VALUES (91, 'G91'), (92, 'G92')"))
    await pg_session.commit()
    return 991


def _activations_repo() -> SubAgentRepository:
    repo = SubAgentRepository()
    repo.set_audit_service(AuditService())
    return repo


@pytest.mark.asyncio
async def test_a_repeated_activation_is_not_audited(pg_session: AsyncSession, test_user: User, agent: int):
    repo = _activations_repo()
    for _ in range(3):  # the panel opens three times
        await repo.bulk_activate_sub_agent(
            db=pg_session,
            actor=test_user,
            user_ids=["noop-user"],
            sub_agent_id=agent,
            activated_by=ActivationSource.EMBED,
        )
        await pg_session.commit()
    assert await _audit_count(pg_session, "sub_agent", str(agent), "activate") == 1

    # A different source is a change: audited.
    await repo.bulk_activate_sub_agent(
        db=pg_session,
        actor=test_user,
        user_ids=["noop-user"],
        sub_agent_id=agent,
        activated_by=ActivationSource.USER,
    )
    await pg_session.commit()
    assert await _audit_count(pg_session, "sub_agent", str(agent), "activate") == 2


@pytest.mark.asyncio
async def test_a_second_group_on_an_activation_is_audited_a_repeat_is_not(
    pg_session: AsyncSession, test_user: User, agent: int
):
    repo = _activations_repo()

    async def by_group(group_id: int) -> list[str]:
        ids = await repo.bulk_activate_sub_agent(
            db=pg_session,
            actor=test_user,
            user_ids=["noop-user"],
            sub_agent_id=agent,
            activated_by=ActivationSource.GROUP,
            group_id=group_id,
        )
        await pg_session.commit()
        return ids

    assert await by_group(91) == ["noop-user"]
    assert await by_group(91) == []  # repeat: nothing written
    assert await _audit_count(pg_session, "sub_agent", str(agent), "activate") == 1

    assert await by_group(92) == []  # not newly activated, but the group is recorded: audited
    assert await _audit_count(pg_session, "sub_agent", str(agent), "activate") == 2
    groups = (
        await pg_session.execute(
            text("SELECT activated_by_groups FROM user_sub_agent_activations WHERE sub_agent_id = :a"),
            {"a": agent},
        )
    ).scalar_one()
    assert sorted(groups) == [91, 92]


def _channel(name: str) -> DeliveryChannelCreate:
    return DeliveryChannelCreate(
        name=name,
        description="Slack workspace T0 via Nannos",
        webhook_url="https://example.test/api/v1/a2a/callback",
        secret="s" * 32,
        installation_id="inst-noop",
        message_formatting="slack",
    )


@pytest.mark.asyncio
async def test_reregistering_an_unchanged_channel_writes_nothing(pg_session: AsyncSession, test_user_db: User):
    repo = DeliveryChannelRepository()
    repo.set_audit_service(AuditService())
    created, _ = await repo.upsert_channel_by_installation(
        db=pg_session, actor=test_user_db, client_id="slack-client", data=_channel("Slack Nannos")
    )
    await pg_session.commit()
    before = created.updated_at

    again, was_created = await repo.upsert_channel_by_installation(
        db=pg_session, actor=test_user_db, client_id="slack-client", data=_channel("Slack Nannos")
    )
    await pg_session.commit()
    assert was_created is False
    assert again.updated_at == before
    assert await _audit_count(pg_session, "delivery_channel", str(created.id), "update") == 0

    renamed, _ = await repo.upsert_channel_by_installation(
        db=pg_session, actor=test_user_db, client_id="slack-client", data=_channel("Slack Nannos 2")
    )
    await pg_session.commit()
    assert renamed.name == "Slack Nannos 2"
    changes = (
        await pg_session.execute(
            text(
                "SELECT changes FROM audit_logs WHERE entity_type = 'delivery_channel' "
                "AND entity_id = :i AND action = 'update'"
            ),
            {"i": str(created.id)},
        )
    ).scalar_one()
    assert set(changes["after"]) - {"updated_at"} == {"name"}
