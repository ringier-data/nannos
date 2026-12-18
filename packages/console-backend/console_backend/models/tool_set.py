"""Tool sets: a named selection of tools the MCP front door serves at its own URL.

A set names tools across servers the way a sub-agent's whitelist does: ``<server>/<tool>``
for a gateway tool, the tool's own name for a console tool (``console_catalog_search``). It
is assigned to groups; their members may use it. A set only narrows: a member gets the
set's tools they already have, never one they do not (ADR-0018 Amendment 12).
"""

from __future__ import annotations

import re
from datetime import datetime

from pydantic import BaseModel, Field, field_validator

#: A slug is one URL path segment: lowercase letters, digits and single hyphens.
_SLUG = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
SLUG_MAX_LENGTH = 48
MAX_TOOLS = 500
_MAX_ENTRY_LENGTH = 300


def check_slug(value: str) -> str:
    slug = (value or "").strip()
    if len(slug) > SLUG_MAX_LENGTH or not _SLUG.match(slug):
        raise ValueError(f"must be lowercase letters, digits and single hyphens, at most {SLUG_MAX_LENGTH} characters")
    return slug


def check_tools(values: list[str]) -> list[str]:
    """The entries stripped and deduplicated, in the order given."""
    tools: list[str] = []
    for value in values:
        entry = (value or "").strip()
        if not entry or len(entry) > _MAX_ENTRY_LENGTH or any(c.isspace() for c in entry):
            raise ValueError("each tool must be '<server>/<tool>' or a console tool name, without spaces")
        if entry not in tools:
            tools.append(entry)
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
    #: The URL an outside app is given; null when the front door's URL is not known here.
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
    """A tool set as one of its users (and the tool-gateway, with that user's token) reads it."""

    slug: str
    name: str
    description: str | None = None
    tools: list[str] = Field(default_factory=list)
    url: str | None = None


class UserToolSetListResponse(BaseModel):
    tool_sets: list[UserToolSet]
