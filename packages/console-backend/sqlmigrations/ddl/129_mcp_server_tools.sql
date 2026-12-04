-- rambler up
-- The last tool list of each MCP server, as the console listed it (Test, the Add run), with
-- when. The access editor picks tools from it without listing the server live — which, for
-- a server whose users each sign in, would need the admin's own connection first. A live
-- list (↻) refreshes it. Names and descriptions only: what the gateway lists to an admin.
CREATE TABLE mcp_server_tools (
    server     TEXT PRIMARY KEY CHECK (length(server) BETWEEN 1 AND 63),
    tools      JSONB NOT NULL,
    listed_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- rambler down
DROP TABLE IF EXISTS mcp_server_tools;
