"""Nannos-owned tool access (ADR-0018 point 5) and the LiteLLM keys it is projected onto.

* A **grant** gives one group one tool server: all of its tools (``tools`` null) or a
  subset (upstream tool names, never gateway-prefixed). A user's access is the UNION over
  their groups.
* A user's **LiteLLM key** carries that union as its ``object_permission`` (Amendment 1).
  It reaches Nannos services only through ``POST /api/v1/tool-gateway/litellm/key``.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from .connection import ConnectionState, is_server_slug

#: An MCP tool name as the upstream declares it. MCP names may not contain "/", and a key
#: (``<server>/<tool>``) splits on the first one.
_MAX_TOOLS = 500


class ToolServerGrantWrite(BaseModel):
    """Body of ``PUT .../tool-grants/{server}``: all tools (``null``) or a non-empty subset."""

    tools: list[str] | None = Field(
        default=None,
        description="Upstream tool names this group may call on the server; null grants every tool.",
    )

    @field_validator("tools")
    @classmethod
    def _check_tools(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        cleaned = [t.strip() for t in value]
        if not cleaned:
            raise ValueError("must name at least one tool, or be null for every tool")
        if len(cleaned) > _MAX_TOOLS:
            raise ValueError(f"must name at most {_MAX_TOOLS} tools")
        for tool in cleaned:
            if not tool or len(tool) > 256 or "/" in tool:
                raise ValueError("each tool must be an upstream tool name (1-256 characters, no '/')")
        return sorted(set(cleaned))


class ToolServerGrant(BaseModel):
    id: int
    group_id: int
    server: str
    #: ``None``: every tool of the server.
    tools: list[str] | None = None
    created_at: datetime
    updated_at: datetime


class ToolServerGrantListResponse(BaseModel):
    grants: list[ToolServerGrant]


class EffectiveGrantSource(BaseModel):
    """One of the user's groups granting a server."""

    group_id: int
    group_name: str | None = None
    #: ``None``: every tool.
    tools: list[str] | None = None


class EffectiveServerAccess(BaseModel):
    """What a user may reach on one server, and why."""

    server: str
    #: The union over the granting groups: ``None`` when any grants every tool.
    tools: list[str] | None = None
    groups: list[EffectiveGrantSource]
    #: The user's own login when Nannos holds the server's per-user logins (a connection
    #: server exists); ``None`` for a server without one.
    connection: ConnectionState | None = None


class EffectiveToolAccess(BaseModel):
    """A user's access over their live groups' grants, per server."""

    user_id: str
    servers: list[EffectiveServerAccess]


GatewayKeyState = Literal["active", "revoking"]


class GatewayKeyStatus(BaseModel):
    """A user's LiteLLM key as admins see it: never the key itself."""

    user_id: str | None
    gateway: Literal["litellm"] = "litellm"
    state: GatewayKeyState
    key_alias: str
    #: Whether the key carries the user's current grant (``False``: a projection is pending).
    projected: bool
    projected_at: datetime | None = None
    created_at: datetime


class GatewayKeyStatusResponse(BaseModel):
    keys: list[GatewayKeyStatus]


class LiteLLMKeyResponse(BaseModel):
    """``POST /api/v1/tool-gateway/litellm/key``: the calling service's user's LiteLLM key."""

    api_key: str
    #: The server slugs the user's grant names that the proxy serves.
    servers: list[str]
    #: How long the caller may cache this answer.
    cache_seconds: int


def check_server_slug(server: str) -> str:
    if not is_server_slug(server):
        raise ValueError("server must be a server slug")
    return server


class LiteLLMContentLoggingSession(BaseModel):
    """One server whose tool-call content the proxy logs (masked), until ``until``."""

    #: The server's name at LiteLLM (``-`` folded to ``_``).
    server: str
    until: datetime


class LiteLLMContentLogging(BaseModel):
    """Every running content-logging session (ADR-0018 Amendment 3)."""

    servers: list[LiteLLMContentLoggingSession]
