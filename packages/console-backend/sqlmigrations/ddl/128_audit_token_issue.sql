-- rambler up
-- A front-door mint creates a token (ADR-0018 Amendment 10); `token_read` stays for a stored
-- token handed out. The value is added on its own: Postgres refuses to use a new enum value in
-- the transaction that adds it, so 129 relabels the existing rows.
ALTER TYPE audit_action ADD VALUE IF NOT EXISTS 'token_issue';

-- rambler down
-- Postgres cannot drop an enum value; 129's down puts the rows back.
