"""The admin audit log: keyset paging, the actor filter, the facets, and their routes."""

from datetime import UTC, datetime, timedelta

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from console_backend.db.session import get_db_session
from console_backend.dependencies import require_admin
from console_backend.models.audit import AuditAction, AuditEntityType
from console_backend.models.user import User, UserRole, UserStatus
from console_backend.routers.admin_audit_router import router as admin_audit_router
from console_backend.services.audit_service import (
    AuditLogFilters,
    AuditService,
    InvalidCursor,
    decode_cursor,
    encode_cursor,
)

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
ADA = "sub-ada"
BOT = "sub-bot"
GHOST = "sub-ghost"  # no users row (a platform service)


async def _insert(
    db: AsyncSession,
    *,
    at: datetime,
    actor: str = ADA,
    entity_type: str = "user",
    entity_id: str = "e",
    action: str = "update",
) -> int:
    row = await db.execute(
        text("""
            INSERT INTO audit_logs (actor_sub, entity_type, entity_id, action, changes, created_at)
            VALUES (:actor, CAST(:entity_type AS audit_entity_type), :entity_id,
                    CAST(:action AS audit_action), '{}', :at)
            RETURNING id
        """),
        {"actor": actor, "entity_type": entity_type, "entity_id": entity_id, "action": action, "at": at},
    )
    return row.scalar_one()


@pytest_asyncio.fixture
async def actors(pg_session: AsyncSession) -> None:
    await pg_session.execute(
        text("""
            INSERT INTO users (id, sub, email, first_name, last_name, is_service_account)
            VALUES ('u-ada', :ada, 'ada@example.com', 'Ada', 'Lovelace', false),
                   ('u-bot', :bot, '', 'Report bot', '', true)
        """),
        {"ada": ADA, "bot": BOT},
    )
    await pg_session.commit()


async def _all_pages(db: AsyncSession, filters: AuditLogFilters | None = None, limit: int = 3) -> list[int]:
    ids: list[int] = []
    cursor = None
    while True:
        logs, cursor = await AuditService().list_logs(db, filters, limit=limit, cursor=cursor)
        ids += [log.id for log in logs]
        if cursor is None:
            return ids


@pytest.mark.asyncio
class TestKeysetPaging:
    async def test_pages_follow_created_at_then_id_without_dupes_or_skips(self, pg_session: AsyncSession):
        # Ties on created_at are broken by id; one tie straddles a page boundary (limit 2).
        times = [T0, T0 + timedelta(seconds=1), T0 + timedelta(seconds=1), T0 + timedelta(seconds=1), T0]
        ids = [await _insert(pg_session, at=at) for at in times]
        await pg_session.commit()
        expected = sorted(zip(times, ids), key=lambda p: (p[0], p[1]), reverse=True)
        assert await _all_pages(pg_session, limit=2) == [i for _, i in expected]
        assert await _all_pages(pg_session, limit=200) == [i for _, i in expected]

    async def test_stable_while_entries_are_written(self, pg_session: AsyncSession):
        ids = [await _insert(pg_session, at=T0 + timedelta(minutes=i)) for i in range(7)]
        await pg_session.commit()
        service = AuditService()

        first, cursor = await service.list_logs(pg_session, limit=3)
        # New entries (newer than everything, and one at the very timestamp of the page's last
        # row) arrive between page loads; the next pages neither repeat nor skip anything.
        await _insert(pg_session, at=T0 + timedelta(hours=1))
        await _insert(pg_session, at=first[-1].created_at)
        await pg_session.commit()
        second, cursor = await service.list_logs(pg_session, limit=3, cursor=cursor)
        await _insert(pg_session, at=T0 + timedelta(hours=2))
        await pg_session.commit()
        third, cursor = await service.list_logs(pg_session, limit=3, cursor=cursor)

        assert cursor is None
        seen = [log.id for log in first + second + third]
        assert seen == list(reversed(ids))

    async def test_last_page_has_no_cursor(self, pg_session: AsyncSession):
        for i in range(3):
            await _insert(pg_session, at=T0 + timedelta(minutes=i))
        await pg_session.commit()
        logs, cursor = await AuditService().list_logs(pg_session, limit=3)
        assert len(logs) == 3 and cursor is None

    async def test_paging_keeps_the_filters(self, pg_session: AsyncSession):
        mine = []
        for i in range(5):
            mine.append(await _insert(pg_session, at=T0 + timedelta(minutes=i), action="create"))
            await _insert(pg_session, at=T0 + timedelta(minutes=i), action="delete")
        await pg_session.commit()
        assert await _all_pages(pg_session, AuditLogFilters(action=(AuditAction.CREATE,)), limit=2) == mine[::-1]

    async def test_cursor_round_trip_and_garbage(self, pg_session: AsyncSession):
        at = datetime(2026, 12, 1, 12, 0, 0, 123456, tzinfo=UTC)
        assert decode_cursor(encode_cursor(at, 42)) == (at, 42)
        # The last: an id past audit_logs.id's int4 range (asyncpg refused it with a 500).
        for bad in (
            "nope",
            "e30",
            encode_cursor(at, 1)[:-3] + "!!!",
            "eyJhdCI6IjIwMjYtMTItMDEiLCJpZCI6MX0",
            encode_cursor(at, 2**31),
        ):
            with pytest.raises(InvalidCursor):
                await AuditService().list_logs(pg_session, cursor=bad)

    async def test_a_retired_type_matches_nothing_instead_of_failing(self, pg_session: AsyncSession):
        """front_door_profile is still in the model (old dev rows read) but no longer in the
        database enum of a fresh database: filtering on it is an empty page, not a 500."""
        filters = AuditLogFilters(entity_type=(AuditEntityType.FRONT_DOOR_PROFILE,))
        logs, _ = await AuditService().list_logs(pg_session, filters)
        assert logs == []
        facets = await AuditService().facets(pg_session, filters)
        assert facets.total == 0


@pytest.mark.asyncio
class TestActorFilter:
    async def test_exact_subject_only(self, pg_session: AsyncSession, actors):
        ada = await _insert(pg_session, at=T0, actor=ADA)
        await _insert(pg_session, at=T0, actor=ADA + "-other")
        await _insert(pg_session, at=T0, actor=BOT)
        await pg_session.commit()
        logs, _ = await AuditService().list_logs(pg_session, AuditLogFilters(actor=(ADA,)))
        assert [log.id for log in logs] == [ada]
        assert logs[0].actor_id == "u-ada" and logs[0].actor_name == "Ada Lovelace"


@pytest.mark.asyncio
async def test_actor_with_blank_names_is_unnamed(pg_session: AsyncSession):
    """A user row with empty first and last names (a service account's) names nobody, so the
    page falls back to the subject instead of showing a blank."""
    await pg_session.execute(
        text("INSERT INTO users (id, sub, email, first_name, last_name) VALUES ('u-blank', 'sub-blank', '', '', '')")
    )
    await _insert(pg_session, at=T0, actor="sub-blank")
    await pg_session.commit()
    logs, _ = await AuditService().list_logs(pg_session)
    assert (logs[0].actor_id, logs[0].actor_name, logs[0].actor_email) == ("u-blank", None, None)
    facets = await AuditService().facets(pg_session)
    assert (facets.actors[0].user_id, facets.actors[0].name) == ("u-blank", None)


@pytest.mark.asyncio
class TestFacets:
    @pytest_asyncio.fixture
    async def entries(self, pg_session: AsyncSession, actors) -> None:
        rows = [
            (ADA, "user", "update"),
            (ADA, "user", "update"),
            (ADA, "group", "create"),
            (BOT, "api_request", "delete"),
            (BOT, "user", "update"),
            (GHOST, "group", "delete"),
        ]
        for i, (actor, entity_type, action) in enumerate(rows):
            await _insert(pg_session, at=T0 + timedelta(minutes=i), actor=actor, entity_type=entity_type, action=action)
        await pg_session.commit()

    async def test_unfiltered(self, pg_session: AsyncSession, entries):
        facets = await AuditService().facets(pg_session)
        assert facets.total == 6
        assert [(f.value.value, f.count) for f in facets.entity_types] == [
            ("user", 3),
            ("group", 2),
            ("api_request", 1),
        ]
        assert [(f.value.value, f.count) for f in facets.actions] == [("update", 3), ("delete", 2), ("create", 1)]
        by_sub = {a.sub: a for a in facets.actors}
        assert [a.sub for a in facets.actors] == [ADA, BOT, GHOST]
        assert (by_sub[ADA].count, by_sub[ADA].user_id, by_sub[ADA].name, by_sub[ADA].email) == (
            3,
            "u-ada",
            "Ada Lovelace",
            "ada@example.com",
        )
        assert by_sub[BOT].is_service_account is True and by_sub[BOT].email is None
        assert by_sub[GHOST].user_id is None and by_sub[GHOST].name is None

    async def test_each_facet_ignores_its_own_filter(self, pg_session: AsyncSession, entries):
        facets = await AuditService().facets(
            pg_session, AuditLogFilters(entity_type=(AuditEntityType.USER,), actor=(ADA,))
        )
        assert facets.total == 2
        # Types: under actor=ADA only.
        assert [(f.value.value, f.count) for f in facets.entity_types] == [("user", 2), ("group", 1)]
        # Actions: under type=user and actor=ADA.
        assert [(f.value.value, f.count) for f in facets.actions] == [("update", 2)]
        # Actors: under type=user only.
        assert [(a.sub, a.count) for a in facets.actors] == [(ADA, 2), (BOT, 1)]

    async def test_common_filters_bound_every_facet(self, pg_session: AsyncSession, entries):
        facets = await AuditService().facets(
            pg_session, AuditLogFilters(from_date=T0 + timedelta(minutes=3), action=(AuditAction.DELETE,))
        )
        assert facets.total == 2
        assert [(f.value.value, f.count) for f in facets.actions] == [("delete", 2), ("update", 1)]
        assert sorted(a.sub for a in facets.actors) == [BOT, GHOST]

    async def test_no_match(self, pg_session: AsyncSession, entries):
        facets = await AuditService().facets(pg_session, AuditLogFilters(entity_id="nothing"))
        assert (facets.total, facets.entity_types, facets.actions, facets.actors) == (0, [], [], [])

    async def test_include_several_values(self, pg_session: AsyncSession, entries):
        filters = AuditLogFilters(entity_type=(AuditEntityType.USER, AuditEntityType.API_REQUEST))
        logs, _ = await AuditService().list_logs(pg_session, filters)
        assert sorted(log.entity_type.value for log in logs) == ["api_request", "user", "user", "user"]
        facets = await AuditService().facets(pg_session, filters)
        assert facets.total == 4
        # The type facet ignores the type filter; the others are bound by it.
        assert [(f.value.value, f.count) for f in facets.entity_types] == [
            ("user", 3),
            ("group", 2),
            ("api_request", 1),
        ]
        assert [(f.value.value, f.count) for f in facets.actions] == [("update", 3), ("delete", 1)]

    async def test_exclude(self, pg_session: AsyncSession, entries):
        filters = AuditLogFilters(action_not=(AuditAction.UPDATE,), actor_not=(GHOST,))
        logs, _ = await AuditService().list_logs(pg_session, filters)
        assert sorted((log.actor_sub, log.action.value) for log in logs) == [(ADA, "create"), (BOT, "delete")]
        facets = await AuditService().facets(pg_session, filters)
        assert facets.total == 2
        # Each facet ignores its own exclusion too.
        assert sorted((f.value.value, f.count) for f in facets.actions) == [("create", 1), ("delete", 1), ("update", 3)]
        assert sorted((a.sub, a.count) for a in facets.actors) == [(ADA, 1), (BOT, 1), (GHOST, 1)]

    async def test_include_and_exclude_on_one_dimension(self, pg_session: AsyncSession, entries):
        filters = AuditLogFilters(actor=(ADA, BOT), actor_not=(BOT,))
        logs, _ = await AuditService().list_logs(pg_session, filters)
        assert {log.actor_sub for log in logs} == {ADA}

    async def test_entity_id_contains_escapes_wildcards(self, pg_session: AsyncSession):
        await _insert(pg_session, at=T0, entity_id="GET /api/v1/admin/users")
        await _insert(pg_session, at=T0, entity_id="7f3a_b")
        await _insert(pg_session, at=T0, entity_id="7f3axb")
        await pg_session.commit()
        logs, _ = await AuditService().list_logs(pg_session, AuditLogFilters(entity_id_contains="ADMIN/US"))
        assert [log.entity_id for log in logs] == ["GET /api/v1/admin/users"]
        logs, _ = await AuditService().list_logs(pg_session, AuditLogFilters(entity_id_contains="7f3a_"))
        assert [log.entity_id for log in logs] == ["7f3a_b"]
        facets = await AuditService().facets(pg_session, AuditLogFilters(entity_id_contains="7f3a"))
        assert facets.total == 2

    async def test_entity_id_exclusions(self, pg_session: AsyncSession):
        await _insert(pg_session, at=T0, entity_id="7f3a_b")
        await _insert(pg_session, at=T0, entity_id="7f3axb")
        await _insert(pg_session, at=T0, entity_id="other")
        await pg_session.commit()
        logs, _ = await AuditService().list_logs(pg_session, AuditLogFilters(entity_id_not="other"))
        assert sorted(log.entity_id for log in logs) == ["7f3a_b", "7f3axb"]
        # The wildcard is escaped: only the literal "_" is left out.
        logs, _ = await AuditService().list_logs(pg_session, AuditLogFilters(entity_id_not_contains="A_"))
        assert sorted(log.entity_id for log in logs) == ["7f3axb", "other"]
        facets = await AuditService().facets(pg_session, AuditLogFilters(entity_id_not_contains="7f3a"))
        assert facets.total == 1

    async def test_retired_types_are_dropped(self, pg_session: AsyncSession, entries):
        retired = AuditEntityType.FRONT_DOOR_PROFILE
        # Next to a live type it is dropped; on its own it leaves an include that matches nothing.
        logs, _ = await AuditService().list_logs(
            pg_session, AuditLogFilters(entity_type=(retired, AuditEntityType.GROUP))
        )
        assert {log.entity_type.value for log in logs} == {"group"}
        # Excluded, it is simply dropped.
        facets = await AuditService().facets(pg_session, AuditLogFilters(entity_type_not=(retired,)))
        assert facets.total == 6


ADMIN = User(
    id="u-admin",
    sub="sub-admin",
    email="admin@example.com",
    first_name="Admin",
    last_name="User",
    is_administrator=True,
    role=UserRole.ADMIN,
    status=UserStatus.ACTIVE,
)


def _client(pg_session: AsyncSession, *, admin: bool = True) -> httpx.AsyncClient:
    app = FastAPI()
    app.include_router(admin_audit_router)
    app.state.audit_service = AuditService()

    async def db():
        yield pg_session

    def allowed() -> User:
        if not admin:
            raise HTTPException(status_code=403, detail="Admin access required")
        return ADMIN

    app.dependency_overrides[get_db_session] = db
    app.dependency_overrides[require_admin] = allowed
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://console")


@pytest.mark.asyncio
class TestRoutes:
    async def test_list_pages_by_cursor(self, pg_session: AsyncSession, actors):
        ids = [await _insert(pg_session, at=T0 + timedelta(minutes=i)) for i in range(3)]
        await pg_session.commit()
        async with _client(pg_session) as client:
            first = (await client.get("/api/v1/admin/audit-logs", params={"limit": 2, "actor": ADA})).json()
            assert set(first) == {"items", "next_cursor"}
            assert [i["id"] for i in first["items"]] == [ids[2], ids[1]]
            assert first["items"][0]["actor_name"] == "Ada Lovelace"
            second = (
                await client.get(
                    "/api/v1/admin/audit-logs", params={"limit": 2, "actor": ADA, "cursor": first["next_cursor"]}
                )
            ).json()
            assert [i["id"] for i in second["items"]] == [ids[0]]
            assert second["next_cursor"] is None

    async def test_refusals(self, pg_session: AsyncSession):
        async with _client(pg_session) as client:
            bad = await client.get("/api/v1/admin/audit-logs", params={"cursor": "garbage"})
            assert bad.status_code == 400
            assert (await client.get("/api/v1/admin/audit-logs", params={"limit": 201})).status_code == 422
            assert (await client.get("/api/v1/admin/audit-logs", params={"page": 2})).status_code == 200
        async with _client(pg_session, admin=False) as client:
            assert (await client.get("/api/v1/admin/audit-logs")).status_code == 403
            assert (await client.get("/api/v1/admin/audit-logs/facets")).status_code == 403

    async def test_facets(self, pg_session: AsyncSession, actors):
        await _insert(pg_session, at=T0, entity_type="group", action="create")
        await _insert(pg_session, at=T0, actor=BOT, action="delete")
        await pg_session.commit()
        async with _client(pg_session) as client:
            answer = await client.get("/api/v1/admin/audit-logs/facets", params={"action": "create"})
        assert answer.status_code == 200
        body = answer.json()
        assert body["total"] == 1
        assert body["entity_types"] == [{"value": "group", "count": 1}]
        assert body["actions"] == [{"value": "create", "count": 1}, {"value": "delete", "count": 1}]
        assert [a["sub"] for a in body["actors"]] == [ADA]

    async def test_list_filters_repeat_their_key(self, pg_session: AsyncSession, actors):
        await _insert(pg_session, at=T0, entity_type="group", action="create", entity_id="g-7f3a")
        await _insert(pg_session, at=T0, actor=BOT, action="delete")
        await _insert(pg_session, at=T0, action="read")
        await pg_session.commit()
        async with _client(pg_session) as client:
            answer = await client.get(
                "/api/v1/admin/audit-logs",
                params=[("action", "create"), ("action", "delete"), ("actor__not", BOT)],
            )
            assert [i["action"] for i in answer.json()["items"]] == ["create"]
            answer = await client.get("/api/v1/admin/audit-logs/facets", params={"entity_id__contains": "7F3A"})
            assert answer.json()["total"] == 1
            answer = await client.get("/api/v1/admin/audit-logs", params={"entity_type__not": "group"})
            assert {i["entity_type"] for i in answer.json()["items"]} == {"user"}
            answer = await client.get("/api/v1/admin/audit-logs/facets", params={"entity_id__not_contains": "7F3A"})
            assert answer.json()["total"] == 2
            answer = await client.get("/api/v1/admin/audit-logs/facets", params={"entity_id__not": "g-7f3a"})
            assert answer.json()["total"] == 2

    async def test_caps_name_the_parameter_only(self, pg_session: AsyncSession):
        secret = "s3cret-" + "x" * 200
        async with _client(pg_session) as client:
            for params in (
                [("actor", f"a{i}") for i in range(51)],
                [("action__not", "read")] * 51,
                {"entity_id": secret},
                {"entity_id__contains": secret},
                {"entity_id__not": secret},
                {"entity_id__not_contains": secret},
            ):
                answer = await client.get("/api/v1/admin/audit-logs", params=params)
                assert answer.status_code == 422
                assert "s3cret" not in answer.text and "a50" not in answer.text
            detail = (await client.get("/api/v1/admin/audit-logs", params={"entity_id__contains": secret})).json()
            assert detail["detail"].startswith("entity_id__contains:")
            ok = await client.get("/api/v1/admin/audit-logs", params=[("actor", f"a{i}") for i in range(50)])
            assert ok.status_code == 200
