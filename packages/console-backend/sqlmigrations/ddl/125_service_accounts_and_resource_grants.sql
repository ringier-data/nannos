-- rambler up
-- Service accounts and resource-scoped role grants (ADR-0019).
--
-- A service account is a confidential client-credentials client in the identity provider
-- that console-backend creates and manages. Its tokens carry `azp` = client_id, which is how
-- a request is recognised as coming from it; on its first call it also gets a user row
-- (users.is_service_account), so audit, usage and ownership work as for anyone else.
ALTER TYPE audit_entity_type ADD VALUE IF NOT EXISTS 'service_account';
ALTER TYPE audit_entity_type ADD VALUE IF NOT EXISTS 'resource_grant';
-- One row per request, no body: a write a service account made through the API, and every
-- admin call a platform administrator made with a CLI admin token (`console:admin` scope),
-- reads included (action 'read'), with the CLI as its channel.
ALTER TYPE audit_entity_type ADD VALUE IF NOT EXISTS 'api_request';
ALTER TYPE audit_action ADD VALUE IF NOT EXISTS 'rotate';
ALTER TYPE audit_action ADD VALUE IF NOT EXISTS 'read';

CREATE TABLE service_accounts (
    id               SERIAL PRIMARY KEY,
    -- The identity provider's clientId; the `azp` of the account's tokens.
    client_id        TEXT NOT NULL UNIQUE,
    -- The identity provider's internal id for the client (rotate, disable, delete).
    idp_client_uuid  TEXT,
    name             TEXT NOT NULL,
    description      TEXT,
    -- The person answerable for the account.
    owner_id         TEXT NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    -- The account's own user row, linked on its first call (users.is_service_account).
    user_id          TEXT REFERENCES users(id) ON DELETE SET NULL,
    -- Platform role (ADR-0019): 'none' = grants only; 'editor' = every admin route except
    -- those managing identities (service accounts, broker clients, SCIM tokens); 'owner' =
    -- every admin route. Prefer resource grants.
    platform_role    TEXT NOT NULL DEFAULT 'none' CHECK (platform_role IN ('none', 'editor', 'owner')),
    enabled          BOOLEAN NOT NULL DEFAULT TRUE,
    last_used_at     TIMESTAMPTZ,
    secret_rotated_at TIMESTAMPTZ,
    created_by       TEXT NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
COMMENT ON TABLE service_accounts IS 'Machine identities: identity-provider client-credentials clients managed by console-backend (ADR-0019).';

-- console-backend mirrors users.is_administrator (active people only) into a Keycloak realm
-- role (ADR-0019). A failed push is marked here and retried by the periodic reconcile.
ALTER TABLE users ADD COLUMN IF NOT EXISTS keycloak_admin_role_pending BOOLEAN NOT NULL DEFAULT FALSE;

-- (principal, role, resource). resource_id '*' covers every resource of the type.
CREATE TABLE resource_grants (
    id             SERIAL PRIMARY KEY,
    principal_type TEXT NOT NULL CHECK (principal_type IN ('user', 'group', 'service_account')),
    -- users.id, user_groups.id or service_accounts.id, as text.
    principal_id   TEXT NOT NULL,
    role           TEXT NOT NULL CHECK (role IN ('viewer', 'maintainer', 'owner')),
    resource_type  TEXT NOT NULL CHECK (resource_type IN ('mcp_server', 'sub_agent')),
    resource_id    TEXT NOT NULL,
    created_by     TEXT NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT resource_grants_unique UNIQUE (principal_type, principal_id, resource_type, resource_id)
);
CREATE INDEX idx_resource_grants_principal ON resource_grants (principal_type, principal_id);
CREATE INDEX idx_resource_grants_resource ON resource_grants (resource_type, resource_id);
COMMENT ON TABLE resource_grants IS 'Resource-scoped roles (viewer < maintainer < owner) for users, groups and service accounts (ADR-0019).';

-- rambler down
ALTER TABLE users DROP COLUMN IF EXISTS keycloak_admin_role_pending;
DROP TABLE IF EXISTS resource_grants;
DROP TABLE IF EXISTS service_accounts;
-- The added enum values cannot be removed (Postgres has no DROP VALUE); harmless to keep.
