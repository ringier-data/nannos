"""The console's own MCP tools on the MCP front door (ADR-0018 point 9).

The front door serves an outside chat client (ChatGPT, claude.ai) the user's gateway tools;
it also serves the console's own tools (``console_*``, ``scheduler_*``: the routes tagged
``MCP`` that fastapi_mcp exposes) when the client's profile selects them, server ``console``.

* **What a profile gets.** ``console/*`` covers the READ-ONLY console tools only (GET routes,
  plus web search/query/fetch and skill search, which read through a POST). A console tool
  that creates, changes or deletes something — sub-agents, skills, scheduled jobs, playbooks,
  bug reports, group defaults — and the two that list the user's gateway tools (the outside
  client already has those through the front door, and they need the user's own gateway
  identity) are listed only when the profile names them one by one
  (``console/scheduler_create_job``), and then only under the profile's risk ceiling like
  every other tool.
* **How a call runs.** In process, as the user the front door resolved from the client's
  token — never with that token (it is for the front door alone). The route is called
  through fastapi_mcp's own executor over an in-process ASGI transport carrying the user
  (``utils.in_process``), so the route's own permission checks apply to exactly that user.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

import httpx
import mcp.types as mcp_types

from ..models.user import User
from ..utils.in_process import as_user

logger = logging.getLogger(__name__)

#: The server name console tools are selected and scored under.
CONSOLE_SERVER = "console"

#: Read-only although their route is a POST (they search or fetch; nothing is stored).
_READ_ONLY_POSTS = frozenset({"console_web_search", "console_web_query", "console_web_fetch", "console_search_skills"})

#: Never in ``console/*``: they list the user's gateway tools, which the outside client
#: already has through the front door, and need the user's own gateway identity.
_NEVER_BY_DEFAULT = frozenset({"console_grep_mcp_tools", "console_list_mcp_servers"})

#: Shown only to a user who may triage bug reports (as on the console's own /mcp).
_TRIAGE_ONLY = frozenset({"console_set_bug_report_external_link"})


def front_door_console_name(tool: str) -> str:
    """The name an outside client sees: server-prefixed like gateway tools
    (``console_<tool>``), without doubling a prefix the tool already has."""
    return tool if tool.startswith(f"{CONSOLE_SERVER}_") else f"{CONSOLE_SERVER}_{tool}"


class ConsoleTools:
    """The console's MCP tools as the front door lists and calls them."""

    def __init__(self, mcp_server: Callable[[], Any], app: Callable[[], Any]) -> None:
        self._mcp = mcp_server
        self._app = app

    def _server(self) -> Any:
        return self._mcp()

    def read_only(self, name: str) -> bool:
        """Whether ``console/*`` covers the tool (see the module docstring)."""
        if name in _NEVER_BY_DEFAULT:
            return False
        if name in _READ_ONLY_POSTS:
            return True
        operation = (getattr(self._server(), "operation_map", None) or {}).get(name) or {}
        return str(operation.get("method", "")).lower() == "get"

    def tools(self, user: User) -> list[mcp_types.Tool]:
        """The console tools this user could call (hidden and triage-only ones left out)."""
        from ..authorization import check_capability
        from ..config import config
        from .web_grounding import hidden_console_tools

        server = self._server()
        if server is None:
            return []
        hidden = set(hidden_console_tools(config.web_grounding))
        triage = user.is_administrator or any(
            check_capability(user.role, "bug_reports", c) for c in ("triage", "triage.admin")
        )
        if not triage:
            hidden |= _TRIAGE_ONLY
        return [t for t in server.tools if t.name not in hidden]

    async def call(self, user: User, name: str, arguments: dict[str, Any]) -> mcp_types.CallToolResult:
        """Run the console tool ``name`` in process as ``user``. A refusal or failure of the
        route is a tool error naming its status, never echoing the request."""
        server = self._server()
        if server is None or name not in server.operation_map:
            return _error(f"Unknown console tool '{name}'.")
        transport = httpx.ASGITransport(app=as_user(self._app(), user), raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://apiserver") as client:
            try:
                # The class's executor, not the instance's keepalive shadow (which needs the
                # console /mcp request context this call does not have).
                content = await type(server)._execute_api_tool(
                    server,
                    client=client,
                    tool_name=name,
                    arguments=arguments,
                    operation_map=server.operation_map,
                    http_request_info=None,
                )
            except Exception as e:  # noqa: BLE001 - fastapi_mcp raises on any 4xx/5xx
                status = _status_of(str(e))
                logger.info("Front door: console tool %s refused or failed (%s)", name, status or type(e).__name__)
                return _error(
                    f"'{front_door_console_name(name)}' did not succeed"
                    + (f" (status {status})" if status else "")
                    + ": you may not be allowed to do this, or the request was invalid."
                )
        return mcp_types.CallToolResult(content=list(content), isError=False)


def _status_of(message: str) -> str | None:
    marker = "Status code: "
    if marker not in message:
        return None
    return message.split(marker, 1)[1].split(".", 1)[0].strip() or None


def _error(text: str) -> mcp_types.CallToolResult:
    return mcp_types.CallToolResult(content=[mcp_types.TextContent(type="text", text=text)], isError=True)
