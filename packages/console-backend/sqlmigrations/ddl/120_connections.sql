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

-- Each user's upstream OAuth connection to a Nannos-held server (ADR-0018 point 4).
--
-- The refresh token never leaves console-backend: a Nannos service asks
-- POST /api/v1/connections/{server}/access-token and gets a short-lived access token,
-- minted from it when the cached one is about to expire. Both are KMS-envelope encrypted
-- with the key that protects user_offline_tokens.
--
-- Refresh runs under a row lock (SELECT ... FOR UPDATE on this row), so one replica
-- refreshes and the others wait and read its result; a rotated refresh token is written
-- in the same transaction as the access token, so rotation can never lock a user out.
--
-- state: 'connected', or 'expired' once the authorization server refused the refresh
-- token (invalid_grant) or issued none. An expired row is kept so the console can say
-- "expired" rather than "not connected"; the next connect replaces it. Deleted on
-- disconnect, with the user (ON DELETE CASCADE covers a hard delete; the soft delete in
-- UserService deletes and revokes explicitly), and with the server's row.
--
-- Sign-in state like user_offline_tokens, so the rows are written directly; what they
-- record is audited where it happens (connect, disconnect, every token read).
CREATE TABLE user_connections (
    user_id                   TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    server_id                 INTEGER NOT NULL REFERENCES connection_servers(id) ON DELETE CASCADE,
    state                     TEXT NOT NULL CHECK (state IN ('connected', 'expired')),
    -- Who holds the connection. Always 'nannos' for rows here; the column exists so the
    -- record says so explicitly next to the gateway-held connections it replaces.
    holder                    TEXT NOT NULL DEFAULT 'nannos' CHECK (holder IN ('nannos')),
    -- The OAuth client the tokens were issued to: a refresh must use the same client, so
    -- a dynamic registration replaced since then makes the row unusable (expired).
    oauth_client_id           TEXT NOT NULL,
    refresh_token_encrypted   BYTEA,
    access_token_encrypted    BYTEA,
    access_expires_at         TIMESTAMPTZ,
    -- Only when the authorization server says (`refresh_token_expires_in`, not standard
    -- but common): the console shows it as the connection's expiry hint.
    refresh_expires_at        TIMESTAMPTZ,
    scopes                    TEXT[] NOT NULL DEFAULT '{}',
    connected_at              TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    refreshed_at              TIMESTAMPTZ,
    expired_at                TIMESTAMPTZ,
    updated_at                TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (user_id, server_id),
    CONSTRAINT user_connections_expired_has_time CHECK ((state = 'expired') = (expired_at IS NOT NULL))
);
CREATE INDEX idx_user_connections_server ON user_connections(server_id);

-- A connect in flight: created by /authorize, consumed once by /callback. Auth-flow state
-- like broker_login_requests: the OAuth state is stored only as a SHA-256, and the PKCE
-- verifier is never stored at all. It is derived at the callback as
-- HMAC-SHA256(verifier_salt, state), so neither a copy of this table (no state) nor an
-- intercepted redirect (no salt) is enough to redeem the code.
CREATE TABLE connection_login_requests (
    state_hash     TEXT PRIMARY KEY,
    user_id        TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    server_id      INTEGER NOT NULL REFERENCES connection_servers(id) ON DELETE CASCADE,
    verifier_salt  BYTEA NOT NULL,
    -- The redirect URI and OAuth client this login was started with; the token request
    -- must repeat both.
    redirect_uri   TEXT NOT NULL,
    oauth_client_id TEXT NOT NULL,
    return_to      TEXT NOT NULL,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at     TIMESTAMPTZ NOT NULL,
    completed_at   TIMESTAMPTZ
);
CREATE INDEX idx_connection_login_requests_expires ON connection_login_requests(expires_at);

-- Which version of a user's upstream access token each Nannos service was last handed
-- (ADR-0018 Contract 3). The audit log records a `token_read` only for the FIRST hand-out of
-- a token version to a caller: a service that asks again for the same token (its cache
-- expired, another replica, a listing) is not a new fact. A new version — a refresh, a
-- reconnect — is audited again, so "who got which token, and when did it change" stays
-- answerable from the audit log alone.
--
-- token_version: when the token was issued (the connection's refreshed_at, else its
-- connected_at). Never the token, nor anything derived from it.
CREATE TABLE user_connection_handouts (
    user_id        TEXT NOT NULL,
    server_id      INTEGER NOT NULL,
    caller         TEXT NOT NULL CHECK (length(caller) BETWEEN 1 AND 255),
    token_version  TIMESTAMPTZ NOT NULL,
    handed_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (user_id, server_id, caller),
    FOREIGN KEY (user_id, server_id) REFERENCES user_connections (user_id, server_id) ON DELETE CASCADE
);

-- rambler down
-- In reverse order of the up section.
DROP TABLE IF EXISTS user_connection_handouts;
DROP TABLE IF EXISTS connection_login_requests;
DROP TABLE IF EXISTS user_connections;
DROP TABLE IF EXISTS connection_server_registrations;
DROP TABLE IF EXISTS connection_servers;
