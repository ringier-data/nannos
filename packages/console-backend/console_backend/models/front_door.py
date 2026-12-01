"""The MCP front door for outside chat clients (ADR-0018 point 9).

Admin data:

* **Profiles**: which tools an outside client may see and call, as selectors over tool
  identity (``"<server>/<tool>"`` or ``"<server>/*"``), and the risk ceiling below which a
  tool is callable without a Nannos approval card (the client has none).
* **Clients**: which OAuth client of the identity provider gets which profile, recognised
  by its exact client id or, for a dynamically registered client, by the prefix of its
  redirect URIs.

A client with no profile gets nothing.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, field_validator
from ringier_a2a_sdk.tools import sanitize_tool_name

from .connection import SERVER_SLUG_PATTERN, is_server_slug

#: The highest ceiling a profile may have: the agents' default approval threshold. A call
#: an agent would have asked the user about is never run for an outside client, which has
#: no Nannos approval card.
MAX_RISK_CEILING = 0.8
#: The default ceiling: the read-only cut the console's one-off invoke uses.
DEFAULT_RISK_CEILING = 0.4

#: Every tool of a server: ``"<server>/*"``.
WILDCARD = "*"

MatchKind = Literal["client_id", "redirect_uri_prefix"]


def _check_selector(raw: str) -> str:
    """``"<server>/<tool>"`` or ``"<server>/*"``. Errors name the rule, not the value."""
    value = raw.strip()
    server, sep, tool = value.partition("/")
    if not sep or not tool:
        raise ValueError("each tool selector must be '<server>/<tool>' or '<server>/*'")
    if not is_server_slug(server):
        raise ValueError(f"a selector's server must match {SERVER_SLUG_PATTERN}")
    if "/" in tool or any(ch.isspace() for ch in tool):
        raise ValueError("a selector's tool must not contain '/' or whitespace")
    return value


def _clean_selectors(values: list[str] | None) -> list[str] | None:
    if values is None:
        return None
    seen: list[str] = []
    for raw in values:
        selector = _check_selector(raw)
        if selector not in seen:
            seen.append(selector)
    return seen


def selector_matches(selectors: list[str], server: str, tool: str) -> bool:
    """Whether a profile's selectors cover the tool ``server/tool``.

    Tool parts compare in their exposed form (``ToolRef.match_key``), so a selector written
    from an exposed name (``okrs_v1_search``) covers the upstream ``okrs.v1.search``.
    """
    folded = sanitize_tool_name(tool)
    for selector in selectors:
        s_server, _, s_tool = selector.partition("/")
        if s_server == server and (s_tool == WILDCARD or sanitize_tool_name(s_tool) == folded):
            return True
    return False


def _check_match(kind: str, value: str) -> str:
    value = value.strip()
    if not value:
        raise ValueError("match_value must not be empty")
    if any(ch.isspace() for ch in value):
        raise ValueError("match_value must not contain whitespace")
    if kind == "redirect_uri_prefix":
        parts = urlsplit(value)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("a redirect_uri_prefix must be an absolute http(s) URL")
        if "@" in parts.netloc or parts.query or parts.fragment:
            raise ValueError("a redirect_uri_prefix must not carry credentials, a query or a fragment")
        if not parts.path.startswith("/"):
            raise ValueError("a redirect_uri_prefix must include a path (at least '/')")
    return value


# ------------------------------------------------------------------------- profiles


class FrontDoorProfileCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=2000)
    tools: list[str] = Field(default_factory=list, max_length=500)
    risk_ceiling: float = Field(default=DEFAULT_RISK_CEILING, gt=0, le=MAX_RISK_CEILING)

    _tools = field_validator("tools")(_clean_selectors)


class FrontDoorProfileUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=2000)
    tools: list[str] | None = Field(default=None, max_length=500)
    risk_ceiling: float | None = Field(default=None, gt=0, le=MAX_RISK_CEILING)

    _tools = field_validator("tools")(_clean_selectors)


class FrontDoorProfile(BaseModel):
    id: int
    name: str
    description: str | None = None
    tools: list[str]
    risk_ceiling: float
    client_count: int = 0
    created_by: str
    created_at: datetime
    updated_at: datetime


class FrontDoorProfileListResponse(BaseModel):
    profiles: list[FrontDoorProfile]


# -------------------------------------------------------------------------- clients


class FrontDoorClientCreate(BaseModel):
    display_name: str = Field(min_length=1, max_length=100)
    match_kind: MatchKind
    match_value: str = Field(min_length=1, max_length=2048)
    profile_id: int
    enabled: bool = True

    def checked(self) -> FrontDoorClientCreate:
        """The body with ``match_value`` normalised for its kind; ValueError names the rule."""
        return self.model_copy(update={"match_value": _check_match(self.match_kind, self.match_value)})


class FrontDoorClientUpdate(BaseModel):
    display_name: str | None = Field(default=None, min_length=1, max_length=100)
    profile_id: int | None = None
    enabled: bool | None = None


class FrontDoorClient(BaseModel):
    id: int
    display_name: str
    match_kind: MatchKind
    match_value: str
    profile_id: int
    profile_name: str
    enabled: bool
    created_by: str
    created_at: datetime
    updated_at: datetime


class FrontDoorClientListResponse(BaseModel):
    clients: list[FrontDoorClient]
    #: The front door's URL: what a user enters into the outside client.
    resource_url: str
    #: Where the outside client is sent to sign the user in.
    authorization_server: str
    #: Whether the front door is served by this deployment (``FRONT_DOOR_ENABLED``).
    enabled: bool
