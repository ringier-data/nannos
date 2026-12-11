"""Nannos adapter: a ``NeedCredentials`` Nannos itself produced → the model.

Two places carry one:

- **The 409 from console-backend's ``access-token`` route** (ADR-0018 Contract 3): the body
  IS a ``NeedCredentials``. Accepted bare, under FastAPI's ``detail``, or under the
  :data:`~.model.ENVELOPE_KEY` envelope.
- **Text** — a :class:`~.model.NeedCredentialsError` flattened by a retry middleware or a
  tool node: ``{"need_credentials": {...}}`` as the whole text or embedded in it. Only the
  envelope is recognised in text, and the inner object must validate as the full model, so
  a business payload with a ``server`` or ``reason`` key never matches.
"""

from __future__ import annotations

import json
import re
from typing import Any

import httpx
from pydantic import ValidationError

from .model import ENVELOPE_KEY, NeedCredentials

_ENVELOPE_START_RE = re.compile(r'\{\s*"' + re.escape(ENVELOPE_KEY) + r'"\s*:')
_DECODER = json.JSONDecoder()


def _validate(value: Any) -> NeedCredentials | None:
    if not isinstance(value, dict):
        return None
    try:
        return NeedCredentials.model_validate(value)
    except ValidationError:
        return None


def from_envelope(payload: Any) -> NeedCredentials | None:
    """``{"need_credentials": {...}}`` (already parsed) → the model, or None."""
    if not isinstance(payload, dict) or ENVELOPE_KEY not in payload:
        return None
    return _validate(payload[ENVELOPE_KEY])


def from_text(text: str) -> NeedCredentials | None:
    """The envelope as the whole text or embedded in a larger one → the model, or None."""
    if not text or ENVELOPE_KEY not in text:
        return None
    for match in _ENVELOPE_START_RE.finditer(text):
        try:
            payload, _ = _DECODER.raw_decode(text, match.start())
        except json.JSONDecodeError:
            continue
        found = from_envelope(payload)
        if found is not None:
            return found
    return None


def from_access_token_conflict(body: Any) -> NeedCredentials | None:
    """The body of the ``access-token`` route's 409 → the model, or None.

    ``body`` may be an ``httpx.Response``, raw bytes/text, or the parsed JSON.
    """
    if isinstance(body, httpx.Response):
        if body.status_code != 409:
            return None
        try:
            body = body.json()
        except (json.JSONDecodeError, ValueError, UnicodeDecodeError):
            return None
    elif isinstance(body, (bytes, bytearray, str)):
        try:
            body = json.loads(body)
        except (json.JSONDecodeError, ValueError, UnicodeDecodeError):
            return None
    if not isinstance(body, dict):
        return None
    return from_envelope(body) or _validate(body.get("detail")) or _validate(body)
