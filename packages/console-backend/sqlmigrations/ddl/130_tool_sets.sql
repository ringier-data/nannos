-- rambler up
-- Tool sets (ADR-0018 Amendment 12): a named selection of tools, across servers, that the MCP
-- front door serves at a URL of its own (<front door>/sets/<slug>) to the members of the
-- groups it is assigned to. A set only narrows what a user already has; it grants nothing.
ALTER TYPE audit_entity_type ADD VALUE IF NOT EXISTS 'tool_set';

CREATE TABLE tool_sets (
    id          SERIAL PRIMARY KEY,
    -- The last path segment of the set's URL. Never changed: outside apps store the URL.
    slug        TEXT NOT NULL UNIQUE,
    name        TEXT NOT NULL,
    description TEXT,
    -- Tool references as sub-agents store them: "<server>/<tool>", or a console tool's name.
    tools       TEXT[] NOT NULL DEFAULT '{}',
    created_by  TEXT REFERENCES users(id) ON DELETE SET NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Who may use a set: the members of these groups. No row, nobody.
CREATE TABLE tool_set_groups (
    tool_set_id   INTEGER NOT NULL REFERENCES tool_sets(id) ON DELETE CASCADE,
    user_group_id INTEGER NOT NULL REFERENCES user_groups(id) ON DELETE CASCADE,
    PRIMARY KEY (tool_set_id, user_group_id)
);
CREATE INDEX idx_tool_set_groups_group ON tool_set_groups(user_group_id);

-- rambler down
DROP TABLE IF EXISTS tool_set_groups;
DROP TABLE IF EXISTS tool_sets;
-- 'tool_set' cannot be removed from audit_entity_type (Postgres has no DROP VALUE); harmless to keep.
