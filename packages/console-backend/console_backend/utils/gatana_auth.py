"""The Gatana gateway's own token: a user token exchanged for the gateway's audience.

Only what is genuinely Gatana-specific lives here — the admin calls that manage Gatana
teams and server access (outbound SCIM projection). Tool listing and tool calls go through
the tool-gateway seam (``services/tool_gateways.py``) instead, which asks each gateway how
it identifies the user.
"""

import logging

from fastapi import HTTPException, Request

from ..config import config
from ..models.user import User
from .user_token import exchange_for_audience, get_user_subject_token

logger = logging.getLogger(__name__)


async def exchange_for_gatana(subject_token: str) -> str:
    """Exchange a user-scoped token for one the Gatana gateway will accept."""
    return await exchange_for_audience(subject_token, config.mcp_gateway.client_id)


async def get_gatana_token(request: Request, user: User) -> str:
    """The MCP gateway token for this request's user.

    Gatana validates the audience and rejects a token minted for any other client, so
    every path to the gateway ends here.

    Raises:
        HTTPException: If the token is missing, expired, or the exchange fails.
    """
    subject_token = await get_user_subject_token(request, user)
    try:
        token = await exchange_for_gatana(subject_token)
        logger.info(f"Exchanged token for {config.mcp_gateway.client_id} audience (user {user.id})")
        return token
    except ValueError as e:
        logger.error(f"Token exchange failed: {e}")
        raise HTTPException(status_code=401, detail=f"Token exchange failed: {e}")
