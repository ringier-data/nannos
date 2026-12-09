"""Keycloak Admin API service for group synchronization.

This service provides one-way synchronization from agent-console backend to Keycloak.
Groups and memberships created in the backend are automatically reflected in Keycloak,
enabling the MCP Gateway and other systems to trust the 'groups' claim in JWT tokens.

Required Keycloak Configuration:
    1. Service account with realm management roles:
       - manage-users (to manage groups, add/remove users from them, and map the platform-admin
         realm role)
       - manage-clients (to read the groups mapper of the OIDC clients, and to manage
         service-account clients, ADR-0019)
       - view-realm or manage-realm (to look up the platform-admin realm role and list its
         members, ADR-0019; the deployed admin client holds manage-realm)
       On Keycloak 26.8.2 or later the admin client also needs the `kc-admin-api` client scope.

    2. Client credentials grant enabled on admin client

    3. The console's OIDC client and the token-exchange targets carry the Group Membership
       mapper described by the GROUPS_MAPPER_* constants and ``EXPECTED_GROUPS_MAPPER_CONFIG``.
       Whoever provisions the realm creates it; this service only checks it (see
       ``check_group_mapper_configured``). The one mapper it writes is the console-audience
       mapper inside a new service account's client (``create_service_client``), which on
       26.8.2 needs the manage-realm the deployed admin client holds.

Usage:
    service = KeycloakAdminService(
        issuer=os.environ["OIDC_ISSUER"],  # e.g., "https://login.p.nannos.rcplus.io/realms/nannos"
        admin_client_id="nannos-admin",
        admin_client_secret="secret",
        oidc_client_id="agent-console",
        exchange_client_ids=["orchestrator", "gatana"],
    )

    # Read-only: warns if the groups mapper is missing, differs or cannot be read
    await service.check_group_mapper_configured()

    # Sync group operations
    group_id = await service.create_group("Engineering", "Engineering team")
    await service.add_user_to_group("user-sub-123", group_id)
"""

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Final
from urllib.parse import urlparse

from keycloak import KeycloakAdmin, KeycloakError
from keycloak.exceptions import KeycloakGetError

logger = logging.getLogger(__name__)

# The Group Membership mapper the console's OIDC client and the token-exchange targets must carry
# so their tokens hold a flat `groups` claim. This is the console's single expected copy; the local
# realm export (scripts/local-dev/keycloak/realm-export.json) and whatever provisions a deployed
# realm hold copies that must match it. The console used to create the mapper through the admin
# API; Keycloak 26.8.2 makes protocol-mapper writes require `manage-realm` (which the console's
# admin client deliberately lacks), so the console now only reads and compares it.
GROUPS_MAPPER_NAME: Final = "groups"
GROUPS_MAPPER_PROTOCOL: Final = "openid-connect"
GROUPS_MAPPER_TYPE: Final = "oidc-group-membership-mapper"  # the mapper's `protocolMapper`
# The config keys that must match. Other keys Keycloak adds on its own (e.g.
# `introspection.token.claim`) are ignored.
EXPECTED_GROUPS_MAPPER_CONFIG: Final[Mapping[str, str]] = MappingProxyType(
    {
        "full.path": "false",  # Flat structure (group names only)
        "id.token.claim": "true",
        "access.token.claim": "true",
        "lightweight.claim": "true",  # CRITICAL: Include in lightweight tokens (token exchange)
        "userinfo.token.claim": "true",
        "claim.name": "groups",
    }
)


def _config_value(value: Any) -> str:
    """Normalise a mapper config value the way Keycloak stores it (strings, "true"/"false")."""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


@dataclass(frozen=True)
class GroupMapperCheck:
    """Outcome of ``check_group_mapper_configured``; each entry names a client, never a value."""

    mismatched: tuple[str, ...] = ()  # mapper missing or differing: the realm must be fixed
    unreadable: tuple[str, ...] = ()  # admin API read failed: the mapper's state is unknown
    clients_not_found: tuple[str, ...] = ()  # client absent from the realm: nothing to check

    @property
    def ok(self) -> bool:
        return not (self.mismatched or self.unreadable or self.clients_not_found)


class KeycloakSyncError(Exception):
    """Raised when Keycloak synchronization fails."""

    pass


class KeycloakAdminService:
    """Service for synchronizing groups with Keycloak using Admin API.

    This service implements one-way sync (Backend → Keycloak) to ensure
    that group memberships in Keycloak always reflect the console backend state.
    Other systems can then trust the 'groups' claim in JWT tokens for authorization.
    """

    def __init__(
        self,
        issuer: str,
        admin_client_id: str,
        admin_client_secret: str,
        oidc_client_id: str,
        group_name_prefix: str,
        exchange_client_ids: Sequence[str] = (),
    ):
        """Initialize Keycloak Admin client.

        Args:
            issuer: OIDC issuer URL (e.g., https://login.p.nannos.rcplus.io/realms/nannos)
            admin_client_id: Client ID with admin permissions (e.g., nannos-admin)
            admin_client_secret: Client secret for admin client
            oidc_client_id: The console's OIDC client ID, whose groups mapper is checked (e.g., agent-console)
            group_name_prefix: Prefix for group names (e.g., "dev-", "stg-", "prod-")
            exchange_client_ids: Token-exchange target client IDs whose groups mapper is also checked
                (e.g., orchestrator, and the MCP gateway's client when one is configured)
        """
        self.issuer = issuer
        self.oidc_client_id = oidc_client_id
        self.exchange_client_ids = tuple(exchange_client_ids)
        self.group_name_prefix = group_name_prefix
        self.realm = self._extract_realm_from_issuer(issuer)
        self.server_url = self._extract_server_url_from_issuer(issuer)

        try:
            self.admin = KeycloakAdmin(
                server_url=self.server_url,
                realm_name=self.realm,
                client_id=admin_client_id,
                client_secret_key=admin_client_secret,
                verify=True,
            )
            logger.info(f"Initialized Keycloak Admin client for realm: {self.realm}")
        except Exception as e:
            logger.error(f"Failed to initialize Keycloak Admin client: {e}")
            raise KeycloakSyncError(f"Failed to initialize Keycloak Admin client: {e}") from e

    def _extract_realm_from_issuer(self, issuer_url: str) -> str:
        """Extract realm name from OIDC issuer URL.

        Example: https://login.p.nannos.rcplus.io/realms/nannos → nannos
        """
        parsed = urlparse(issuer_url)
        path_parts = parsed.path.split("/")

        try:
            realm_index = path_parts.index("realms")
            if realm_index + 1 < len(path_parts):
                return path_parts[realm_index + 1]
        except ValueError:
            pass

        raise ValueError(f"Invalid OIDC issuer URL format (missing /realms/<name>): {issuer_url}")

    def _extract_server_url_from_issuer(self, issuer_url: str) -> str:
        """Extract Keycloak server base URL from issuer.

        Example: https://login.p.nannos.rcplus.io/realms/nannos → https://login.p.nannos.rcplus.io
        """
        parsed = urlparse(issuer_url)
        return f"{parsed.scheme}://{parsed.netloc}"

    def _prefixed_name(self, name: str) -> str:
        """Apply environment prefix to group name if configured.

        Examples:
            - dev env: "marketing" → "dev-marketing"
            - stg env: "marketing" → "stg-marketing"
            - prod env: "marketing" → "prod-marketing"
        """
        return f"{self.group_name_prefix}{name}" if self.group_name_prefix else name

    async def _inspect_group_mapper(self, client_id_str: str) -> tuple[str, str] | None:
        """Compare one client's groups mapper with the expected one (read-only).

        Reading needs `view-clients` or `manage-clients` on the admin client. On Keycloak 26.8.2+
        the admin client also needs the `kc-admin-api` client scope.

        Args:
            client_id_str: The clientId string (e.g., "agent-console", "gatana")

        Returns:
            None when the mapper is present and matches, otherwise ``(kind, detail)`` where kind is
            "not_found", "unreadable" or "mismatched" and detail names the client, the mapper and
            config keys only.
        """
        try:
            client_uuid = await self.admin.a_get_client_id(client_id_str)
            if not client_uuid:
                return "not_found", client_id_str

            mappers = await self.admin.a_get_mappers_from_client(client_uuid)
        except KeycloakError as e:
            # Status code only: the response body is not ours to log. A transport failure
            # (KeycloakConnectionError) carries no status code.
            if e.response_code is None:
                return "unreadable", f"'{client_id_str}' (cannot reach Keycloak: {type(e).__name__})"
            return "unreadable", f"'{client_id_str}' (HTTP {e.response_code})"
        except Exception as e:
            return "unreadable", f"'{client_id_str}' ({type(e).__name__})"

        mapper = next(
            (
                m
                for m in mappers or []
                if m.get("protocol") == GROUPS_MAPPER_PROTOCOL and m.get("name") == GROUPS_MAPPER_NAME
            ),
            None,
        )
        if mapper is None:
            return "mismatched", f"client '{client_id_str}': mapper '{GROUPS_MAPPER_NAME}' missing"

        differing: list[str] = []
        if mapper.get("protocolMapper") != GROUPS_MAPPER_TYPE:
            differing.append("protocolMapper")
        actual_config = mapper.get("config") or {}
        for key, expected_value in EXPECTED_GROUPS_MAPPER_CONFIG.items():
            if key not in actual_config or _config_value(actual_config[key]) != expected_value:
                differing.append(f"config.{key}")
        if differing:
            return (
                "mismatched",
                f"client '{client_id_str}': mapper '{GROUPS_MAPPER_NAME}' differs in {', '.join(differing)}",
            )
        return None

    async def check_group_mapper_configured(self) -> GroupMapperCheck:
        """Check, read-only, that the console's client and the exchange targets carry the groups mapper.

        Checks the Group Membership mapper on the console's OIDC client (user login tokens) and on
        each token-exchange target in ``exchange_client_ids``: token exchange copies claims from
        the *target* client's mappers, not the source client's.

        Never writes and never raises. Logs, once per call (the check runs once per process):
        - a WARNING when a mapper is missing or differs: the realm's provisioning must create it;
        - a separate WARNING when the mappers could not be read (the mapper's state is unknown);
        - an INFO line for clients absent from the realm, which are not checked.

        Returns:
            What was found, per category.
        """
        clients_to_check = list(dict.fromkeys([self.oidc_client_id, *self.exchange_client_ids]))
        found: dict[str, list[str]] = {"mismatched": [], "unreadable": [], "not_found": []}
        for client_id in clients_to_check:
            outcome = await self._inspect_group_mapper(client_id)
            if outcome:
                kind, detail = outcome
                found[kind].append(detail)

        result = GroupMapperCheck(
            mismatched=tuple(found["mismatched"]),
            unreadable=tuple(found["unreadable"]),
            clients_not_found=tuple(found["not_found"]),
        )
        if result.mismatched:
            expected = ", ".join(f"{k}={v}" for k, v in EXPECTED_GROUPS_MAPPER_CONFIG.items())
            logger.warning(
                f"Keycloak groups mapper not as expected in realm '{self.realm}': {'; '.join(result.mismatched)}. "
                "The console does not create protocol mappers: whoever provisions the realm must add a "
                f"'{GROUPS_MAPPER_TYPE}' mapper named '{GROUPS_MAPPER_NAME}' to these clients with {expected} "
                "(see 'Keycloak: the groups mapper' in the repository README). Until then their tokens lack "
                "the 'groups' claim that group-based authorization relies on."
            )
        if result.unreadable:
            logger.warning(
                f"Could not read the Keycloak groups mapper in realm '{self.realm}' for client(s) "
                f"{', '.join(result.unreadable)}, so its state is unknown. Check that the console's admin client "
                "has the realm-management role view-clients or manage-clients and, on Keycloak 26.8.2 or later, "
                "the kc-admin-api client scope, and that Keycloak is reachable. HTTP 401 usually means the admin "
                "client's id or secret is wrong (or, on 26.8.2 or later, that it lacks the kc-admin-api scope)."
            )
        if result.clients_not_found:
            logger.info(
                f"Keycloak client(s) {', '.join(result.clients_not_found)} not found in realm '{self.realm}': "
                "groups mapper not checked for them."
            )
        if result.ok:
            logger.info(f"Groups mapper present on clients {', '.join(clients_to_check)}")
        return result

    async def create_group(self, name: str, description: str | None = None) -> str:
        """Create a group in Keycloak.

        Args:
            name: Group name (will be prefixed with environment prefix if configured)
            description: Optional group description

        Returns:
            Keycloak group ID

        Raises:
            KeycloakSyncError: If group creation fails
        """
        try:
            prefixed_name = self._prefixed_name(name)
            group_payload: dict[str, Any] = {"name": prefixed_name, "description": description}

            # Create group and get ID from location header
            group_id = await self.admin.a_create_group(group_payload, parent=None, skip_exists=False)
            if not group_id:
                # should not happen, since skip_exists=False should imply that create_group raises an error when a group
                # already exists
                raise KeycloakSyncError(f"Failed to create Keycloak group '{prefixed_name}': Group already exists")
            logger.info(f"Created Keycloak group: {prefixed_name} (ID: {group_id})")
            return group_id

        except KeycloakError as e:
            logger.error(f"Failed to create Keycloak group '{name}': {e}")
            raise KeycloakSyncError(f"Failed to create Keycloak group '{name}': {e}") from e
        except Exception as e:
            logger.error(f"Unexpected error creating Keycloak group '{name}': {e}")
            raise KeycloakSyncError(f"Unexpected error creating Keycloak group '{name}': {e}") from e

    async def update_group(self, keycloak_group_id: str, name: str, description: str | None = None) -> None:
        """Update a group in Keycloak.

        Args:
            keycloak_group_id: Keycloak group ID
            name: New group name (will be prefixed with environment prefix if configured)
            description: New group description (or None to clear)

        Raises:
            KeycloakSyncError: If group update fails
        """
        try:
            prefixed_name = self._prefixed_name(name)
            group_payload: dict[str, Any] = {"name": prefixed_name, "description": description}
            await self.admin.a_update_group(keycloak_group_id, group_payload)
            logger.info(f"Updated Keycloak group: {keycloak_group_id}")

        except KeycloakError as e:
            logger.error(f"Failed to update Keycloak group '{keycloak_group_id}': {e}")
            raise KeycloakSyncError(f"Failed to update Keycloak group '{keycloak_group_id}': {e}") from e
        except Exception as e:
            logger.error(f"Unexpected error updating Keycloak group '{keycloak_group_id}': {e}")
            raise KeycloakSyncError(f"Unexpected error updating Keycloak group '{keycloak_group_id}': {e}") from e

    async def delete_group(self, keycloak_group_id: str) -> None:
        """Delete a group from Keycloak.

        Args:
            keycloak_group_id: Keycloak group ID

        Raises:
            KeycloakSyncError: If group deletion fails
        """
        try:
            await self.admin.a_delete_group(keycloak_group_id)
            logger.info(f"Deleted Keycloak group: {keycloak_group_id}")

        except KeycloakError as e:
            logger.error(f"Failed to delete Keycloak group '{keycloak_group_id}': {e}")
            raise KeycloakSyncError(f"Failed to delete Keycloak group '{keycloak_group_id}': {e}") from e
        except Exception as e:
            logger.error(f"Unexpected error deleting Keycloak group '{keycloak_group_id}': {e}")
            raise KeycloakSyncError(f"Unexpected error deleting Keycloak group '{keycloak_group_id}': {e}") from e

    async def add_user_to_group(self, user_sub: str, keycloak_group_id: str) -> None:
        """Add a user to a Keycloak group.

        Args:
            user_sub: User's OIDC subject identifier (Keycloak user ID)
            keycloak_group_id: Keycloak group ID

        Raises:
            KeycloakSyncError: If adding user to group fails
        """
        try:
            await self.admin.a_group_user_add(user_sub, keycloak_group_id)
            logger.info(f"Added user {user_sub} to Keycloak group {keycloak_group_id}")

        except KeycloakError as e:
            logger.error(f"Failed to add user '{user_sub}' to group '{keycloak_group_id}': {e}")
            raise KeycloakSyncError(f"Failed to add user '{user_sub}' to group '{keycloak_group_id}': {e}") from e
        except Exception as e:
            logger.error(f"Unexpected error adding user '{user_sub}' to group '{keycloak_group_id}': {e}")
            raise KeycloakSyncError(
                f"Unexpected error adding user '{user_sub}' to group '{keycloak_group_id}': {e}"
            ) from e

    async def remove_user_from_group(self, user_sub: str, keycloak_group_id: str) -> None:
        """Remove a user from a Keycloak group.

        Args:
            user_sub: User's OIDC subject identifier (Keycloak user ID)
            keycloak_group_id: Keycloak group ID

        Raises:
            KeycloakSyncError: If removing user from group fails
        """
        try:
            await self.admin.a_group_user_remove(user_sub, keycloak_group_id)
            logger.info(f"Removed user {user_sub} from Keycloak group {keycloak_group_id}")

        except KeycloakError as e:
            logger.error(f"Failed to remove user '{user_sub}' from group '{keycloak_group_id}': {e}")
            raise KeycloakSyncError(f"Failed to remove user '{user_sub}' from group '{keycloak_group_id}': {e}") from e
        except Exception as e:
            logger.error(f"Unexpected error removing user '{user_sub}' from group '{keycloak_group_id}': {e}")
            raise KeycloakSyncError(
                f"Unexpected error removing user '{user_sub}' from group '{keycloak_group_id}': {e}"
            ) from e

    async def update_user_attribute(self, user_sub: str, attribute_name: str, attribute_value: str | None) -> None:
        """Update a user attribute in Keycloak.

        Args:
            user_sub: User's OIDC subject identifier (Keycloak user ID)
            attribute_name: Name of the attribute (e.g., "phoneNumberOverride", "phoneNumber")
            attribute_value: Value to set. If None, clears the attribute.

        Raises:
            KeycloakSyncError: If user update fails
        """
        try:
            # Keycloak PUT /users/{id} replaces the ENTIRE user representation.
            # We must fetch the current user first, merge the attribute, then PUT
            # the full representation — otherwise required fields like email are lost.
            # open issue https://github.com/keycloak/keycloak/issues/19691 to implement PATCH semantics.
            user_repr = await self.admin.a_get_user(user_sub)
            existing_attrs = user_repr.get("attributes", {})
            existing_attrs[attribute_name] = [attribute_value] if attribute_value else []
            user_repr["attributes"] = existing_attrs

            await self.admin.a_update_user(user_sub, user_repr)
            logger.info(f"Updated user {user_sub} attribute '{attribute_name}' = {attribute_value}")

        except KeycloakError as e:
            logger.error(f"Failed to update user '{user_sub}' attribute '{attribute_name}': {e}")
            raise KeycloakSyncError(f"Failed to update user '{user_sub}' attribute '{attribute_name}': {e}") from e
        except Exception as e:
            logger.error(f"Unexpected error updating user '{user_sub}' attribute '{attribute_name}': {e}")
            raise KeycloakSyncError(
                f"Unexpected error updating user '{user_sub}' attribute '{attribute_name}': {e}"
            ) from e

    async def sync_phone_number_override(self, user_sub: str, phone_override: str | None) -> None:
        """Sync phone number override to Keycloak user attribute.

        Called when a user creates/updates/deletes a phone override in the backend.
        Ensures the 'phoneNumberOverride' attribute is synchronized.

        Args:
            user_sub: User's OIDC subject identifier (Keycloak user ID)
            phone_override: Phone override value, or None to clear

        Raises:
            KeycloakSyncError: If synchronization fails
        """
        await self.update_user_attribute(user_sub, "phoneNumberOverride", phone_override)

    # ── Service-account clients (ADR-0019) ────────────────────────────────────────────
    # Needs the admin client's realm-management role `manage-clients`.

    async def create_service_client(
        self, client_id: str, name: str, description: str | None, audience: str
    ) -> tuple[str, str]:
        """Create a confidential client-credentials client whose tokens carry ``audience``.

        No browser flows, no direct grants: it can only obtain tokens for itself.

        Returns:
            (the client's internal id, its secret). The secret is not kept here.
        """
        payload: dict[str, Any] = {
            "clientId": client_id,
            "name": name,
            "description": description or "",
            "enabled": True,
            "protocol": "openid-connect",
            "publicClient": False,
            "clientAuthenticatorType": "client-secret",
            "serviceAccountsEnabled": True,
            "standardFlowEnabled": False,
            "implicitFlowEnabled": False,
            "directAccessGrantsEnabled": False,
            "attributes": {"nannos.service-account": "true"},
            "protocolMappers": [
                {
                    "name": f"audience-{audience}",
                    "protocol": "openid-connect",
                    "protocolMapper": "oidc-audience-mapper",
                    "config": {
                        "included.client.audience": audience,
                        "access.token.claim": "true",
                        "id.token.claim": "false",
                    },
                }
            ],
        }
        try:
            uuid = await self.admin.a_create_client(payload, skip_exists=False)
            secret = (await self.admin.a_get_client_secrets(uuid))["value"]
        except KeycloakError as e:
            raise KeycloakSyncError(f"Failed to create service-account client '{client_id}': {e}") from e
        logger.info("Created service-account client %s", client_id)
        return uuid, secret

    async def rotate_client_secret(self, client_uuid: str) -> str:
        """Issue a new secret; the old one stops working at once."""
        try:
            return (await self.admin.a_generate_client_secrets(client_uuid))["value"]
        except KeycloakError as e:
            raise KeycloakSyncError(f"Failed to rotate the client secret: {e}") from e

    async def set_client_enabled(self, client_uuid: str, enabled: bool) -> None:
        try:
            await self.admin.a_update_client(client_uuid, {"enabled": enabled})
        except KeycloakError as e:
            raise KeycloakSyncError(f"Failed to {'enable' if enabled else 'disable'} the client: {e}") from e

    async def delete_client(self, client_uuid: str) -> None:
        try:
            await self.admin.a_delete_client(client_uuid)
        except KeycloakError as e:
            raise KeycloakSyncError(f"Failed to delete the client: {e}") from e

    # -- realm role membership (ADR-0019: the platform-admin role) -------------------------------

    async def get_realm_role(self, role_name: str) -> dict | None:
        """The realm role's representation, or None when the realm has no such role. Needs
        ``view-realm`` (or ``manage-realm``). Never creates the role: the Keycloak provisioner owns it."""
        try:
            return await self.admin.a_get_realm_role(role_name)
        except KeycloakGetError as e:
            if e.response_code == 404:
                return None
            raise KeycloakSyncError(f"Failed to look up realm role '{role_name}': {e}") from e
        except KeycloakError as e:
            raise KeycloakSyncError(f"Failed to look up realm role '{role_name}': {e}") from e

    async def assign_realm_role(self, user_sub: str, role: dict) -> None:
        """Give the Keycloak user *user_sub* the realm role *role* (idempotent). Needs
        ``manage-users``."""
        try:
            await self.admin.a_assign_realm_roles(user_sub, [{"id": role["id"], "name": role["name"]}])
        except KeycloakError as e:
            raise KeycloakSyncError(f"Failed to assign realm role '{role['name']}': {e}") from e

    async def remove_realm_role(self, user_sub: str, role: dict) -> None:
        """Take the realm role *role* from the Keycloak user *user_sub* (idempotent; a user
        Keycloak no longer knows counts as done). Needs ``manage-users``."""
        try:
            await self.admin.a_delete_realm_roles_of_user(user_sub, [{"id": role["id"], "name": role["name"]}])
        except KeycloakGetError as e:
            if e.response_code == 404:
                return
            raise KeycloakSyncError(f"Failed to remove realm role '{role['name']}': {e}") from e
        except KeycloakError as e:
            if getattr(e, "response_code", None) == 404:
                return
            raise KeycloakSyncError(f"Failed to remove realm role '{role['name']}': {e}") from e

    async def realm_role_member_ids(self, role_name: str) -> set[str]:
        """Ids of the users holding the realm role directly (not through a group or a composite
        role). Needs ``view-realm`` (or ``manage-realm``) and ``query-users`` (``manage-users`` implies it)."""
        try:
            members = await self.admin.a_get_realm_role_members(role_name, {"briefRepresentation": True})
        except KeycloakError as e:
            raise KeycloakSyncError(f"Failed to list members of realm role '{role_name}': {e}") from e
        return {m["id"] for m in members if isinstance(m, dict) and m.get("id")}
