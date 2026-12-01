"""LiteLLM adapter: the proxy's upstream-auth tool error → :class:`NeedCredentials`.

LiteLLM (checked against v1.103.0 and v1.111.1, ``litellm/proxy/mcp_server/server.py``; before
v1.111 under ``proxy/_experimental/mcp_server/``) turns an
upstream 401/403 during an MCP ``tools/call`` into a tool result with ``isError`` set and
one text block::

    Error: upstream authentication required (HTTP 401)

It names neither a server nor an authorize URL.

Tool servers hosted on the Nannos function runtime (ADR-0018 point 6), which sit behind
LiteLLM, answer with a JSON marker instead, also without a URL::

    {"errorCode": "credentials-rejected", "message": "..."}   → reason=rejected
    {"errorCode": "credentials-missing", "message": "..."}    → reason=not_connected

The marker is a field, so it is matched like the Gatana payload: whole or embedded, on
the ``errorCode`` field only, never on prose. Its ``message`` is the tool's own text and
is not carried over. The server comes from the caller (the
tool-gateway layer knows which server it routed to); the URL is built from configuration,
pointing at console-backend's connect route (ADR-0018 Contract 3).

**Reason of LiteLLM's own phrase.** ``rejected`` when Nannos holds the connection,
``not_connected`` when the gateway does. With Nannos-held connections the per-call credential provider checks the
connection BEFORE the call and raises ``need-credentials`` (``not_connected`` /
``expired``) itself when there is none, so an upstream 401 that still reaches LiteLLM means
a token WAS forwarded and the upstream refused it. With the gateway holding logins (not a
supported LiteLLM mode per ADR-0018, kept for completeness) LiteLLM has no pre-flight, so
the same answer most likely means the user never connected.

**False positives.** LiteLLM's phrase is prose, not a field, so it is only believed on a result
already known to be an error (MCP ``isError``, a raised ``ToolException``, an error
``ToolMessage``). A successful tool result that merely quotes it — a log search, an issue
tracker — never matches.

Configuration (read at call time):

- ``CONSOLE_FRONTEND_URL`` — the console's public URL (the same variable the chat clients
  and the orchestrator's prompt placeholders use for browser links).
- ``NEED_CREDENTIALS_CONNECT_URL_TEMPLATE`` — optional override of the connect link;
  ``{console_url}`` and ``{server}`` are substituted. Default
  ``{console_url}/api/v1/connections/{server}/authorize``.
- ``TOOL_GATEWAYS`` — who holds the connection is the ``connections_holder`` of the
  ``litellm`` entry, with its per-server overrides (``ringier_a2a_sdk.tools.parse_tool_gateways``);
  ``nannos`` when LiteLLM is not listed or the list cannot be read.
"""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

from .model import HOLDER_NANNOS, NeedCredentials, NeedCredentialsReason

logger = logging.getLogger(__name__)

DEFAULT_CONNECT_URL_TEMPLATE = "{console_url}/api/v1/connections/{server}/authorize"

_UPSTREAM_AUTH_RE = re.compile(r"upstream authentication required \(HTTP (401|403)\)")

#: The Nannos function runtime's markers (packages/mcp-function-runtime). Its ``message``
#: is the tool's own text, so it is never carried: the contract's message is Nannos's.
_RUNTIME_REASONS: dict[str, NeedCredentialsReason] = {
    "credentials-rejected": NeedCredentialsReason.REJECTED,
    "credentials-missing": NeedCredentialsReason.NOT_CONNECTED,
}
# The field, never the words: prose mentioning "credentials-rejected" must not match.
_RUNTIME_FIELD_RE = re.compile(r'"errorCode"\s*:\s*"(credentials-rejected|credentials-missing)"')


@dataclass(frozen=True)
class LiteLLMNeedCredentialsConfig:
    """How a LiteLLM refusal is completed into a ``NeedCredentials``."""

    holder: str = HOLDER_NANNOS
    console_url: str = ""
    connect_url_template: str = DEFAULT_CONNECT_URL_TEMPLATE
    #: server slug -> holder, for servers whose holder differs from :attr:`holder`.
    holder_overrides: Mapping[str, str] = field(default_factory=dict)

    def holder_for(self, server: str | None) -> str:
        return self.holder_overrides.get(server or "", self.holder)

    @classmethod
    def from_env(cls) -> LiteLLMNeedCredentialsConfig:
        # Imported here: the tools package imports this one's model module.
        from ringier_a2a_sdk.tools.gateway import GatewayConfigError, gateway_spec_from_env

        try:
            spec = gateway_spec_from_env("litellm")
            holder, overrides = spec.connections_holder, dict(spec.holder_overrides)
        except GatewayConfigError as e:
            # Discovery refuses the same list loudly; detection must still answer.
            logger.warning("TOOL_GATEWAYS unreadable (%s); LiteLLM connections assumed Nannos-held", e)
            holder, overrides = HOLDER_NANNOS, {}
        return cls(
            holder=holder,
            holder_overrides=overrides,
            console_url=(os.environ.get("CONSOLE_FRONTEND_URL") or "").strip().rstrip("/"),
            connect_url_template=(os.environ.get("NEED_CREDENTIALS_CONNECT_URL_TEMPLATE") or "").strip()
            or DEFAULT_CONNECT_URL_TEMPLATE,
        )

    def connect_url(self, server: str) -> str | None:
        """The console's connect link for ``server``, or None when it cannot be built.

        No link is better than a wrong one: without a server, or with a template that
        needs the console URL and none configured, the ask goes out without a URL.
        """
        if not server:
            return None
        if "{console_url}" in self.connect_url_template and not self.console_url:
            return None
        try:
            return self.connect_url_template.format(console_url=self.console_url, server=quote(server, safe=""))
        except (KeyError, IndexError, ValueError):
            return None


def connect_url_for(server: str) -> str | None:
    """The console's connect link for a Nannos-held ``server`` (its authorize route), from
    the environment: ``CONSOLE_FRONTEND_URL`` and ``NEED_CREDENTIALS_CONNECT_URL_TEMPLATE``.
    Whatever gateway serves the server, a Nannos-held connection is made there."""
    return LiteLLMNeedCredentialsConfig.from_env().connect_url(server)


def _build(
    reason: NeedCredentialsReason, server: str | None, tool: str | None, config: LiteLLMNeedCredentialsConfig | None
) -> NeedCredentials:
    cfg = config or LiteLLMNeedCredentialsConfig.from_env()
    server = server or ""
    return NeedCredentials(
        server=server,
        tool=tool or None,
        reason=reason,
        connect_url=cfg.connect_url(server),
        holder=cfg.holder_for(server),
    )


def from_payload(
    payload: Any,
    *,
    server: str | None = None,
    tool: str | None = None,
    config: LiteLLMNeedCredentialsConfig | None = None,
) -> NeedCredentials | None:
    """A parsed function-runtime marker (a dict) → ``NeedCredentials``, or None."""
    if not isinstance(payload, dict):
        return None
    code = payload.get("errorCode")
    reason = _RUNTIME_REASONS.get(code) if isinstance(code, str) else None
    if reason is None:
        return None
    return _build(reason, server, tool, config)


def from_text(
    text: str,
    *,
    is_error: bool,
    server: str | None = None,
    tool: str | None = None,
    config: LiteLLMNeedCredentialsConfig | None = None,
) -> NeedCredentials | None:
    """A tool result's text carrying a credentials refusal from behind LiteLLM → ``NeedCredentials``.

    The function runtime's marker is a field and is matched like the Gatana payload,
    whole or embedded, on any result; LiteLLM's own phrase only on an error result.
    """
    if not text:
        return None
    try:
        whole = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        whole = None
    if (found := from_payload(whole, server=server, tool=tool, config=config)) is not None:
        return found
    marker = _RUNTIME_FIELD_RE.search(text)
    if marker is not None:
        return _build(_RUNTIME_REASONS[marker.group(1)], server, tool, config)

    if not is_error or not _UPSTREAM_AUTH_RE.search(text):
        return None
    cfg = config or LiteLLMNeedCredentialsConfig.from_env()
    holder = cfg.holder_for(server)
    reason = NeedCredentialsReason.REJECTED if holder == HOLDER_NANNOS else NeedCredentialsReason.NOT_CONNECTED
    return _build(reason, server, tool, cfg)
