"""Mirror the platform-admin flag into a Keycloak realm role (ADR-0019).

Keycloak issues the ``console:admin`` client scope only to holders of a realm role, one per
environment (``<env>-nannos-platform-admin``; this environment's in
``KEYCLOAK_PLATFORM_ADMIN_ROLE``, unset = nothing is synced). The realm is shared, so each
environment reconciles only its own role. Who is a platform administrator is decided here, in
``users``, so console-backend keeps the role's direct members equal to the people it admits on
admin routes:

    an active person (not a service account) with ``users.is_administrator``, who has an account
    at the identity provider (not a SCIM placeholder subject).

Exactly what ``require_admin`` and the CLI admin check read; the ``admin`` system role is not
part of it, because it admits nobody to an admin route.

How it stays in step:

- Every console path that changes the flag or a user's status calls ``mark_platform_admin_change``
  inside its transaction. After that transaction commits (never on rollback), the marked users
  are synced in the background, each from a fresh read of their row. The call never fails or
  delays the console change: the console's per-request check is the real guard, and the role
  only stops Keycloak handing the scope to everyone else.
- A failed sync is logged with ids only and recorded on the row
  (``users.keycloak_admin_role_pending``).
- ``reconcile`` compares the people above with the role's direct members and fixes the
  difference both ways (missing members added; non-administrators, suspended or deleted users
  and service accounts removed). It runs every ``KEYCLOAK_PLATFORM_ADMIN_RECONCILE_SECONDS`` and
  clears the retry marks it settles.

The role itself is provisioned by the Keycloak provisioner, never created here: while it is
missing, a warning is logged once and nothing is synced.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Iterable
from typing import Any

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.user import has_idp_identity

logger = logging.getLogger(__name__)

#: Key of the set of marked user ids in ``Session.info``.
_INFO_PENDING = "platform_admin_role_pending_user_ids"
_INFO_LISTENING = "platform_admin_role_listening"

#: The people whose Keycloak user should hold the role (see the module docstring).
_DESIRED_SQL = """
    SELECT id, sub FROM users
    WHERE is_administrator IS TRUE
      AND is_service_account IS NOT TRUE
      AND status = 'active'
      AND deleted_at IS NULL
"""

_service: PlatformAdminRoleService | None = None


def register(service: PlatformAdminRoleService | None) -> None:
    """Install (or, with None, remove) the process's mirror. Without one, marks are no-ops."""
    global _service
    _service = service


def mark_platform_admin_change(db: AsyncSession, user_id: str) -> None:
    """Record that *user_id*'s administrator flag or status changed in *db*'s transaction; the
    user is synced to the realm role after that transaction commits. Safe to call anywhere: it
    neither queries nor raises, and does nothing when no mirror is installed."""
    if _service is None:
        return
    session = db.sync_session
    session.info.setdefault(_INFO_PENDING, set()).add(user_id)
    if not session.info.get(_INFO_LISTENING):
        session.info[_INFO_LISTENING] = True
        event.listen(session, "after_commit", _after_commit)
        event.listen(session, "after_rollback", _after_rollback)


def _after_commit(session: Any) -> None:
    user_ids = session.info.pop(_INFO_PENDING, None)
    if user_ids and _service is not None:
        _service.schedule(user_ids)


def _after_rollback(session: Any) -> None:
    session.info.pop(_INFO_PENDING, None)


class PlatformAdminRoleService:
    """Keeps the Keycloak realm role's direct members equal to the platform administrators."""

    def __init__(
        self,
        keycloak: Any,
        role_name: str,
        session_factory: Callable[[], Any],
    ) -> None:
        self.keycloak = keycloak
        self.role_name = role_name
        self.session_factory = session_factory
        self._warned_missing = False
        self._tasks: set[asyncio.Task] = set()

    # -- after-commit syncs ------------------------------------------------------------------

    def schedule(self, user_ids: Iterable[str]) -> None:
        """Sync *user_ids* in the background (called after a commit)."""
        ids = sorted(set(user_ids))
        try:
            task = asyncio.get_running_loop().create_task(self.sync_users(ids))
        except RuntimeError:
            logger.warning("No event loop to sync the platform-admin role for %d user(s)", len(ids))
            return
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def drain(self) -> None:
        """Wait for the scheduled syncs (tests, shutdown)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def sync_users(self, user_ids: list[str]) -> None:
        """Sync each user from a fresh read of their row; never raises."""
        try:
            role = await self._role()  # once per pass, not once per user
            if role is None:
                return
            async with self.session_factory() as db:
                for user_id in user_ids:
                    await self.sync_user(db, user_id, role=role)
                await db.commit()
        except Exception:  # noqa: BLE001 - a mirror failure must never surface
            logger.exception("Platform-admin role sync failed for %d user(s)", len(user_ids))

    async def sync_user(self, db: AsyncSession, user_id: str, *, role: dict | None = None) -> None:
        """Assign or remove the role for one user, as their row says now. A Keycloak error is
        logged and recorded on the row for the reconcile to retry; it is never raised."""
        row = (
            (
                await db.execute(
                    text(
                        "SELECT id, sub, is_administrator, is_service_account, status, deleted_at "
                        "FROM users WHERE id = :id"
                    ),
                    {"id": user_id},
                )
            )
            .mappings()
            .first()
        )
        if row is None or not has_idp_identity(row["sub"]):
            return  # nobody, or no Keycloak user yet: the reconcile picks them up after first login
        should_hold = (
            bool(row["is_administrator"])
            and not row["is_service_account"]
            and row["status"] == "active"
            and row["deleted_at"] is None
        )
        try:
            if role is None:
                role = await self._role()
            if role is None:
                return
            if should_hold:
                await self.keycloak.assign_realm_role(row["sub"], role)
            else:
                await self.keycloak.remove_realm_role(row["sub"], role)
        except Exception as e:  # noqa: BLE001 - logged with ids only, retried by the reconcile
            logger.warning(
                "Could not %s the platform-admin role for user %s; marked for retry (%s)",
                "assign" if should_hold else "remove",
                user_id,
                type(e).__name__,
            )
            await self._set_pending(db, [user_id], True)
            return
        await self._set_pending(db, [user_id], False)

    # -- reconcile ---------------------------------------------------------------------------

    async def reconcile(self) -> dict[str, int]:
        """Make the role's direct members equal to the platform administrators, both ways.
        Returns counts (added, removed, failed). Never raises."""
        counts = {"added": 0, "removed": 0, "failed": 0}
        try:
            role = await self._role()
            if role is None:
                return counts
            async with self.session_factory() as db:
                rows = (await db.execute(text(_DESIRED_SQL))).mappings().all()
                desired = {r["sub"]: r["id"] for r in rows if has_idp_identity(r["sub"])}
                members = await self.keycloak.realm_role_member_ids(self.role_name)
                failed_subs: set[str] = set()
                for sub in sorted(set(desired) - members):
                    try:
                        await self.keycloak.assign_realm_role(sub, role)
                        counts["added"] += 1
                    except Exception as e:  # noqa: BLE001
                        failed_subs.add(sub)
                        logger.warning("Reconcile could not assign the platform-admin role (%s)", type(e).__name__)
                for sub in sorted(members - set(desired)):
                    try:
                        await self.keycloak.remove_realm_role(sub, role)
                        counts["removed"] += 1
                    except Exception as e:  # noqa: BLE001
                        failed_subs.add(sub)
                        logger.warning("Reconcile could not remove the platform-admin role (%s)", type(e).__name__)
                counts["failed"] = len(failed_subs)
                # Settle the retry marks: everyone the pass did not fail on is in step now.
                await db.execute(
                    text("UPDATE users SET keycloak_admin_role_pending = FALSE WHERE keycloak_admin_role_pending")
                )
                if failed_subs:
                    await db.execute(
                        text("UPDATE users SET keycloak_admin_role_pending = TRUE WHERE sub = ANY(:subs)"),
                        {"subs": sorted(failed_subs)},
                    )
                await db.commit()
            if counts["added"] or counts["removed"] or counts["failed"]:
                logger.info(
                    "Platform-admin role reconciled: %d added, %d removed, %d failed",
                    counts["added"],
                    counts["removed"],
                    counts["failed"],
                )
        except Exception:  # noqa: BLE001 - the loop must never die
            logger.exception("Platform-admin role reconcile failed")
        return counts

    # -- helpers -----------------------------------------------------------------------------

    async def _role(self) -> dict | None:
        """The role's representation, or None (with one warning) while it does not exist."""
        role = await self.keycloak.get_realm_role(self.role_name)
        if role is None:
            if not self._warned_missing:
                self._warned_missing = True
                logger.warning(
                    "Keycloak realm role %r does not exist; platform administrators are not mirrored "
                    "into it until the provisioner creates it",
                    self.role_name,
                )
            return None
        self._warned_missing = False
        return role

    @staticmethod
    async def _set_pending(db: AsyncSession, user_ids: list[str], pending: bool) -> None:
        await db.execute(
            text("UPDATE users SET keycloak_admin_role_pending = :pending WHERE id = ANY(:ids)"),
            {"pending": pending, "ids": user_ids},
        )
