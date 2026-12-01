-- rambler up
-- Enum vocabulary for Nannos-owned tool access (ADR-0018 point 5, Amendment 1). Kept in its
-- own file so the forward-only enum additions are isolated from the reversible table work
-- in 122, as 117 was split from 118 and 119.

-- One group's grant of one tool server (all of its tools, or a subset). Admin data.
ALTER TYPE audit_entity_type ADD VALUE IF NOT EXISTS 'tool_server_grant';
-- A user's LiteLLM virtual key: minted on first need, rotated, revoked.
ALTER TYPE audit_entity_type ADD VALUE IF NOT EXISTS 'gateway_key';

-- A key was replaced by a new one (the old one is deleted at the proxy).
ALTER TYPE audit_action ADD VALUE IF NOT EXISTS 'rotate';

-- rambler down
-- Note: PostgreSQL does not support removing enum values
-- This is a forward-only migration
