-- rambler up
-- Enum vocabulary for Nannos-held connections (ADR-0018 point 4): console-backend keeps
-- each user's upstream OAuth connection to a tool server. Kept in its own file so the
-- forward-only enum additions are isolated from the reversible table work in 118 and 119,
-- as 102 was split from 103.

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

-- rambler down
-- Note: PostgreSQL does not support removing enum values
-- This is a forward-only migration
