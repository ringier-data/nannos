"""Ringier A2A SDK - Shared components for A2A agents and servers."""

from ringier_a2a_sdk.cost_tracking.logger import (
    CostLogger,
    add_to_cost_batch,
    flush_cost_batch,
    get_request_access_token,
    get_request_conversation_id,
    get_request_credentials,
    get_request_user_sub,
    is_cost_batching_active,
    set_request_access_token,
    set_request_conversation_id,
    set_request_user_sub,
    start_cost_batching,
)

from .models import AgentStreamResponse, BaseAgentStreamResponse, TodoItem, UserConfig
from .utils.mcp_compat import ensure_mcp_compat as _ensure_mcp_compat
from .utils.schema_cleaning import CleanupLevel, clean_schema_properties, validate_and_clean_tool_dict

# Accept MCP tools whose structured output is not a JSON object (see utils/mcp_compat).
# Installed once here, so every MCP client in every service that uses the SDK is covered
# without a per-module call; a no-op when the optional ``mcp`` package is absent.
_ensure_mcp_compat()


# Lazy import for CostTrackingCallback (requires langchain_core)
def __getattr__(name):
    if name == "CostTrackingCallback":
        from .cost_tracking import CostTrackingCallback

        return CostTrackingCallback
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__version__ = "0.7.0"

__all__ = [
    "BaseAgentStreamResponse",
    "AgentStreamResponse",
    "UserConfig",
    "TodoItem",
    "CostLogger",
    "CostTrackingCallback",
    "set_request_access_token",
    "set_request_conversation_id",
    "set_request_user_sub",
    "get_request_access_token",
    "get_request_conversation_id",
    "get_request_user_sub",
    "get_request_credentials",
    "start_cost_batching",
    "is_cost_batching_active",
    "add_to_cost_batch",
    "flush_cost_batch",
]
