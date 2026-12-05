-- rambler up
-- Enum vocabulary of the gateway package (ADR-0018). Kept in a file of its own so the
-- forward-only enum additions are isolated from the reversible table work in 120-124, as 102
-- was split from 103: rambler runs each file in one transaction, and a value added to an enum
-- there cannot be used before that transaction commits.

-- --- Nannos-held connections (ADR-0018 point 4): console-backend keeps each user's upstream
-- OAuth connection to a tool server (tables in 120).

-- A server's OAuth configuration is admin data, audited like broker clients.
ALTER TYPE audit_entity_type ADD VALUE IF NOT EXISTS 'connection_server';
-- One user's connection to one server.
ALTER TYPE audit_entity_type ADD VALUE IF NOT EXISTS 'user_connection';

-- A user connected (the callback stored tokens) or disconnected (by themselves, or
-- because their account was deleted).
ALTER TYPE audit_action ADD VALUE IF NOT EXISTS 'connect';
ALTER TYPE audit_action ADD VALUE IF NOT EXISTS 'disconnect';
-- An upstream access token was handed out to a Nannos service (one record per read).
ALTER TYPE audit_action ADD VALUE IF NOT EXISTS 'token_read';

-- --- Nannos-owned tool access (ADR-0018 point 5, Amendment 1; tables in 121).

-- One group's grant of one tool server (all of its tools, or a subset). Admin data.
ALTER TYPE audit_entity_type ADD VALUE IF NOT EXISTS 'tool_server_grant';
-- A user's LiteLLM virtual key: minted on first need, rotated, revoked.
ALTER TYPE audit_entity_type ADD VALUE IF NOT EXISTS 'gateway_key';

-- A key was replaced by a new one (the old one is deleted at the proxy).
ALTER TYPE audit_action ADD VALUE IF NOT EXISTS 'rotate';

-- --- The MCP front door (ADR-0018 point 9): outside chat clients (ChatGPT, claude.ai) reach a
-- user's tools through console-backend (tables in 123).

-- A profile: which servers and tools an outside client gets, and how much risk it may run.
ALTER TYPE audit_entity_type ADD VALUE IF NOT EXISTS 'front_door_profile';
-- An outside client (an OAuth client of the identity provider) assigned to a profile.
ALTER TYPE audit_entity_type ADD VALUE IF NOT EXISTS 'front_door_client';

-- One tool call made through the front door (allowed, refused, or failed).
ALTER TYPE audit_action ADD VALUE IF NOT EXISTS 'tool_call';

-- --- Debug sessions of MCP tool-call content logging (ADR-0018 Amendment 3; table in 124).

-- An admin switched a server's tool-call content logging on (activate) or off (deactivate).
ALTER TYPE audit_entity_type ADD VALUE IF NOT EXISTS 'mcp_content_logging';

-- rambler down
-- Note: PostgreSQL does not support removing enum values
-- This is a forward-only migration
