-- rambler up
-- Which tool servers have their per-user OAuth connections held by Nannos (ADR-0018
-- point 4, the `nannos` connections provider), and how console-backend reaches each
-- server's authorization server. Admin data, audited like broker clients and delivery
-- channels; the client secret is KMS-envelope encrypted, like the vaulted offline tokens,
-- and redacted from the audit trail.
--
-- Two ways to reach the authorization server:
--   * mcp_oauth: MCP OAuth. From resource_url (the MCP server's URL) console-backend
--     discovers the protected-resource metadata (RFC 9728), the authorization server's
--     metadata (RFC 8414) and registers itself dynamically (RFC 7591). PKCE always.
--   * preregistered: an OAuth client an admin registered with the upstream (Google,
--     Salesforce connected apps, ...): client id and secret, authorize and token URLs.
--     PKCE as well, which every current authorization server accepts.
CREATE TABLE connection_servers (
    id                        SERIAL PRIMARY KEY,
    -- The server slug, as tool identity (`<server>/<tool>`) and the connections routes
    -- name it. Never renamed: every user's connection is keyed by it.
    server                    TEXT NOT NULL UNIQUE CHECK (server ~ '^[a-z0-9][a-z0-9_-]{0,62}$'),
    display_name              TEXT NOT NULL,
    description               TEXT,
    auth_mode                 TEXT NOT NULL CHECK (auth_mode IN ('mcp_oauth', 'preregistered')),
    resource_url              TEXT,
    client_id                 TEXT,
    client_secret_encrypted   BYTEA,
    authorize_url             TEXT,
    token_url                 TEXT,
    revocation_url            TEXT,
    -- How a preregistered client authenticates at the token endpoint (RFC 8414 names).
    token_endpoint_auth_method TEXT NOT NULL DEFAULT 'client_secret_post'
        CHECK (token_endpoint_auth_method IN ('none', 'client_secret_post', 'client_secret_basic')),
    scopes                    TEXT[] NOT NULL DEFAULT '{}',
    enabled                   BOOLEAN NOT NULL DEFAULT TRUE,
    created_by                TEXT NOT NULL REFERENCES users(id),
    created_at                TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at                TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT connection_servers_mcp_oauth_has_resource
        CHECK (auth_mode <> 'mcp_oauth' OR resource_url IS NOT NULL),
    CONSTRAINT connection_servers_preregistered_has_client
        CHECK (auth_mode <> 'preregistered'
               OR (client_id IS NOT NULL AND authorize_url IS NOT NULL AND token_url IS NOT NULL))
);

-- What discovery and dynamic client registration found for an mcp_oauth server. A cache
-- of the upstream's answers, not admin data: written by the first connect, dropped by an
-- admin's "reset registration" or by any change to the server's row. Not audited; the
-- admin action that drops it is. One registration per server, shared by every user,
-- keyed to the redirect URI it was registered with so a moved console re-registers.
CREATE TABLE connection_server_registrations (
    server_id                 INTEGER PRIMARY KEY REFERENCES connection_servers(id) ON DELETE CASCADE,
    issuer                    TEXT,
    resource                  TEXT,
    authorize_url             TEXT NOT NULL,
    token_url                 TEXT NOT NULL,
    revocation_url            TEXT,
    client_id                 TEXT NOT NULL,
    client_secret_encrypted   BYTEA,
    token_endpoint_auth_method TEXT NOT NULL DEFAULT 'none'
        CHECK (token_endpoint_auth_method IN ('none', 'client_secret_post', 'client_secret_basic')),
    redirect_uri              TEXT NOT NULL,
    scopes                    TEXT[] NOT NULL DEFAULT '{}',
    registered_at             TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- rambler down
DROP TABLE IF EXISTS connection_server_registrations;
DROP TABLE IF EXISTS connection_servers;
