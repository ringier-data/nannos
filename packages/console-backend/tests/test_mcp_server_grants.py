"""Resource grants on MCP servers (ADR-0019): who may read, change and remove a server.

The real router runs on a small app against the test database, with an in-memory gateway
(``FakeConnector``) and the principal set the way BearerPrincipalMiddleware or the session
middleware leave it.
"""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import jwt
import pytest
import pytest_asyncio
from fastapi import FastAPI, HTTPException, Request
from fastapi.routing import APIRoute
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

import console_backend.dependencies as deps
from console_backend.config import config
from console_backend.db.session import get_db_session
from console_backend.dependencies import mcp_server_lister, require_admin, require_mcp_server_role
from console_backend.models.service_account import GrantRole, PlatformRole, ServiceAccount
from console_backend.models.user import User, UserRole, UserStatus
from console_backend.repositories.service_account_repository import ResourceGrantRepository
from console_backend.routers import admin_mcp_server_router as routes
from console_backend.services.audit_service import AuditService
from console_backend.services.mcp_server_admin import GatewayServerRecord, McpServerAdminService
from tests.test_connections import _make_service
from tests.test_mcp_server_admin import FakeConnector, _tool_access

NOW = datetime.now(timezone.utc)


def _record(name: str, **o) -> GatewayServerRecord:
    fields = dict(
        gateway="litellm",
        name=name,
        server_id=f"id-{name}",
        url=f"http://{name}/mcp",
        transport="http",
        delegated=False,
        shared_header_names=(),
        display_name=name.title(),
        description=None,
        from_config=False,
    )
    return GatewayServerRecord(**(fields | o))


@pytest.fixture
def connector() -> FakeConnector:
    """crm sends no credential; billing a shared key; notes each user's own sign-in."""
    return FakeConnector(
        [
            _record("crm"),
            _record("billing", shared_header_names=("X-Api-Key",)),
            _record("notes", delegated=True),
        ]
    )


@pytest.fixture
def grants_repo() -> ResourceGrantRepository:
    repo = ResourceGrantRepository()
    repo.set_audit_service(AuditService())
    return repo


@pytest.fixture
def service(pg_session, connector, grants_repo) -> McpServerAdminService:
    return McpServerAdminService(
        connections=_make_service(),
        tool_access=_tool_access(pg_session),
        connectors={"litellm": connector},
        gateway_names=lambda: ["litellm"],
        connections_enabled=lambda: True,
        caller_client_id="agent-console",
        resource_grants=grants_repo,
    )


async def _user(db, uid: str, *, admin: bool = False, service_account: bool = False) -> User:
    await db.execute(
        text(
            "INSERT INTO users (id, sub, email, first_name, last_name, is_administrator, role, status,"
            " is_service_account) VALUES (:id, :sub, '', 'T', 'U', :admin, :role, 'active', :sa)"
        ),
        {"id": uid, "sub": f"sub-{uid}", "admin": admin, "role": "admin" if admin else "member", "sa": service_account},
    )
    await db.commit()
    return User(
        id=uid,
        sub=f"sub-{uid}",
        email="",
        first_name="T",
        last_name="U",
        is_administrator=admin,
        role=UserRole.ADMIN if admin else UserRole.MEMBER,
        status=UserStatus.ACTIVE,
        is_service_account=service_account,
        created_at=NOW,
        updated_at=NOW,
    )


@pytest_asyncio.fixture
async def creator(pg_session) -> User:
    return await _user(pg_session, "grant-admin", admin=True)


async def _account(db, creator: User, uid: str, role: PlatformRole = PlatformRole.NONE) -> tuple[User, ServiceAccount]:
    user = await _user(db, uid, service_account=True)
    pk = (
        await db.execute(
            text(
                "INSERT INTO service_accounts (client_id, name, owner_id, user_id, platform_role, created_by)"
                " VALUES (:cid, :cid, :owner, :uid, :role, :owner) RETURNING id"
            ),
            {"cid": f"sa-{uid}", "owner": creator.id, "uid": uid, "role": role.value},
        )
    ).scalar_one()
    await db.commit()
    account = ServiceAccount(
        id=pk,
        client_id=f"sa-{uid}",
        name=uid,
        owner_id=creator.id,
        platform_role=role,
        enabled=True,
        created_by=creator.id,
        created_at=NOW,
        updated_at=NOW,
    )
    return user, account


async def _grant(db, creator: User, principal_type: str, principal_id: str, role: str, server: str) -> None:
    await db.execute(
        text(
            "INSERT INTO resource_grants (principal_type, principal_id, role, resource_type, resource_id, created_by)"
            " VALUES (:pt, :pid, :role, 'mcp_server', :rid, :by)"
        ),
        {"pt": principal_type, "pid": principal_id, "role": role, "rid": server, "by": creator.id},
    )
    await db.commit()


async def _group(db, name: str, *members: str) -> int:
    gid = (await db.execute(text("INSERT INTO user_groups (name) VALUES (:n) RETURNING id"), {"n": name})).scalar_one()
    for member in members:
        await db.execute(
            text("INSERT INTO user_group_members (user_group_id, user_id) VALUES (:g, :u)"), {"g": gid, "u": member}
        )
    await db.commit()
    return gid


class Who:
    """The principal the next request carries, as the middlewares would leave it."""

    def __init__(self) -> None:
        self.session: User | None = None
        self.account: tuple[User, ServiceAccount] | None = None
        self.admin_mode = False

    def apply(self, request: Request) -> None:
        request.state.user = self.session
        request.state.original_user = None
        request.state.service_account = self.account[1] if self.account else None
        request.state.bearer_user = self.account[0] if self.account else None
        request.state.bearer_azp = self.account[1].client_id if self.account else None
        request.state.cli_admin_user = None
        request.state.cli_user = None
        request.state.admin_channel = None


@pytest_asyncio.fixture
async def http(pg_session, service):
    who = Who()
    app = FastAPI()
    app.state.mcp_server_admin_service = service
    app.state.user_service = MagicMock(get_user_by_sub=AsyncMock(return_value=None))
    app.include_router(routes.router)

    async def db():
        yield pg_session

    app.dependency_overrides[get_db_session] = db

    @app.middleware("http")
    async def principal(request: Request, call_next):
        who.apply(request)
        return await call_next(request)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:

        async def call(method: str, path: str, **kw):
            headers = {"X-Admin-Mode": "true"} if who.admin_mode else {}
            return await client.request(method, f"/api/v1/admin/mcp-servers{path}", headers=headers, **kw)

        yield who, call


# --------------------------------------------------------------------- which route needs what


def _calls(dependant) -> set:
    found = set()
    for dep in dependant.dependencies:
        found.add(dep.call)
        found |= _calls(dep)
    return found


def test_every_route_names_who_may_call_it_and_which_are_public():
    """A new route on the router fails here until it is classified."""
    by_check = {
        routes.viewer: "viewer",
        routes.maintainer: "maintainer",
        routes.owner: "owner",
        require_admin: "admin",
        mcp_server_lister: "grants",
    }
    seen = {}
    for route in routes.router.routes:
        assert isinstance(route, APIRoute)
        checks = {by_check[c] for c in _calls(route.dependant) if c in by_check}
        assert len(checks) == 1, route.path
        (check,) = checks
        for method in route.methods:
            seen[(method, route.path.removeprefix("/api/v1/admin/mcp-servers"))] = (check, "public" in route.tags)
    assert seen == {
        ("GET", ""): ("grants", True),
        ("POST", ""): ("admin", True),
        ("POST", "/discover"): ("admin", True),
        ("POST", "/redirect-uri"): ("admin", True),
        ("GET", "/gatana-servers"): ("admin", False),
        ("GET", "/{name}"): ("viewer", True),
        ("PATCH", "/{name}"): ("maintainer", True),
        ("DELETE", "/{name}"): ("owner", True),
        ("GET", "/{name}/tools"): ("viewer", True),
        ("POST", "/{name}/test"): ("maintainer", True),
        ("PUT", "/{name}/content-logging"): ("admin", False),
        ("DELETE", "/{name}/content-logging"): ("admin", False),
        ("PUT", "/{name}/access/{group_id}"): ("owner", True),
        ("DELETE", "/{name}/access/{group_id}"): ("owner", True),
    }


# --------------------------------------------------------------------- service accounts


@pytest.mark.asyncio
async def test_an_account_without_a_grant_sees_nothing_and_reads_nothing(http, pg_session, creator):
    who, call = http
    who.account = await _account(pg_session, creator, "ci-none")
    listing = await call("GET", "")
    assert listing.status_code == 200 and listing.json()["servers"] == []
    denied = await call("GET", "/crm")
    assert denied.status_code == 403
    assert "viewer" in denied.json()["detail"] and "no role" in denied.json()["detail"]
    # The refusal comes before the lookup: a server that does not exist answers the same.
    assert (await call("GET", "/no-such-server")).status_code == 403


@pytest.mark.asyncio
async def test_a_viewer_reads_its_server_only(http, pg_session, creator):
    who, call = http
    who.account = await _account(pg_session, creator, "ci-viewer")
    await _grant(pg_session, creator, "service_account", str(who.account[1].id), "viewer", "crm")

    assert [s["name"] for s in (await call("GET", "")).json()["servers"]] == ["crm"]
    assert (await call("GET", "/crm")).status_code == 200
    assert (await call("GET", "/crm/tools")).status_code == 200
    assert (await call("GET", "/billing")).status_code == 403
    for method, path, body in (
        ("PATCH", "/crm", {"description": "x"}),
        ("POST", "/crm/test", None),
        ("DELETE", "/crm", None),
        ("PUT", "/crm/access/1", {"tools": None}),
    ):
        refused = await call(method, path, json=body)
        assert refused.status_code == 403, (method, path)
        assert "you hold viewer" in refused.json()["detail"]


@pytest.mark.asyncio
async def test_a_maintainer_changes_details_but_never_credentials(http, pg_session, creator, connector):
    who, call = http
    who.account = await _account(pg_session, creator, "ci-maint")
    await _grant(pg_session, creator, "service_account", str(who.account[1].id), "maintainer", "*")

    assert len((await call("GET", "")).json()["servers"]) == 3  # '*' sees every server
    ok = await call("PATCH", "/crm", json={"description": "CRM", "url": "http://crm-v2/mcp"})
    assert ok.status_code == 200, ok.text
    assert connector.records["crm"].url == "http://crm-v2/mcp"
    assert (await call("POST", "/crm/test")).json()["ok"] is True

    for path, body, field in (
        ("/billing", {"url": "http://elsewhere/mcp"}, "url"),  # the shared key would follow it
        ("/notes", {"url": "http://elsewhere/mcp"}, "url"),  # users' own tokens would follow it
        ("/crm", {"auth": "shared_key", "shared_headers": {"X-Key": "k"}}, "auth, shared_headers"),
        ("/billing", {"shared_headers": {"X-Api-Key": "mine"}}, "shared_headers"),
        ("/notes", {"login": {"auth_mode": "mcp_oauth"}}, "login"),
    ):
        refused = await call("PATCH", path, json=body)
        assert refused.status_code == 403, (path, body)
        assert refused.json()["detail"].startswith(field), refused.json()
        assert "owner" in refused.json()["detail"]
    assert connector.records["billing"].url == "http://billing/mcp"
    assert connector.headers.get("billing") is None  # never touched
    # Unchanged values are not changes.
    same = await call("PATCH", "/billing", json={"auth": "shared_key", "url": "http://billing/mcp"})
    assert same.status_code == 200, same.text

    for method, path, body in (("DELETE", "/crm", None), ("PUT", "/crm/access/1", {"tools": None})):
        assert (await call(method, path, json=body)).status_code == 403
    # Registering and discovery stay with administrators.
    created = await call("POST", "", json={"name": "new", "display_name": "New", "url": "http://new/mcp"})
    assert created.status_code == 403
    assert (await call("POST", "/discover", json={"url": "http://new/mcp"})).status_code == 403


@pytest.mark.asyncio
async def test_an_owner_re_points_manages_access_and_removes(http, pg_session, creator, connector):
    who, call = http
    who.account = await _account(pg_session, creator, "ci-owner")
    sa_id = str(who.account[1].id)
    await _grant(pg_session, creator, "service_account", sa_id, "owner", "billing")
    await _grant(pg_session, creator, "service_account", sa_id, "viewer", "*")
    gid = await _group(pg_session, "Finance")

    moved = await call("PATCH", "/billing", json={"url": "http://billing-v2/mcp"})
    assert moved.status_code == 200, moved.text

    granted = await call("PUT", f"/billing/access/{gid}", json={"tools": ["invoices"]})
    assert granted.status_code == 200, granted.text
    assert granted.json() == {"group_id": gid, "group_name": "Finance", "tools": ["invoices"], "member_count": 0}
    assert (await call("GET", "/billing")).json()["grants"][0]["group_id"] == gid
    assert (await call("PUT", "/billing/access/999999", json={"tools": None})).status_code == 422
    assert (await call("DELETE", f"/billing/access/{gid}")).status_code == 204
    assert (await call("DELETE", f"/billing/access/{gid}")).status_code == 404

    removed = await call("DELETE", "/billing")
    assert removed.status_code == 200 and removed.json()["gateway_removed"] is True
    # The roles on the removed server go with it; those on '*' stay.
    left = (
        await pg_session.execute(
            text("SELECT resource_id, role FROM resource_grants WHERE principal_id = :p"), {"p": sa_id}
        )
    ).all()
    assert [tuple(r) for r in left] == [("*", "viewer")]


@pytest.mark.asyncio
async def test_roles_stay_while_the_gateway_keeps_a_server(http, pg_session, creator, connector):
    """A removal the gateway refused is retried by the same owner, who must still hold the role."""
    who, call = http
    who.account = await _account(pg_session, creator, "ci-retry")
    await _grant(pg_session, creator, "service_account", str(who.account[1].id), "owner", "crm")
    connector.fail.add("delete")
    first = await call("DELETE", "/crm")
    assert first.json()["gateway_removed"] is False
    connector.fail.clear()
    assert (await call("DELETE", "/crm")).json()["gateway_removed"] is True
    assert (await pg_session.execute(text("SELECT COUNT(*) FROM resource_grants"))).scalar_one() == 0


@pytest.mark.asyncio
async def test_an_editor_account_is_an_administrator_here(http, pg_session, creator):
    who, call = http
    who.account = await _account(pg_session, creator, "ci-editor", PlatformRole.EDITOR)
    assert len((await call("GET", "")).json()["servers"]) == 3
    created = await call("POST", "", json={"name": "fresh", "display_name": "Fresh", "url": "http://fresh/mcp"})
    assert created.status_code == 201, created.text
    assert (await call("PATCH", "/billing", json={"url": "http://x/mcp"})).status_code == 200
    assert (await call("DELETE", "/fresh")).status_code == 200


@pytest.mark.asyncio
async def test_a_disabled_accounts_grants_count_for_nothing(http, pg_session, creator):
    who, call = http
    who.account = await _account(pg_session, creator, "ci-off")
    await _grant(pg_session, creator, "service_account", str(who.account[1].id), "owner", "*")
    await pg_session.execute(
        text("UPDATE service_accounts SET enabled = FALSE WHERE id = :i"), {"i": who.account[1].id}
    )
    await pg_session.commit()
    assert (await call("GET", "/crm")).status_code == 403


# --------------------------------------------------------------------- people


@pytest.mark.asyncio
async def test_a_person_in_the_browser_acts_by_their_groups_grant(http, pg_session, creator):
    who, call = http
    who.session = await _user(pg_session, "person-1")
    gid = await _group(pg_session, "Ops", "person-1")
    await _grant(pg_session, creator, "group", str(gid), "maintainer", "crm")

    assert [s["name"] for s in (await call("GET", "")).json()["servers"]] == ["crm"]
    assert (await call("PATCH", "/crm", json={"description": "ops"})).status_code == 200
    assert (await call("GET", "/notes")).status_code == 403


@pytest.mark.asyncio
async def test_an_administrator_outside_admin_mode_acts_by_grants(http, pg_session, creator):
    """Admin mode is the browser's toggle: without it an administrator is a plain user here."""
    who, call = http
    who.session = creator
    assert (await call("GET", "/crm")).status_code == 403
    who.admin_mode = True
    assert (await call("GET", "/crm")).status_code == 200


@pytest.mark.asyncio
async def test_nobody_signed_in_is_401(http):
    _, call = http
    assert (await call("GET", "")).status_code == 401
    assert (await call("GET", "/crm")).status_code == 401


# --------------------------------------------------------------------- Bearer people (CLI)


def _bearer_request(token_claims: dict | None, person: User | None, *, cli_admin: User | None = None) -> MagicMock:
    request = MagicMock()
    request.state.user = None
    request.state.original_user = None
    request.state.service_account = None
    request.state.bearer_user = None
    request.state.cli_admin_user = cli_admin
    request.state.cli_admin_auth_time = None
    request.state.cli_user = None
    request.state.admin_channel = None
    request.headers = {"Authorization": "Bearer x.y.z"}
    request.app.state.user_service = MagicMock(get_user_by_sub=AsyncMock(return_value=person))
    return request


def _cli_claims(**o) -> dict:
    return {
        "sub": "sub-cli-person",
        "azp": "nannos-cli",
        "sid": "s-1",
        "typ": "Bearer",
        "scope": "openid profile email",
        "preferred_username": "person",
        "aud": ["agent-console"],
    } | o


@pytest.fixture
def cli_config(monkeypatch):
    monkeypatch.setattr(config.oidc, "client_id", "agent-console")
    monkeypatch.setattr(config.oidc, "cli_client_id", "nannos-cli")
    monkeypatch.setattr(config.oidc, "bearer_audience_mode", "enforce")


@pytest.mark.asyncio
async def test_a_plain_cli_login_acts_by_its_persons_grants_on_the_cli_channel(
    monkeypatch, cli_config, pg_session, creator
):
    person = await _user(pg_session, "cli-person")
    await _grant(pg_session, creator, "user", person.id, "maintainer", "crm")
    monkeypatch.setattr(deps, "get_token_claims_from_request", AsyncMock(return_value=_cli_claims()))
    request = _bearer_request(_cli_claims(), person)

    caller = await require_mcp_server_role(GrantRole.MAINTAINER)("crm", request, pg_session)
    assert caller.user is person and caller.role is GrantRole.MAINTAINER
    assert request.state.cli_user is person and request.state.admin_channel == "cli"  # audited


@pytest.mark.parametrize(
    "claims",
    [
        pytest.param(_cli_claims(azp="agent-console"), id="broker-minted"),
        pytest.param(_cli_claims(azp="cockpit-backend"), id="another-client"),
        pytest.param(_cli_claims(aud=["cockpit-backend"]), id="another-audience"),
        pytest.param(_cli_claims(sid=None, preferred_username="service-account-nannos-cli"), id="client-credentials"),
    ],
)
@pytest.mark.asyncio
async def test_a_token_another_client_holds_never_carries_its_persons_grants(
    monkeypatch, cli_config, pg_session, creator, claims
):
    """A grant is the person's, not every client's that holds one of their tokens."""
    claims = {k: v for k, v in claims.items() if v is not None}
    person = await _user(pg_session, "held-person")
    await _grant(pg_session, creator, "user", person.id, "owner", "*")
    monkeypatch.setattr(deps, "get_token_claims_from_request", AsyncMock(return_value=claims))
    with pytest.raises(HTTPException) as refused:
        await require_mcp_server_role(GrantRole.VIEWER)("crm", _bearer_request(claims, person), pg_session)
    assert refused.value.status_code == 401


@pytest.mark.asyncio
async def test_a_stale_cli_admin_elevation_falls_back_to_grants_or_says_how_to_renew(
    monkeypatch, cli_config, pg_session, creator
):
    admin = await _user(pg_session, "stale-admin", admin=True)
    request = _bearer_request(None, admin, cli_admin=admin)
    request.state.cli_admin_auth_time = 1  # signed in long ago
    with pytest.raises(HTTPException) as refused:
        await require_mcp_server_role(GrantRole.VIEWER)("crm", request, pg_session)
    assert refused.value.status_code == 401 and "nannos auth login --admin" in refused.value.detail

    await _grant(pg_session, creator, "user", admin.id, "viewer", "crm")
    request = _bearer_request(None, admin, cli_admin=admin)
    request.state.cli_admin_auth_time = 1
    caller = await require_mcp_server_role(GrantRole.VIEWER)("crm", request, pg_session)
    assert caller.role is GrantRole.VIEWER and request.state.admin_channel == "cli"


@pytest.mark.asyncio
async def test_a_maintainer_may_not_re_point_a_server_whose_gateway_holds_a_credential(
    http, pg_session, creator, connector
):
    """A server registered at the gateway itself with a bearer token reads as auth "none" in
    Nannos's view; the URL guard must still refuse to send that token elsewhere."""
    who, call = http
    connector.records["vault"] = _record("vault", auth_type="bearer_token")
    who.account = await _account(pg_session, creator, "ci-vault")
    await _grant(pg_session, creator, "service_account", str(who.account[1].id), "maintainer", "vault")
    refused = await call("PATCH", "/vault", json={"url": "http://elsewhere/mcp"})
    assert refused.status_code == 403 and refused.json()["detail"].startswith("url")
    assert connector.records["vault"].url == "http://vault/mcp"


def test_a_login_sent_back_unchanged_is_not_a_change():
    """ADR-0019: a value equal to the stored one is not a change (an API client PATCHing the
    full state it read back)."""
    from types import SimpleNamespace

    from console_backend.models.mcp_server_admin import GatewayMcpServerLogin
    from console_backend.services.mcp_server_admin import _login_changes

    stored = SimpleNamespace(
        auth_mode="preregistered",
        resource_url=None,
        client_id="nannos",
        authorize_url="https://as/authorize",
        token_url="https://as/token",
        revocation_url=None,
        token_endpoint_auth_method="client_secret_post",
        scopes=["repo"],
    )
    same = GatewayMcpServerLogin(
        auth_mode="preregistered", client_id="nannos", token_url="https://as/token", scopes=["repo"]
    )
    assert _login_changes(same, stored) is False
    assert _login_changes(same.model_copy(update={"scopes": ["repo", "org"]}), stored) is True
    assert _login_changes(same.model_copy(update={"client_secret": "s"}), stored) is True
    assert _login_changes(same, None) is True
    # Clearing a field is a change: a maintainer must not drop the revocation URL with a null.
    stored.revocation_url = "https://as/revoke"
    assert _login_changes(GatewayMcpServerLogin.model_validate({**same.model_dump(exclude_unset=True), "revocation_url": None}), stored) is True


@pytest.mark.asyncio
async def test_a_new_server_does_not_inherit_the_roles_left_on_its_name(service, pg_session, creator, grants_repo):
    """A server that left its gateway some other way than a console removal left its roles;
    one registered under the same name starts without them."""
    from console_backend.models.mcp_server_admin import GatewayMcpServerCreate
    from console_backend.models.service_account import ResourceType

    await _grant(pg_session, creator, "user", "someone", "owner", "reborn")
    await _grant(pg_session, creator, "user", "someone", "viewer", "*")
    await service.create(
        pg_session, creator, GatewayMcpServerCreate(name="reborn", display_name="Reborn", url="http://reborn/mcp")
    )
    assert await grants_repo.list(pg_session, resource_type=ResourceType.MCP_SERVER, resource_id="reborn") == []
    assert len(await grants_repo.list(pg_session, resource_type=ResourceType.MCP_SERVER, resource_id="*")) == 1


@pytest.mark.asyncio
async def test_an_administrator_on_a_plain_cli_login_is_told_to_elevate_not_shown_nothing(
    monkeypatch, cli_config, pg_session
):
    """Without grants, an administrator's plain CLI login used to get 200 {servers: []}."""
    admin = await _user(pg_session, "cli-admin", admin=True)
    monkeypatch.setattr(deps, "get_token_claims_from_request", AsyncMock(return_value=_cli_claims()))
    request = _bearer_request(_cli_claims(), admin)
    request.headers = {"Authorization": f"Bearer {jwt.encode(_cli_claims(), 'k' * 32, algorithm='HS256')}"}
    with pytest.raises(HTTPException) as exc:
        await mcp_server_lister(request, pg_session)
    assert exc.value.status_code == 403 and "--admin" in exc.value.detail


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["gatana-servers", "console", "discover", "redirect-uri"])
async def test_a_reserved_name_is_refused(service, pg_session, creator, connector, name):
    """GET /mcp-servers/gatana-servers is the Gatana list, declared before /{name}: a server of that
    name would never be read. A server named console would be dropped by every agent."""
    from console_backend.models.mcp_server_admin import GatewayMcpServerCreate
    from console_backend.services.mcp_server_admin import McpServerAdminError

    with pytest.raises(McpServerAdminError) as exc:
        await service.create(
            pg_session, creator, GatewayMcpServerCreate(name=name, display_name="X", url="http://x/mcp")
        )
    assert exc.value.status_code == 422 and "reserved" in exc.value.detail
    assert name not in connector.records


@pytest.mark.asyncio
async def test_a_delegated_server_without_a_login_here_takes_a_description_edit(service, pg_session, creator):
    """Its login was removed (or it was registered outside the console): editing its
    description must work, not crash on the missing login."""
    from console_backend.models.mcp_server_admin import GatewayMcpServerUpdate

    updated = await service.update(pg_session, creator, "notes", GatewayMcpServerUpdate(description="Notes"))
    assert updated.name == "notes" and updated.auth == "user_login"  # saved, no 500
