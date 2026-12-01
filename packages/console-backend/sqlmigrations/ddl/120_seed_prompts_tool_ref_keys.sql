-- rambler up

-- ============================================================================
-- The seeded agent-creator and task-scheduler prompts name tools the old way.
--
-- Since migration 116 (ADR-0018) a gateway tool is stored as its key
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
'  - Optional: mcp_tools (gateway tools, each written as its key "<server>/<tool>" exactly as console_grep_mcp_tools lists it — never the prefixed name the agent sees, such as github_get_me), system_tools (for platform management)'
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

UPDATE sub_agent_config_versions cv
SET system_prompt = replace(
        replace(
            cv.system_prompt,
'- console_grep_mcp_tools — Discover available MCP tools that can be assigned to agents; each tool''s name is its key "<server>/<tool>"',
'- console_grep_mcp_tools — Discover available MCP tools that can be assigned to agents'
        ),
'  - Optional: mcp_tools (gateway tools, each written as its key "<server>/<tool>" exactly as console_grep_mcp_tools lists it — never the prefixed name the agent sees, such as github_get_me), system_tools (for platform management)',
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
