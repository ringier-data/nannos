"""A stand-in tool for a server the user may use but has not connected (ADR-0018).

A server whose login Nannos holds lists its tools only with the user's own upstream token
(LiteLLM asks the upstream as the user; GitHub, for one, refuses even ``tools/list``
without it). A user who is granted such a server but has not connected it — or whose
connection expired or was refused — would otherwise see no trace of it: the agent cannot
call what it never saw, so it can never raise the authorization card that would let the
user connect.

So discovery puts exactly one stand-in in the catalogue for such a server:
``connect_<server>``, no arguments, read-only. Calling it never touches the server: it
raises the server's :class:`NeedCredentialsError` (with the connect link), which the
in-task authorization path turns into the card. Once the user is connected, the next
discovery lists the server's real tools and no stand-in (the per-user catalogue key
carries the connection state, see console-backend's entitlement version).

The stand-in is not a tool of the server: it carries no ``tool_ref`` (so no whitelist,
stored selection or risk record can name it), and :func:`is_connect_placeholder` lets the
approval gate treat it as risk-free.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from langchain_core.tools import BaseTool, StructuredTool
from pydantic import BaseModel, ConfigDict
from ringier_a2a_sdk.auth.need_credentials import NeedCredentials, NeedCredentialsError
from ringier_a2a_sdk.tools import CONNECT_FIRST_META_KEY, NannosToolGateway, sanitize_tool_name

#: Marks the stand-in in ``tool.metadata``.
PLACEHOLDER_KEY = "nannos_connect_placeholder"
#: The gateway that listed a gateway tool (``ToolGateway.name``), stamped by discovery.
GATEWAY_METADATA_KEY = "nannos_gateway"


class _NoArgs(BaseModel):
    model_config = ConfigDict(extra="ignore")


def placeholder_name(server: str) -> str:
    """The stand-in's model-facing name: ``connect_<server>``."""
    return sanitize_tool_name(f"connect_{server}")


def connect_placeholder_tool(
    server: str,
    need: NeedCredentials,
    display_name: str | None = None,
    *,
    recheck: Callable[[], Awaitable[Any]] | None = None,
) -> BaseTool:
    """The stand-in for ``server``: calling it raises ``need`` (the in-task auth card).

    ``recheck`` asks for the user's credential again at call time (the upstream provider):
    once the user has connected — the card's "continue" re-runs this very call — it
    answers that the server is ready instead of asking again. It raises
    ``NeedCredentialsError`` while the user still has to connect.
    """
    label = display_name or server
    state = {
        "expired": f"The user's {label} connection has expired",
        "rejected": f"{label} no longer accepts the user's connection",
    }.get(str(need.reason), f"The user has not connected {label}")

    async def _ask_to_connect(**_: Any) -> str:
        if recheck is None:
            raise NeedCredentialsError(need)
        await recheck()  # raises NeedCredentialsError while still not connected
        return (
            f"{label} is connected now. Its tools are available: continue with the user's request using "
            f"{label}'s tools (list them again if you do not see them yet)."
        )

    def _sync(**_: Any) -> str:
        raise NeedCredentialsError(need)

    return StructuredTool.from_function(
        func=_sync,
        coroutine=_ask_to_connect,
        name=placeholder_name(server),
        description=(
            f"{label} (connect first). {state}, so its tools are not available yet. Call this when the "
            f"user's request needs {label}: it asks the user to connect their {label} account. Once they "
            f"have, {label}'s tools are available. Takes no arguments and changes nothing."
        ),
        args_schema=_NoArgs,
        metadata={
            PLACEHOLDER_KEY: True,
            "server_name": server,
            "title": f"{label} (connect first)",
            # MCP-style annotations: it reads nothing and changes nothing.
            "annotations": {"readOnlyHint": True, "idempotentHint": True, "destructiveHint": False},
        },
    )


def is_connect_placeholder(tool: Any) -> bool:
    """Whether ``tool`` is a connect stand-in (risk-free, never a stored tool): this module's
    own, or the tool-gateway service's (``_meta`` :data:`CONNECT_FIRST_META_KEY`, Amendment 11)."""
    metadata = getattr(tool, "metadata", None)
    if not isinstance(metadata, dict):
        return False
    if metadata.get(PLACEHOLDER_KEY) is True:
        # This module's own stand-in: never a tool a listing produced.
        from agent_common.core.tool_catalogue import LazyMcpTool

        return not isinstance(tool, LazyMcpTool)
    # The tool-gateway's flag counts only on a tool the tool-gateway listed: any upstream server
    # can put the same key in its own ``_meta`` to skip approval (the service strips it from
    # upstream tools; a gateway reached directly does not).
    meta = metadata.get("_meta")
    return (
        metadata.get(GATEWAY_METADATA_KEY) == NannosToolGateway.name
        and isinstance(meta, dict)
        and meta.get(CONNECT_FIRST_META_KEY) is True
    )
