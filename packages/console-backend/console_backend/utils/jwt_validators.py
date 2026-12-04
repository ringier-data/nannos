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
from collections.abc import Awaitable, Callable

from ringier_a2a_sdk.auth import JWTValidator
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


async def console_audience_accepted(claims: dict) -> bool:
    """Whether a validated token is meant for this backend: it names the console's client id
    (or a configured extra audience), or console-backend minted it for a registered client."""
    audiences = _audiences(claims)
    if config.oidc.accepted_bearer_audiences().intersection(audiences):
        return True
    if claims.get("azp") == config.oidc.client_id and _registered_minted_audience is not None:
        # The host ids a console-minted token can name (never the console's own id).
        from ..services.embed_binding_service import candidate_client_ids  # noqa: PLC0415 - avoids an import cycle

        for audience in candidate_client_ids(claims):
            try:
                if await _registered_minted_audience(audience):
                    return True
            except Exception:  # noqa: BLE001 - a failed lookup is "not shown to be ours", never a 500
                logger.warning("Broker client lookup failed while judging a token's audience", exc_info=True)
                return False
    return False


def report_foreign_audience(claims: dict, path: str | None) -> None:
    logger.warning(
        "Bearer token for another audience accepted (report mode): client=%s aud=%s path=%s",
        claims.get("azp") or claims.get("client_id"),
        _audiences(claims),
        path,
    )


async def validate_console_bearer(token: str, *, path: str | None = None) -> dict:
    """Validate a Bearer token presented to this backend and return its claims.

    Beyond issuer, signature and lifetime, the token must be meant for this backend
    (``console_audience_accepted``). A token minted for another client of the same realm
    would otherwise act here as its user. In ``report`` mode a foreign audience is logged
    (client, audiences, path; never the token) and accepted.

    Raises:
        JWTValidationError: the token does not validate, or (enforce mode) its audience
            is not accepted.
    """
    payload = await get_jwt_validator(issuer=config.oidc.issuer).validate(token)
    if await console_audience_accepted(payload):
        return payload
    if bearer_audience_mode() == "report":
        report_foreign_audience(payload, path)
        return payload
    client = payload.get("azp") or payload.get("client_id")
    raise InvalidAudienceError(f"Token audience {_audiences(payload)} is not accepted here (client {client})")
