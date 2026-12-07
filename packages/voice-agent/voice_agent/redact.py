"""Keep personal data out of logs.

A phone number or e-mail identifies a person; logs carry ids instead (the user id, the
Twilio CallSid). Where a number genuinely helps operations, only its last two digits are
shown.
"""

from __future__ import annotations


def mask_phone(number: str | None) -> str:
    """``+41791234567`` → ``…67``; empty or short input → ``…``."""
    digits = "".join(c for c in (number or "") if c.isdigit())
    return f"…{digits[-2:]}" if len(digits) >= 4 else "…"


def exc_kind(exc: BaseException) -> str:
    """An exception's type, for logs: its message can carry a URL with a phone number."""
    status = getattr(getattr(exc, "response", None), "status_code", None)
    return f"{type(exc).__name__} {status}" if status else type(exc).__name__
