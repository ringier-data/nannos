"""118 rewrites the seeded prompts to name tools by their "<server>/<tool>" key.

A ``replace()`` whose search text does not match is a silent no-op, so this reads the
prompts as the migrated test database actually stores them (065 → 070 → 075 → 085 →
104 → 118), not the migration's own text.
"""

import pytest
from sqlalchemy import text

_PROMPT = text("""
    SELECT cv.system_prompt
    FROM sub_agent_config_versions cv
    JOIN sub_agents sa ON sa.id = cv.sub_agent_id
    WHERE sa.owner_user_id = 'system' AND sa.name = :name
""")


async def _prompts(db, name: str) -> list[str]:
    return [row[0] for row in (await db.execute(_PROMPT, {"name": name})).all()]


@pytest.mark.asyncio
async def test_agent_creator_writes_keys(pg_session):
    prompts = await _prompts(pg_session, "agent-creator")
    assert prompts
    for prompt in prompts:
        assert "for Gatana gateway tools" not in prompt
        assert 'mcp_tools (MCP gateway tools, each written as its key "<server>/<tool>"' in prompt
        assert prompt.count('"<server>/<tool>"') == 2


@pytest.mark.asyncio
async def test_task_scheduler_writes_a_key_as_check_tool(pg_session):
    prompts = await _prompts(pg_session, "task-scheduler")
    assert prompts
    for prompt in prompts:
        assert "Tool names are EXACT and case-sensitive" not in prompt
        assert "Use the EXACT tool name discovered in steps 2-3" not in prompt
        assert 'Set check_tool to the EXACT key "<server>/<tool>"' in prompt
        assert prompt.count('"<server>/<tool>"') == 2
