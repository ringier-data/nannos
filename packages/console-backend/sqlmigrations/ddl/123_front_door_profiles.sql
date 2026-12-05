-- rambler up
-- Per-client profiles of the MCP front door (ADR-0018 point 9). Admin data, audited.
--
-- An outside chat client signs the user in at the identity provider and calls
-- console-backend's front door with that token. What the client may then see and call is
-- decided here, never by the client:
--
--   tools/list = the user's own gateway tools (their access policy)
--              ∩ the tools of the profile assigned to the calling client
--              ∩ the tools whose risk is below the profile's ceiling.
--
-- A client with no profile gets nothing.

-- tools: selectors over tool identity (ADR-0018 Contract 1): "<server>/<tool>" names one
-- tool, "<server>/*" every tool of a server. Empty = nothing.
-- risk_ceiling: a tool is listed and callable only while its risk score is BELOW this.
-- 0.4 is the read-only ceiling the console's one-off invoke uses; 0.8 is the agents'
-- default approval threshold, the most an outside client can be given, because it has no
-- Nannos approval card to stop a call that an agent would have asked about.
CREATE TABLE front_door_profiles (
    id            SERIAL PRIMARY KEY,
    name          TEXT NOT NULL UNIQUE CHECK (length(name) BETWEEN 1 AND 100),
    description   TEXT,
    tools         TEXT[] NOT NULL DEFAULT '{}',
    risk_ceiling  DOUBLE PRECISION NOT NULL DEFAULT 0.4 CHECK (risk_ceiling > 0 AND risk_ceiling <= 0.8),
    created_by    TEXT NOT NULL REFERENCES users(id),
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Which outside client gets which profile. A client is recognised by the OAuth client the
-- token was issued to (its azp):
--   client_id:           that exact client id. A pre-registered client, or a client id
--                        metadata document URL (CIMD, e.g. claude.ai's published identity).
--   redirect_uri_prefix: a client registered dynamically (RFC 7591) gets a random id per
--                        registration, so it is recognised by where its authorization
--                        codes go: every redirect URI registered on the client must start
--                        with this prefix (read from the identity provider's admin API).
-- An exact client_id rule wins over a prefix rule; of several prefixes, the longest wins.
CREATE TABLE front_door_clients (
    id            SERIAL PRIMARY KEY,
    display_name  TEXT NOT NULL CHECK (length(display_name) BETWEEN 1 AND 100),
    match_kind    TEXT NOT NULL CHECK (match_kind IN ('client_id', 'redirect_uri_prefix')),
    match_value   TEXT NOT NULL CHECK (length(match_value) BETWEEN 1 AND 2048),
    profile_id    INTEGER NOT NULL REFERENCES front_door_profiles(id) ON DELETE RESTRICT,
    enabled       BOOLEAN NOT NULL DEFAULT TRUE,
    created_by    TEXT NOT NULL REFERENCES users(id),
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT front_door_clients_match_unique UNIQUE (match_kind, match_value),
    -- A prefix must pin at least the origin and a path, so "https://" cannot match everyone.
    CONSTRAINT front_door_clients_prefix_has_path
        CHECK (match_kind <> 'redirect_uri_prefix' OR match_value ~ '^https?://[^/]+/')
);

CREATE INDEX idx_front_door_clients_profile ON front_door_clients (profile_id);

-- rambler down
DROP TABLE IF EXISTS front_door_clients;
DROP TABLE IF EXISTS front_door_profiles;
