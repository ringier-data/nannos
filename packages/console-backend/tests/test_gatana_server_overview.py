"""Gatana's servers on the MCP Servers page: one server list plus one access preview per synced
group (never one call per server), cached per admin, failures reported as a status."""

from __future__ import annotations

import httpx
import pytest
import respx
from ringier_a2a_sdk.tools import GatanaGateway

from console_backend.services.gatana_server_overview import RESTRICTED_HINT, GatanaServerOverview, map_authorization

GATANA = GatanaGateway(url="https://gatana.test/mcp")
SERVERS = "https://gatana.test/api/v1/mcp-servers"
PREVIEW = "https://gatana.test/api/v1/mcp-servers/access-preview"
TEAMS = [(1, "sales", "team-sales"), (2, "Engineering", "team-eng"), (3, "finance", "team-fin")]


def _servers(mock: respx.MockRouter):
    return mock.get(SERVERS).respond(
        200,
        json={
            "servers": [
                {
                    "id": "id-jira",
                    "slug": "jira",
                    "visibility": "private",
                    "isEnabled": True,
                    "authorization": {"method": "oauth", "credentialsScope": "user"},
                },
                {
                    "id": "id-slack",
                    "slug": "slack-riad",
                    "visibility": "organization",
                    "isEnabled": True,
                    "authorization": {"method": "apikey", "credentialsScope": "server"},
                },
                {"id": "id-fetch", "slug": "fetch", "visibility": "private", "isEnabled": True},
            ]
        },
    )


def _previews(mock: respx.MockRouter, answers: dict[str, object]):
    def answer(request: httpx.Request) -> httpx.Response:
        team = request.url.params["teamId"]
        value = answers[team]
        if isinstance(value, int):
            return httpx.Response(value)
        return httpx.Response(200, json={"accessibleServerIds": value})

    return mock.get(PREVIEW).mock(side_effect=answer)


def _overview(teams=TEAMS, **kw) -> tuple[GatanaServerOverview, list[int]]:
    reads: list[int] = []

    async def synced():
        reads.append(1)
        return list(teams)

    return GatanaServerOverview(synced_teams=synced, **kw), reads


async def _token() -> str:
    return "gatana-token"


async def _read(overview: GatanaServerOverview, *, access=True, refresh=False, admin="admin-1"):
    return await overview.read(admin_id=admin, token_for=_token, gateway=GATANA, access=access, refresh=refresh)


@pytest.mark.asyncio
async def test_server_to_groups_is_built_from_one_preview_per_synced_group():
    overview, _ = _overview()
    with respx.mock() as mock:
        listed = _servers(mock)
        previews = _previews(mock, {"team-sales": ["id-jira"], "team-eng": ["id-jira", "id-slack"], "team-fin": []})
        result = await _read(overview)
        # 1 + N requests for N synced groups; nothing per server, no members calls.
        assert listed.call_count == 1 and previews.call_count == len(TEAMS)
        assert all("/members" not in str(c.request.url) for c in mock.calls)
        assert all(c.request.headers["authorization"] == "Bearer gatana-token" for c in mock.calls)
    by_name = {s.name: s for s in result.servers}
    assert result.access_status == "ok" and result.synced_groups == 3
    assert [g.name for g in by_name["jira"].groups] == ["Engineering", "sales"]
    assert [g.name for g in by_name["slack-riad"].groups] == ["Engineering"]
    assert by_name["fetch"].groups == []  # no synced group has it: known, not unknown
    assert (by_name["jira"].auth, by_name["slack-riad"].auth, by_name["fetch"].auth) == (
        "user_login",
        "shared_key",
        None,
    )


@pytest.mark.asyncio
async def test_answers_are_cached_per_admin_and_a_refresh_reads_again():
    overview, _ = _overview()
    with respx.mock() as mock:
        listed = _servers(mock)
        _previews(mock, {"team-sales": [], "team-eng": [], "team-fin": []})
        await _read(overview)
        await _read(overview)
        assert listed.call_count == 1
        await _read(overview, admin="admin-2")  # another admin's Gatana view is their own
        assert listed.call_count == 2
        await _read(overview, refresh=True)
        assert listed.call_count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answer", "status"),
    [(401, "unauthorized"), (403, "unauthorized"), (503, "unreachable"), (httpx.ReadTimeout("slow"), "unreachable")],
)
async def test_a_failed_server_list_is_a_status_and_is_not_cached(answer, status):
    overview, _ = _overview()
    with respx.mock() as mock:
        route = mock.get(SERVERS)
        if isinstance(answer, int):
            route.respond(answer)
        else:
            route.side_effect = answer
        result = await _read(overview)
        await _read(overview)
        assert route.call_count == 2  # not cached
    assert not result.available and result.status == status and result.servers == []
    assert result.detail


@pytest.mark.asyncio
async def test_a_failed_access_preview_leaves_every_servers_groups_unknown_not_empty():
    overview, _ = _overview()
    with respx.mock() as mock:
        _servers(mock)
        _previews(mock, {"team-sales": ["id-jira"], "team-eng": 403, "team-fin": []})
        result = await _read(overview)
    assert result.available and result.access_status == "unauthorized" and result.access_detail
    assert all(s.groups is None for s in result.servers)


@pytest.mark.asyncio
async def test_a_refused_preview_names_the_restrictive_profile_and_the_log_names_each_team(caplog):
    overview, _ = _overview()
    with respx.mock() as mock:
        _servers(mock)
        _previews(mock, {"team-sales": ["id-jira"], "team-eng": 403, "team-fin": 401})
        with caplog.at_level("WARNING", logger="console_backend.services.gatana_server_overview"):
            result = await _read(overview)
    assert result.access_detail == (
        "Gatana refused the access preview for 2 of 3 synced groups (HTTP 401, HTTP 403). " + RESTRICTED_HINT
    )
    logged = " ".join(r.getMessage() for r in caplog.records)
    assert "2 of 3 synced groups" in logged and "HTTP 401, HTTP 403" in logged
    assert "(team team-eng): HTTP 403" in logged and "(team team-fin): HTTP 401" in logged
    assert "gatana-token" not in logged

    overview, _ = _overview()
    with respx.mock() as mock, caplog.at_level("WARNING", logger="console_backend.services.gatana_server_overview"):
        mock.get(SERVERS).respond(403)
        result = await _read(overview, admin="admin-2")
    assert result.status == "unauthorized" and result.detail == "Gatana refused the read (HTTP 403)."
    assert "Gatana server list for admin admin-2 failed: HTTP 403 (unauthorized)" in caplog.text


@pytest.mark.asyncio
async def test_the_previews_run_at_bounded_concurrency():
    import asyncio

    teams = [(i, f"g{i}", f"team-{i}") for i in range(12)]
    overview, _ = _overview(teams=teams, concurrency=3)
    running = 0
    peak = 0

    async def answer(request: httpx.Request) -> httpx.Response:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        running -= 1
        return httpx.Response(200, json={"accessibleServerIds": []})

    with respx.mock() as mock:
        _servers(mock)
        mock.get(PREVIEW).mock(side_effect=answer)
        await _read(overview)
    assert peak <= 3


@pytest.mark.asyncio
async def test_without_access_no_preview_is_made():
    overview, reads = _overview()
    with respx.mock() as mock:
        _servers(mock)
        result = await _read(overview, access=False)
        assert all("access-preview" not in str(c.request.url) for c in mock.calls)
    assert reads == [] and result.access_status is None and all(s.groups is None for s in result.servers)


@pytest.mark.asyncio
async def test_no_gatana_token_is_unauthorized_not_an_error():
    overview, _ = _overview()

    async def no_token() -> str:
        raise RuntimeError("no session")

    result = await overview.read(admin_id="a", token_for=no_token, gateway=GATANA, access=True)
    assert not result.available and result.status == "unauthorized"


def test_authorization_maps_onto_the_three_labels():
    assert map_authorization({"method": "none", "credentialsScope": "server"}) == "none"
    assert map_authorization({"method": "oauth", "credentialsScope": "user"}) == "user_login"
    assert map_authorization({"method": "apikey", "credentialsScope": "user"}) == "user_login"
    assert map_authorization({"method": "apikey", "credentialsScope": "server"}) == "shared_key"
    assert map_authorization(None) is None


@pytest.mark.asyncio
async def test_synced_teams_are_the_groups_with_a_remote_id_at_the_gatana_endpoint(
    pg_session, test_admin_user_db
):
    from contextlib import asynccontextmanager

    from sqlalchemy import text

    from console_backend.services.mcp_gateway_server_access_service import McpGatewayServerAccessService

    admin = test_admin_user_db.id
    await pg_session.execute(
        text(
            "INSERT INTO outbound_scim_endpoints "
            "(id, name, endpoint_url, bearer_token, created_by, is_mcp_gateway, enabled) VALUES "
            "(901, 'gatana', 'https://g', 't', :a, true, true), (902, 'other', 'https://o', 't', :a, false, true)"
        ),
        {"a": admin},
    )
    await pg_session.execute(
        text("INSERT INTO user_groups (id, name) VALUES (801, 'sales'), (802, 'eng'), (803, 'gone'), (804, 'unsynced')")
    )
    await pg_session.execute(text("UPDATE user_groups SET deleted_at = NOW() WHERE id = 803"))
    await pg_session.execute(
        text(
            "INSERT INTO outbound_scim_sync_state (endpoint_id, entity_type, entity_id, remote_id) VALUES "
            "(901, 'group', '801', 'team-sales'), (901, 'group', '802', 'team-eng'), "
            "(901, 'group', '803', 'team-gone'), "
            "(902, 'group', '804', 'elsewhere'), (901, 'user', '801', 'not-a-group')"
        )
    )
    await pg_session.commit()

    @asynccontextmanager
    async def factory():
        yield pg_session

    service = McpGatewayServerAccessService()
    service.set_db_session_factory(factory)  # type: ignore[arg-type]
    assert await service.synced_teams() == [(801, "sales", "team-sales"), (802, "eng", "team-eng")]
