"""The Nannos ``need-credentials`` contract (ADR-0018).

A tool call that cannot run because the user has not connected (or can no longer use)
their account on the upstream service is described by ONE shape, whatever produced it:
a gateway's own refusal, the LiteLLM proxy's bare 401, or console-backend's
``access-token`` route answering 409. Each provider adapter translates its own error into
:class:`NeedCredentials`; the middleware, ADR-0009 parking, the chat sign-in cards and the
voice agent read only this.
"""

from __future__ import annotations

import json
from enum import StrEnum

from pydantic import BaseModel, ConfigDict

#: The gateway keeps the user's upstream login (Gatana today).
HOLDER_GATEWAY = "gateway"
#: console-backend keeps the user's upstream login (Nannos-held connections).
HOLDER_NANNOS = "nannos"

#: The key a :class:`NeedCredentials` is carried under when it has to travel as text —
#: the body of a ``ToolException``, a tool error result. A wrapper object rather than the
#: bare model, so a tool's business data that happens to have ``server``/``reason`` keys
#: is never mistaken for one.
ENVELOPE_KEY = "need_credentials"


class NeedCredentialsReason(StrEnum):
    """Why the call needs the user to (re)connect."""

    #: The user never connected this server (or disconnected it).
    NOT_CONNECTED = "not_connected"
    #: A connection exists but can no longer be refreshed (refresh token expired or revoked).
    EXPIRED = "expired"
    #: A credential was presented and the upstream refused it.
    REJECTED = "rejected"


class NeedCredentials(BaseModel):
    """A tool call blocked on the user's own credential for an upstream server."""

    model_config = ConfigDict(frozen=True)

    #: Server slug.
    server: str
    #: Upstream tool name, when known.
    tool: str | None = None
    reason: NeedCredentialsReason
    #: Where the USER goes to connect; None when unknown.
    connect_url: str | None = None
    #: Who holds the connection: ``"gateway"`` or ``"nannos"``.
    holder: str
    #: Safe, human-readable text. Never an upstream payload.
    message: str | None = None
    #: The server's name for people ("Demo OAuth"), when the holder knows it.
    display_name: str | None = None

    def user_message(self) -> str:
        """The text to show the user: ``message`` when set, else one worded for ``reason``.

        The reason is what tells a user whether to connect for the first time or to
        reconnect something that used to work, so the default text differs per reason.
        """
        if self.message:
            return self.message
        subject = f"your {self.server} account" if self.server else "your account"
        if self.reason is NeedCredentialsReason.EXPIRED:
            return f"The connection to {subject} has expired. Reconnect it to continue."
        if self.reason is NeedCredentialsReason.REJECTED:
            return f"The connection to {subject} was refused by the service. Reconnect it to continue."
        return f"Connect {subject} to continue."

    def to_error_text(self) -> str:
        """The model as the text of a tool error, readable back by ``detect_need_credentials``."""
        return json.dumps({ENVELOPE_KEY: self.model_dump(mode="json", exclude_none=True)})


class NeedCredentialsError(Exception):
    """Raised where a call learns before (or instead of) running that it needs credentials.

    ``str()`` is :meth:`NeedCredentials.to_error_text`, so the model survives every layer
    that flattens an exception into text (retry middleware, ToolNode error handling).
    """

    def __init__(self, need_credentials: NeedCredentials):
        self.need_credentials = need_credentials
        super().__init__(need_credentials.to_error_text())

    def __str__(self) -> str:
        return self.need_credentials.to_error_text()
