"""The console's own MCP tools on the MCP front door (ADR-0018 point 9, Amendment 8).

The front door serves an outside chat client (ChatGPT, claude.ai) the user's gateway tools and
the console's own tools (``console_*``, ``scheduler_*``: the routes tagged ``MCP`` that the
console's ``/mcp`` serves, ``routers.console_mcp``), server ``console``.

* **Which.** Every console tool the user could call on the console's ``/mcp``, except the two
  that list the user's gateway tools (the outside client already has those through the front
  door, and they need the user's own gateway identity).
* **Annotations** are Nannos's: the console is our own API, so we know which routes only read
  (GET routes, plus web search/query/fetch and skill search, which read through a POST) and
  which delete (DELETE routes, and the skill-file removal, a POST). The client decides its
  confirmations by them.
* **How a call runs.** In process, as the user the front door resolved from the client's
  token — never with that token (it is for the front door alone). The route is called
  through the console's MCP server over its in-process ASGI transport, carrying the user
  (``ConsoleMcp.call``, ``utils.in_process``), so the route's own permission checks apply to
  exactly that user.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

import mcp.types as mcp_types

from ..models.user import User

logger = logging.getLogger(__name__)

#: The server name console tools are listed and audited under.
CONSOLE_SERVER = "console"

#: Read-only although their route is a POST (they search or fetch; nothing is stored).
_READ_ONLY_POSTS = frozenset({"console_web_search", "console_web_query", "console_web_fetch", "console_search_skills"})

#: Destructive although their route is a POST (it deletes what it names).
_DESTRUCTIVE_POSTS = frozenset({"console_delete_skill_file"})

#: Never served: they list the user's gateway tools, which the outside client already has
#: through the front door, and need the user's own gateway identity.
_NOT_SERVED = frozenset({"console_grep_mcp_tools", "console_list_mcp_servers"})

#: Shown only to a user who may triage bug reports (as on the console's own /mcp).
_TRIAGE_ONLY = frozenset({"console_set_bug_report_external_link"})


def front_door_console_name(tool: str) -> str:
    """The name an outside client sees: server-prefixed like gateway tools
    (``console_<tool>``), without doubling a prefix the tool already has."""
    return tool if tool.startswith(f"{CONSOLE_SERVER}_") else f"{CONSOLE_SERVER}_{tool}"


class ConsoleTools:
    """The console's MCP tools as the front door lists and calls them."""

    def __init__(self, console_mcp: Callable[[], Any]) -> None:
        #: The console's MCP server (``routers.console_mcp.ConsoleMcp``), or None.
        self._mcp = console_mcp

    def _server(self) -> Any:
        return self._mcp()

    def annotations(self, name: str) -> mcp_types.ToolAnnotations:
        """What Nannos knows of the tool from its route: read-only, or a write that deletes
        (destructive) or does not."""
        method = None
        server = self._server()
        if server is not None:
            method = server.method(name)
        if name in _READ_ONLY_POSTS or method == "get":
            return mcp_types.ToolAnnotations(read_only_hint=True, destructive_hint=False)
        return mcp_types.ToolAnnotations(
            read_only_hint=False, destructive_hint=method == "delete" or name in _DESTRUCTIVE_POSTS
        )

    def tools(self, user: User) -> list[mcp_types.Tool]:
        """The console tools this user could call (hidden and triage-only ones left out)."""
        from ..authorization import check_capability
        from ..config import config
        from .web_grounding import hidden_console_tools

        server = self._server()
        if server is None:
            return []
        hidden = set(hidden_console_tools(config.web_grounding)) | _NOT_SERVED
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
        if server is None or server.method(name) is None:
            return _error(f"Unknown console tool '{name}'.")
        try:
            result = await server.call(name, arguments, user=user)
        except Exception as e:  # noqa: BLE001 - reported as a failure, never echoing the request
            return _did_not_succeed(name, None, type(e).__name__)
        if result.is_error:
            return _did_not_succeed(name, _status_of(_text(result)), "error")
        return mcp_types.CallToolResult(content=list(result.content), is_error=False)


def _did_not_succeed(name: str, status: str | None, kind: str) -> mcp_types.CallToolResult:
    """A refused or failed console tool, naming its status but never echoing the response."""
    logger.info("Front door: console tool %s refused or failed (%s)", name, status or kind)
    return _error(
        f"'{front_door_console_name(name)}' did not succeed"
        + (f" (status {status})" if status else "")
        + ": you may not be allowed to do this, or the request was invalid."
    )


def _text(result: mcp_types.CallToolResult) -> str:
    return " ".join(c.text for c in result.content if isinstance(c, mcp_types.TextContent))


def _status_of(message: str) -> str | None:
    marker = "Status code: "
    if marker not in message:
        return None
    return message.split(marker, 1)[1].split(".", 1)[0].strip() or None


def _error(text: str) -> mcp_types.CallToolResult:
    return mcp_types.CallToolResult(content=[mcp_types.TextContent(type="text", text=text)], is_error=True)
