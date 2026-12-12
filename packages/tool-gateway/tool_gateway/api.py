"""The internal API: ``GET /api/v1/tool-calls``, the tool-call log for console-backend's
"Tool activity" page (ADR-0018 Amendment 10).

**Auth.** A Bearer client-credentials token: issued by ``OIDC_ISSUER``, ``aud`` naming this
service (``TOOL_GATEWAY_CLIENT_ID``), ``azp`` one of ``TOOL_CALLS_READERS`` (default
``agent-console``), and the reader's own service account (no user session, subject
``service-account-<azp>``). A person's token is refused, whatever its audience: the reader
decides who may see the log (console-backend: administrators only).

**Query.** ``user_id, channel, client, server, tool, outcome, conversation, client_request,
script_id`` (exact), ``since``/``until`` (ISO 8601; ``since`` inclusive, ``until`` exclusive),
``q`` (a substring of server or tool), ``limit`` (1–200, default 50), ``cursor`` (opaque, from
the previous page). Answer ``{"items": [ToolCall], "next_cursor": str | null}``, newest first.

``GET /api/v1/tool-calls/facets`` (same auth): the distinct values for a page's filter lists in
``since``/``until`` (default: the retention window), ``{"servers", "tools": [{server, tool}],
"clients", "channels", "outcomes"}``, sorted, at most 500 each.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from ringier_a2a_sdk.auth import JWTValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse

from .config import Config
from .identity import SERVICE_ACCOUNT_PREFIX, audiences, is_access_token, validators
from .tool_calls import CONTAINS_FILTERS, DEFAULT_LIMIT, FILTERS, MAX_LIMIT, InvalidCursor, ToolCallLog, ToolCallQuery

logger = logging.getLogger(__name__)

_NO_STORE = {"Cache-Control": "no-store"}


def _error(status: int, code: str, message: str, headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse(
        {"code": code, "message": message}, status_code=status, headers={**_NO_STORE, **(headers or {})}
    )


def is_own_client_credentials(claims: dict[str, Any], client_id: str) -> bool:
    """A client-credentials token ``client_id`` got for itself: Keycloak opens no user session
    for that grant (no ``sid``), and the subject is the client's own service account."""
    if not client_id or "sid" in claims:
        return False
    return str(claims.get("preferred_username") or "").lower() == f"{SERVICE_ACCOUNT_PREFIX}{client_id}".lower()


async def authorize_reader(request: Request, config: Config) -> str | JSONResponse:
    """The reading client's id, or the refusal to send."""
    header = request.headers.get("authorization", "")
    challenge = {"WWW-Authenticate": "Bearer"}
    if not header.lower().startswith("bearer ") or not header[7:].strip():
        return _error(401, "unauthorized", "A bearer token is required.", challenge)
    try:
        claims = await validators.get(config.oidc_issuer, config.client_id).validate(header[7:].strip())
    except JWTValidationError as e:
        logger.info("Tool-call log: token refused (%s)", type(e).__name__)
        return _error(401, "invalid_token", "The token is not valid for this service.", challenge)
    azp = str(claims.get("azp") or "")
    if not is_access_token(claims) or config.client_id not in audiences(claims):
        return _error(401, "invalid_token", "The token is not valid for this service.", challenge)
    if azp not in config.tool_calls_readers or not is_own_client_credentials(claims, azp):
        logger.info("Tool-call log: reader %s refused", azp or "-")
        return _error(403, "forbidden", "This client may not read the tool-call log.")
    return azp


def _parse_time(name: str, value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError(f"{name} must be an ISO 8601 time") from None
    if parsed.tzinfo is None:
        raise ValueError(f"{name} must carry a time zone")
    return parsed


#: Most values one filter takes, and the longest value or substring.
MAX_FILTER_VALUES = 50
MAX_FILTER_CHARS = 200

_QUERY_PARAMS = frozenset(
    {"since", "until", "q", "limit", "cursor"}
    | set(FILTERS)
    | {f"{name}__not" for name in FILTERS}
    | {f"{name}__contains" for name in CONTAINS_FILTERS}
    | {f"{name}__not_contains" for name in CONTAINS_FILTERS}
)
_FACETS_PARAMS = frozenset({"since", "until"})


def _refuse_unknown(params: Any, known: frozenset[str]) -> None:
    """A parameter this API does not know is refused, not ignored: an older gateway ignoring a
    newer filter would answer unfiltered rows as if they matched."""
    for name in params:
        if name not in known:
            raise ValueError(f"unknown parameter {name[:40]}")


def _filter_values(params: Any, name: str) -> tuple[str, ...]:
    values = [v for v in params.getlist(name) if v]
    if len(values) > MAX_FILTER_VALUES:
        raise ValueError(f"{name}: at most {MAX_FILTER_VALUES} values")
    if any(len(v) > MAX_FILTER_CHARS for v in values):
        raise ValueError(f"{name}: at most {MAX_FILTER_CHARS} characters per value")
    return tuple(dict.fromkeys(values))


def parse_query(params: Any) -> ToolCallQuery:
    """The query of a request; raises ``ValueError`` naming the parameter (never its value).

    A filter repeats its key for several values (``?server=a&server=b``: either); its
    ``__not`` twin excludes, and the id filters' ``__contains`` twin matches a substring
    (``__not_contains``: leaves it out)."""
    _refuse_unknown(params, _QUERY_PARAMS)
    filters = {name: values for name in FILTERS if (values := _filter_values(params, name))}
    exclude = {name: values for name in FILTERS if (values := _filter_values(params, f"{name}__not"))}
    contains: dict[str, str] = {}
    not_contains: dict[str, str] = {}
    for name in CONTAINS_FILTERS:
        for suffix, terms in (("__contains", contains), ("__not_contains", not_contains)):
            term = (params.get(f"{name}{suffix}") or "").strip()
            if len(term) > MAX_FILTER_CHARS:
                raise ValueError(f"{name}{suffix}: at most {MAX_FILTER_CHARS} characters")
            if term:
                terms[name] = term
    raw_limit = params.get("limit")
    if raw_limit in (None, ""):
        limit = DEFAULT_LIMIT
    else:
        try:
            limit = int(raw_limit)
        except ValueError:
            raise ValueError("limit must be an integer") from None
        if not 1 <= limit <= MAX_LIMIT:
            raise ValueError(f"limit must be between 1 and {MAX_LIMIT}")
    q = (params.get("q") or "").strip() or None
    return ToolCallQuery(
        filters=filters,
        exclude=exclude,
        contains=contains,
        not_contains=not_contains,
        since=_parse_time("since", params.get("since")),
        until=_parse_time("until", params.get("until")),
        q=q[:200] if q else None,
        limit=limit,
        cursor=params.get("cursor") or None,
    )


def tool_calls_endpoint(config: Config, log: ToolCallLog | None):
    async def endpoint(request: Request) -> JSONResponse:
        reader = await authorize_reader(request, config)
        if isinstance(reader, JSONResponse):
            return reader
        if log is None:
            return _error(503, "unavailable", "The tool-call log is not configured.")
        try:
            query = parse_query(request.query_params)
            items, next_cursor = await log.query(query)
        except InvalidCursor:
            return _error(400, "invalid_cursor", "cursor is not valid.")
        except ValueError as e:
            return _error(400, "invalid_query", str(e))
        logger.info("Tool-call log read by %s: %d item(s)", reader, len(items))
        return JSONResponse({"items": items, "next_cursor": next_cursor}, headers=_NO_STORE)

    return endpoint


def facets_endpoint(config: Config, log: ToolCallLog | None):
    async def endpoint(request: Request) -> JSONResponse:
        reader = await authorize_reader(request, config)
        if isinstance(reader, JSONResponse):
            return reader
        if log is None:
            return _error(503, "unavailable", "The tool-call log is not configured.")
        try:
            _refuse_unknown(request.query_params, _FACETS_PARAMS)
            since = _parse_time("since", request.query_params.get("since"))
            until = _parse_time("until", request.query_params.get("until"))
        except ValueError as e:
            return _error(400, "invalid_query", str(e))
        if since is None and config.retention_days > 0:
            since = datetime.now(UTC) - timedelta(days=config.retention_days)
        facets = await log.facets(since, until)
        logger.info("Tool-call log facets read by %s", reader)
        return JSONResponse(facets, headers=_NO_STORE)

    return endpoint
