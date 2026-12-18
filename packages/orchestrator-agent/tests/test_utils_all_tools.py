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
        patch("agent_common.agents.dynamic_agent.create_dynamic_local_subagent") as factory,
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


def _console_tool(name: str) -> StructuredTool:
    async def run(**kwargs):
        return "{}", None

    return StructuredTool.from_function(
        coroutine=run, name=name, description=name, response_format="content_and_artifact"
    )


CATALOG_TOOLS = ["console_catalog_search", "console_list_catalogs"]


def _catalog_user(catalog_ids: list[str], *, catalog_tools: bool = True) -> UserConfig:
    tools = [_tool("list_campaigns"), *(_console_tool(n) for n in (CATALOG_TOOLS if catalog_tools else []))]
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


def _context(user_config: UserConfig, *, embeddings: bool = True):
    """``embeddings=False``: the defaults were read and hold no embedding model."""
    with patch("agent_common.core.model_factory.embedding_default_known_absent", return_value=not embeddings):
        return build_runtime_context(user_config, agent_settings=Mock(), checkpointer=Mock())


def test_a_user_with_catalogs_gets_the_consoles_catalog_tools_without_a_whitelist():
    """Catalog search is console-backend's tool, called by its own name: no agent-side copy
    and no second name for it."""
    context = _context(_catalog_user(["cat-1"]))
    assert set(CATALOG_TOOLS) <= context.whitelisted_tool_names
    assert "catalog_search" not in context.tool_registry
    assert "list_campaigns" not in context.whitelisted_tool_names


def test_catalog_search_is_not_offered_where_it_cannot_work():
    """Without a catalog both tools leave the registry, so neither the orchestrator nor a
    sub-agent it hosts (which binds the search as an essential tool, or is handed the whole
    registry) sees them. Without an embedding model only the search goes: listing needs none."""
    none = _context(_catalog_user([]))
    assert not set(CATALOG_TOOLS) & set(none.tool_registry)
    assert not set(CATALOG_TOOLS) & none.whitelisted_tool_names

    no_model = _context(_catalog_user(["cat-1"]), embeddings=False)
    assert "console_catalog_search" not in no_model.tool_registry
    assert "console_list_catalogs" in no_model.whitelisted_tool_names

    # A console that does not list the tools (an older one): nothing to offer, nothing breaks.
    older = _context(_catalog_user(["cat-1"], catalog_tools=False))
    assert not set(CATALOG_TOOLS) & set(older.tool_registry)


def test_a_defaults_fetch_that_failed_does_not_hide_the_search():
    """Only a known-absent embedding model takes the search away. A cold or failed read of the
    model defaults looks like "none configured" to is_embeddings_configured; the console can
    still search, so the tool stays for the turn."""
    with (
        patch("agent_common.core.model_factory.is_embeddings_configured", return_value=False),
        patch("agent_common.core.model_factory.embedding_default_known_absent", return_value=False),
    ):
        context = build_runtime_context(_catalog_user(["cat-1"]), agent_settings=Mock(), checkpointer=Mock())
    assert set(CATALOG_TOOLS) <= context.whitelisted_tool_names


def test_every_sub_agent_can_bind_the_search_as_an_essential_tool(monkeypatch):
    from agent_common.agents.dynamic_agent import CONSOLE_CATALOG_SEARCH_TOOL

    config = LocalLangGraphSubAgentConfig(name="plain-agent", description="Plain agent", system_prompt="Prompt.")
    user_config = _catalog_user(["cat-1"])
    user_config.local_subagents = [config]
    with (
        patch("agent_common.core.model_factory.create_model", return_value=Mock()),
        patch("agent_common.core.model_factory.embedding_default_known_absent", return_value=False),
        patch("agent_common.agents.dynamic_agent.create_dynamic_local_subagent") as factory,
    ):
        factory.return_value = {"name": config.name, "description": config.description, "runnable": Mock()}
        build_runtime_context(user_config, agent_settings=Mock(), checkpointer=Mock())
    # The sub-agent picks its essential tools, by name, from what the orchestrator hands it.
    handed = {t.name for t in factory.call_args.kwargs["orchestrator_tools"]}
    assert CONSOLE_CATALOG_SEARCH_TOOL in handed
