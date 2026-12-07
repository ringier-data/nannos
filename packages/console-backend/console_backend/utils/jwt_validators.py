"""Process-wide JWT validator cache.

``JWTValidator``'s expensive state is its ``JWKSFetcher`` — OIDC discovery plus a
PyJWKClient whose JWKS cache lives on the *instance*. Constructing a fresh validator
per request/connect (the previous pattern at every call site) re-fetched
``.well-known/openid-configuration`` and the JWKS from Keycloak each time; with the
embedded widget reconnecting roughly every token lifetime, that is recurring latency
on every socket connect and steady background load on Keycloak.

``get_jwt_validator`` shares one ``JWKSFetcher`` per issuer and memoizes validators
per (issuer, expected_azp, expected_aud). Validators are stateless beyond the
fetcher, so sharing across requests/tasks is safe; a benign construction race at
worst builds one duplicate that is immediately superseded.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from ringier_a2a_sdk.auth import JWTValidationError, JWTValidator
from ringier_a2a_sdk.auth.jwt_validator import InvalidAudienceError, JWKSFetcher

from ..config import config
from .embed_host import host_token_allowed_on

logger = logging.getLogger(__name__)

_jwks_fetchers: dict[str, JWKSFetcher] = {}
_validators: dict[tuple[str, tuple[str, ...] | str | None, str | None], JWTValidator] = {}


def is_front_door_token(payload: dict[str, Any]) -> bool:
    """Whether *payload* is a token minted for the MCP front door (ADR-0018 point 9; served by
    the tool-gateway service, Amendment 10), by its audience ``FRONT_DOOR_AUDIENCE``.

    Such a token is held by an outside chat client (ChatGPT, claude.ai). It is good for the
    front door only (and for the trade at ``/api/v1/tool-gateway/front-door/token``, which
    validates it itself), never for this backend's REST API or socket. The audience rule
    (``bearer_accepted``) already refuses it in enforce mode; this check refuses it in report
    mode too, where tokens for other audiences are otherwise accepted and only logged.
    Recognised by the front door's audience, unless the token is ALSO addressed to this
    backend's own client (an exchange for it says so explicitly).
    """
    from ..config import config

    aud = payload.get("aud")
    audiences = [aud] if isinstance(aud, str) else list(aud or [])
    return config.front_door_audience in audiences and config.oidc.client_id not in audiences


class ConsoleBearerValidator(JWTValidator):
    """The validator of the backend's own bearer paths: the issuer's signature and lifetime,
    and never a token minted for the MCP front door, whatever the audience mode
    (``validate_console_bearer`` then applies the audience rule)."""

    async def validate(self, token: str) -> dict[str, Any]:
        payload = await super().validate(token)
        if is_front_door_token(payload):
            raise InvalidAudienceError("The token was issued for the MCP front door")
        return payload


def get_jwt_validator(
    issuer: str,
    expected_azp: str | list[str] | None = None,
    expected_aud: str | None = None,
) -> JWTValidator:
    """Return a shared ``JWTValidator`` for the given expectations.

    Same-issuer validators share one ``JWKSFetcher`` (and therefore one OIDC
    discovery + JWKS cache) even when their azp/aud expectations differ.
    """
    azp_key: tuple[str, ...] | str | None = (
        tuple(sorted(expected_azp)) if isinstance(expected_azp, list) else expected_azp
    )
    key = (issuer, azp_key, expected_aud)
    validator = _validators.get(key)
    if validator is None:
        fetcher = _jwks_fetchers.get(issuer)
        if fetcher is None:
            fetcher = _jwks_fetchers[issuer] = JWKSFetcher(issuer)
        # No audience expected: one of the backend's own bearer paths, which must not accept
        # a front-door token (see is_front_door_token).
        cls = ConsoleBearerValidator if expected_aud is None else JWTValidator
        validator = _validators[key] = cls(
            issuer=issuer,
            expected_azp=expected_azp,
            expected_aud=expected_aud,
            jwks_fetcher=fetcher,
        )
    return validator


def clear_jwt_validator_cache() -> None:
    """Drop all cached fetchers/validators (tests, or an issuer key rollover)."""
    _jwks_fetchers.clear()
    _validators.clear()


def bearer_audience_mode() -> str:
    """``report`` or ``enforce`` (anything else, after trimming and lower-casing, enforces)."""
    return "report" if config.oidc.bearer_audience_mode.strip().lower() == "report" else "enforce"


def _audiences(claims: dict) -> list[str]:
    aud = claims.get("aud") or []
    return [aud] if isinstance(aud, str) else [a for a in aud if isinstance(a, str)]


#: ``typ`` values of an access token (Keycloak writes ``Bearer``; RFC 9068 ``at+jwt``). An ID
#: token (``ID``) or a refresh token must never authenticate an API call: the ID token travels
#: in logout redirects and stays valid after logout.
_ACCESS_TOKEN_TYPES = frozenset({"bearer", "at+jwt"})


def is_access_token(claims: dict) -> bool:
    """False for a token that says it is not an access token (``typ`` present and not an
    access-token type). An identity provider that writes no ``typ`` is not judged."""
    typ = claims.get("typ")
    return typ is None or (isinstance(typ, str) and typ.strip().lower() in _ACCESS_TOKEN_TYPES)


# -- logging the allowances, once per (client, audiences, route) per window -------------------

_LOG_WINDOW_S = 600.0
_REPORT_REMINDER_S = 3600.0
_last_logged: dict[tuple, float] = {}
_last_report_reminder = float("-inf")


def _log_once(kind: str, claims: dict, route: str | None, level: int) -> None:
    """Log a foreign-audience token at most once per window per (kind, client, audiences,
    route template). Never the token, ``sub`` or e-mail."""
    global _last_report_reminder
    client = claims.get("azp") or claims.get("client_id")
    audiences = tuple(sorted(_audiences(claims)))
    key = (kind, client, audiences, route)
    now = time.monotonic()
    if now - _last_logged.get(key, -_LOG_WINDOW_S) >= _LOG_WINDOW_S:
        _last_logged[key] = now
        if len(_last_logged) > 4096:
            _last_logged.clear()
        logger.log(level, "Bearer token %s: client=%s aud=%s route=%s", kind, client, list(audiences), route)
    if bearer_audience_mode() == "report" and now - _last_report_reminder >= _REPORT_REMINDER_S:
        _last_report_reminder = now
        logger.warning(
            "Bearer audience check is in REPORT mode: tokens for other audiences are accepted. "
            "Set OIDC_BEARER_AUDIENCE_MODE=enforce once no unexpected client is reported."
        )


def console_audience_accepted(claims: dict) -> bool:
    """Whether a validated token is meant for this backend: its ``aud`` names the console."""
    return bool(config.oidc.client_id) and config.oidc.client_id in _audiences(claims)


def report_foreign_audience(claims: dict, route: str | None) -> None:
    _log_once("for another audience accepted (report mode)", claims, route, logging.WARNING)


def report_host_token_off_route(claims: dict, route: str | None) -> None:
    _log_once("for an embedded host accepted outside the embed routes (report mode)", claims, route, logging.WARNING)


def bearer_accepted(claims: dict, route: str | None) -> bool:
    """The one Bearer rule, for REST and the socket alike: ``aud`` names the console, and a host
    token (utils/embed_host) is on an embed route. In report mode a refusal is logged (route
    template only) and the token accepted. Callers check ``is_access_token`` first."""
    if not console_audience_accepted(claims):
        if bearer_audience_mode() == "report":
            report_foreign_audience(claims, route)
            return True
        return False
    if not host_token_allowed_on(claims, route):
        if bearer_audience_mode() == "report":
            report_host_token_off_route(claims, route)
            return True
        return False
    return True


async def validate_console_bearer(token: str, *, route: str | None = None) -> dict:
    """Validate a Bearer token presented to this backend and return its claims.

    Beyond issuer, signature and lifetime, the token must be an access token (not an ID
    token) and meant for this backend (``console_audience_accepted``); a token minted for
    another client of the same realm would otherwise act here as its user. ``route`` is the
    route template (never the raw path, which carries ids). In ``report`` mode a foreign
    audience is logged and accepted; a token that is not an access token is always refused.

    Raises:
        JWTValidationError: the token does not validate, is not an access token, or (enforce
            mode) its audience is not accepted.
    """
    payload = await get_jwt_validator(issuer=config.oidc.issuer).validate(token)
    if not is_access_token(payload):
        raise InvalidTokenTypeError(f"Not an access token (typ {payload.get('typ')!r})")
    if bearer_accepted(payload, route):
        return payload
    client = payload.get("azp") or payload.get("client_id")
    if console_audience_accepted(payload):
        raise EmbedHostRouteError(f"A token for an embedded host is not accepted on this route (client {client})")
    raise InvalidAudienceError(f"Token audience {_audiences(payload)} is not accepted here (client {client})")


class EmbedHostRouteError(JWTValidationError):
    """A host token (utils/embed_host) presented outside the embed routes."""


class InvalidTokenTypeError(JWTValidationError):
    """A validly signed token that is not an access token (e.g. an ID token)."""
