-- rambler up
-- Per-user LiteLLM keys expire (ADR-0018 Amendment 1, LITELLM_USER_KEY_DURATION): when this one
-- does (NULL: a key minted without expiry). A key close to its expiry is replaced on its next
-- hand-out and the old one is deleted at the proxy only once it has expired by itself
-- (revoke_not_before), so a holder's cached copy or a call in flight never meets a deleted key.
-- A revocation (deletion, suspension, admin rotation) leaves revoke_not_before NULL: at once.
ALTER TABLE user_gateway_keys ADD COLUMN expires_at TIMESTAMPTZ;
ALTER TABLE user_gateway_keys ADD COLUMN revoke_not_before TIMESTAMPTZ;

-- rambler down
ALTER TABLE user_gateway_keys DROP COLUMN IF EXISTS revoke_not_before;
ALTER TABLE user_gateway_keys DROP COLUMN IF EXISTS expires_at;
