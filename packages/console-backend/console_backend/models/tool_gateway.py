"""What console-backend serves for the tool-gateway service (ADR-0018 Amendment 10): the
front-door token trade."""

from __future__ import annotations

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
