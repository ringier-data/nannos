-- rambler up
-- The tool-call log (ADR-0018 Amendment 10): one row per tool call the gateway made, and one
-- per code-mode script (server 'code', tool 'execute'), tied together by script_id.
--
-- Unqualified on purpose: rambler runs with search_path = RAMBLER_SCHEMA (TOOL_GATEWAY_DB_SCHEMA,
-- default tool_gateway), which migrate.sh creates first. Never values: argument NAMES only, a
-- script's length but never its code. Rows older than TOOL_CALL_RETENTION_DAYS are deleted by
-- the service.
--
-- user_id:        the Nannos user id (NULL when the caller could not be identified)
-- channel:        where the call came from ('front_door' for outside apps)
-- client:         the OAuth client the caller's token was issued to (azp)
-- conversation:   the client's conversation id (ChatGPT: _meta "openai/session")
-- client_request: the client's id of the user's request (ChatGPT: _meta "openai/request_id")
-- gateway:        the gateway that served the call (gatana, litellm, console; NULL for a script)
-- outcome:        ok, tool_error, need_credentials, refused_identity, refused_unknown, failed,
--                 script_error
CREATE TABLE tool_calls (
    id             BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    at             TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    user_id        TEXT,
    channel        TEXT NOT NULL,
    client         TEXT,
    conversation   TEXT,
    client_request TEXT,
    script_id      TEXT,
    gateway        TEXT,
    server         TEXT,
    tool           TEXT,
    outcome        TEXT NOT NULL,
    elapsed_ms     INTEGER,
    arg_keys       TEXT[],
    calls_started  INTEGER,
    code_chars     INTEGER
);

-- Newest first, with the id as the keyset tie-break (the query API's cursor).
CREATE INDEX tool_calls_at_idx ON tool_calls (at DESC, id DESC);
CREATE INDEX tool_calls_user_at_idx ON tool_calls (user_id, at DESC);
CREATE INDEX tool_calls_server_tool_at_idx ON tool_calls (server, tool, at DESC);
CREATE INDEX tool_calls_conversation_idx ON tool_calls (conversation) WHERE conversation IS NOT NULL;
CREATE INDEX tool_calls_script_id_idx ON tool_calls (script_id) WHERE script_id IS NOT NULL;

-- rambler down
DROP TABLE IF EXISTS tool_calls;
