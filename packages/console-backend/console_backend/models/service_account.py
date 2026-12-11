"""Service accounts and resource-scoped role grants (ADR-0019)."""

from __future__ import annotations

import re
from datetime import datetime
from enum import Enum

from pydantic import BaseModel, Field, field_validator

#: The identity provider's clientId of a service account: lowercase letters, digits, '-'.
_CLIENT_ID = re.compile(r"^[a-z][a-z0-9-]{2,62}$")
#: Every service account's clientId starts with this, so its clients are recognisable in the
#: identity provider and can never collide with the platform's own.
SERVICE_ACCOUNT_CLIENT_PREFIX = "sa-"


def service_account_client_id(slug: str, env_prefix: str) -> str:
    """The clientId of a service account: ``sa-<env prefix><slug>``, e.g. ``sa-dev-ci-deploy``.

    One realm serves every environment, so the environment's prefix (``KEYCLOAK_GROUP_NAME_PREFIX``,
    as for groups) keeps the same slug free in each of them: without it, an account created on dev
    would take the id prod needs (Keycloak refuses a second client with the same id)."""
    return SERVICE_ACCOUNT_CLIENT_PREFIX + env_prefix + slug


def client_id_valid(client_id: str) -> bool:
    return bool(_CLIENT_ID.match(client_id))


class PlatformRole(str, Enum):
    """What a service account may do on the admin routes (ADR-0019), after the clouds' split
    between running a platform and administering who may use it.

    - ``none``: no admin route; the account has its resource grants and nothing else.
    - ``editor``: every admin route except those that manage identities (service accounts,
      broker clients, SCIM tokens), so a leaked key cannot mint more keys or identities.
    - ``owner``: every admin route, identities included.
    """

    NONE = "none"
    EDITOR = "editor"
    OWNER = "owner"


class ServiceAccount(BaseModel):
    """A service account as the API returns it (never with its secret)."""

    id: int
    client_id: str
    name: str
    description: str | None = None
    owner_id: str
    platform_role: PlatformRole
    enabled: bool
    last_used_at: datetime | None = None
    secret_rotated_at: datetime | None = None
    created_by: str
    created_at: datetime
    updated_at: datetime


class ServiceAccountCreate(BaseModel):
    """Create a service account. ``slug`` becomes the clientId ``sa-<env prefix><slug>``."""

    slug: str = Field(
        min_length=3,
        max_length=50,
        description="Lowercase letters, digits and '-'. The clientId is sa-<environment prefix><slug>.",
    )
    name: str = Field(min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    owner_id: str | None = Field(default=None, description="The person answerable for it; default the caller.")
    platform_role: PlatformRole = Field(
        default=PlatformRole.NONE,
        description=(
            "none: resource grants only. editor: every admin route except managing identities "
            "(service accounts, broker clients, SCIM tokens). owner: every admin route. Prefer grants."
        ),
    )

    @field_validator("slug")
    @classmethod
    def _slug(cls, value: str) -> str:
        if not _CLIENT_ID.match(SERVICE_ACCOUNT_CLIENT_PREFIX + value):
            raise ValueError("slug: lowercase letters, digits and '-', starting with a letter")
        return value


class ServiceAccountUpdate(BaseModel):
    """Partial update. ``enabled: false`` disables the identity-provider client too."""

    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    owner_id: str | None = None
    platform_role: PlatformRole | None = None
    enabled: bool | None = None


class ServiceAccountSecret(BaseModel):
    """Returned once, on create and on rotate. The secret is not stored by Nannos."""

    service_account: ServiceAccount
    client_id: str
    client_secret: str
    token_url: str


class ServiceAccountListResponse(BaseModel):
    service_accounts: list[ServiceAccount]


class PrincipalType(str, Enum):
    USER = "user"
    GROUP = "group"
    SERVICE_ACCOUNT = "service_account"


class GrantRole(str, Enum):
    VIEWER = "viewer"
    MAINTAINER = "maintainer"
    OWNER = "owner"


#: Each role includes the ones before it.
ROLE_RANK = {GrantRole.VIEWER: 1, GrantRole.MAINTAINER: 2, GrantRole.OWNER: 3}


class ResourceType(str, Enum):
    MCP_SERVER = "mcp_server"
    SUB_AGENT = "sub_agent"


class ResourceGrant(BaseModel):
    id: int
    principal_type: PrincipalType
    principal_id: str
    role: GrantRole
    resource_type: ResourceType
    resource_id: str
    created_by: str
    created_at: datetime


class ResourceGrantCreate(BaseModel):
    principal_type: PrincipalType
    principal_id: str = Field(min_length=1, max_length=200)
    role: GrantRole
    resource_type: ResourceType
    resource_id: str = Field(min_length=1, max_length=500, description="'*' for every resource of the type.")


class ResourceGrantListResponse(BaseModel):
    grants: list[ResourceGrant]
