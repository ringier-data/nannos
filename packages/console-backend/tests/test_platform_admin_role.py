"""The platform-admin flag is mirrored into a Keycloak realm role (ADR-0019).

Keycloak is a stateful in-memory double; the console side runs on the real database.
"""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

import pytest
import pytest_asyncio
from keycloak.exceptions import KeycloakDeleteError, KeycloakGetError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

import console_backend.services.platform_admin_role_service as mirror
from console_backend.models.user import BulkUserOperation, UserStatus
from console_backend.services.keycloak_admin_service import KeycloakAdminService, KeycloakSyncError
from console_backend.services.platform_admin_role_service import PlatformAdminRoleService

ROLE = {"id": "role-uuid", "name": "dev-nannos-platform-admin"}


class FakeKeycloak:
    """The realm role's direct members, keyed by Keycloak user id (= users.sub)."""

    def __init__(self, role: dict | None = ROLE) -> None:
        self.role = role
        self.members: set[str] = set()
        self.fail = False

    async def get_realm_role(self, name: str) -> dict | None:
        return self.role if self.role and self.role["name"] == name else None

    async def assign_realm_role(self, sub: str, role: dict) -> None:
        if self.fail:
            raise KeycloakSyncError("keycloak down")
        self.members.add(sub)

    async def remove_realm_role(self, sub: str, role: dict) -> None:
        if self.fail:
            raise KeycloakSyncError("keycloak down")
        self.members.discard(sub)

    async def realm_role_member_ids(self, name: str) -> set[str]:
        return set(self.members)


@pytest.fixture
def keycloak() -> FakeKeycloak:
    return FakeKeycloak()


@pytest_asyncio.fixture
async def service(pg_session, keycloak):
    svc = PlatformAdminRoleService(
        keycloak=keycloak,
        role_name=ROLE["name"],
        session_factory=async_sessionmaker(pg_session.bind, expire_on_commit=False),
    )
    mirror.register(svc)
    yield svc
    await svc.drain()
    mirror.register(None)


async def _person(db, *, admin: bool = False, service_account: bool = False, sub: str | None = None) -> tuple[str, str]:
    uid = f"u-{uuid4().hex[:8]}"
    sub = sub or f"kc-{uuid4().hex[:8]}"
    await db.execute(
        text(
            "INSERT INTO users (id, sub, email, first_name, last_name, is_administrator, is_service_account) "
            "VALUES (:id, :sub, :email, 'A', 'B', :admin, :sa)"
        ),
        {"id": uid, "sub": sub, "email": f"{uid}@example.com", "admin": admin, "sa": service_account},
    )
    await db.commit()
    return uid, sub


async def _pending(db, uid: str) -> bool:
    return (
        await db.execute(text("SELECT keycloak_admin_role_pending FROM users WHERE id = :id"), {"id": uid})
    ).scalar_one()


class TestConsoleChangesFollowToKeycloak:
    @pytest.mark.asyncio
    async def test_promote_assigns_and_demote_removes(
        self, pg_session, user_service, service, keycloak, test_admin_user_db
    ):
        users = user_service
        uid, sub = await _person(pg_session)
        await users.update_user_admin_fields(pg_session, uid, test_admin_user_db, is_administrator=True)
        assert sub not in keycloak.members  # nothing before the commit
        await pg_session.commit()
        await service.drain()
        assert sub in keycloak.members

        await users.update_user_admin_fields(pg_session, uid, test_admin_user_db, is_administrator=False)
        await pg_session.commit()
        await service.drain()
        assert sub not in keycloak.members

    @pytest.mark.asyncio
    async def test_a_rolled_back_promotion_is_not_mirrored(
        self, pg_session, user_service, service, keycloak, test_admin_user_db
    ):
        uid, sub = await _person(pg_session)
        await user_service.update_user_admin_fields(pg_session, uid, test_admin_user_db, is_administrator=True)
        await pg_session.rollback()
        await service.drain()
        assert sub not in keycloak.members

    @pytest.mark.asyncio
    async def test_suspend_removes_and_reactivate_assigns(
        self, pg_session, user_service, service, keycloak, test_admin_user_db
    ):
        users = user_service
        uid, sub = await _person(pg_session, admin=True)
        keycloak.members.add(sub)
        await users.update_user_status(pg_session, uid, test_admin_user_db, UserStatus.SUSPENDED)
        await pg_session.commit()
        await service.drain()
        assert sub not in keycloak.members

        await users.update_user_status(pg_session, uid, test_admin_user_db, UserStatus.ACTIVE)
        await pg_session.commit()
        await service.drain()
        assert sub in keycloak.members

    @pytest.mark.asyncio
    async def test_bulk_delete_removes(self, pg_session, user_service, service, keycloak, test_admin_user_db):
        uid, sub = await _person(pg_session, admin=True)
        keycloak.members.add(sub)
        await user_service.bulk_update_users(
            pg_session, test_admin_user_db, [BulkUserOperation(user_id=uid, action="delete")]
        )
        await pg_session.commit()
        await service.drain()
        assert sub not in keycloak.members

    @pytest.mark.asyncio
    async def test_a_service_account_never_gets_the_role(
        self, pg_session, user_service, service, keycloak, test_admin_user_db
    ):
        uid, sub = await _person(pg_session, service_account=True)
        await user_service.update_user_admin_fields(pg_session, uid, test_admin_user_db, is_administrator=True)
        await pg_session.commit()
        await service.drain()
        assert sub not in keycloak.members
        await service.reconcile()
        assert sub not in keycloak.members

    @pytest.mark.asyncio
    async def test_a_scim_placeholder_is_not_pushed(
        self, pg_session, user_service, service, keycloak, test_admin_user_db
    ):
        uid, _ = await _person(pg_session, sub="scim-pending:x1")
        await user_service.update_user_admin_fields(pg_session, uid, test_admin_user_db, is_administrator=True)
        await pg_session.commit()
        await service.drain()
        assert keycloak.members == set()

    @pytest.mark.asyncio
    async def test_a_keycloak_error_keeps_the_console_change_and_marks_for_retry(
        self, pg_session, user_service, service, keycloak, test_admin_user_db, caplog
    ):
        uid, sub = await _person(pg_session)
        keycloak.fail = True
        with caplog.at_level(logging.WARNING):
            await user_service.update_user_admin_fields(pg_session, uid, test_admin_user_db, is_administrator=True)
            await pg_session.commit()
            await service.drain()
        row = (await pg_session.execute(text("SELECT is_administrator FROM users WHERE id = :id"), {"id": uid})).one()
        assert row.is_administrator is True  # the console change stands
        assert await _pending(pg_session, uid) is True
        assert uid in caplog.text and sub not in caplog.text  # ids only

        keycloak.fail = False  # the reconcile retries and settles the mark
        assert (await service.reconcile())["failed"] == 0
        assert sub in keycloak.members and await _pending(pg_session, uid) is False


class TestReconcile:
    @pytest.mark.asyncio
    async def test_fixes_drift_both_ways(self, pg_session, service, keycloak):
        admin_uid, admin_sub = await _person(pg_session, admin=True)
        _, person_sub = await _person(pg_session)
        _, sa_sub = await _person(pg_session, admin=True, service_account=True)
        suspended_uid, suspended_sub = await _person(pg_session, admin=True)
        await pg_session.execute(text("UPDATE users SET status = 'suspended' WHERE id = :id"), {"id": suspended_uid})
        await pg_session.commit()
        keycloak.members |= {person_sub, sa_sub, suspended_sub, "kc-hand-assigned"}

        counts = await service.reconcile()
        assert keycloak.members == {admin_sub}
        assert counts == {"added": 1, "removed": 4, "failed": 0}
        assert (await service.reconcile()) == {"added": 0, "removed": 0, "failed": 0}

    @pytest.mark.asyncio
    async def test_a_failure_marks_the_user_and_never_raises(self, pg_session, service, keycloak):
        uid, _ = await _person(pg_session, admin=True)
        keycloak.fail = True
        assert (await service.reconcile())["failed"] == 1
        assert await _pending(pg_session, uid) is True

    @pytest.mark.asyncio
    async def test_a_missing_role_warns_once_and_changes_nothing(self, pg_session, keycloak, caplog):
        keycloak.role = None
        svc = PlatformAdminRoleService(
            keycloak=keycloak,
            role_name=ROLE["name"],
            session_factory=async_sessionmaker(pg_session.bind, expire_on_commit=False),
        )
        uid, _ = await _person(pg_session, admin=True)
        with caplog.at_level(logging.WARNING):
            assert await svc.reconcile() == {"added": 0, "removed": 0, "failed": 0}
            await svc.sync_users([uid])
            await svc.reconcile()
        assert caplog.text.count("does not exist") == 1
        assert keycloak.members == set() and await _pending(pg_session, uid) is False


def test_marks_are_no_ops_without_a_mirror():
    mirror.register(None)
    mirror.mark_platform_admin_change(Mock(), "u-1")  # no session access, no error


class TestKeycloakAdminServiceRealmRole:
    """The realm-role calls on the Keycloak admin client (mocked; no network)."""

    @staticmethod
    def _service():
        with patch("console_backend.services.keycloak_admin_service.KeycloakAdmin") as cls:
            admin = Mock()
            cls.return_value = admin
            svc = KeycloakAdminService(
                issuer="https://kc.invalid/realms/nannos",
                admin_client_id="nannos-admin",
                admin_client_secret="secret",
                oidc_client_id="agent-console",
                group_name_prefix="",
            )
        return svc, admin

    @pytest.mark.asyncio
    async def test_a_missing_role_is_none_and_is_never_created(self):
        svc, admin = self._service()
        admin.a_get_realm_role = AsyncMock(side_effect=KeycloakGetError("nope", response_code=404))
        admin.a_create_realm_role = AsyncMock()
        assert await svc.get_realm_role("dev-nannos-platform-admin") is None
        admin.a_create_realm_role.assert_not_called()

    @pytest.mark.asyncio
    async def test_other_lookup_errors_raise(self):
        svc, admin = self._service()
        admin.a_get_realm_role = AsyncMock(side_effect=KeycloakGetError("forbidden", response_code=403))
        with pytest.raises(KeycloakSyncError):
            await svc.get_realm_role("dev-nannos-platform-admin")

    @pytest.mark.asyncio
    async def test_assign_remove_and_members(self):
        svc, admin = self._service()
        admin.a_assign_realm_roles = AsyncMock()
        admin.a_delete_realm_roles_of_user = AsyncMock(side_effect=KeycloakDeleteError("gone", response_code=404))
        admin.a_get_realm_role_members = AsyncMock(return_value=[{"id": "kc-1"}, {"id": "kc-2"}])
        await svc.assign_realm_role("kc-1", ROLE)
        admin.a_assign_realm_roles.assert_awaited_once_with("kc-1", [ROLE])
        await svc.remove_realm_role("kc-9", ROLE)  # a user Keycloak no longer knows: done
        assert await svc.realm_role_member_ids("dev-nannos-platform-admin") == {"kc-1", "kc-2"}


class TestRoleConfig:
    """One realm serves every environment, and each reconciles its role both ways: a stack must
    name its own role, or sync nothing (a local slot on the shared realm)."""

    def test_no_role_by_default(self, monkeypatch):
        from console_backend.config import KeycloakAdminConfig

        monkeypatch.delenv("KEYCLOAK_PLATFORM_ADMIN_ROLE", raising=False)
        assert KeycloakAdminConfig().platform_admin_role == ""

    def test_environment_names_its_role(self, monkeypatch):
        from console_backend.config import KeycloakAdminConfig

        monkeypatch.setenv("KEYCLOAK_PLATFORM_ADMIN_ROLE", "stg-nannos-platform-admin")
        assert KeycloakAdminConfig().platform_admin_role == "stg-nannos-platform-admin"
