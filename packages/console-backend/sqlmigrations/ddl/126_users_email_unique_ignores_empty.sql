-- rambler up
-- An empty e-mail names no one (ADR-0019). Service accounts sign in with client-credentials
-- tokens that carry no e-mail, so every one of them has email = ''. The unique index on
-- LOWER(email) allowed only one such live row, and the Bearer upsert matched users by e-mail,
-- so every service account after the first was resolved onto the first one's row and re-keyed
-- it: one shared user row (grants, ownership and audit attribution) for all of them.
-- Uniqueness now applies to real addresses only; the upsert no longer matches an empty one.
DROP INDEX IF EXISTS idx_users_email_unique;
CREATE UNIQUE INDEX idx_users_email_unique
    ON users(LOWER(email))
    WHERE deleted_at IS NULL AND email <> '';

-- rambler down
DROP INDEX IF EXISTS idx_users_email_unique;
CREATE UNIQUE INDEX idx_users_email_unique
    ON users(LOWER(email))
    WHERE deleted_at IS NULL;
