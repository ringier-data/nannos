"""Ask Twilio whether a CallSid is a live inbound call, and from which number.

Used to verify an inbound-call registration (``VOICE_INBOUND_TWILIO_CHECK``): without it,
whoever holds the voice-agent's credentials could register a made-up CallSid for any user.

It assumes the voice-agent's Keycloak and Twilio secrets are not both compromised: a holder
of both could list live calls and claim a real call's one mint before the voice-agent does
(that same Twilio key could already redirect the call). Give the voice-agent a Twilio key
that needs no call listing where possible.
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
    """The account and ONE key pair: the voice key pair if complete, else the Verify pair.

    Chosen as a unit, so a half-set pair is never completed with the other pair's secret.
    """
    account = os.getenv("TWILIO_ACCOUNT_SID", "")
    for key_var, secret_var in (("TWILIO_API_KEY", "TWILIO_API_SECRET"), ("TWILIO_VERIFY_API_KEY", "TWILIO_VERIFY_API_SECRET")):
        key, secret = os.getenv(key_var, ""), os.getenv(secret_var, "")
        if account and key and secret:
            return account, key, secret
    return None


def _api_host() -> str:
    """Twilio's API host for the region that processes the calls: API keys are region-scoped,
    so a key from IE1 is refused by the default US1 host. ``TWILIO_REGION`` / ``TWILIO_EDGE``
    as the voice-agent uses them (e.g. ie1 / dublin → api.dublin.ie1.twilio.com)."""
    region, edge = os.getenv("TWILIO_REGION", ""), os.getenv("TWILIO_EDGE", "")
    if region and edge:
        return f"api.{edge}.{region}.twilio.com"
    if region:
        return f"api.{region}.twilio.com"
    return "api.twilio.com"


async def fetch_call(call_sid: str) -> TwilioCall | None:
    """The call as Twilio reports it, or None when it can't be had (unknown SID, no
    credentials, Twilio unreachable). None is a refusal: the caller fails closed."""
    creds = _credentials()
    if creds is None:
        logger.error("Twilio call check is on but Twilio credentials are not configured")
        return None
    account, key, secret = creds
    url = f"https://{_api_host()}/2010-04-01/Accounts/{account}/Calls/{call_sid}.json"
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
