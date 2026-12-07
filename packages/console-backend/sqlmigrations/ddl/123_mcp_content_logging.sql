-- rambler up
-- Debug sessions of MCP tool-call content logging (ADR-0018 Amendment 3).
--
-- By default the tool gateway (LiteLLM) logs a tool call's metadata only: who, which server
-- and tool, status, error class, timing. An admin may switch one server's content logging on
-- for a short debugging session; while it runs, the proxy logs that server's arguments and
-- result text with PII and secrets masked. A session ends at `until` by itself: the proxy
-- compares it with the time of each call, so nothing has to switch it off. At most one
-- session per server; switching on again replaces it, switching off deletes it. Who did what
-- is in the audit log (entity mcp_content_logging), not here.
--
-- server: the Nannos name of the server ("<server>/<tool>" keys), as on the MCP Servers page.
CREATE TABLE mcp_content_logging (
    server      TEXT PRIMARY KEY CHECK (length(server) BETWEEN 1 AND 63),
    gateway     TEXT NOT NULL,
    until       TIMESTAMPTZ NOT NULL,
    enabled_by  TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    enabled_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- rambler down
DROP TABLE IF EXISTS mcp_content_logging;
