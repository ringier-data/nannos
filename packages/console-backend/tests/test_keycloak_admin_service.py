"""Tests for KeycloakAdminService."""

from unittest.mock import AsyncMock, Mock, patch

import pytest
from keycloak import KeycloakError

from console_backend.services.keycloak_admin_service import (
    EXPECTED_GROUPS_MAPPER,
    KeycloakAdminService,
    KeycloakSyncError,
    _logged_mapper_warnings,
)


@pytest.fixture
def mock_keycloak_admin():
    """Create a mocked KeycloakAdmin instance."""
    with patch("console_backend.services.keycloak_admin_service.KeycloakAdmin") as mock_kc:
        mock_instance = Mock()
        mock_kc.return_value = mock_instance
        yield mock_instance


class TestKeycloakAdminServiceInit:
    """Test KeycloakAdminService initialization."""

    def test_init_with_valid_issuer(self, mock_keycloak_admin):
        """Test service initializes correctly with valid issuer URL."""
        service = KeycloakAdminService(
            issuer="https://login.p.nannos.rcplus.io/realms/nannos",
            admin_client_id="nannos-admin",
            admin_client_secret="secret",
            oidc_client_id="agent-console",
            group_name_prefix="",
        )

        assert service.realm == "nannos"
        assert service.server_url == "https://login.p.nannos.rcplus.io"
        assert service.oidc_client_id == "agent-console"

    def test_init_with_invalid_issuer(self, mock_keycloak_admin):
        """Test service raises error with invalid issuer format."""
        with pytest.raises(ValueError, match="Invalid OIDC issuer URL format"):
            KeycloakAdminService(
                issuer="https://login.p.nannos.rcplus.io/invalid",
                admin_client_id="nannos-admin",
                admin_client_secret="secret",
                oidc_client_id="agent-console",
                group_name_prefix="",
            )

    def test_init_with_keycloak_connection_error(self):
        """Test service raises KeycloakSyncError on connection failure."""
        with patch("console_backend.services.keycloak_admin_service.KeycloakAdmin") as mock_kc:
            mock_kc.side_effect = Exception("Connection failed")

            with pytest.raises(KeycloakSyncError, match="Failed to initialize Keycloak Admin client"):
                KeycloakAdminService(
                    issuer="https://login.p.nannos.rcplus.io/realms/nannos",
                    admin_client_id="nannos-admin",
                    admin_client_secret="secret",
                    oidc_client_id="agent-console",
                    group_name_prefix="",
                )


def _matching_mapper(**config_overrides: str) -> dict:
    """The groups mapper as Keycloak returns it, matching EXPECTED_GROUPS_MAPPER unless overridden."""
    config = {**EXPECTED_GROUPS_MAPPER["config"], "introspection.token.claim": "true", **config_overrides}
    return {
        "id": "mapper-uuid",
        "name": "groups",
        "protocol": "openid-connect",
        "protocolMapper": "oidc-group-membership-mapper",
        "consentRequired": False,
        "config": config,
    }


def _service() -> KeycloakAdminService:
    return KeycloakAdminService(
        issuer="https://login.p.nannos.rcplus.io/realms/nannos",
        admin_client_id="nannos-admin",
        admin_client_secret="secret",
        oidc_client_id="agent-console",
        group_name_prefix="",
    )


def _assert_no_mapper_writes(mock_keycloak_admin) -> None:
    for method in (
        "a_add_mapper_to_client",
        "a_update_client_mapper",
        "a_remove_client_mapper",
        "a_update_client",
        "a_create_client_scope",
        "a_add_mapper_to_client_scope",
    ):
        getattr(mock_keycloak_admin, method).assert_not_called()


@pytest.fixture(autouse=True)
def _reset_mapper_warning_guard():
    _logged_mapper_warnings.clear()
    yield
    _logged_mapper_warnings.clear()


@pytest.fixture
def clients_present(mock_keycloak_admin):
    """agent-console, gatana and orchestrator all exist; tests set their mappers."""
    uuids = {"agent-console": "ac-uuid", "gatana": "gatana-uuid", "orchestrator": "orch-uuid"}
    mock_keycloak_admin.a_get_client_id = AsyncMock(side_effect=lambda client_id: uuids.get(client_id))
    return mock_keycloak_admin


class TestCheckGroupMapperConfigured:
    """check_group_mapper_configured reads and compares, never writes, never raises."""

    @pytest.mark.asyncio
    async def test_present_and_matching_no_write_no_warning(self, clients_present, caplog):
        clients_present.a_get_mappers_from_client = AsyncMock(return_value=[_matching_mapper()])

        with caplog.at_level("INFO"):
            problems = await _service().check_group_mapper_configured()

        assert problems == []
        assert not [r for r in caplog.records if r.levelname == "WARNING"]
        assert {c.args[0] for c in clients_present.a_get_mappers_from_client.call_args_list} == {
            "ac-uuid",
            "gatana-uuid",
            "orch-uuid",
        }
        _assert_no_mapper_writes(clients_present)

    @pytest.mark.asyncio
    async def test_boolean_config_values_match(self, clients_present, caplog):
        """Keycloak stores "true"/"false"; a real boolean is the same value."""
        mapper = _matching_mapper()
        mapper["config"]["full.path"] = False
        clients_present.a_get_mappers_from_client = AsyncMock(return_value=[mapper])

        assert await _service().check_group_mapper_configured() == []

    @pytest.mark.asyncio
    async def test_missing_warns_without_writing_or_raising(self, clients_present, caplog):
        clients_present.a_get_mappers_from_client = AsyncMock(
            side_effect=lambda uuid: [] if uuid == "ac-uuid" else [_matching_mapper()]
        )

        with caplog.at_level("WARNING"):
            problems = await _service().check_group_mapper_configured()

        assert problems == ["client 'agent-console': mapper 'groups' missing"]
        warnings = [r for r in caplog.records if r.levelname == "WARNING"]
        assert len(warnings) == 1
        assert "agent-console" in warnings[0].getMessage()
        assert "Keycloak provisioning must create" in warnings[0].getMessage()
        _assert_no_mapper_writes(clients_present)

    @pytest.mark.asyncio
    async def test_differing_warns_with_field_names(self, clients_present, caplog):
        clients_present.a_get_mappers_from_client = AsyncMock(
            side_effect=lambda uuid: (
                [_matching_mapper(**{"full.path": "true", "lightweight.claim": "false"})]
                if uuid == "orch-uuid"
                else [_matching_mapper()]
            )
        )

        with caplog.at_level("WARNING"):
            problems = await _service().check_group_mapper_configured()

        assert problems == [
            "client 'orchestrator': mapper 'groups' differs in config.full.path, config.lightweight.claim"
        ]
        assert len([r for r in caplog.records if r.levelname == "WARNING"]) == 1
        _assert_no_mapper_writes(clients_present)

    @pytest.mark.asyncio
    async def test_wrong_mapper_type_differs(self, clients_present):
        mapper = _matching_mapper()
        mapper["protocolMapper"] = "oidc-usermodel-attribute-mapper"
        clients_present.a_get_mappers_from_client = AsyncMock(return_value=[mapper])

        problems = await _service().check_group_mapper_configured()

        assert len(problems) == 3
        assert all("differs in protocolMapper" in p for p in problems)

    @pytest.mark.asyncio
    async def test_client_not_found_warns(self, clients_present, caplog):
        clients_present.a_get_client_id = AsyncMock(return_value=None)

        with caplog.at_level("WARNING"):
            problems = await _service().check_group_mapper_configured()

        assert "client 'agent-console' not found" in problems
        assert len([r for r in caplog.records if r.levelname == "WARNING"]) == 1
        _assert_no_mapper_writes(clients_present)

    @pytest.mark.asyncio
    async def test_admin_api_error_warns_without_raising(self, mock_keycloak_admin, caplog):
        mock_keycloak_admin.a_get_client_id = AsyncMock(
            side_effect=KeycloakError("secret-bearing body", response_code=403)
        )

        with caplog.at_level("WARNING"):
            problems = await _service().check_group_mapper_configured()

        assert problems == [
            "client 'agent-console': admin API error (HTTP 403)",
            "client 'gatana': admin API error (HTTP 403)",
            "client 'orchestrator': admin API error (HTTP 403)",
        ]
        warnings = [r for r in caplog.records if r.levelname == "WARNING"]
        assert len(warnings) == 1
        # The response body is never logged.
        assert "secret-bearing body" not in caplog.text
        _assert_no_mapper_writes(mock_keycloak_admin)

    @pytest.mark.asyncio
    async def test_unexpected_error_warns_without_raising(self, clients_present, caplog):
        clients_present.a_get_mappers_from_client = AsyncMock(side_effect=RuntimeError("boom"))

        with caplog.at_level("WARNING"):
            problems = await _service().check_group_mapper_configured()

        assert all("unexpected error (RuntimeError)" in p for p in problems)
        assert len([r for r in caplog.records if r.levelname == "WARNING"]) == 1

    @pytest.mark.asyncio
    async def test_warns_once_per_process(self, clients_present, caplog):
        clients_present.a_get_mappers_from_client = AsyncMock(return_value=[])

        with caplog.at_level("WARNING"):
            first = await _service().check_group_mapper_configured()
            second = await _service().check_group_mapper_configured()

        assert first and second == first
        assert len([r for r in caplog.records if r.levelname == "WARNING"]) == 1


class TestCreateGroup:
    """Test create_group method."""

    @pytest.mark.asyncio
    async def test_creates_group_successfully(self, mock_keycloak_admin):
        """Test creates group and returns group ID."""
        mock_keycloak_admin.a_create_group = AsyncMock(return_value="kc-group-id-123")

        service = KeycloakAdminService(
            issuer="https://login.p.nannos.rcplus.io/realms/nannos",
            admin_client_id="nannos-admin",
            admin_client_secret="secret",
            oidc_client_id="agent-console",
            group_name_prefix="",
        )

        group_id = await service.create_group("Engineering", "Engineering team")

        assert group_id == "kc-group-id-123"
        mock_keycloak_admin.a_create_group.assert_called_once()
        call_args = mock_keycloak_admin.a_create_group.call_args[0][0]
        assert call_args["name"] == "Engineering"
        assert call_args["description"] == "Engineering team"

    @pytest.mark.asyncio
    async def test_creates_group_without_description(self, mock_keycloak_admin):
        """Test creates group without description."""
        mock_keycloak_admin.a_create_group = AsyncMock(return_value="kc-group-id-456")

        service = KeycloakAdminService(
            issuer="https://login.p.nannos.rcplus.io/realms/nannos",
            admin_client_id="nannos-admin",
            admin_client_secret="secret",
            oidc_client_id="agent-console",
            group_name_prefix="",
        )

        group_id = await service.create_group("Marketing")

        assert group_id == "kc-group-id-456"
        call_args = mock_keycloak_admin.a_create_group.call_args[0][0]
        assert call_args["name"] == "Marketing"
        assert call_args["description"] is None

    @pytest.mark.asyncio
    async def test_raises_on_keycloak_error(self, mock_keycloak_admin):
        """Test raises KeycloakSyncError on Keycloak API errors."""
        mock_keycloak_admin.a_create_group.side_effect = KeycloakError("Group already exists", response_code=409)

        service = KeycloakAdminService(
            issuer="https://login.p.nannos.rcplus.io/realms/nannos",
            admin_client_id="nannos-admin",
            admin_client_secret="secret",
            oidc_client_id="agent-console",
            group_name_prefix="",
        )

        with pytest.raises(KeycloakSyncError, match="Failed to create Keycloak group"):
            await service.create_group("DuplicateGroup")


class TestUpdateGroup:
    """Test update_group method."""

    @pytest.mark.asyncio
    async def test_updates_group_successfully(self, mock_keycloak_admin):
        """Test updates group name and description."""
        mock_keycloak_admin.a_update_group = AsyncMock()
        service = KeycloakAdminService(
            issuer="https://login.p.nannos.rcplus.io/realms/nannos",
            admin_client_id="nannos-admin",
            admin_client_secret="secret",
            oidc_client_id="agent-console",
            group_name_prefix="",
        )

        await service.update_group("kc-group-id-123", "New Name", "New Description")

        mock_keycloak_admin.a_update_group.assert_called_once()
        call_args = mock_keycloak_admin.a_update_group.call_args[0]
        assert call_args[0] == "kc-group-id-123"
        assert call_args[1]["name"] == "New Name"
        assert call_args[1]["description"] == "New Description"

    @pytest.mark.asyncio
    async def test_clears_description_when_none(self, mock_keycloak_admin):
        """Test clears description when None is provided."""
        mock_keycloak_admin.a_update_group = AsyncMock()
        service = KeycloakAdminService(
            issuer="https://login.p.nannos.rcplus.io/realms/nannos",
            admin_client_id="nannos-admin",
            admin_client_secret="secret",
            oidc_client_id="agent-console",
            group_name_prefix="",
        )

        await service.update_group("kc-group-id-123", "Name Only", None)

        call_args = mock_keycloak_admin.a_update_group.call_args[0][1]
        assert call_args["description"] is None

    @pytest.mark.asyncio
    async def test_raises_on_keycloak_error(self, mock_keycloak_admin):
        """Test raises KeycloakSyncError on Keycloak API errors."""
        mock_keycloak_admin.a_update_group.side_effect = KeycloakError("Group not found", response_code=404)

        service = KeycloakAdminService(
            issuer="https://login.p.nannos.rcplus.io/realms/nannos",
            admin_client_id="nannos-admin",
            admin_client_secret="secret",
            oidc_client_id="agent-console",
            group_name_prefix="",
        )

        with pytest.raises(KeycloakSyncError, match="Failed to update Keycloak group"):
            await service.update_group("invalid-id", "Name")


class TestDeleteGroup:
    """Test delete_group method."""

    @pytest.mark.asyncio
    async def test_deletes_group_successfully(self, mock_keycloak_admin):
        """Test deletes group from Keycloak."""
        mock_keycloak_admin.a_delete_group = AsyncMock()
        service = KeycloakAdminService(
            issuer="https://login.p.nannos.rcplus.io/realms/nannos",
            admin_client_id="nannos-admin",
            admin_client_secret="secret",
            oidc_client_id="agent-console",
            group_name_prefix="",
        )

        await service.delete_group("kc-group-id-123")

        mock_keycloak_admin.a_delete_group.assert_called_once_with("kc-group-id-123")

    @pytest.mark.asyncio
    async def test_raises_on_keycloak_error(self, mock_keycloak_admin):
        """Test raises KeycloakSyncError on Keycloak API errors."""
        mock_keycloak_admin.a_delete_group.side_effect = KeycloakError("Group not found", response_code=404)

        service = KeycloakAdminService(
            issuer="https://login.p.nannos.rcplus.io/realms/nannos",
            admin_client_id="nannos-admin",
            admin_client_secret="secret",
            oidc_client_id="agent-console",
            group_name_prefix="",
        )

        with pytest.raises(KeycloakSyncError, match="Failed to delete Keycloak group"):
            await service.delete_group("invalid-id")


class TestAddUserToGroup:
    """Test add_user_to_group method."""

    @pytest.mark.asyncio
    async def test_adds_user_successfully(self, mock_keycloak_admin):
        """Test adds user to group."""
        mock_keycloak_admin.a_group_user_add = AsyncMock()
        service = KeycloakAdminService(
            issuer="https://login.p.nannos.rcplus.io/realms/nannos",
            admin_client_id="nannos-admin",
            admin_client_secret="secret",
            oidc_client_id="agent-console",
            group_name_prefix="",
        )

        await service.add_user_to_group("user-sub-123", "kc-group-id-456")

        mock_keycloak_admin.a_group_user_add.assert_called_once_with("user-sub-123", "kc-group-id-456")

    @pytest.mark.asyncio
    async def test_raises_on_keycloak_error(self, mock_keycloak_admin):
        """Test raises KeycloakSyncError on Keycloak API errors."""
        mock_keycloak_admin.a_group_user_add.side_effect = KeycloakError("User not found", response_code=404)

        service = KeycloakAdminService(
            issuer="https://login.p.nannos.rcplus.io/realms/nannos",
            admin_client_id="nannos-admin",
            admin_client_secret="secret",
            oidc_client_id="agent-console",
            group_name_prefix="",
        )

        with pytest.raises(KeycloakSyncError, match="Failed to add user"):
            await service.add_user_to_group("invalid-user", "group-id")


class TestRemoveUserFromGroup:
    """Test remove_user_from_group method."""

    @pytest.mark.asyncio
    async def test_removes_user_successfully(self, mock_keycloak_admin):
        """Test removes user from group."""
        mock_keycloak_admin.a_group_user_remove = AsyncMock()
        service = KeycloakAdminService(
            issuer="https://login.p.nannos.rcplus.io/realms/nannos",
            admin_client_id="nannos-admin",
            admin_client_secret="secret",
            oidc_client_id="agent-console",
            group_name_prefix="",
        )

        await service.remove_user_from_group("user-sub-123", "kc-group-id-456")

        mock_keycloak_admin.a_group_user_remove.assert_called_once_with("user-sub-123", "kc-group-id-456")

    @pytest.mark.asyncio
    async def test_raises_on_keycloak_error(self, mock_keycloak_admin):
        """Test raises KeycloakSyncError on Keycloak API errors."""
        mock_keycloak_admin.a_group_user_remove.side_effect = KeycloakError("User not in group", response_code=404)

        service = KeycloakAdminService(
            issuer="https://login.p.nannos.rcplus.io/realms/nannos",
            admin_client_id="nannos-admin",
            admin_client_secret="secret",
            oidc_client_id="agent-console",
            group_name_prefix="",
        )

        with pytest.raises(KeycloakSyncError, match="Failed to remove user"):
            await service.remove_user_from_group("user-sub-123", "group-id")
