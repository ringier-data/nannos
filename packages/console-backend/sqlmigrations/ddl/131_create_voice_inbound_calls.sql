-- rambler up
-- Inbound calls the voice-agent registered once it had identified the caller. A user-scoped
-- gateway token for an inbound call is minted only while that call is registered, active and
-- younger than its maximum duration, so the voice-agent's credentials alone can no longer mint
-- one for any user at any time.
CREATE TABLE voice_inbound_calls (
    call_sid TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'ended')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    ended_at TIMESTAMPTZ
);

CREATE INDEX idx_voice_inbound_calls_user_active ON voice_inbound_calls (user_id) WHERE status = 'active';

-- rambler down
DROP TABLE IF EXISTS voice_inbound_calls;
