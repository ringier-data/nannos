-- rambler up
-- A subscription whose job uses a server whose logins Nannos holds is held until its
-- subscriber connects that server (ADR-0018 point 4, "Pre-flight"); the detail names the
-- server ({"server": "<slug>"}). Connecting releases it.
ALTER TABLE scheduled_job_subscriptions DROP CONSTRAINT scheduled_job_subscriptions_pause_code_known;
ALTER TABLE scheduled_job_subscriptions
    ADD CONSTRAINT scheduled_job_subscriptions_pause_code_known CHECK (pause_code IN (
        'disabled_by_user', 'manually_paused', 'auto_paused', 'elapsed_on_subscribe',
        'elapsed_on_inherit', 'elapsed_while_held', 'agent_inaccessible', 'invalid_timezone',
        'condition_met_once', 'no_offline_token', 'awaiting_sign_in', 'sign_in_expired',
        'access_revoked', 'unreachable', 'undelivered', 'awaiting_connection', 'legacy'
    ));

-- rambler down
UPDATE scheduled_job_subscriptions
    SET pause_code = 'legacy',
        pause_detail = jsonb_build_object('text', 'Waiting for you to connect ' || COALESCE(pause_detail->>'server', 'a server'))
    WHERE pause_code = 'awaiting_connection';
ALTER TABLE scheduled_job_subscriptions DROP CONSTRAINT scheduled_job_subscriptions_pause_code_known;
ALTER TABLE scheduled_job_subscriptions
    ADD CONSTRAINT scheduled_job_subscriptions_pause_code_known CHECK (pause_code IN (
        'disabled_by_user', 'manually_paused', 'auto_paused', 'elapsed_on_subscribe',
        'elapsed_on_inherit', 'elapsed_while_held', 'agent_inaccessible', 'invalid_timezone',
        'condition_met_once', 'no_offline_token', 'awaiting_sign_in', 'sign_in_expired',
        'access_revoked', 'unreachable', 'undelivered', 'legacy'
    ));
