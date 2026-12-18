"""``build_runtime_context``: a sub-agent with ``all_tools`` gets the GP agent's lazy catalog (ADR-0006)."""

from unittest.mock import Mock, patch

from agent_common.a2a.models import LocalLangGraphSubAgentConfig
from langchain_core.tools import StructuredTool, Tool
from pydantic import SecretStr

from app.models.config import UserConfig
from app.utils import build_runtime_context


def _tool(name: str) -> Tool:
    return Tool(name=name, description=name, func=lambda x: x)


def _build(config: LocalLangGraphSubAgentConfig, monkeypatch) -> dict:
    """Build the context with one sub-agent and return the kwargs it was created with."""
    monkeypatch.setenv("GP_TOOL_CATALOG", "true")
    user_config = UserConfig(
        user_id="user-123",
        user_sub="sub-123",
        name="Test User",
        email="test@example.com",
        access_token=SecretStr("test-token"),
        model="claude-sonnet-4.5",
        tools=[_tool("list_campaigns"), _tool("get_campaign")],
        local_subagents=[config],
    )
    with (
        patch("agent_common.core.model_factory.create_model", return_value=Mock()),
        patch(
            "agent_common.agents.dynamic_agent.create_dynamic_local_subagent"
        ) as factory,
    ):
        factory.return_value = {
            "name": config.name,
            "description": config.description,
            "runnable": Mock(),
        }
        build_runtime_context(user_config, agent_settings=Mock(), checkpointer=Mock())
    assert factory.call_count == 1
    return factory.call_args.kwargs


def test_all_tools_sub_agent_gets_the_whole_registry_as_a_catalog(monkeypatch):
    kwargs = _build(
        LocalLangGraphSubAgentConfig(
            name="alloy-ai-assistant",
            description="Embedded agent",
            system_prompt="Domain guidance.",
            all_tools=True,
        ),
        monkeypatch,
    )
    assert kwargs["inject_all_tools"] is None  # never the bind-all path
    assert {"list_campaigns", "get_campaign"} <= set(kwargs["tool_catalog"])


def test_plain_sub_agent_without_tools_gets_no_catalog(monkeypatch):
    kwargs = _build(
        LocalLangGraphSubAgentConfig(
            name="plain-agent",
            description="Plain agent",
            system_prompt="Prompt.",
        ),
        monkeypatch,
    )
    assert kwargs["tool_catalog"] is None
    assert kwargs["inject_all_tools"] is None


def test_the_orchestrator_can_call_a_connect_stand_in_itself():
    """A granted server the user must connect first: the orchestrator binds its stand-in, so
    it raises the connect card directly instead of delegating the same question."""
    from agent_common.core.connect_placeholder import connect_placeholder_tool
    from ringier_a2a_sdk.auth.need_credentials import NeedCredentials

    stand_in = connect_placeholder_tool(
        "github", NeedCredentials(server="github", reason="not_connected", holder="nannos")
    )
    user_config = UserConfig(
        user_id="user-123",
        user_sub="sub-123",
        name="Test User",
        email="test@example.com",
        access_token=SecretStr("test-token"),
        model="claude-sonnet-4.5",
        tools=[_tool("list_campaigns"), stand_in],
    )
    context = build_runtime_context(user_config, agent_settings=Mock(), checkpointer=Mock())
    assert "connect_github" in context.whitelisted_tool_names
    assert "list_campaigns" not in context.whitelisted_tool_names


def _console_catalog_search(calls: list) -> StructuredTool:
    async def search(**kwargs):
        calls.append(kwargs)
        return '{"results": []}', None

    return StructuredTool.from_function(
        coroutine=search,
        name="console_catalog_search",
        description="console search",
        response_format="content_and_artifact",
    )


def _catalog_user(tools: list, catalog_ids: list[str]) -> UserConfig:
    return UserConfig(
        user_id="user-123",
        user_sub="sub-123",
        name="Test User",
        email="test@example.com",
        access_token=SecretStr("test-token"),
        model="claude-sonnet-4.5",
        tools=tools,
        accessible_catalog_ids=catalog_ids,
    )


async def test_catalog_search_is_the_console_tool_under_its_old_name():
    """A user with catalogs gets ``catalog_search``; it runs console_catalog_search, which
    itself stays off the orchestrator's whitelist (one search tool, not two)."""
    calls: list = []
    user_config = _catalog_user([_console_catalog_search(calls)], ["cat-1"])
    with patch("agent_common.core.model_factory.is_embeddings_configured", return_value=True):
        context = build_runtime_context(user_config, agent_settings=Mock(), checkpointer=Mock())

    assert "catalog_search" in context.whitelisted_tool_names
    assert "console_catalog_search" not in context.whitelisted_tool_names
    tool = context.tool_registry["catalog_search"]
    assert set(tool.args) == {"query", "top_k", "slides_only", "include_thumbnails"}
    answer = await tool.ainvoke({"query": "revenue", "slides_only": True})
    assert answer == '{"results": []}'
    # Thumbnail links are asked for, never sent by default.
    assert calls == [{"query": "revenue", "top_k": 10, "slides_only": True, "include_thumbnails": False}]


def test_no_catalog_search_without_catalogs_or_embeddings():
    with patch("agent_common.core.model_factory.is_embeddings_configured", return_value=True):
        none = build_runtime_context(
            _catalog_user([_console_catalog_search([])], []), agent_settings=Mock(), checkpointer=Mock()
        )
    with patch("agent_common.core.model_factory.is_embeddings_configured", return_value=False):
        unconfigured = build_runtime_context(
            _catalog_user([_console_catalog_search([])], ["cat-1"]), agent_settings=Mock(), checkpointer=Mock()
        )
    missing = build_runtime_context(_catalog_user([_tool("x")], ["cat-1"]), agent_settings=Mock(), checkpointer=Mock())
    for context in (none, unconfigured, missing):
        assert "catalog_search" not in context.tool_registry


def test_an_agent_with_the_whole_registry_gets_one_catalog_search(monkeypatch):
    """The GP agent (and an all_tools sub-agent) is handed the registry; catalog_search is
    in it, so the console tool it calls is left out of what the agent sees, in both modes."""
    config = LocalLangGraphSubAgentConfig(
        name="alloy-ai-assistant", description="Embedded agent", system_prompt="Domain guidance.", all_tools=True
    )

    def build(catalog_mode: str) -> dict:
        monkeypatch.setenv("GP_TOOL_CATALOG", catalog_mode)
        user_config = _catalog_user([_tool("list_campaigns"), _console_catalog_search([])], ["cat-1"])
        user_config.local_subagents = [config]
        with (
            patch("agent_common.core.model_factory.create_model", return_value=Mock()),
            patch("agent_common.core.model_factory.is_embeddings_configured", return_value=True),
            patch("agent_common.agents.dynamic_agent.create_dynamic_local_subagent") as factory,
        ):
            factory.return_value = {"name": config.name, "description": config.description, "runnable": Mock()}
            context = build_runtime_context(user_config, agent_settings=Mock(), checkpointer=Mock())
        # Still resolvable by a whitelist that names it.
        assert "console_catalog_search" in context.tool_registry
        return factory.call_args.kwargs

    lazy = set(build("true")["tool_catalog"])
    assert "catalog_search" in lazy and "console_catalog_search" not in lazy and "list_campaigns" in lazy
    bound = {t.name for t in build("false")["inject_all_tools"]}
    assert "catalog_search" in bound and "console_catalog_search" not in bound and "list_campaigns" in bound
