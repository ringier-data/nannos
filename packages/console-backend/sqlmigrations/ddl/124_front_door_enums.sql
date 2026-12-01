-- rambler up
-- Enum vocabulary for the MCP front door (ADR-0018 point 9): outside chat clients
-- (ChatGPT, claude.ai) reach a user's tools through console-backend. Kept in its own file
-- so the forward-only enum additions are isolated from the reversible table work in 125,
-- as 117 was split from 118.

-- A profile: which servers and tools an outside client gets, and how much risk it may run.
ALTER TYPE audit_entity_type ADD VALUE IF NOT EXISTS 'front_door_profile';
-- An outside client (an OAuth client of the identity provider) assigned to a profile.
ALTER TYPE audit_entity_type ADD VALUE IF NOT EXISTS 'front_door_client';

-- One tool call made through the front door (allowed, refused, or failed).
ALTER TYPE audit_action ADD VALUE IF NOT EXISTS 'tool_call';

-- rambler down
-- Note: PostgreSQL does not support removing enum values
-- This is a forward-only migration
