-- rambler up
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
DROP TABLE IF EXISTS user_connection_handouts;
