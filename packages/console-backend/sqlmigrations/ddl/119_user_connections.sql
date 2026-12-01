-- rambler up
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

-- rambler down
DROP TABLE IF EXISTS connection_login_requests;
DROP TABLE IF EXISTS user_connections;
