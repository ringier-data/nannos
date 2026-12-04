-- rambler up
-- Enum vocabulary for debug sessions of MCP tool-call content logging (ADR-0018 Amendment 3).
-- Kept in its own file so the forward-only enum addition is isolated from the reversible
-- table in 127, as 124 was split from 125.

-- An admin switched a server's tool-call content logging on (activate) or off (deactivate).
ALTER TYPE audit_entity_type ADD VALUE IF NOT EXISTS 'mcp_content_logging';

-- rambler down
-- Note: PostgreSQL does not support removing enum values
-- This is a forward-only migration
