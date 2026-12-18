"""What console-backend serves for the tool-gateway service (ADR-0018 Amendment 10): the
front-door token trade and the gateway's tool-call log as the console reads it."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field


class FrontDoorTokenRequest(BaseModel):
    """The outside app's front-door access token, as the gateway received it."""

    token: str = Field(min_length=1, max_length=16384)


class FrontDoorTokenResponse(BaseModel):
    """The user's token for the tool-gateway's audience, minted from their vaulted offline token."""

    access_token: str
    expires_in: int
    user_id: str


class ToolGatewayError(BaseModel):
    """A refusal of a tool-gateway route: a machine-readable ``code`` and a ``message`` for
    the user (or the operator)."""

    code: str
    message: str


class ToolCall(BaseModel):
    """One tool call the tool-gateway served (its ``tool_calls`` table). Never argument values."""

    id: str
    at: datetime
    user_id: str | None = None
    #: Where the call came from: ``front_door`` (an outside app) for now.
    channel: str
    #: The outside app's OAuth client id (``azp`` of its front-door token).
    client: str | None = None
    #: The client's conversation and request ids, when it sends them.
    conversation: str | None = None
    client_request: str | None = None
    #: The code-mode script the call was made from (calls of one script share it).
    script_id: str | None = None
    gateway: str | None = None
    server: str | None = None
    tool: str | None = None
    outcome: str
    elapsed_ms: int | None = None
    #: The argument names (never their values).
    arg_keys: list[str] | None = None
    #: For an ``execute`` script: how many tool calls it started, and its code's length.
    calls_started: int | None = None
    code_chars: int | None = None
    #: The slug of the tool set the call came through (``<front door>/sets/<slug>``); None
    #: for a call on the front door itself.
    tool_set: str | None = None


class ToolCallPage(BaseModel):
    """A page of tool calls, newest first; ``next_cursor`` fetches the next (None: the last)."""

    items: list[ToolCall]
    next_cursor: str | None = None


class ToolCallTool(BaseModel):
    """A tool, by its server."""

    server: str
    tool: str


class ToolCallFacets(BaseModel):
    """The values the tool-call log's filters can take, in a time window (sorted, capped)."""

    servers: list[str]
    tools: list[ToolCallTool]
    clients: list[str]
    channels: list[str]
    outcomes: list[str]
