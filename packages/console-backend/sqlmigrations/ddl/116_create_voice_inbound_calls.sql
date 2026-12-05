-- rambler up
-- Inbound calls the voice-agent registered once it had identified the caller. A user-scoped
-- gateway token for an inbound call is minted once per registered call, within a short window
-- after registration, and each registration and mint is audited. With
-- VOICE_INBOUND_TWILIO_CHECK on, a registration must also name a live inbound Twilio call from
-- the user's phone number.
CREATE TABLE voice_inbound_calls (
    call_sid TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    minted_at TIMESTAMPTZ
);

-- rambler down
DROP TABLE IF EXISTS voice_inbound_calls;
