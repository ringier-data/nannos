"""Tests for Audit Log functionality.

These tests use the PostgreSQL fixtures with Rambler migrations to ensure
schema parity with production.
"""

import pytest
import pytest_asyncio
from console_backend.models.audit import AuditAction, AuditEntityType
from console_backend.services.audit_service import AuditLogFilters, AuditService
from sqlalchemy.ext.asyncio import AsyncSession


@pytest.fixture
def audit_service():
    """Create AuditService instance."""
    return AuditService()


# Alias pg_session to db_session for compatibility with tests
@pytest_asyncio.fixture
async def db_session(pg_session):
    """Alias for pg_session to match test expectations."""
    yield pg_session


@pytest.mark.asyncio
class TestAuditService:
    """Test AuditService functionality."""

    async def test_log_action_user_create(self, audit_service: AuditService, db_session: AsyncSession, test_user):
        """Test logging a user creation action."""
        log = await audit_service.log_action(
            db=db_session,
            actor=test_user,
            entity_type=AuditEntityType.USER,
            entity_id="new-user-id",
            action=AuditAction.CREATE,
            changes={
                "email": "newuser@example.com",
                "first_name": "New",
                "last_name": "User",
            },
        )

        assert log is not None
        assert log.actor_sub == test_user.sub
        assert log.entity_type == AuditEntityType.USER
        assert log.entity_id == "new-user-id"
        assert log.action == AuditAction.CREATE
        assert log.changes["email"] == "newuser@example.com"
        assert log.created_at is not None

    async def test_log_action_user_update(self, audit_service: AuditService, db_session: AsyncSession, test_user):
        """Test logging a user update action."""
        log = await audit_service.log_action(
            db=db_session,
            actor=test_user,
            entity_type=AuditEntityType.USER,
            entity_id="existing-user",
            action=AuditAction.UPDATE,
            changes={
                "status": {"old": "active", "new": "suspended"},
            },
        )

        assert log.action == AuditAction.UPDATE
        assert log.changes["status"]["old"] == "active"
        assert log.changes["status"]["new"] == "suspended"

    async def test_log_action_group(self, audit_service: AuditService, db_session: AsyncSession, test_user):
        """Test logging a group-related action."""
        log = await audit_service.log_action(
            db=db_session,
            actor=test_user,
            entity_type=AuditEntityType.GROUP,
            entity_id="1",
            action=AuditAction.CREATE,
            changes={
                "name": "New Group",
                "permissions": {"sub_agents": ["read"]},
            },
        )

        assert log.entity_type == AuditEntityType.GROUP
        assert log.entity_id == "1"

    async def test_log_action_sub_agent(self, audit_service: AuditService, db_session: AsyncSession, test_user):
        """Test logging a sub-agent action."""
        log = await audit_service.log_action(
            db=db_session,
            actor=test_user,
            entity_type=AuditEntityType.SUB_AGENT,
            entity_id="42",
            action=AuditAction.APPROVE,
            changes={
                "status": {"old": "pending_approval", "new": "approved"},
                "approved_by": "admin-user",
            },
        )

        assert log.entity_type == AuditEntityType.SUB_AGENT
        assert log.action == AuditAction.APPROVE

    async def test_list_logs_empty(self, audit_service: AuditService, db_session: AsyncSession):
        """Test listing logs when none exist."""
        logs, next_cursor = await audit_service.list_logs(db_session)

        assert logs == []
        assert next_cursor is None

    async def test_list_logs_with_data(self, audit_service: AuditService, db_session: AsyncSession, test_user):
        """Test listing logs with pagination."""
        # Create multiple log entries
        for i in range(5):
            await audit_service.log_action(
                db=db_session,
                actor=test_user,
                entity_type=AuditEntityType.USER,
                entity_id=f"user-{i}",
                action=AuditAction.CREATE,
                changes={"index": i},
            )

        logs, cursor = await audit_service.list_logs(db_session, limit=2)
        assert [log.changes["index"] for log in logs] == [4, 3]
        assert cursor is not None

        logs, cursor = await audit_service.list_logs(db_session, limit=2, cursor=cursor)
        assert [log.changes["index"] for log in logs] == [2, 1]

        logs, cursor = await audit_service.list_logs(db_session, limit=2, cursor=cursor)
        assert [log.changes["index"] for log in logs] == [0]
        assert cursor is None

    async def test_list_logs_filter_by_entity_type(
        self, audit_service: AuditService, db_session: AsyncSession, test_user
    ):
        """Test filtering logs by entity type."""
        await audit_service.log_action(
            db=db_session,
            actor=test_user,
            entity_type=AuditEntityType.USER,
            entity_id="user-1",
            action=AuditAction.CREATE,
            changes={},
        )
        await audit_service.log_action(
            db=db_session,
            actor=test_user,
            entity_type=AuditEntityType.GROUP,
            entity_id="group-1",
            action=AuditAction.CREATE,
            changes={},
        )

        logs, _ = await audit_service.list_logs(db_session, AuditLogFilters(entity_type=(AuditEntityType.USER,)))

        assert len(logs) == 1
        assert logs[0].entity_type == AuditEntityType.USER

    async def test_list_logs_filter_by_entity_id(
        self, audit_service: AuditService, db_session: AsyncSession, test_user
    ):
        """Test filtering logs by entity ID."""
        await audit_service.log_action(
            db=db_session,
            actor=test_user,
            entity_type=AuditEntityType.USER,
            entity_id="specific-user",
            action=AuditAction.CREATE,
            changes={},
        )
        await audit_service.log_action(
            db=db_session,
            actor=test_user,
            entity_type=AuditEntityType.USER,
            entity_id="other-user",
            action=AuditAction.CREATE,
            changes={},
        )

        logs, _ = await audit_service.list_logs(db_session, AuditLogFilters(entity_id="specific-user"))

        assert len(logs) == 1
        assert logs[0].entity_id == "specific-user"

    async def test_list_logs_filter_by_action(self, audit_service: AuditService, db_session: AsyncSession, test_user):
        """Test filtering logs by action."""
        await audit_service.log_action(
            db=db_session,
            actor=test_user,
            entity_type=AuditEntityType.USER,
            entity_id="user-1",
            action=AuditAction.CREATE,
            changes={},
        )
        await audit_service.log_action(
            db=db_session,
            actor=test_user,
            entity_type=AuditEntityType.USER,
            entity_id="user-1",
            action=AuditAction.UPDATE,
            changes={},
        )

        logs, _ = await audit_service.list_logs(db_session, AuditLogFilters(action=(AuditAction.CREATE,)))

        assert len(logs) == 1
        assert logs[0].action == AuditAction.CREATE

    async def test_list_logs_filter_by_actor(self, audit_service: AuditService, db_session: AsyncSession, test_user):
        """Test filtering logs by actor."""
        await audit_service.log_action(
            db=db_session,
            actor=test_user,
            entity_type=AuditEntityType.USER,
            entity_id="user-1",
            action=AuditAction.CREATE,
            changes={},
        )
        await audit_service.log_action(
            db=db_session,
            actor=test_user,
            entity_type=AuditEntityType.USER,
            entity_id="user-2",
            action=AuditAction.CREATE,
            changes={},
        )

        logs, _ = await audit_service.list_logs(db_session, AuditLogFilters(actor=(test_user.sub,)))

        assert len(logs) == 2
        assert logs[0].actor_sub == test_user.sub

    async def test_list_logs_combined_filters(self, audit_service: AuditService, db_session: AsyncSession, test_user):
        """Test filtering logs with multiple filters."""
        # Create various log entries
        await audit_service.log_action(
            db=db_session,
            actor=test_user,
            entity_type=AuditEntityType.USER,
            entity_id="user-1",
            action=AuditAction.CREATE,
            changes={},
        )
        await audit_service.log_action(
            db=db_session,
            actor=test_user,
            entity_type=AuditEntityType.USER,
            entity_id="user-1",
            action=AuditAction.UPDATE,
            changes={},
        )
        await audit_service.log_action(
            db=db_session,
            actor=test_user,
            entity_type=AuditEntityType.USER,
            entity_id="user-1",
            action=AuditAction.UPDATE,
            changes={},
        )

        logs, _ = await audit_service.list_logs(
            db_session,
            AuditLogFilters(
                entity_type=(AuditEntityType.USER,),
                entity_id="user-1",
                action=(AuditAction.UPDATE,),
                actor=(test_user.sub,),
            ),
        )

        assert len(logs) == 2
        assert logs[0].actor_sub == test_user.sub
        assert logs[0].action == AuditAction.UPDATE

    async def test_list_logs_ordered_by_created_at_desc(
        self, audit_service: AuditService, db_session: AsyncSession, test_user
    ):
        """Test that logs are returned newest first.

        Since inserts happen very quickly and may have the same timestamp,
        we verify by ID order (higher ID = newer).
        """
        log1 = await audit_service.log_action(
            db=db_session,
            actor=test_user,
            entity_type=AuditEntityType.USER,
            entity_id="user-1",
            action=AuditAction.CREATE,
            changes={"order": 1},
        )
        log2 = await audit_service.log_action(
            db=db_session,
            actor=test_user,
            entity_type=AuditEntityType.USER,
            entity_id="user-1",
            action=AuditAction.UPDATE,
            changes={"order": 2},
        )
        log3 = await audit_service.log_action(
            db=db_session,
            actor=test_user,
            entity_type=AuditEntityType.USER,
            entity_id="user-1",
            action=AuditAction.DELETE,
            changes={"order": 3},
        )

        logs, _ = await audit_service.list_logs(db_session)

        # Verify we have 3 logs
        assert len(logs) == 3

        # Newest should be first - ordered by created_at DESC
        # Since timestamps may be identical, verify by ID order (higher ID = newer)
        assert logs[0].id == log3.id  # Most recent
        assert logs[1].id == log2.id
        assert logs[2].id == log1.id  # Oldest

    async def test_log_assign_action(self, audit_service: AuditService, db_session: AsyncSession, test_user):
        """Test logging an assign action (e.g., adding user to group)."""
        log = await audit_service.log_action(
            db=db_session,
            actor=test_user,
            entity_type=AuditEntityType.GROUP,
            entity_id="1",
            action=AuditAction.ASSIGN,
            changes={
                "user_id": "new-member",
                "role": "member",
            },
        )

        assert log.action == AuditAction.ASSIGN
        assert log.changes["user_id"] == "new-member"

    async def test_log_unassign_action(self, audit_service: AuditService, db_session: AsyncSession, test_user):
        """Test logging an unassign action (e.g., removing user from group)."""
        log = await audit_service.log_action(
            db=db_session,
            actor=test_user,
            entity_type=AuditEntityType.GROUP,
            entity_id="1",
            action=AuditAction.UNASSIGN,
            changes={
                "user_id": "removed-member",
            },
        )

        assert log.action == AuditAction.UNASSIGN

    async def test_log_reject_action(self, audit_service: AuditService, db_session: AsyncSession, test_user):
        """Test logging a reject action."""
        log = await audit_service.log_action(
            db=db_session,
            actor=test_user,
            entity_type=AuditEntityType.SUB_AGENT,
            entity_id="42",
            action=AuditAction.REJECT,
            changes={
                "status": {"old": "pending_approval", "new": "rejected"},
                "rejection_reason": "Does not meet security requirements",
            },
        )

        assert log.action == AuditAction.REJECT
        assert "rejection_reason" in log.changes


@pytest.mark.asyncio
async def test_list_logs_names_the_actor(audit_service: AuditService, pg_session: AsyncSession, test_user_db):
    """The page shows who acted, not a bare subject: name and e-mail from the users table, and
    nothing for a subject without a user row (a platform service)."""
    from types import SimpleNamespace

    await audit_service.log_action(
        db=pg_session,
        actor=test_user_db,
        entity_type=AuditEntityType.USER,
        entity_id="a",
        action=AuditAction.UPDATE,
        changes={},
    )
    await audit_service.log_action(
        db=pg_session,
        actor=SimpleNamespace(sub="no-user-row-sub", id="x"),
        entity_type=AuditEntityType.USER,
        entity_id="b",
        action=AuditAction.UPDATE,
        changes={},
    )
    logs, _ = await audit_service.list_logs(pg_session)
    by_entity = {log.entity_id: log for log in logs}
    named = by_entity["a"]
    assert named.actor_id == test_user_db.id
    assert named.actor_name == f"{test_user_db.first_name} {test_user_db.last_name}"
    assert named.actor_email == test_user_db.email
    assert named.actor_is_service_account is False
    unnamed = by_entity["b"]
    assert unnamed.actor_name is None and unnamed.actor_email is None and unnamed.actor_id is None
