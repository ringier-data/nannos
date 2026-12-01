"""Gatana adapter: the gateway's ``need-credentials`` refusal → :class:`NeedCredentials`.

Gatana answers a call it cannot authorize for the user with a JSON object::

    {"errorCode": "need-credentials", "authorizeUrl": "https://…", "message": "…"}

either as the whole tool result, or embedded in a larger text — ``ToolRetryMiddleware``
wraps the original ``ToolException`` as ``"Tool 'X' failed after N attempts with
ToolException: {...}. Please try again."``. The PTC guard additionally stamps ``tool`` and
``service`` (the server slug) onto the object before it escapes the sandbox, where the
inner tool is still known.

Detection is on the actual ``"errorCode": "need-credentials"`` FIELD, never on the words:
a business payload merely mentioning "need-credentials" in prose must not match.
"""

from __future__ import annotations

import json
import re
from typing import Any

from .model import HOLDER_GATEWAY, NeedCredentials, NeedCredentialsReason

ERROR_CODE = "need-credentials"

# Compiled once at import: detection runs on every tool result.
_FIELD_RE = re.compile(r'"errorCode"\s*:\s*"need-credentials"')
_AUTHORIZE_URL_RE = re.compile(r'"authorizeUrl"\s*:\s*"([^"]+)"')
_MESSAGE_RE = re.compile(r'"message"\s*:\s*"((?:[^"\\]|\\.)*)"')
_TOOL_RE = re.compile(r'"tool"\s*:\s*"([^"]+)"')
_SERVICE_RE = re.compile(r'"service"\s*:\s*"([^"]+)"')
_REASON_RE = re.compile(r'"reason"\s*:\s*"([^"]+)"')


def _reason(value: Any) -> NeedCredentialsReason:
    """``not_connected`` unless the payload names one of the contract's reasons."""
    try:
        return NeedCredentialsReason(value)
    except ValueError:
        return NeedCredentialsReason.NOT_CONNECTED


def _str_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def from_payload(
    payload: dict[str, Any], *, server: str | None = None, tool: str | None = None
) -> NeedCredentials | None:
    """A parsed Gatana payload (a dict) → ``NeedCredentials``, or None for anything else."""
    if not isinstance(payload, dict) or payload.get("errorCode") != ERROR_CODE:
        return None
    return NeedCredentials(
        # Stamped by the PTC guard where the inner tool is still known. Absent for a tool
        # that failed outside the sandbox, where the caller's names ARE the truth.
        server=_str_or_none(payload.get("service")) or server or "",
        tool=_str_or_none(payload.get("tool")) or tool or None,
        reason=_reason(payload.get("reason")),
        connect_url=_str_or_none(payload.get("authorizeUrl")),
        holder=HOLDER_GATEWAY,
        # The gateway's own sentence, shown as it always was. None when it sent none:
        # each consumer then words its own default (``user_message`` or a tool name).
        message=_str_or_none(payload.get("message")),
    )


def from_text(text: str, *, server: str | None = None, tool: str | None = None) -> NeedCredentials | None:
    """Tool-result text carrying a Gatana refusal → ``NeedCredentials``, or None.

    Tried in two positions, in order: the whole text is the JSON object; or the object is
    embedded in a larger text, where the fields are pulled out of the surrounding text so
    detection does not depend on the whole payload being parseable.
    """
    if not text:
        return None

    try:
        whole = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        whole = None
    if isinstance(whole, dict):
        found = from_payload(whole, server=server, tool=tool)
        if found is not None:
            return found

    if not _FIELD_RE.search(text):
        return None
    url_match = _AUTHORIZE_URL_RE.search(text)
    msg_match = _MESSAGE_RE.search(text)
    message: str | None = None
    if msg_match:
        try:
            message = json.loads(f'"{msg_match.group(1)}"')
        except json.JSONDecodeError:
            message = msg_match.group(1)
    tool_match = _TOOL_RE.search(text)
    service_match = _SERVICE_RE.search(text)
    reason_match = _REASON_RE.search(text)
    return NeedCredentials(
        server=(service_match.group(1) if service_match else "") or server or "",
        tool=(tool_match.group(1) if tool_match else "") or tool or None,
        reason=_reason(reason_match.group(1) if reason_match else None),
        connect_url=url_match.group(1) if url_match else None,
        holder=HOLDER_GATEWAY,
        message=message if isinstance(message, str) and message else None,
    )


def annotate(text: str, *, tool: str, server: str | None) -> str | None:
    """Stamp ``tool`` (and ``service``) into a whole-text Gatana payload; None if it is not one.

    The PTC guard's half of the contract: the payload escapes ``eval``, and the middleware
    that reads it would otherwise only know the sandbox tool. Only a plain JSON object is
    rewritten — a best-effort annotation must never change how the error is detected.
    """
    if '"errorCode"' not in text or ERROR_CODE not in text:
        return None
    try:
        payload = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(payload, dict) or payload.get("errorCode") != ERROR_CODE:
        return None
    payload.setdefault("tool", tool)
    if server:
        payload.setdefault("service", server)
    return json.dumps(payload)
