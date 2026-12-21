"""Tool sets: the admin CRUD and who may read a set, driven through the endpoint functions
against the test database."""

from unittest.mock import MagicMock

import pytest
import pytest_asyncio
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import text

import console_backend.routers.tool_set_router as router
from console_backend.config import config
from console_backend.models.tool_set import ToolSetCreate, ToolSetUpdate
from console_backend.repositories.tool_set_repository import ToolSetRepository
from console_backend.services.audit_service import AuditService

TOOLS = ["console_catalog_search", "github/search_issues"]


@pytest_asyncio.fixture
async def request_(pg_session) -> MagicMock:
    repo = ToolSetRepository()
    repo.set_audit_service(AuditService())
    request = MagicMock()
    request.app.state.tool_set_repository = repo
    return request


async def _group(db, name: str, *members: str) -> int:
    group_id = (
        await db.execute(text("INSERT INTO user_groups (name) VALUES (:name) RETURNING id"), {"name": name})
    ).scalar_one()
    for user_id in members:
        await db.execute(
            text("INSERT INTO user_group_members (user_id, user_group_id) VALUES (:u, :g)"),
            {"u": user_id, "g": group_id},
        )
    return group_id


def _body(**overrides) -> ToolSetCreate:
    return ToolSetCreate(**({"slug": "catalogs", "name": "Catalogs", "tools": TOOLS} | overrides))


@pytest.mark.asyncio
async def test_create_list_update_delete(request_, pg_session, test_admin_user_db, monkeypatch):
    # The URL comes from where the front door is served, not from its tokens' audience.
    monkeypatch.setattr(config.tool_gateway, "front_door_resource_url_override", "https://mcp.example.test/mcp")
    monkeypatch.setattr(config.tool_gateway, "front_door_audience_override", "nannos-front-door")
    sales = await _group(pg_session, "sales")
    ops = await _group(pg_session, "ops")

    created = await router.create_tool_set(_body(group_ids=[sales]), request_, pg_session, test_admin_user_db)
    assert created.slug == "catalogs" and created.tools == TOOLS
    assert [g.name for g in created.groups] == ["sales"]
    assert created.url == "https://mcp.example.test/mcp/sets/catalogs"

    listed = await router.list_tool_sets(request_, pg_session, test_admin_user_db)
    assert [s.slug for s in listed.tool_sets] == ["catalogs"]

    updated = await router.update_tool_set(
        created.id,
        ToolSetUpdate(name="Catalog search", tools=["console_list_catalogs"], group_ids=[ops, sales]),
        request_,
        pg_session,
        test_admin_user_db,
    )
    assert updated.name == "Catalog search" and updated.tools == ["console_list_catalogs"]
    assert [g.name for g in updated.groups] == ["ops", "sales"]

    # An omitted field is unchanged; description is the one field a null clears.
    described = await router.update_tool_set(
        created.id, ToolSetUpdate(description="For ChatGPT"), request_, pg_session, test_admin_user_db
    )
    assert described.description == "For ChatGPT" and [g.name for g in described.groups] == ["ops", "sales"]
    cleared = await router.update_tool_set(
        created.id, ToolSetUpdate(description=None, group_ids=[]), request_, pg_session, test_admin_user_db
    )
    assert cleared.description is None and cleared.groups == [] and cleared.tools == ["console_list_catalogs"]

    audits = (
        await pg_session.execute(
            text("SELECT action, changes FROM audit_logs WHERE entity_type = 'tool_set' ORDER BY id")
        )
    ).all()
    assert [a[0] for a in audits].count("create") == 1
    assert any((a[1] or {}).get("after", {}).get("group_ids") == sorted([ops, sales]) for a in audits)

    await router.delete_tool_set(created.id, request_, pg_session, test_admin_user_db)
    with pytest.raises(HTTPException) as gone:
        await router.get_tool_set(created.id, request_, pg_session, test_admin_user_db)
    assert gone.value.status_code == 404
    left = (await pg_session.execute(text("SELECT count(*) FROM tool_set_groups"))).scalar_one()
    assert left == 0


@pytest.mark.asyncio
async def test_a_taken_slug_is_409_and_an_unknown_group_422(request_, pg_session, test_admin_user_db):
    await router.create_tool_set(_body(), request_, pg_session, test_admin_user_db)
    with pytest.raises(HTTPException) as taken:
        await router.create_tool_set(_body(name="Again"), request_, pg_session, test_admin_user_db)
    assert taken.value.status_code == 409
    with pytest.raises(HTTPException) as unknown:
        await router.create_tool_set(_body(slug="other", group_ids=[987654]), request_, pg_session, test_admin_user_db)
    assert unknown.value.status_code == 422
    assert [s.slug for s in (await router.list_tool_sets(request_, pg_session, test_admin_user_db)).tool_sets] == [
        "catalogs"
    ]


@pytest.mark.parametrize(
    "slug", ["", "Catalogs", "a/b", "a--b", "-a", "a b", "x" * 49, "sales\n", " sales", "sales ", "code"]
)
def test_a_slug_is_one_plain_path_segment(slug):
    with pytest.raises(ValidationError):
        _body(slug=slug)


def test_tools_are_stripped_deduplicated_and_never_blank():
    assert _body(tools=[" a/b ", "a/b", "console_x"]).tools == ["a/b", "console_x"]
    with pytest.raises(ValidationError):
        _body(tools=["a b"])
    with pytest.raises(ValidationError):
        _body(tools=[""])
    # No control or format characters (a bidi override would display as another name), and
    # a bound on what one request may carry before any of it is looked at.
    for hidden in ("crm/x\u202e", "crm/x\u200b", "crm/\x07x"):
        with pytest.raises(ValidationError):
            _body(tools=[hidden])
    with pytest.raises(ValidationError):
        _body(tools=[f"crm/t{i}" for i in range(5001)])


@pytest.mark.asyncio
async def test_only_a_member_of_an_assigned_group_reads_a_set(
    request_, pg_session, test_admin_user_db, test_user_db, monkeypatch
):
    members = await _group(pg_session, "members", test_user_db.id)
    others = await _group(pg_session, "others")
    mine = await router.create_tool_set(_body(group_ids=[members]), request_, pg_session, test_admin_user_db)
    await router.create_tool_set(
        _body(slug="not-mine", name="Not mine", group_ids=[others]), request_, pg_session, test_admin_user_db
    )
    await router.create_tool_set(_body(slug="unassigned", name="Nobody's"), request_, pg_session, test_admin_user_db)

    # A person reads what the set is and how many entries it has, not the entries: those name
    # tools on servers a member may never have been granted.
    request_.headers = {}
    listed = await router.list_my_tool_sets(request_, pg_session, test_user_db)
    assert [(s.slug, s.tool_count) for s in listed.tool_sets] == [("catalogs", 2)]
    found = await router.get_my_tool_set("catalogs", request_, pg_session, test_user_db)
    assert (found.name, found.tool_count) == ("Catalogs", 2)
    assert "tools" not in found.model_dump()

    # The entries are the tool-gateway's alone, acting for that member. Any other client acting
    # for them is refused before the set is looked up, so a 403 says nothing about the set.
    async def claims_of(azp):
        async def claims(request):
            return {"sub": test_user_db.sub, "azp": azp}

        return claims

    monkeypatch.setattr(router, "get_token_claims_from_request", await claims_of("tool-gateway"))
    entries = await router.get_my_tool_set_entries("catalogs", request_, pg_session, test_user_db)
    assert (entries.slug, entries.tools) == ("catalogs", TOOLS)
    for slug in ("not-mine", "unassigned", "missing", "Not A Slug"):
        with pytest.raises(HTTPException) as refused:
            await router.get_my_tool_set_entries(slug, request_, pg_session, test_user_db)
        assert refused.value.status_code == 404
    for azp in ("orchestrator", None):
        monkeypatch.setattr(router, "get_token_claims_from_request", await claims_of(azp))
        for slug in ("catalogs", "missing"):
            with pytest.raises(HTTPException) as refused:
                await router.get_my_tool_set_entries(slug, request_, pg_session, test_user_db)
            assert refused.value.status_code == 403
    monkeypatch.undo()

    # The same 404 for a set that is someone else's, nobody's, missing or not a slug at all;
    # an administrator who is in none of its groups gets no more than anyone else.
    for slug in ("not-mine", "unassigned", "missing", "Not A Slug", "catalogs\n", " catalogs"):
        with pytest.raises(HTTPException) as refused:
            await router.get_my_tool_set(slug, request_, pg_session, test_user_db)
        assert refused.value.status_code == 404
    with pytest.raises(HTTPException):
        await router.get_my_tool_set("catalogs", request_, pg_session, test_admin_user_db)

    # A deleted group (soft delete) stops counting at once.
    await pg_session.execute(text("UPDATE user_groups SET deleted_at = NOW() WHERE id = :id"), {"id": members})
    with pytest.raises(HTTPException):
        await router.get_my_tool_set("catalogs", request_, pg_session, test_user_db)
    assert (await router.get_tool_set(mine.id, request_, pg_session, test_admin_user_db)).groups == []


def test_a_whole_server_replaces_its_tools_and_is_the_only_wildcard():
    tools = _body(tools=["crm/list_accounts", "github/search", "crm/*", "console_list_catalogs", "crm/delete"]).tools
    assert tools == ["github/search", "crm/*", "console_list_catalogs"]
    # A name without a "/" must be a console tool's: no "<server>_<tool>" names in a set.
    # "/foo" and "github/" are no "<server>/<tool>": the gateway would select nothing with them.
    refused_entries = ("*", "crm/list_*", "*/search", "console/*", "a/b/*", "github_search_code", "search")
    for refused in (*refused_entries, "/foo", "github/"):
        with pytest.raises(ValidationError):
            _body(tools=[refused])


@pytest.mark.asyncio
async def test_a_save_that_changes_nothing_leaves_no_audit_record(request_, pg_session, test_admin_user_db):
    sales = await _group(pg_session, "sales")
    gone = await _group(pg_session, "gone")
    created = await router.create_tool_set(_body(group_ids=[sales, gone]), request_, pg_session, test_admin_user_db)

    async def audits() -> int:
        return (
            await pg_session.execute(text("SELECT count(*) FROM audit_logs WHERE entity_type = 'tool_set'"))
        ).scalar_one()

    before = await audits()
    # What the console's form sends on every save: every field, unchanged.
    same = ToolSetUpdate(name=created.name, description=None, tools=created.tools, group_ids=[gone, sales])
    unchanged = await router.update_tool_set(created.id, same, request_, pg_session, test_admin_user_db)
    assert await audits() == before and unchanged.updated_at == created.updated_at

    # A group deleted since is not a change either: the set no longer shows it, and saving what
    # it shows writes nothing.
    await pg_session.execute(text("UPDATE user_groups SET deleted_at = NOW() WHERE id = :id"), {"id": gone})
    shown = await router.get_tool_set(created.id, request_, pg_session, test_admin_user_db)
    assert [g.id for g in shown.groups] == [sales]
    await router.update_tool_set(created.id, ToolSetUpdate(group_ids=[sales]), request_, pg_session, test_admin_user_db)
    assert await audits() == before

    # A real change is one record for the row and one for the groups.
    await router.update_tool_set(
        created.id, ToolSetUpdate(name="Renamed", group_ids=[]), request_, pg_session, test_admin_user_db
    )
    assert await audits() == before + 2
    left = (await pg_session.execute(text("SELECT count(*) FROM tool_set_groups"))).scalar_one()
    assert left == 0


def test_the_set_url_follows_the_resource_url_then_a_url_audience_then_the_default(monkeypatch):
    monkeypatch.setattr(config, "frontend_url", "https://console.example.test")
    monkeypatch.setattr(config.tool_gateway, "front_door_resource_url_override", "")
    monkeypatch.setattr(config.tool_gateway, "front_door_audience_override", "")
    assert router.tool_set_url("s") == "https://mcp.console.example.test/mcp/sets/s"
    # A deployment that names its audience by the front door's URL has said where it is.
    monkeypatch.setattr(config.tool_gateway, "front_door_audience_override", "https://mcp.example.test/mcp")
    assert router.tool_set_url("s") == "https://mcp.example.test/mcp/sets/s"
    # An audience of another kind names no place.
    monkeypatch.setattr(config.tool_gateway, "front_door_audience_override", "nannos-front-door")
    assert router.tool_set_url("s") == "https://mcp.console.example.test/mcp/sets/s"
    monkeypatch.setattr(config.tool_gateway, "front_door_resource_url_override", "https://mcp.other.test/mcp")
    assert router.tool_set_url("s") == "https://mcp.other.test/mcp/sets/s"
