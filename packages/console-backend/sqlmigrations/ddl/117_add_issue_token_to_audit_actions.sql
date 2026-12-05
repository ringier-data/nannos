-- rambler up
ALTER TYPE audit_action ADD VALUE IF NOT EXISTS 'issue_token';

-- rambler down
-- NOTE: PostgreSQL does not support removing enum values; this migration is intentionally irreversible.
