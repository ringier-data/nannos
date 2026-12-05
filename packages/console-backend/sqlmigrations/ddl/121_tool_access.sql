-- rambler up
-- Nannos owns tool access (ADR-0018 point 5) and identifies users to the LiteLLM tool gateway
-- with one LiteLLM virtual key each (Amendment 1).

-- Which tool servers a group grants, and optionally which of their tools. A user's access is
-- the UNION over their groups: a server is granted when any of their groups grants it, all of
-- its tools when any of those grants is unrestricted (tools IS NULL), else the union of the
-- subsets. Projected to each user's LiteLLM key as its object_permission; Gatana keeps its own
-- team and profile projection, which this table does not feed.
--
-- `server` is the server slug (tool identity `<server>/<tool>`); `tools` are upstream tool
-- names, never a gateway-prefixed name. Admin data, audited (AuditedRepository).
CREATE TABLE group_tool_grants (
    id          SERIAL PRIMARY KEY,
    group_id    INTEGER NOT NULL REFERENCES user_groups(id) ON DELETE CASCADE,
    server      TEXT NOT NULL CHECK (server ~ '^[a-z0-9][a-z0-9_-]{0,62}$'),
    tools       TEXT[],
    created_by  TEXT REFERENCES users(id) ON DELETE SET NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT group_tool_grants_one_per_server UNIQUE (group_id, server),
    -- An empty subset would read as "nothing" here and as "everything" at the proxy.
    CONSTRAINT group_tool_grants_subset_not_empty CHECK (tools IS NULL OR cardinality(tools) > 0)
);
CREATE INDEX idx_group_tool_grants_server ON group_tool_grants(server);

-- Each user's LiteLLM virtual key (ADR-0018 Amendment 1). Minted by console-backend with the
-- proxy's master key on the user's first tool call through LiteLLM, confined to the MCP data
-- plane (allowed_routes: mcp_inference_routes) and to no model (models: no-default-models),
-- carrying the user's union grant as its object_permission. KMS-envelope encrypted with the
-- key that protects user_offline_tokens and user_connections; handed to Nannos services only
-- through POST /api/v1/tool-gateway/litellm/key. Only LiteLLM gets a stored key: Gatana
-- identifies a user by a bearer exchanged per request, so nothing is kept for it.
--
-- state: 'active' (at most one per user), or 'revoking' once it was replaced
-- (rotation) or its user deleted and the proxy has not confirmed the delete yet; the periodic
-- reconcile retries those and drops the row once the proxy has. user_id is SET NULL rather
-- than cascaded so a hard-deleted user's live key is still found and revoked.
--
-- grant_digest: digest of the object_permission last written to the proxy, so a projection
-- that would change nothing is skipped. NULL marks the key for re-projection: a group,
-- membership or policy change sets it in its own transaction, and the projector (after
-- commit, from committed rows) writes the proxy and the digest. The proxy is never written
-- from inside a transaction that could still roll back.
CREATE TABLE user_gateway_keys (
    id                   SERIAL PRIMARY KEY,
    user_id              TEXT REFERENCES users(id) ON DELETE SET NULL,
    state                TEXT NOT NULL CHECK (state IN ('active', 'revoking')),
    key_encrypted        BYTEA NOT NULL,
    -- The key's alias at the proxy, for operators; never the key.
    key_alias            TEXT NOT NULL UNIQUE,
    grant_digest         TEXT,
    projected_at         TIMESTAMPTZ,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    revoke_requested_at  TIMESTAMPTZ,
    revoke_attempts      INTEGER NOT NULL DEFAULT 0,
    CONSTRAINT user_gateway_keys_revoking_has_time CHECK ((state = 'revoking') = (revoke_requested_at IS NOT NULL))
);
CREATE UNIQUE INDEX idx_user_gateway_keys_one_active ON user_gateway_keys(user_id) WHERE state = 'active';
CREATE INDEX idx_user_gateway_keys_revoking ON user_gateway_keys(revoke_requested_at) WHERE state = 'revoking';

-- The last tool list of each MCP server, as the console listed it (Test, the Add run), with
-- when. The access editor picks tools from it without listing the server live — which, for
-- a server whose users each sign in, would need the admin's own connection first. A live
-- list (↻) refreshes it. Names and descriptions only: what the gateway lists to an admin.
CREATE TABLE mcp_server_tools (
    server     TEXT PRIMARY KEY CHECK (length(server) BETWEEN 1 AND 63),
    tools      JSONB NOT NULL,
    listed_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- rambler down
-- In reverse order of the up section.
DROP TABLE IF EXISTS mcp_server_tools;
DROP TABLE IF EXISTS user_gateway_keys;
DROP TABLE IF EXISTS group_tool_grants;
