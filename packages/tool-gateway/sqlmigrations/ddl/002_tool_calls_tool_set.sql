-- rambler up
-- The tool set a call came through (ADR-0018 Amendment 12): its slug for a call on
-- <front door>/sets/<slug> (or .../code), NULL for a call on /mcp, /mcp/code or /internal/mcp.
-- A slug can be given to another set after a delete, so it names the set as it was called.
ALTER TABLE tool_calls ADD COLUMN tool_set TEXT;

-- rambler down
ALTER TABLE tool_calls DROP COLUMN tool_set;
