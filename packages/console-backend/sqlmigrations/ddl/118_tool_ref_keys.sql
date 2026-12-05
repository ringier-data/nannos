-- rambler up
-- ============================================================================
-- 1. Stored gateway tool names become (server, tool) identities (ADR-0018, point 2).
--
-- Until now every stored tool name was the name the MCP gateway (Gatana) showed the
-- model: `<server>_<tool>`, folded to PTC-safe characters. That name is the gateway's,
-- not ours — another gateway names the same tool differently — so what is stored from now
-- on is the identity:
--
--   * whitelists (`sub_agent_config_versions.mcp_tools`, `user_settings.mcp_tools`) and a
--     watch's check tool (`scheduled_job_definitions.check_tool`) store the key
--     "<server>/<tool>" (MCP tool names cannot contain "/", so the first "/" splits it);
--   * risk scores (`tool_risk_scores`, keyed (tool_name, server_slug)) and HITL bypass
--     rules (`user_settings.tool_bypass_rules`, keyed "<tool_name>::<server_slug>") keep
--     their shapes, but for a gateway server tool_name is now the tool's own name — the
--     `<server_slug>_` prefix is dropped ("github_get_me" on "github" -> "get_me").
--
-- Console tools (`console_*`, `scheduler_*`) are not gateway tools and keep their names;
-- rows on the `console` and `_self` servers are not touched.
--
-- HOW A NAME IS SPLIT. A name alone is ambiguous: slugs contain "-" and "_", so
-- "a_b_c" may be server "a" or "a_b". It is split against the slugs this database
-- already knows are servers — every `tool_risk_scores.server_slug` and the server part of
-- every bypass-rule key, minus `console`/`_self` — and the LONGEST slug that prefixes the
-- name wins ("alloy-riad-stg_getHealth" is server "alloy-riad-stg", not "alloy-riad").
-- The prefix test is an exact string comparison (never LIKE, where "_" is a wildcard).
-- Risk scores and bypass rules carry their server, so they always split.
--
-- WHAT IS NOT SPLIT, AND WHY NOTHING IS DROPPED. A whitelist entry or check tool whose
-- prefix is no known slug (its server was never scored nor bypassed here) is LEFT AS IT
-- IS and recorded in `tool_ref_migration_unresolved`. The tempting fallback — guessing
-- the slug from an HTTP-method token (`<slug>_<method>_<path>`) — is not used: a wrong
-- guess produces a key naming a server that does not exist, and a key never matches by
-- name, so the tool would silently vanish from the agent. An unsplit entry keeps working
-- instead: readers match an entry without "/" against the tool's model-facing name
-- (`ringier_a2a_sdk.tools.entry_matches`), which in the Gatana configuration is the very
-- name stored here. Names that are not gateway tools at all — a direct server's raw tool
-- name, a built-in agent tool — land in the table for the same reason and work the same
-- way. The table is for an admin to review; re-saving the agent or setting from the
-- console writes keys.
--
-- Risk-score collisions: two rows can map to the same (tool_name, server_slug) only if a
-- row already used the stripped name. The most recently updated one is kept.
--
-- DEPLOY: ship with the readers that understand keys (orchestrator, agent-runner,
-- console-backend). `ToolRiskCache` merges additively, so warm orchestrator/agent-runner
-- pods keep their old in-memory keys until restarted; restart them with this release.

CREATE TABLE tool_ref_migration_unresolved (
    id           BIGSERIAL PRIMARY KEY,
    source_table TEXT NOT NULL,
    row_id       TEXT NOT NULL,
    column_name  TEXT NOT NULL,
    name         TEXT NOT NULL,
    recorded_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

COMMENT ON TABLE tool_ref_migration_unresolved IS
    'Stored tool names migration 118 could not split into <server>/<tool>; left unchanged (they still match by name). For review.';

-- The servers this database knows about.
CREATE TABLE tool_ref_118_slugs AS
SELECT DISTINCT slug
FROM (
    SELECT server_slug AS slug FROM tool_risk_scores
    UNION
    SELECT substring(k FROM '::([^:]*)$') AS slug
    FROM user_settings us, jsonb_object_keys(
        CASE WHEN jsonb_typeof(us.tool_bypass_rules) = 'object' THEN us.tool_bypass_rules ELSE '{}'::jsonb END
    ) AS k
) s
WHERE slug IS NOT NULL
  AND slug NOT IN ('', 'console', '_self')
  AND position('/' IN slug) = 0;

-- One whitelist entry -> its key, or NULL when it stays as it is.
CREATE FUNCTION tool_ref_118_key(entry TEXT) RETURNS TEXT
LANGUAGE sql STABLE AS $$
    SELECT s.slug || '/' || substr(entry, length(s.slug) + 2)
    FROM tool_ref_118_slugs s
    WHERE entry IS NOT NULL
      AND position('/' IN entry) = 0
      AND left(entry, 8) <> 'console_'
      AND left(entry, 10) <> 'scheduler_'
      AND left(entry, length(s.slug) + 1) = s.slug || '_'
      AND length(entry) > length(s.slug) + 1
    ORDER BY length(s.slug) DESC
    LIMIT 1
$$;

-- Whether an entry needs no migration (a key already, or a console tool).
CREATE FUNCTION tool_ref_118_settled(entry TEXT) RETURNS BOOLEAN
LANGUAGE sql IMMUTABLE AS $$
    SELECT entry IS NULL
        OR position('/' IN entry) > 0
        OR left(entry, 8) = 'console_'
        OR left(entry, 10) = 'scheduler_'
$$;

-- --- 1. Whitelists -------------------------------------------------------------------

INSERT INTO tool_ref_migration_unresolved (source_table, row_id, column_name, name)
SELECT 'sub_agent_config_versions', cv.id::text, 'mcp_tools', e.value #>> '{}'
FROM sub_agent_config_versions cv, jsonb_array_elements(cv.mcp_tools) e
WHERE jsonb_typeof(cv.mcp_tools) = 'array'
  AND NOT tool_ref_118_settled(e.value #>> '{}')
  AND tool_ref_118_key(e.value #>> '{}') IS NULL;

INSERT INTO tool_ref_migration_unresolved (source_table, row_id, column_name, name)
SELECT 'user_settings', us.user_id, 'mcp_tools', e.value #>> '{}'
FROM user_settings us, jsonb_array_elements(us.mcp_tools) e
WHERE jsonb_typeof(us.mcp_tools) = 'array'
  AND NOT tool_ref_118_settled(e.value #>> '{}')
  AND tool_ref_118_key(e.value #>> '{}') IS NULL;

-- Order kept; an entry that now duplicates an earlier one (both spellings were present)
-- is kept once, at its first position.
UPDATE sub_agent_config_versions cv
SET mcp_tools = (
    SELECT coalesce(jsonb_agg(to_jsonb(m.entry) ORDER BY m.first_ord), '[]'::jsonb)
    FROM (
        SELECT x.entry, min(x.ord) AS first_ord
        FROM (
            SELECT coalesce(tool_ref_118_key(e.value #>> '{}'), e.value #>> '{}') AS entry, e.ord
            FROM jsonb_array_elements(cv.mcp_tools) WITH ORDINALITY AS e(value, ord)
        ) x
        GROUP BY x.entry
    ) m
)
WHERE jsonb_typeof(cv.mcp_tools) = 'array'
  AND EXISTS (
      SELECT 1 FROM jsonb_array_elements(cv.mcp_tools) e WHERE tool_ref_118_key(e.value #>> '{}') IS NOT NULL
  );

UPDATE user_settings us
SET mcp_tools = (
    SELECT coalesce(jsonb_agg(to_jsonb(m.entry) ORDER BY m.first_ord), '[]'::jsonb)
    FROM (
        SELECT x.entry, min(x.ord) AS first_ord
        FROM (
            SELECT coalesce(tool_ref_118_key(e.value #>> '{}'), e.value #>> '{}') AS entry, e.ord
            FROM jsonb_array_elements(us.mcp_tools) WITH ORDINALITY AS e(value, ord)
        ) x
        GROUP BY x.entry
    ) m
)
WHERE jsonb_typeof(us.mcp_tools) = 'array'
  AND EXISTS (
      SELECT 1 FROM jsonb_array_elements(us.mcp_tools) e WHERE tool_ref_118_key(e.value #>> '{}') IS NOT NULL
  );

-- --- 2. Watch check tools ------------------------------------------------------------

INSERT INTO tool_ref_migration_unresolved (source_table, row_id, column_name, name)
SELECT 'scheduled_job_definitions', d.id::text, 'check_tool', d.check_tool
FROM scheduled_job_definitions d
WHERE d.check_tool IS NOT NULL
  AND NOT tool_ref_118_settled(d.check_tool)
  AND tool_ref_118_key(d.check_tool) IS NULL;

UPDATE scheduled_job_definitions
SET check_tool = tool_ref_118_key(check_tool)
WHERE tool_ref_118_key(check_tool) IS NOT NULL;

-- --- 3. Risk scores ------------------------------------------------------------------
-- Rebuilt rather than updated in place: an in-place rename could collide with a row
-- that is itself about to be renamed.

CREATE TABLE tool_ref_118_scores AS
SELECT DISTINCT ON (x.target, x.server_slug)
    x.target AS tool_name, x.server_slug, x.schema_hash, x.base_score, x.risk_factors,
    x.allowed_actions, x.updated_at, x.created_at
FROM (
    SELECT t.*,
        CASE
            WHEN t.server_slug <> ''
             AND left(t.tool_name, length(t.server_slug) + 1) = t.server_slug || '_'
             AND length(t.tool_name) > length(t.server_slug) + 1
            THEN substr(t.tool_name, length(t.server_slug) + 2)
            ELSE t.tool_name
        END AS target
    FROM tool_risk_scores t
    WHERE t.server_slug NOT IN ('console', '_self')
) x
ORDER BY x.target, x.server_slug, x.updated_at DESC, (x.tool_name = x.target) DESC;

DELETE FROM tool_risk_scores WHERE server_slug NOT IN ('console', '_self');

INSERT INTO tool_risk_scores (
    tool_name, server_slug, schema_hash, base_score, risk_factors, allowed_actions, updated_at, created_at
)
SELECT tool_name, server_slug, schema_hash, base_score, risk_factors, allowed_actions, updated_at, created_at
FROM tool_ref_118_scores;

-- --- 4. HITL bypass rules ------------------------------------------------------------
-- "<tool>::<server>": the server is after the LAST "::". On a key collision the key that
-- needed no rewrite wins.

UPDATE user_settings us
SET tool_bypass_rules = (
    SELECT coalesce(jsonb_object_agg(r.new_key, r.value ORDER BY (r.key = r.new_key)), '{}'::jsonb)
    FROM (
        SELECT e.key, e.value,
            CASE
                WHEN p.server NOT IN ('', 'console', '_self')
                 AND left(p.tool, length(p.server) + 1) = p.server || '_'
                 AND length(p.tool) > length(p.server) + 1
                THEN substr(p.tool, length(p.server) + 2) || '::' || p.server
                ELSE e.key
            END AS new_key
        FROM jsonb_each(us.tool_bypass_rules) e,
            LATERAL (
                SELECT substring(e.key FROM '^(.*)::[^:]*$') AS tool,
                       coalesce(substring(e.key FROM '::([^:]*)$'), '') AS server
            ) p
    ) r
)
WHERE jsonb_typeof(us.tool_bypass_rules) = 'object'
  AND us.tool_bypass_rules <> '{}'::jsonb;

DROP TABLE tool_ref_118_scores;
DROP FUNCTION tool_ref_118_settled(TEXT);
DROP FUNCTION tool_ref_118_key(TEXT);
DROP TABLE tool_ref_118_slugs;

-- ============================================================================
-- 2. The seeded prompts follow the keys.
-- ============================================================================
-- The seeded agent-creator and task-scheduler prompts name tools the old way.
--
-- Since the rename above (ADR-0018) a gateway tool is stored as its key
-- "<server>/<tool>" — exactly the `name` console_list_mcp_tools and
-- console_grep_mcp_tools return — and a write of mcp_tools or check_tool that is
-- neither such a key nor a console tool name is refused with a 422. The seeded
-- prompts (065, 075, reworded by 085/104) still say "Gatana gateway tools" and
-- "tool names are exact", which a model reads as the gateway's prefixed name
-- (`github_get_me`), the one form that is now refused.
--
-- Targeted replacements, in the style of 085 and 104, so an operator's edits to
-- the rest of a prompt survive. Each replace() is a no-op when its text is gone,
-- the WHERE clauses keep this to the system-owned seeds, and every replacement
-- text contains a marker the up guard checks, so re-running up never doubles it.
-- ============================================================================

UPDATE sub_agent_config_versions cv
SET system_prompt = replace(
        replace(
            cv.system_prompt,
'- console_grep_mcp_tools — Discover available MCP tools that can be assigned to agents',
'- console_grep_mcp_tools — Discover available MCP tools that can be assigned to agents; each tool''s name is its key "<server>/<tool>"'
        ),
'  - Optional: mcp_tools (for Gatana gateway tools), system_tools (for platform management)',
'  - Optional: mcp_tools (MCP gateway tools, each written as its key "<server>/<tool>" exactly as console_grep_mcp_tools lists it — never the prefixed name the agent sees, such as github_get_me), system_tools (for platform management)'
    )
FROM sub_agents sa
WHERE cv.sub_agent_id = sa.id
  AND sa.owner_user_id = 'system'
  AND sa.name = 'agent-creator'
  AND cv.system_prompt NOT LIKE '%"<server>/<tool>"%';

UPDATE sub_agent_config_versions cv
SET system_prompt = replace(
        replace(
            cv.system_prompt,
'   - Tool names are EXACT and case-sensitive — copy them exactly',
'   - Each tool''s name is its key "<server>/<tool>" (e.g. github/get_me), EXACT and case-sensitive — copy it exactly'
        ),
'   - Use the EXACT tool name discovered in steps 2-3',
'   - Set check_tool to the EXACT key "<server>/<tool>" discovered in steps 2-3 (never the prefixed name you call it by, such as github_get_me)'
    )
FROM sub_agents sa
WHERE cv.sub_agent_id = sa.id
  AND sa.owner_user_id = 'system'
  AND sa.name = 'task-scheduler'
  AND cv.system_prompt NOT LIKE '%"<server>/<tool>"%';

-- rambler down
-- In reverse order: the seeded prompts first, then the stored names.
UPDATE sub_agent_config_versions cv
SET system_prompt = replace(
        replace(
            cv.system_prompt,
'- console_grep_mcp_tools — Discover available MCP tools that can be assigned to agents; each tool''s name is its key "<server>/<tool>"',
'- console_grep_mcp_tools — Discover available MCP tools that can be assigned to agents'
        ),
'  - Optional: mcp_tools (MCP gateway tools, each written as its key "<server>/<tool>" exactly as console_grep_mcp_tools lists it — never the prefixed name the agent sees, such as github_get_me), system_tools (for platform management)',
'  - Optional: mcp_tools (for Gatana gateway tools), system_tools (for platform management)'
    )
FROM sub_agents sa
WHERE cv.sub_agent_id = sa.id
  AND sa.owner_user_id = 'system'
  AND sa.name = 'agent-creator';

UPDATE sub_agent_config_versions cv
SET system_prompt = replace(
        replace(
            cv.system_prompt,
'   - Each tool''s name is its key "<server>/<tool>" (e.g. github/get_me), EXACT and case-sensitive — copy it exactly',
'   - Tool names are EXACT and case-sensitive — copy them exactly'
        ),
'   - Set check_tool to the EXACT key "<server>/<tool>" discovered in steps 2-3 (never the prefixed name you call it by, such as github_get_me)',
'   - Use the EXACT tool name discovered in steps 2-3'
    )
FROM sub_agents sa
WHERE cv.sub_agent_id = sa.id
  AND sa.owner_user_id = 'system'
  AND sa.name = 'task-scheduler';

-- The stored-name rewrite is not reversible, by design. The keys this migration wrote —
-- and every key written since — carry the upstream tool name, from which the gateway-shaped name cannot be
-- rebuilt without knowing which gateway serves the server. Readers of the previous
-- release still work for entries this migration left unchanged (see the unresolved
-- table), not for keys. Only the review table is removed.
DROP TABLE IF EXISTS tool_ref_migration_unresolved;
