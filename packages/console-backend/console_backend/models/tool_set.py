"""Tool sets: a named selection of tools the MCP front door serves at its own URL.

A set names tools across servers the way a sub-agent's whitelist does: ``<server>/<tool>``
for a gateway tool, the tool's own name for a console tool (``console_catalog_search``); and
``<server>/*`` for every tool of a server, including tools it adds later. It
is assigned to groups; their members may use it. A set only narrows: a member gets the
set's tools they already have, never one they do not (ADR-0018 Amendment 12).
"""

from __future__ import annotations

import re
import unicodedata
from datetime import datetime

from pydantic import BaseModel, Field, field_validator
from ringier_a2a_sdk.tools import CONSOLE_SERVER, ToolRef, is_console_tool_name

#: A slug is one URL path segment: lowercase letters, digits and single hyphens.
_SLUG = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
SLUG_MAX_LENGTH = 48
#: Not a set's slug: `<front door>/sets/<slug>/code` is a set in code mode, and a set named
#: "code" would read as that path cut short.
RESERVED_SLUGS = frozenset({"code"})
MAX_TOOLS = 500
#: The tool part of an entry that stands for every tool of its server, including tools the
#: server adds later.
WHOLE_SERVER = "*"
_MAX_ENTRY_LENGTH = 300
#: Entries accepted in one request before any is looked at (a whole server's tools collapse
#: into one entry, so a request may hold more than MAX_TOOLS).
_MAX_SUBMITTED = 5000


def check_slug(value: str) -> str:
    """The slug, exactly as given: nothing is stripped (" sales" and "sales\n" are not
    "sales"), and the whole value must match (``match`` with ``$`` accepts a trailing newline)."""
    slug = value or ""
    if len(slug) > SLUG_MAX_LENGTH or not _SLUG.fullmatch(slug):
        raise ValueError(f"must be lowercase letters, digits and single hyphens, at most {SLUG_MAX_LENGTH} characters")
    if slug in RESERVED_SLUGS:
        raise ValueError(f"{slug!r} is reserved")
    return slug


def whole_server(entry: str) -> str | None:
    """The server an entry takes whole (``<server>/*``), or None for any other entry."""
    server, separator, tool = entry.partition("/")
    return server if separator and tool == WHOLE_SERVER else None


def _plain(entry: str) -> bool:
    """No whitespace and no control or format characters (a bidi override in a tool name
    would show an administrator something other than what is stored)."""
    return not any(c.isspace() or unicodedata.category(c).startswith("C") for c in entry)


def check_tools(values: list[str]) -> list[str]:
    """The entries stripped and deduplicated, in the order given. A server taken whole
    (``<server>/*``) replaces that server's individual tools, so it counts as one entry."""
    if len(values) > _MAX_SUBMITTED:
        raise ValueError(f"at most {_MAX_SUBMITTED} entries in one request")
    tools: list[str] = []
    seen: set[str] = set()
    for value in values:
        entry = (value or "").strip()
        if not entry or len(entry) > _MAX_ENTRY_LENGTH or not _plain(entry):
            raise ValueError("each tool must be '<server>/<tool>' or a console tool name, without spaces")
        if WHOLE_SERVER in entry:
            server = whole_server(entry)
            if not server or WHOLE_SERVER in server or "/" in server:
                raise ValueError("'*' is only allowed as '<server>/*', for every tool of a server")
            if server == CONSOLE_SERVER:
                raise ValueError("the console's tools are picked one by one; 'console/*' is not allowed")
        elif "/" not in entry and not is_console_tool_name(entry):
            # A set is newer than "<server>/<tool>" keys: a name without a "/" is a console
            # tool's, never a gateway tool's old "<server>_<tool>" spelling.
            raise ValueError(f"{entry!r} is neither '<server>/<tool>' nor a console tool's name")
        elif "/" in entry and ToolRef.try_parse(entry) is None:
            # The gateway parses entries this way: "/foo" or "github/" would select nothing.
            raise ValueError(f"{entry!r} is not '<server>/<tool>'")
        if entry not in seen:
            seen.add(entry)
            tools.append(entry)
    whole = {server for entry in tools if (server := whole_server(entry))}
    tools = [e for e in tools if whole_server(e) or e.partition("/")[0] not in whole or "/" not in e]
    if len(tools) > MAX_TOOLS:
        raise ValueError(f"at most {MAX_TOOLS} tools")
    return tools


class ToolSetGroup(BaseModel):
    id: int
    name: str


class ToolSet(BaseModel):
    """A tool set as an administrator sees it."""

    id: int
    slug: str
    name: str
    description: str | None = None
    tools: list[str] = Field(default_factory=list)
    groups: list[ToolSetGroup] = Field(default_factory=list)
    #: The URL an outside app is given (set by the router, from ``FRONT_DOOR_RESOURCE_URL``).
    url: str | None = None
    created_at: datetime
    updated_at: datetime


class ToolSetListResponse(BaseModel):
    tool_sets: list[ToolSet]


class ToolSetCreate(BaseModel):
    slug: str
    name: str = Field(min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=1000)
    tools: list[str] = Field(default_factory=list)
    group_ids: list[int] = Field(default_factory=list)

    _slug = field_validator("slug")(check_slug)
    _tools = field_validator("tools")(check_tools)


class ToolSetUpdate(BaseModel):
    """Omitted fields are unchanged. The slug cannot change: outside apps store the URL."""

    name: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=1000)
    tools: list[str] | None = None
    group_ids: list[int] | None = None

    @field_validator("tools")
    @classmethod
    def _tools(cls, value: list[str] | None) -> list[str] | None:
        return None if value is None else check_tools(value)


class UserToolSet(BaseModel):
    """A tool set as one of its users reads it: what it is and where to connect. It carries no
    entries: they name tools on servers a member may never have been granted. The tool-gateway
    reads them separately (:class:`ToolSetEntries`)."""

    slug: str
    name: str
    description: str | None = None
    #: How many entries the set holds (a whole server counts as one).
    tool_count: int = 0
    url: str | None = None


class ToolSetEntries(BaseModel):
    """A set's entries, for the tool-gateway acting for one of its users: what it filters that
    user's own tools with. No one else is given them."""

    slug: str
    tools: list[str]


class UserToolSetListResponse(BaseModel):
    tool_sets: list[UserToolSet]
