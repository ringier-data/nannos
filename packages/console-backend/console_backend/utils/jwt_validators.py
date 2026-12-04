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
from collections.abc import Awaitable, Callable

from ringier_a2a_sdk.auth import JWTValidationError, JWTValidator
from ringier_a2a_sdk.auth.jwt_validator import InvalidAudienceError, JWKSFetcher

from ..config import config

logger = logging.getLogger(__name__)

_jwks_fetchers: dict[str, JWKSFetcher] = {}
_validators: dict[tuple[str, tuple[str, ...] | str | None, str | None], JWTValidator] = {}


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
        validator = _validators[key] = JWTValidator(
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



#: Recognises a token console-backend minted for a registered client (the token broker's
#: hosts): ``azp`` is the console, ``aud`` the host. Installed at startup with the broker's
#: client lookup; without it such tokens are judged by audience alone.
_registered_minted_audience: Callable[[str], Awaitable[bool]] | None = None


def set_minted_audience_check(check: Callable[[str], Awaitable[bool]] | None) -> None:
    global _registered_minted_audience
    _registered_minted_audience = check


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


def _log_once(kind: str, claims: dict, route: str | None, level: int, operation: str | None = None) -> None:
    """Log an accepted-by-allowance or foreign-audience token at most once per window per
    (kind, client, audiences, route template). Never the token, ``sub`` or e-mail."""
    global _last_report_reminder
    client = claims.get("azp") or claims.get("client_id")
    audiences = tuple(sorted(_audiences(claims)))
    key = (kind, client, audiences, route, operation)
    now = time.monotonic()
    if now - _last_logged.get(key, -_LOG_WINDOW_S) >= _LOG_WINDOW_S:
        _last_logged[key] = now
        if len(_last_logged) > 4096:
            _last_logged.clear()
        logger.log(
            level,
            "Bearer token %s: client=%s aud=%s route=%s operation=%s",
            kind,
            client,
            list(audiences),
            route,
            operation,
        )
    if bearer_audience_mode() == "report" and now - _last_report_reminder >= _REPORT_REMINDER_S:
        _last_report_reminder = now
        logger.warning(
            "Bearer audience check is in REPORT mode: tokens for other audiences are accepted. "
            "Set OIDC_BEARER_AUDIENCE_MODE=enforce once no unexpected client is reported."
        )


async def console_audience_accepted(
    claims: dict, *, mcp_operation: str | None = None, route: str | None = None
) -> bool:
    """Whether a validated token is meant for this backend:

    - it names the console's client id in ``aud``;
    - on an allowed route exposed as an MCP tool (``mcp_operation``, its operation id), it is
      a configured ``(azp, aud)`` extra pair (a trusted gateway's own tokens for its users);
    - console-backend minted it (``azp`` = the console) for a registered broker client.

    Acceptances through the last two are logged (once per window) so they can be narrowed.
    """
    audiences = _audiences(claims)
    if config.oidc.client_id and config.oidc.client_id in audiences:
        return True
    azp = claims.get("azp")
    if isinstance(azp, str) and config.oidc.extra_audience_allows(mcp_operation):
        if any((azp, aud) in config.oidc.extra_audience_pairs() for aud in audiences):
            _log_once("accepted via an extra audience", claims, route, logging.INFO, mcp_operation)
            return True
    if azp == config.oidc.client_id and _registered_minted_audience is not None:
        # The host ids a console-minted token can name (never the console's own id).
        from ..services.embed_binding_service import candidate_client_ids  # noqa: PLC0415 - avoids an import cycle

        for audience in candidate_client_ids(claims):
            try:
                if await _registered_minted_audience(audience):
                    _log_once("accepted as minted for a broker client", claims, route, logging.INFO)
                    return True
            except Exception:  # noqa: BLE001 - a failed lookup is "not shown to be ours", never a 500
                logger.warning("Broker client lookup failed while judging a token's audience", exc_info=True)
                return False
    return False


def matches_extra_pair(claims: dict) -> bool:
    """Whether a token is a configured extra pair's (a trusted gateway's own token),
    whatever operation it is used for."""
    azp = claims.get("azp")
    return isinstance(azp, str) and any((azp, aud) in config.oidc.extra_audience_pairs() for aud in _audiences(claims))


def report_foreign_audience(claims: dict, route: str | None, operation: str | None = None) -> None:
    # An extra pair's token outside its allowed operations says so: the operation is missing
    # from OIDC_BEARER_EXTRA_AUDIENCE_OPERATIONS, not the audience.
    kind = (
        "of an extra pair outside its allowed operations accepted (report mode)"
        if matches_extra_pair(claims)
        else "for another audience accepted (report mode)"
    )
    _log_once(kind, claims, route, logging.WARNING, operation)


async def validate_console_bearer(
    token: str, *, route: str | None = None, mcp_operation: str | None = None
) -> dict:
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
    if await console_audience_accepted(payload, mcp_operation=mcp_operation, route=route):
        return payload
    if bearer_audience_mode() == "report":
        report_foreign_audience(payload, route, mcp_operation)
        return payload
    client = payload.get("azp") or payload.get("client_id")
    raise InvalidAudienceError(f"Token audience {_audiences(payload)} is not accepted here (client {client})")


class InvalidTokenTypeError(JWTValidationError):
    """A validly signed token that is not an access token (e.g. an ID token)."""
