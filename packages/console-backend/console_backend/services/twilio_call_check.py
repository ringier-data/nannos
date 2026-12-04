"""Ask Twilio whether a CallSid is a live inbound call, and from which number.

Used to verify an inbound-call registration (``VOICE_INBOUND_TWILIO_CHECK``): without it,
whoever holds the voice-agent's credentials could register a made-up CallSid for any user.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass

import httpx

logger = logging.getLogger(__name__)

_LIVE = frozenset({"queued", "ringing", "in-progress"})
_TIMEOUT = httpx.Timeout(5.0)


@dataclass(frozen=True)
class TwilioCall:
    status: str
    direction: str
    from_number: str

    @property
    def is_live_inbound(self) -> bool:
        return self.direction == "inbound" and self.status in _LIVE


def _credentials() -> tuple[str, str, str] | None:
    account = os.getenv("TWILIO_ACCOUNT_SID", "")
    key = os.getenv("TWILIO_API_KEY", "") or os.getenv("TWILIO_VERIFY_API_KEY", "")
    secret = os.getenv("TWILIO_API_SECRET", "") or os.getenv("TWILIO_VERIFY_API_SECRET", "")
    return (account, key, secret) if account and key and secret else None


async def fetch_call(call_sid: str) -> TwilioCall | None:
    """The call as Twilio reports it, or None when it can't be had (unknown SID, no
    credentials, Twilio unreachable). None is a refusal: the caller fails closed."""
    creds = _credentials()
    if creds is None:
        logger.error("Twilio call check is on but Twilio credentials are not configured")
        return None
    account, key, secret = creds
    url = f"https://api.twilio.com/2010-04-01/Accounts/{account}/Calls/{call_sid}.json"
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            resp = await client.get(url, auth=(key, secret))
        if resp.status_code != 200:
            logger.warning("Twilio call check for %s answered %s", call_sid, resp.status_code)
            return None
        body = resp.json()
        return TwilioCall(
            status=str(body.get("status") or ""),
            direction=str(body.get("direction") or ""),
            from_number=str(body.get("from") or ""),
        )
    except httpx.HTTPError as exc:
        logger.warning("Twilio call check for %s failed: %s", call_sid, type(exc).__name__)
        return None
