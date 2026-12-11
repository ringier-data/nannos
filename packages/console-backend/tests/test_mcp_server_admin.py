"""Registering MCP servers at a gateway from the console (ADR-0018, the "MCP Servers" page).

The LiteLLM connector runs against a respx-mocked proxy through the real key client; the
service runs against the test database with an in-memory connector, so what is left behind
after a failed step can be checked.
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from dataclasses import replace
from unittest.mock import MagicMock

import pytest
import pytest_asyncio
import respx
from sqlalchemy import text

from console_backend.models.mcp_server_admin import (
    GatewayMcpServerCreate,
    GatewayMcpServerLogin,
    GatewayMcpServerUpdate,
)
from console_backend.repositories.tool_access_repository import (
    GroupToolGrantRepository,
    UserGatewayKeyRepository,
)
from console_backend.services.audit_service import AuditService
from console_backend.services.litellm_key_client import (
    LiteLLMKeyClient,
    LiteLLMProxyError,
)
from console_backend.services.mcp_server_admin import (
    GatewayServerRecord,
    GatewayServerSpec,
    LiteLLMServerAdmin,
    McpServerAdminError,
    McpServerAdminService,
)
from console_backend.services.tool_access_service import ToolAccessService
from tests.test_connections import AS, _add_user, _make_service
from tests.test_tool_access import FakeCrypto, FakeProxy

PROXY = "http://proxy.test"


# --------------------------------------------------------------------- the LiteLLM connector


def _connector() -> LiteLLMServerAdmin:
    return LiteLLMServerAdmin(client=LiteLLMKeyClient(base_url=PROXY, master_key="mk-test"))


ROWS = [
    {
        "server_id": "id-1",
        "server_name": "crm_api",
        "url": "http://crm/mcp",
        "transport": "http",
        "auth_type": None,
        "static_headers": {"X-Api-Key": "s3cret"},
        "mcp_info": {"display_name": "CRM"},
        "description": "the crm",
        "is_config": False,
    },
    {
        "server_id": "id-2",
        "server_name": "demo_oauth",
        "url": "http://d/mcp",
        "auth_type": "oauth_delegate",
        "is_config": True,
    },
]


@pytest.mark.asyncio
async def test_listing_maps_names_and_never_carries_header_values():
    with respx.mock(base_url=PROXY) as mock:
        route = mock.get("/v1/mcp/server").respond(200, json=ROWS)
        records = await _connector().list()
    assert route.calls[0].request.headers["authorization"] == "Bearer mk-test"
    crm, demo = records
    assert (
        crm.name,
        crm.server_id,
        crm.shared_header_names,
        crm.display_name,
        crm.from_config,
    ) == (
        "crm-api",
        "id-1",
        ("X-Api-Key",),
        "CRM",
        False,
    )
    assert "s3cret" not in repr(crm)
    assert (demo.name, demo.delegated, demo.from_config) == ("demo-oauth", True, True)


@pytest.mark.asyncio
async def test_create_folds_the_name_and_sets_delegation_and_headers():
    spec = GatewayServerSpec(
        name="crm-api",
        display_name="CRM",
        description=None,
        url="http://crm/mcp",
        transport="http",
        delegated=True,
        shared_headers=None,
    )
    with respx.mock(base_url=PROXY) as mock:
        route = mock.post("/v1/mcp/server").respond(200, json={**ROWS[0], "auth_type": "oauth_delegate"})
        record = await _connector().create(spec)
    body = json.loads(route.calls[0].request.content)
    assert body["server_name"] == "crm_api" and body["auth_type"] == "oauth_delegate"
    assert body["transport"] == "http" and body["mcp_info"] == {"display_name": "CRM"}
    assert "static_headers" not in body
    assert record.server_id == "id-1"


@pytest.mark.asyncio
async def test_update_is_partial_and_keeps_headers_unless_given():
    record = GatewayServerRecord(
        gateway="litellm",
        name="crm-api",
        server_id="id-1",
        url="http://crm/mcp",
        transport="http",
        delegated=False,
        shared_header_names=("X-Api-Key",),
        display_name="CRM",
        description=None,
        from_config=False,
    )
    spec = GatewayServerSpec(
        name="crm-api",
        display_name=None,
        description=None,
        url="http://crm2/mcp",
        transport=None,
        delegated=None,
    )
    with respx.mock(base_url=PROXY) as mock:
        route = mock.put("/v1/mcp/server").respond(200, json=ROWS[0])
        await _connector().update(record, spec)
    assert json.loads(route.calls[0].request.content) == {
        "server_id": "id-1",
        "url": "http://crm2/mcp",
    }


@pytest.mark.asyncio
async def test_clearing_the_shared_headers_sends_an_empty_object_not_null():
    """LiteLLM's database refuses ``static_headers: null`` (a 500 from Prisma)."""
    spec = GatewayServerSpec(
        name="crm-api",
        display_name=None,
        description=None,
        url=None,
        transport=None,
        delegated=False,
        shared_headers={},
    )
    with respx.mock(base_url=PROXY) as mock:
        route = mock.put("/v1/mcp/server").respond(200, json=ROWS[0])
        await _connector().update(await _record(), spec)
    body = json.loads(route.calls[0].request.content)
    assert body["static_headers"] == {} and body["auth_type"] is None


@pytest.mark.asyncio
async def test_delete_tolerates_a_server_already_gone():
    record = replace(await _record(), server_id="gone")
    with respx.mock(base_url=PROXY) as mock:
        mock.delete("/v1/mcp/server/gone").respond(404, json={"detail": "not found"})
        await _connector().delete(record)


async def _record() -> GatewayServerRecord:
    return GatewayServerRecord(
        gateway="litellm",
        name="crm-api",
        server_id="id-1",
        url=None,
        transport=None,
        delegated=True,
        shared_header_names=(),
        display_name=None,
        description=None,
        from_config=False,
    )


@pytest.mark.asyncio
async def test_list_tools_forwards_the_upstream_credential_and_strips_the_prefix():
    connector = _connector()
    headers = connector.upstream_credential_headers("crm-api", "up-1")
    assert headers == {"x-mcp-crm_api-authorization": "Bearer up-1"}
    with respx.mock(base_url=PROXY) as mock:
        route = mock.get("/mcp-rest/tools/list").respond(
            200,
            json={
                "tools": [{"name": "crm_api-search", "description": "Search"}],
                "error": None,
            },
        )
        tools = await connector.list_tools(await _record(), headers)
    request = route.calls[0].request
    assert request.url.params["server_id"] == "id-1"
    assert request.headers["x-mcp-crm_api-authorization"] == "Bearer up-1"
    assert request.headers["authorization"] == "Bearer mk-test"  # never replaced
    assert [(t.name, t.description) for t in tools] == [("search", "Search")]


# --------------------------------------------------------------------- the service


class FakeConnector:
    """A gateway in memory: its servers, what was asked, and failures on demand."""

    gateway = "litellm"

    def __init__(self, records: list[GatewayServerRecord] | None = None) -> None:
        self.records = {r.name: r for r in records or []}
        self.headers: dict[str, dict[str, str]] = {}
        self.calls: list[tuple[str, str]] = []
        self.fail: set[str] = set()
        self.tools_seen_headers: dict[str, str] | None = None

    async def list(self):
        return list(self.records.values())

    async def create(self, spec: GatewayServerSpec):
        self.calls.append(("create", spec.name))
        if "create" in self.fail:
            raise LiteLLMProxyError("LiteLLM /v1/mcp/server answered 400", 400)
        record = GatewayServerRecord(
            gateway="litellm",
            name=spec.name,
            server_id=f"id-{spec.name}",
            url=spec.url,
            transport=spec.transport,
            delegated=bool(spec.delegated),
            shared_header_names=tuple(sorted(spec.shared_headers or {})),
            display_name=spec.display_name,
            description=spec.description,
            from_config=False,
        )
        self.records[spec.name] = record
        self.headers[spec.name] = dict(spec.shared_headers or {})
        return record

    async def update(self, record, spec):
        self.calls.append(("update", spec.name))
        updated = replace(
            record,
            url=spec.url or record.url,
            delegated=record.delegated if spec.delegated is None else spec.delegated,
            display_name=spec.display_name or record.display_name,
        )
        if spec.shared_headers is not None:
            self.headers[spec.name] = dict(spec.shared_headers)
            updated = replace(updated, shared_header_names=tuple(sorted(spec.shared_headers)))
        self.records[spec.name] = updated
        return updated

    async def delete(self, record):
        self.calls.append(("delete", record.name))
        if "delete" in self.fail:
            raise LiteLLMProxyError("LiteLLM down")
        self.records.pop(record.name, None)

    async def list_tools(self, record, upstream_headers):
        from console_backend.models.mcp_server_admin import GatewayMcpServerTool

        self.tools_seen_headers = upstream_headers
        return [GatewayMcpServerTool(name="whoami")]

    def upstream_credential_headers(self, name, token):
        return {f"x-mcp-{name.replace('-', '_')}-authorization": f"Bearer {token}"}


def _tool_access(pg_session) -> ToolAccessService:
    audit = AuditService()
    grants = GroupToolGrantRepository()
    grants.set_audit_service(audit)

    @asynccontextmanager
    async def same_session():
        yield pg_session

    return ToolAccessService(
        grants=grants,
        keys=UserGatewayKeyRepository(),
        audit_service=audit,
        crypto=FakeCrypto(),
        proxy=FakeProxy(),
        server_names={},
        cache_seconds=60,
        session_factory=same_session,
    )


@pytest.fixture
def connector() -> FakeConnector:
    return FakeConnector(
        [
            GatewayServerRecord(
                gateway="litellm",
                name="from-file",
                server_id="cfg-1",
                url="http://file/mcp",
                transport="http",
                delegated=False,
                shared_header_names=(),
                display_name=None,
                description=None,
                from_config=True,
            )
        ]
    )


@pytest.fixture
def admin_service(pg_session, connector) -> McpServerAdminService:
    return McpServerAdminService(
        connections=_make_service(),
        tool_access=_tool_access(pg_session),
        connectors={"litellm": connector},
        gateway_names=lambda: ["gatana", "litellm"],
        connections_enabled=lambda: True,
        caller_client_id="agent-console",
    )


@pytest_asyncio.fixture
async def admin(pg_session):
    return await _add_user(pg_session, "msa-admin")


@pytest_asyncio.fixture
async def group(pg_session) -> int:
    gid = (await pg_session.execute(text("INSERT INTO user_groups (name) VALUES ('Sales') RETURNING id"))).scalar_one()
    await pg_session.commit()
    return gid


LOGIN = GatewayMcpServerLogin(
    auth_mode="preregistered",
    client_id="nannos",
    client_secret="client-s3cret",
    authorize_url=f"{AS}/authorize",
    token_url=f"{AS}/token",
    revocation_url=f"{AS}/revoke",
)


@pytest.mark.asyncio
async def test_gateways_say_which_accept_registrations(admin_service):
    assert [(g.name, g.supports_admin) for g in admin_service.gateways()] == [
        ("gatana", False),
        ("litellm", True),
    ]


@pytest.mark.asyncio
async def test_a_server_without_login_is_registered_and_granted(admin_service, pg_session, admin, group, connector):
    body = GatewayMcpServerCreate(
        name="hello-db",
        display_name="Hello",
        url="http://h/mcp",
        grants=[{"group_id": group}],
    )
    server = await admin_service.create(pg_session, admin, body)
    assert (server.name, server.auth, server.source, server.editable) == (
        "hello-db",
        "none",
        "console",
        True,
    )
    assert [(g.group_id, g.group_name, g.tools) for g in server.grants] == [(group, "Sales", None)]
    assert server.login is None
    assert connector.records["hello-db"].delegated is False


@pytest.mark.asyncio
async def test_a_per_user_login_creates_the_connection_server(admin_service, pg_session, admin, connector):
    body = GatewayMcpServerCreate(
        name="crm",
        display_name="CRM",
        url="http://c/mcp",
        auth="user_login",
        login=LOGIN,
    )
    server = await admin_service.create(pg_session, admin, body)
    assert server.auth == "user_login" and connector.records["crm"].delegated is True
    assert server.login is not None and server.login.has_client_secret and server.login.revocation_url
    assert "client-s3cret" not in server.model_dump_json()


@pytest.mark.asyncio
async def test_a_shared_key_goes_to_the_gateway_only(admin_service, pg_session, admin, connector):
    body = GatewayMcpServerCreate(
        name="search",
        display_name="Search",
        url="http://s/mcp",
        auth="shared_key",
        shared_headers={"X-Key": "k-1"},
    )
    server = await admin_service.create(pg_session, admin, body)
    assert server.auth == "shared_key" and server.shared_header_names == ["X-Key"]
    assert connector.headers["search"] == {"X-Key": "k-1"}
    assert "k-1" not in server.model_dump_json()


@pytest.mark.asyncio
async def test_a_bad_header_value_is_named_without_its_value(admin_service, pg_session, admin):
    body = GatewayMcpServerCreate(
        name="search",
        display_name="S",
        url="http://s/mcp",
        auth="shared_key",
        shared_headers={"X-Key": "a\nb"},
    )
    with pytest.raises(McpServerAdminError) as exc:
        await admin_service.create(pg_session, admin, body)
    assert exc.value.status_code == 422 and "X-Key" in exc.value.detail and "a\nb" not in exc.value.detail


@pytest.mark.asyncio
async def test_a_name_the_gateway_already_serves_is_refused(admin_service, pg_session, admin, connector):
    """LiteLLM would accept it and silently keep serving the config-file server."""
    with pytest.raises(McpServerAdminError) as exc:
        await admin_service.create(
            pg_session,
            admin,
            GatewayMcpServerCreate(name="from-file", display_name="X", url="http://x/mcp"),
        )
    assert exc.value.status_code == 409
    assert ("create", "from-file") not in connector.calls


@pytest.mark.asyncio
async def test_a_failed_nannos_step_removes_the_gateway_server_again(
    admin_service, pg_session, admin, connector, monkeypatch
):
    async def refuse(*args, **kwargs):
        raise ValueError("grant refused")

    monkeypatch.setattr(admin_service._tool_access, "put_grant", refuse)
    gid = (await pg_session.execute(text("INSERT INTO user_groups (name) VALUES ('G') RETURNING id"))).scalar_one()
    body = GatewayMcpServerCreate(
        name="crm",
        display_name="CRM",
        url="http://c/mcp",
        auth="user_login",
        login=LOGIN,
        grants=[{"group_id": gid}],
    )
    with pytest.raises(McpServerAdminError) as exc:
        await admin_service.create(pg_session, admin, body)
    assert exc.value.status_code == 409
    assert "crm" not in connector.records and ("delete", "crm") in connector.calls
    leftover = await pg_session.execute(text("SELECT count(*) FROM connection_servers WHERE server = 'crm'"))
    assert leftover.scalar_one() == 0


@pytest.mark.asyncio
async def test_unknown_groups_are_refused_before_anything_is_written(admin_service, pg_session, admin, connector):
    with pytest.raises(McpServerAdminError) as exc:
        await admin_service.create(
            pg_session,
            admin,
            GatewayMcpServerCreate(
                name="x",
                display_name="X",
                url="http://x/mcp",
                grants=[{"group_id": 999999}],
            ),
        )
    assert exc.value.status_code == 422 and connector.calls == []


@pytest.mark.asyncio
async def test_switching_to_a_per_user_login_and_back(admin_service, pg_session, admin, connector):
    await admin_service.create(
        pg_session,
        admin,
        GatewayMcpServerCreate(name="crm", display_name="CRM", url="http://c/mcp"),
    )
    server = await admin_service.update(
        pg_session, admin, "crm", GatewayMcpServerUpdate(auth="user_login", login=LOGIN)
    )
    assert server.auth == "user_login" and server.login is not None and connector.records["crm"].delegated
    server = await admin_service.update(pg_session, admin, "crm", GatewayMcpServerUpdate(auth="none"))
    assert server.auth == "none" and server.login is None and not connector.records["crm"].delegated


@pytest.mark.asyncio
async def test_an_update_cannot_carry_grants(admin_service, pg_session, admin, group):
    """A details or login edit must never rewrite access: grants on an update are refused,
    naming the field, and the server's grants stay as they were."""
    await admin_service.create(
        pg_session,
        admin,
        GatewayMcpServerCreate(name="crm", display_name="CRM", url="http://c/mcp", grants=[{"group_id": group}]),
    )
    with pytest.raises(McpServerAdminError) as e:
        await admin_service.update(
            pg_session, admin, "crm", GatewayMcpServerUpdate(grants=[{"group_id": 99, "tools": ["x"]}])
        )
    assert e.value.status_code == 422 and e.value.detail.startswith("grants:") and "99" not in e.value.detail
    server = await admin_service.update(pg_session, admin, "crm", GatewayMcpServerUpdate(description="new"))
    assert [g.group_id for g in server.grants] == [group]
    assert "grants" not in GatewayMcpServerUpdate.model_json_schema()["properties"]


@pytest.mark.asyncio
async def test_delete_withdraws_access_and_the_login_then_removes_the_server(
    admin_service, pg_session, admin, group, connector
):
    await admin_service.create(
        pg_session,
        admin,
        GatewayMcpServerCreate(
            name="crm",
            display_name="CRM",
            url="http://c/mcp",
            auth="user_login",
            login=LOGIN,
            grants=[{"group_id": group}],
        ),
    )
    removal = await admin_service.delete(pg_session, admin, "crm")
    assert (removal.groups_withdrawn, removal.signins_deleted, removal.gateway_removed) == (1, 0, True)
    assert "crm" not in connector.records
    grants = await pg_session.execute(text("SELECT count(*) FROM group_tool_grants WHERE server = 'crm'"))
    logins = await pg_session.execute(text("SELECT count(*) FROM connection_servers WHERE server = 'crm'"))
    assert grants.scalar_one() == 0 and logins.scalar_one() == 0


@pytest.mark.asyncio
async def test_a_gateway_failure_on_delete_can_be_retried(admin_service, pg_session, admin, group, connector):
    await admin_service.create(
        pg_session,
        admin,
        GatewayMcpServerCreate(
            name="crm",
            display_name="CRM",
            url="http://c/mcp",
            grants=[{"group_id": group}],
        ),
    )
    connector.fail.add("delete")
    partial = await admin_service.delete(pg_session, admin, "crm")
    assert partial.groups_withdrawn == 1 and not partial.gateway_removed and "refused" in partial.gateway_error
    assert "crm" in connector.records
    connector.fail.clear()
    retried = await admin_service.delete(pg_session, admin, "crm")
    assert retried.gateway_removed and retried.groups_withdrawn == 0
    assert "crm" not in connector.records


@pytest.mark.asyncio
async def test_config_file_servers_are_read_only(admin_service, pg_session, admin):
    with pytest.raises(McpServerAdminError) as exc:
        await admin_service.delete(pg_session, admin, "from-file")
    assert exc.value.status_code == 409


@pytest.mark.asyncio
async def test_testing_a_per_user_server_asks_the_admin_to_connect_first(admin_service, pg_session, admin, connector):
    await admin_service.create(
        pg_session,
        admin,
        GatewayMcpServerCreate(
            name="crm",
            display_name="CRM",
            url="http://c/mcp",
            auth="user_login",
            login=LOGIN,
        ),
    )
    result = await admin_service.test(pg_session, admin, "crm")
    assert (
        result.ok is False and result.needs_login and result.connect_url.endswith("/api/v1/connections/crm/authorize")
    )
    assert connector.tools_seen_headers is None


@pytest.mark.asyncio
async def test_testing_a_server_without_login_lists_its_tools(admin_service, pg_session, admin, connector):
    await admin_service.create(
        pg_session,
        admin,
        GatewayMcpServerCreate(name="hello", display_name="H", url="http://h/mcp"),
    )
    result = await admin_service.test(pg_session, admin, "hello")
    assert result.ok and [t.name for t in result.tools] == ["whoami"] and connector.tools_seen_headers == {}


def test_a_name_with_underscore_is_refused():
    """``_`` would not survive LiteLLM's ``-``/``_`` folding."""
    with pytest.raises(ValueError):
        GatewayMcpServerCreate(name="crm_api", display_name="X", url="http://x/mcp")


def test_shared_header_values_are_not_echoed_by_validation():
    """A wrong type must not come back in a 422: the field is typed loosely and checked in code."""
    body = GatewayMcpServerCreate(
        name="s",
        display_name="S",
        url="http://s/mcp",
        auth="shared_key",
        shared_headers={"K": 123},
    )
    assert body.shared_headers == {"K": 123}


# --------------------------------------------------------------------- mcp_oauth checked at save


GH_MCP = "https://api.mcp.example.com/mcp/"
GH_AS = "https://login.example.com/login/oauth"


def _mock_github_like(mock, *, registration: bool) -> None:
    mock.get("https://api.mcp.example.com/.well-known/oauth-protected-resource/mcp").respond(
        200, json={"resource": GH_MCP, "authorization_servers": [GH_AS]}
    )
    metadata = {
        "issuer": GH_AS,
        "authorization_endpoint": f"{GH_AS}/authorize",
        "token_endpoint": f"{GH_AS}/access_token",
    }
    if registration:
        metadata["registration_endpoint"] = f"{GH_AS}/register"
    mock.get("https://login.example.com/.well-known/oauth-authorization-server/login/oauth").respond(200, json=metadata)


MCP_OAUTH = GatewayMcpServerLogin(auth_mode="mcp_oauth", resource_url=GH_MCP)


@pytest.fixture
def with_redirect(admin_service, monkeypatch):
    from console_backend.config import config

    monkeypatch.setattr(config, "frontend_url", "https://console.example.test")
    return admin_service


@pytest.mark.asyncio
async def test_mcp_oauth_without_registration_is_refused_at_save_with_the_redirect_uri(
    with_redirect, pg_session, admin, connector
):
    body = GatewayMcpServerCreate(name="github", display_name="GitHub", url=GH_MCP, auth="user_login", login=MCP_OAUTH)
    with respx.mock(assert_all_called=False) as mock:
        _mock_github_like(mock, registration=False)
        with pytest.raises(McpServerAdminError) as exc:
            await with_redirect.create(pg_session, admin, body)
    assert exc.value.status_code == 422 and exc.value.detail.startswith("login.auth_mode:")
    assert "automatic client registration" in exc.value.detail
    assert "https://console.example.test/api/v1/connections/callback/cs_" in exc.value.detail
    assert "github/callback" not in exc.value.detail
    assert connector.calls == []  # nothing registered at the gateway


@pytest.mark.asyncio
async def test_a_reserved_redirect_uri_becomes_the_logins_and_is_shown_in_a_refusal(
    with_redirect, pg_session, admin
):
    """The wizard shows the reserved URI before the server exists (to copy into a provider's
    OAuth app) and sends its id: the login keeps exactly that URI."""
    reserved = with_redirect.reserve_redirect_uri()
    assert reserved.redirect_uri == f"https://console.example.test/api/v1/connections/callback/{reserved.callback_id}"
    login = MCP_OAUTH.model_copy(update={"callback_id": reserved.callback_id})
    body = GatewayMcpServerCreate(name="github", display_name="GitHub", url=GH_MCP, auth="user_login", login=login)
    with respx.mock(assert_all_called=False) as mock:
        _mock_github_like(mock, registration=False)
        with pytest.raises(McpServerAdminError) as exc:
            await with_redirect.create(pg_session, admin, body)
    assert reserved.redirect_uri in exc.value.detail
    with respx.mock(assert_all_called=False) as mock:
        _mock_github_like(mock, registration=True)
        server = await with_redirect.create(pg_session, admin, body)
    assert server.login is not None and server.login.redirect_uri == reserved.redirect_uri
    # Never two reservations alike.
    assert with_redirect.reserve_redirect_uri().callback_id != reserved.callback_id


@pytest.mark.asyncio
async def test_mcp_oauth_with_registration_is_saved(with_redirect, pg_session, admin):
    body = GatewayMcpServerCreate(name="github", display_name="GitHub", url=GH_MCP, auth="user_login", login=MCP_OAUTH)
    with respx.mock(assert_all_called=False) as mock:
        _mock_github_like(mock, registration=True)
        server = await with_redirect.create(pg_session, admin, body)
    assert server.login is not None and server.login.auth_mode == "mcp_oauth"


@pytest.mark.asyncio
async def test_test_shows_why_users_cannot_connect(with_redirect, pg_session, admin, monkeypatch):
    with respx.mock(assert_all_called=False) as mock:
        _mock_github_like(mock, registration=True)
        await with_redirect.create(
            pg_session,
            admin,
            GatewayMcpServerCreate(
                name="github", display_name="GitHub", url=GH_MCP, auth="user_login", login=MCP_OAUTH
            ),
        )
    with respx.mock(assert_all_called=False) as mock:
        _mock_github_like(mock, registration=False)  # the provider stopped offering it
        result = await with_redirect.test(pg_session, admin, "github")
    assert result.ok is False and result.error.startswith("Users can't connect:")
    assert "automatic client registration" in result.error


@pytest.mark.asyncio
async def test_switching_to_a_preregistered_client_without_connections(with_redirect, pg_session, admin):
    with respx.mock(assert_all_called=False) as mock:
        _mock_github_like(mock, registration=True)
        await with_redirect.create(
            pg_session,
            admin,
            GatewayMcpServerCreate(
                name="github", display_name="GitHub", url=GH_MCP, auth="user_login", login=MCP_OAUTH
            ),
        )
    server = await with_redirect.update(
        pg_session,
        admin,
        "github",
        GatewayMcpServerUpdate(
            login=GatewayMcpServerLogin(
                auth_mode="preregistered",
                client_id="gh-app",
                client_secret="gh-secret",
                authorize_url=f"{GH_AS}/authorize",
                token_url=f"{GH_AS}/access_token",
            )
        ),
    )
    assert server.login is not None and server.login.auth_mode == "preregistered"
    assert server.login.client_id == "gh-app" and "gh-secret" not in server.model_dump_json()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("methods", "suggested"),
    [(None, "client_secret_basic"), (["client_secret_post"], "client_secret_post")],
)
async def test_discovery_suggests_the_client_authentication(admin_service, methods, suggested):
    """GitHub publishes no token_endpoint_auth_methods_supported: RFC 8414's default then."""
    import httpx

    from console_backend.services.mcp_server_discovery import McpServerProber

    admin_service._prober = McpServerProber(
        local=False, client_factory=lambda: httpx.AsyncClient(follow_redirects=False)
    )
    metadata = {"authorization_endpoint": f"{GH_AS}/authorize", "token_endpoint": f"{GH_AS}/access_token"}
    if methods is not None:
        metadata["token_endpoint_auth_methods_supported"] = methods
    with respx.mock(assert_all_called=False) as mock:
        mock.post(GH_MCP).respond(401)
        mock.get("https://api.mcp.example.com/.well-known/oauth-protected-resource/mcp").respond(
            200, json={"resource": GH_MCP, "authorization_servers": [GH_AS]}
        )
        mock.get("https://login.example.com/.well-known/oauth-authorization-server/login/oauth").respond(
            200, json=metadata
        )
        found = await admin_service.discover(GH_MCP)
    assert found.login is not None and found.login.auth_mode == "preregistered"
    assert found.login.suggested_token_endpoint_auth_method == suggested


# ------------------------------------------------------------------ content logging (Amendment 3)


class _Clock:
    def __init__(self) -> None:
        from datetime import UTC, datetime

        self.now = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)

    def __call__(self):
        return self.now


@pytest.fixture
def clock() -> _Clock:
    return _Clock()


@pytest.fixture
def logging_service(pg_session, connector, clock) -> McpServerAdminService:
    from console_backend.services.mcp_content_logging import McpContentLogging

    connector.records["gatana-side"] = replace(
        connector.records["from-file"], gateway="gatana", name="gatana-side", server_id="g-1"
    )
    return McpServerAdminService(
        connections=_make_service(),
        tool_access=_tool_access(pg_session),
        connectors={"litellm": connector},
        gateway_names=lambda: ["gatana", "litellm"],
        connections_enabled=lambda: True,
        caller_client_id="agent-console",
        content_logging=McpContentLogging(AuditService(), clock=clock),
    )


async def _content_audits(db) -> list[dict]:
    rows = await db.execute(
        text("SELECT action, entity_id, changes FROM audit_logs WHERE entity_type = 'mcp_content_logging' ORDER BY id")
    )
    return [dict(r) for r in rows.mappings().all()]


@pytest.mark.asyncio
async def test_content_logging_runs_for_its_hours_and_is_audited(logging_service, pg_session, admin, clock):
    from datetime import timedelta

    view = await logging_service.enable_content_logging(pg_session, admin, "from-file", 4)
    assert view.content_logging_supported is True, "a config-file server too: the session is Nannos data"
    assert view.content_logging is not None
    assert view.content_logging.until == clock.now + timedelta(hours=4)
    assert view.content_logging.enabled_by == admin.id
    [audit] = await _content_audits(pg_session)
    assert audit["action"] == "activate" and audit["entity_id"] == "from-file"
    changes = audit["changes"] if isinstance(audit["changes"], dict) else json.loads(audit["changes"])
    assert changes["hours"] == 4 and changes["until"] == (clock.now + timedelta(hours=4)).isoformat()

    listed = {s.name: s for s in (await logging_service.list(pg_session)).servers}
    assert listed["from-file"].content_logging is not None
    assert listed["gatana-side"].content_logging_supported is False
    assert await logging_service.content_logging_sessions(pg_session) == [
        ("from_file", clock.now + timedelta(hours=4))
    ], "the proxy is told the LiteLLM name"

    clock.now += timedelta(hours=4)
    assert (await logging_service.get(pg_session, "from-file")).content_logging is None, "ends by itself"
    assert await logging_service.content_logging_sessions(pg_session) == []


@pytest.mark.asyncio
async def test_content_logging_can_be_ended_early(logging_service, pg_session, admin):
    await logging_service.enable_content_logging(pg_session, admin, "from-file", 1)
    view = await logging_service.disable_content_logging(pg_session, admin, "from-file")
    assert view.content_logging is None
    assert [a["action"] for a in await _content_audits(pg_session)] == ["activate", "deactivate"]
    # Ending a session that is not running changes nothing and audits nothing.
    await logging_service.disable_content_logging(pg_session, admin, "from-file")
    assert len(await _content_audits(pg_session)) == 2


@pytest.mark.asyncio
async def test_switching_on_again_replaces_the_session(logging_service, pg_session, admin, clock):
    from datetime import timedelta

    await logging_service.enable_content_logging(pg_session, admin, "from-file", 24)
    view = await logging_service.enable_content_logging(pg_session, admin, "from-file", 1)
    assert view.content_logging.until == clock.now + timedelta(hours=1)


@pytest.mark.asyncio
async def test_content_logging_is_refused_off_litellm(logging_service, pg_session, admin):
    with pytest.raises(McpServerAdminError) as e:
        await logging_service.enable_content_logging(pg_session, admin, "gatana-side", 1)
    assert e.value.status_code == 422 and "LiteLLM" in e.value.detail
    assert await _content_audits(pg_session) == []


@pytest.mark.asyncio
async def test_the_proxy_reads_the_sessions_with_the_gateway_secret(logging_service, pg_session, admin, monkeypatch):
    from types import SimpleNamespace

    from fastapi import HTTPException

    from console_backend.routers.tool_gateway_router import litellm_content_logging

    monkeypatch.setenv("GATEWAY_INGEST_TOKEN", "gw-secret")
    await logging_service.enable_content_logging(pg_session, admin, "from-file", 1)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(mcp_server_admin_service=logging_service)))
    with pytest.raises(HTTPException) as e:
        await litellm_content_logging(request, pg_session, authorization="Bearer wrong")
    assert e.value.status_code == 401
    response = await litellm_content_logging(request, pg_session, authorization="Bearer gw-secret")
    body = json.loads(response.body)
    assert [s["server"] for s in body["servers"]] == ["from_file"]
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_the_view_counts_who_a_grant_reaches_and_who_signed_in(admin_service, pg_session, admin, group):
    """Remove and the sign-in switch warning say how many people they affect."""
    member = await _add_user(pg_session, "msa-member")
    await pg_session.execute(
        text("INSERT INTO user_group_members (user_group_id, user_id, group_role) VALUES (:g, :u, 'read')"),
        {"g": group, "u": member.id},
    )
    await pg_session.commit()
    server = await admin_service.create(
        pg_session,
        admin,
        GatewayMcpServerCreate(name="crm", display_name="CRM", url="http://c/mcp", grants=[{"group_id": group}]),
    )
    assert [g.member_count for g in server.grants] == [1]


@pytest.mark.asyncio
async def test_a_tested_servers_tools_are_remembered(admin_service, pg_session, admin, connector):
    """The access editor picks tools from the last list, with its time, without a live call."""
    assert (await admin_service.cached_tools(pg_session, "from-file")).listed_at is None
    result = await admin_service.test(pg_session, admin, "from-file")
    assert result.ok
    cached = await admin_service.cached_tools(pg_session, "from-file")
    assert cached.listed_at is not None and [t.name for t in cached.tools] == [t.name for t in result.tools]


class TestGatanaServers:
    """``GET /api/v1/admin/mcp-servers/gatana-servers``: Gatana's servers only, never a failure
    read as "Gatana serves nothing"."""

    @pytest.fixture
    def gatana(self, monkeypatch):
        from console_backend.config import config
        from console_backend.routers import admin_mcp_server_router
        from console_backend.services import tool_gateways

        monkeypatch.setattr(config.mcp_gateway, "url", "https://gatana.test/mcp")
        monkeypatch.setattr(config.mcp_gateway, "gateways", "gatana")
        tool_gateways._build.cache_clear()

        async def token(request, user):
            return "gatana-token"

        monkeypatch.setattr(admin_mcp_server_router, "get_gatana_token", token)
        yield admin_mcp_server_router
        tool_gateways._build.cache_clear()

    @staticmethod
    def _request(teams=()):
        from console_backend.services.gatana_server_overview import GatanaServerOverview

        async def synced():
            return list(teams)

        request = MagicMock()
        request.app.state.gatana_server_overview = GatanaServerOverview(synced_teams=synced)
        return request

    @pytest.mark.asyncio
    async def test_lists_gatanas_servers_with_the_admins_token(self, gatana, admin):
        with respx.mock() as mock:
            route = mock.get("https://gatana.test/api/v1/mcp-servers").respond(
                200,
                json={
                    "servers": [
                        {"id": "s1", "slug": "slack-riad", "visibility": "organization", "isEnabled": True},
                        {"id": "s2", "slug": "compression", "visibility": "private", "isEnabled": True},
                    ]
                },
            )
            listed = await gatana.list_gatana_servers(self._request(), admin)
        assert route.calls.last.request.headers["authorization"] == "Bearer gatana-token"
        assert listed.available and [s.name for s in listed.servers] == ["compression", "slack-riad"]
        assert listed.servers[1].visibility == "organization"
        assert listed.access_status is None and listed.servers[0].groups is None  # not asked for

    @pytest.mark.asyncio
    async def test_a_failure_is_unauthorized_not_empty(self, gatana, admin):
        with respx.mock() as mock:
            mock.get("https://gatana.test/api/v1/mcp-servers").respond(403)
            listed = await gatana.list_gatana_servers(self._request(), admin)
        assert not listed.available and listed.status == "unauthorized" and listed.servers == []
        assert "403" in (listed.detail or "")

    @pytest.mark.asyncio
    async def test_without_gatana_there_is_nothing_to_list(self, gatana, admin, monkeypatch):
        from console_backend.config import config
        from console_backend.services import tool_gateways

        monkeypatch.setattr(config.mcp_gateway, "url", "")
        monkeypatch.setattr(config.mcp_gateway, "gateways", "")
        tool_gateways._build.cache_clear()
        listed = await gatana.list_gatana_servers(self._request(), admin)
        assert not listed.available and listed.status == "not_configured"
