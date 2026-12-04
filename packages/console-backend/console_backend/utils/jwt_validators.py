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

from ringier_a2a_sdk.auth import JWTValidator
from ringier_a2a_sdk.auth.jwt_validator import InvalidAudienceError, JWKSFetcher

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


async def validate_console_bearer(token: str, *, path: str | None = None) -> dict:
    """Validate a Bearer token presented to this backend and return its claims.

    Beyond issuer, signature and lifetime, the token must be meant for this backend: one
    of its audiences must be the console's client id or a configured extra
    (``OIDC_BEARER_EXTRA_AUDIENCES``). A token minted for another client of the same
    realm would otherwise act here as its user. In ``report`` mode a foreign audience is
    logged (client, audiences, path; never the token) and accepted.

    Raises:
        JWTValidationError: the token does not validate, or (enforce mode) its audience
            is not accepted.
    """
    from ..config import config  # noqa: PLC0415 - config imports nothing from here; keep the module light

    payload = await get_jwt_validator(issuer=config.oidc.issuer).validate(token)
    audiences = payload.get("aud") or []
    if isinstance(audiences, str):
        audiences = [audiences]
    accepted = config.oidc.accepted_bearer_audiences()
    if accepted.intersection(audiences):
        return payload
    client = payload.get("azp") or payload.get("client_id")
    if config.oidc.bearer_audience_mode == "report":
        logger.warning(
            "Bearer token for another audience accepted (report mode): client=%s aud=%s path=%s",
            client,
            audiences,
            path,
        )
        return payload
    raise InvalidAudienceError(f"Token audience {audiences} is not accepted here (client {client})")
