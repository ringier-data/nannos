"""Refresh and re-run once when a tool server rejects a Nannos-held token (ADR-0018 point 4).

A Nannos-held connection hands the tool server a short-lived access token
(:mod:`ringier_a2a_sdk.tools.nannos_connections`). The upstream can still refuse it — revoked
early, rotated elsewhere, a clock that disagrees — and the refusal arrives in one of three
shapes:

* the function runtime's ``{"errorCode": "credentials-rejected"}`` tool error
  (``CredentialsRejectedError`` in the tool's source);
* the LiteLLM proxy's ``upstream authentication required (HTTP 401)`` tool error;
* an HTTP 401 answered by the server itself (a direct server). Through the MCP client
  (mcp 2.x reports every HTTP error status alike) this one is seen by the connection's auth
  slot instead: the agents' gateway calls put a direct server's upstream token there, which
  refreshes it and resends the request once (``agent_common.core.tool_gateways``).

The answer is the same in every caller of gateway tools — the agents' tool interceptor,
console-backend's watch checks and tool invoke, the voice agent — so it lives here, once:
drop the cached token, ask console-backend for a fresh one (``force_refresh``) and re-run
the call ONCE, but only when re-running cannot repeat an effect:

* ``credentials-rejected`` — the runtime's contract is that the tool threw before doing
  anything;
* any rejection of a tool annotated ``readOnlyHint`` or ``idempotentHint``.

Anything else surfaces as ``NeedCredentials(reason=rejected)`` without a second call, and
so does a re-run that is rejected again. A refresh that fails is console-backend's 409
(``expired`` when the grant is gone), raised as is.

Only a call that carried a Nannos-held credential is retried: a provider that added no
headers for the server (Gatana mode, a shared-key server) leaves the result untouched, so
a gateway that holds its own logins answers exactly as it did before.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Awaitable, Callable, Mapping
from enum import StrEnum
from typing import Any

import httpx

from ..auth.need_credentials import (
    HOLDER_NANNOS,
    NeedCredentials,
    NeedCredentialsError,
    NeedCredentialsReason,
    connect_url_for,
    content_to_text,
)
from ..utils.mcp_errors import flatten_exceptions
from .gateway import UpstreamHeaders

logger = logging.getLogger(__name__)

try:  # the MCP client's HTTP stack (the SDK's langgraph extra); console-backend may call with httpx alone
    import httpx2

    _HTTP_STATUS_ERRORS: tuple[type[BaseException], ...] = (httpx.HTTPStatusError, httpx2.HTTPStatusError)
except ImportError:  # pragma: no cover - depends on the installed extras
    _HTTP_STATUS_ERRORS = (httpx.HTTPStatusError,)

#: A tool's MCP annotations, or a way to look them up only when a rejection needs them.
Annotations = Mapping[str, Any] | Callable[[], Awaitable[Mapping[str, Any] | None]] | None


class Rejection(StrEnum):
    """How a tool server said it would not take the token."""

    #: The function runtime's marker: the tool threw before doing anything.
    MARKER = "credentials-rejected"
    #: The LiteLLM proxy relayed the upstream's 401.
    PROXY_401 = "proxy-401"
    #: The server answered the request itself with 401.
    HTTP_401 = "http-401"


# The field, never the words: prose mentioning "credentials-rejected" must not match.
_MARKER_RE = re.compile(r'"errorCode"\s*:\s*"credentials-rejected"')
# 401 only: a 403 says the token is valid and lacks a permission a refresh will not add.
_PROXY_401_RE = re.compile(r"upstream authentication required \(HTTP 401\)")


def _text(content: Any) -> str:
    if isinstance(content, dict):
        try:
            return json.dumps(content, default=str)
        except (TypeError, ValueError):
            return str(content)
    return content_to_text(content)


def rejection_in_result(content: Any, *, is_error: bool) -> Rejection | None:
    """The rejection a tool RESULT reports, or None. Only an error result is read: a
    successful result quoting either phrase is business data."""
    if not is_error:
        return None
    text = _text(content)
    if not text:
        return None
    if _MARKER_RE.search(text):
        return Rejection.MARKER
    if _PROXY_401_RE.search(text):
        return Rejection.PROXY_401
    return None


def _in_result(read: tuple[Any, bool]) -> Rejection | None:
    content, is_error = read
    return rejection_in_result(content, is_error=is_error)


def rejection_in_error(error: BaseException) -> Rejection | None:
    """The rejection a raised call reports, or None.

    The MCP client raises an HTTP 401 inside an anyio task group, so the leaves of an
    exception group are searched. A ``NeedCredentialsError`` is a verdict already, never a
    rejection to retry.
    """
    if isinstance(error, NeedCredentialsError):
        return None
    for leaf in flatten_exceptions(error):
        if isinstance(leaf, NeedCredentialsError):
            return None
        if isinstance(leaf, _HTTP_STATUS_ERRORS) and leaf.response.status_code == 401:  # type: ignore[union-attr]
            return Rejection.HTTP_401
        found = rejection_in_result(str(leaf), is_error=True)
        if found is not None:
            return found
    return None


def mcp_result(result: Any) -> tuple[Any, bool]:
    """``(content, is_error)`` of an MCP ``CallToolResult``; anything else (a ``ToolMessage``
    or ``Command`` an inner interceptor returned) reads as a non-error."""
    content = getattr(result, "content", None)
    is_error = getattr(result, "isError", None)
    if is_error is None:
        is_error = getattr(result, "is_error", False)
    return content, bool(is_error)


async def _annotations_now(annotations: Annotations) -> Mapping[str, Any]:
    if annotations is None:
        return {}
    if isinstance(annotations, Mapping):
        return annotations
    try:
        found = await annotations()
    except Exception:  # a lookup that fails only means "not known safe"
        logger.warning("Could not look up a tool's annotations to decide a re-run", exc_info=True)
        return {}
    return found or {}


async def may_rerun(rejection: Rejection, annotations: Annotations) -> bool:
    """Whether re-running the call after a refresh cannot repeat an effect."""
    if rejection is Rejection.MARKER:
        return True
    found = await _annotations_now(annotations)
    return found.get("readOnlyHint") is True or found.get("idempotentHint") is True


def rejected(server: str, tool: str | None, connect_url: str | None = None) -> NeedCredentials:
    """The ``NeedCredentials`` a rejected Nannos-held token amounts to."""
    return NeedCredentials(
        server=server,
        tool=tool or None,
        reason=NeedCredentialsReason.REJECTED,
        connect_url=connect_url if connect_url is not None else connect_url_for(server),
        holder=HOLDER_NANNOS,
    )


async def call_with_upstream_retry[T](
    attempt: Callable[[dict[str, str]], Awaitable[T]],
    *,
    server: str,
    upstream_headers: UpstreamHeaders,
    user_ctx: Any,
    tool: str | None = None,
    annotations: Annotations = None,
    result_of: Callable[[T], tuple[Any, bool]] = mcp_result,
    connect_url: str | None = None,
) -> T:
    """Run ``attempt(upstream headers)`` for one tool call, refreshing and re-running once
    when the server rejects a Nannos-held token (see the module docstring).

    ``attempt`` is the call itself, given the Contract-4 headers for ``server`` (empty when
    the server's logins are not Nannos-held); ``result_of`` reads a returned result as
    ``(content, is_error)``. ``annotations`` are the tool's MCP annotations, or an async
    lookup run only when a rejection needs them.

    Raises:
        NeedCredentialsError: the user must connect (again) — before the call (not
            connected, expired), or after it (rejected and not safely re-runnable,
            rejected again, or a refresh console-backend refused).
    """
    headers = await upstream_headers(server, user_ctx)
    refresh = getattr(upstream_headers, "refresh", None)
    retryable = bool(headers) and callable(refresh)
    try:
        result = await attempt(headers)
    except Exception as exc:
        kind = rejection_in_error(exc) if retryable else None
        if kind is None:
            raise
    else:
        kind = _in_result(result_of(result)) if retryable else None
        if kind is None:
            return result

    need = rejected(server, tool, connect_url)
    if not await may_rerun(kind, annotations):
        logger.info(
            "Tool server %s rejected the upstream token (%s) for %s; not re-run: the tool is not known to be safe "
            "to repeat",
            server,
            kind.value,
            tool or "-",
        )
        invalidate = getattr(upstream_headers, "invalidate", None)
        if callable(invalidate):
            invalidate(server, user_ctx)
        raise NeedCredentialsError(need)

    logger.info(
        "Tool server %s rejected the upstream token (%s); refreshing and re-running %s once",
        server,
        kind.value,
        tool or "-",
    )
    assert refresh is not None
    fresh = await refresh(server, user_ctx)
    try:
        result = await attempt(fresh)
    except Exception as exc:
        if rejection_in_error(exc) is None:
            raise
    else:
        if _in_result(result_of(result)) is None:
            return result
    logger.info("Tool server %s rejected the refreshed token too", server)
    raise NeedCredentialsError(need)
