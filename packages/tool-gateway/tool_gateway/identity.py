"""Who is calling, and the tokens the gateway uses for them (ADR-0018 Amendment 10).

**One token shape.** The gateway always holds the user's token for its own audience
(``tool-gateway``) and exchanges it (RFC 8693, as the ``tool-gateway`` client) for whatever
a gateway needs: ``agent-console`` for console APIs, console tools, the LiteLLM key route
and Nannos-held connections; Gatana's audience for Gatana.

* **Front-door token** (:class:`FrontDoorTokenVerifier`): an outside app's access token,
  issued by the identity provider with ``aud`` exactly the front door's, naming a person
  (``sub``) and the app (``azp``). It is never passed on.
* **Trade** (:class:`FrontDoorTrade`): the gateway authenticates to console-backend as itself
  (client credentials) and hands over the front-door token; console-backend validates it and
  mints from the person's vaulted offline token a token with audience ``tool-gateway``. The
  answer is reused per user and app (the verified front-door token's ``sub`` and ``azp``: ChatGPT
  sends a new token with every request) for at most five minutes, and never past 30 s before the
  minted token expires. A refusal carries console-backend's message (sign in once, account suspended, …),
  which the caller shows as an empty listing and as a tool error.
* **Exchange** (:class:`UserIdentity.get`): the user's ``tool-gateway`` token exchanged per
  audience, cached per (user, audience) until 30 s before expiry. A refused exchange for a
  gateway's audience (Gatana, when the identity provider does not let ``tool-gateway``
  exchange into it) is logged once per audience and remembered for a minute; that gateway's
  tools are then missing, the others are served.

Never logged: a token, a response body, an e-mail. Users are named by their Nannos id.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any

import httpx
from fastmcp.server.auth import AccessToken, TokenVerifier
from ringier_a2a_sdk.auth import JWKSFetcher, JWTValidationError, JWTValidator
from ringier_a2a_sdk.oauth import ClientCredentialsError, OidcOAuth2Client, TokenExchangeError

logger = logging.getLogger(__name__)

#: The console-backend route that trades a front-door token for the user's gateway token.
TRADE_ROUTE = "/api/v1/tool-gateway/front-door/token"
#: A cached token is used only while at least this many seconds remain.
REFRESH_MARGIN_S = 30.0
#: Longest a trade is reused for one user and app. ChatGPT sends a new front-door token with every
#: request (measured on dev, 2026-12-07), so the trade is keyed by the verified token's user and
#: app; this bound keeps console-backend's checks (account active, vault entry valid) current.
TRADE_REUSE_MAX_S = 300.0
#: How long a refused exchange for an audience is remembered per user.
REFUSED_EXCHANGE_TTL_S = 60.0
#: Keycloak's prefix for a client's service-account user.
SERVICE_ACCOUNT_PREFIX = "service-account-"
#: ``typ`` values of an access token (Keycloak writes ``Bearer``; RFC 9068 ``at+jwt``).
_ACCESS_TOKEN_TYPES = frozenset({"bearer", "at+jwt"})


def is_access_token(claims: dict[str, Any]) -> bool:
    """False for a token that says it is not an access token (an ID or refresh token)."""
    typ = claims.get("typ")
    return typ is None or (isinstance(typ, str) and typ.strip().lower() in _ACCESS_TOKEN_TYPES)


def is_service_account(claims: dict[str, Any]) -> bool:
    """Whether the token belongs to a client's service account, not a person."""
    return str(claims.get("preferred_username") or "").startswith(SERVICE_ACCOUNT_PREFIX)


def audiences(claims: dict[str, Any]) -> list[str]:
    aud = claims.get("aud") or []
    return [aud] if isinstance(aud, str) else [a for a in aud if isinstance(a, str)]


def unverified_claims(token: str) -> dict[str, Any]:
    """A JWT's claims, unverified: for cache lifetimes and keys only, never for a decision."""
    try:
        segment = token.split(".")[1]
        segment += "=" * (-len(segment) % 4)
        claims = json.loads(base64.urlsafe_b64decode(segment))
    except Exception:  # noqa: BLE001 - an opaque token simply has no claims to read
        return {}
    return claims if isinstance(claims, dict) else {}


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class _Validators:
    """One JWKS fetcher per issuer, one validator per (issuer, audience)."""

    def __init__(self) -> None:
        self.fetchers: dict[str, Any] = {}
        self._validators: dict[tuple[str, str | None], JWTValidator] = {}

    def get(self, issuer: str, audience: str | None) -> JWTValidator:
        key = (issuer, audience)
        validator = self._validators.get(key)
        if validator is None:
            fetcher = self.fetchers.get(issuer)
            if fetcher is None:
                fetcher = self.fetchers[issuer] = JWKSFetcher(issuer)
            validator = self._validators[key] = JWTValidator(issuer=issuer, expected_aud=audience, jwks_fetcher=fetcher)
        return validator

    def clear(self) -> None:
        self.fetchers.clear()
        self._validators.clear()


#: The process's validators (tests replace a fetcher to sign their own tokens).
validators = _Validators()


class FrontDoorTokenVerifier(TokenVerifier):
    """A front-door bearer: an access token from ``issuer`` (the one the metadata announces)
    whose audience is exactly the front door's, naming a subject and a client.

    Anything else is ``None`` (FastMCP answers 401 ``invalid_token``). A service account's
    token passes here and is refused with 403 after authentication (``mcp_server``).
    """

    def __init__(self, *, issuer: str, audience: str) -> None:
        super().__init__()
        self._issuer = issuer
        self._audience = audience

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            claims = await validators.get(self._issuer, self._audience).validate(token.strip())
        except JWTValidationError as e:
            # The reason class only: the message can quote claims.
            logger.info("Front door: token refused (%s)", type(e).__name__)
            return None
        if not is_access_token(claims):
            logger.info("Front door: token refused (not an access token)")
            return None
        # Exactly this front door's audience: a token naming further audiences would be valid
        # in each of them.
        if audiences(claims) != [self._audience]:
            logger.info("Front door: token refused (audience is not exactly the front door's)")
            return None
        sub, azp = claims.get("sub"), claims.get("azp")
        if not sub or not azp:
            logger.info("Front door: token refused (no sub or azp)")
            return None
        scope = claims.get("scope")
        exp = claims.get("exp")
        return AccessToken(
            token=token,
            client_id=str(azp),
            scopes=scope.split() if isinstance(scope, str) else [],
            expires_at=int(exp) if isinstance(exp, (int, float)) else None,
            subject=str(sub),
            claims=claims,
        )


class IdentityRefusal(Exception):
    """Nannos cannot act for this caller; ``message`` says why and what to do."""

    def __init__(self, message: str, code: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.code = code


class GatewayIdentityRefused(Exception):
    """The identity provider would not exchange the user's token for ``audience``."""

    def __init__(self, audience: str) -> None:
        super().__init__(f"no token for audience {audience}")
        self.audience = audience


@dataclass
class _Expiring:
    value: Any
    expires_at: float  # time.time()


class _TtlMap:
    """A bounded map with absolute expiry (wall clock, so JWT ``exp`` can be used)."""

    def __init__(self, max_entries: int = 4096) -> None:
        self._max = max_entries
        self._entries: OrderedDict[Any, _Expiring] = OrderedDict()

    def get(self, key: Any) -> Any:
        hit = self._entries.get(key)
        if hit is None:
            return None
        if hit.expires_at <= time.time():
            self._entries.pop(key, None)
            return None
        self._entries.move_to_end(key)
        return hit.value

    def put(self, key: Any, value: Any, expires_at: float) -> None:
        if expires_at <= time.time():
            return
        self._entries[key] = _Expiring(value, expires_at)
        self._entries.move_to_end(key)
        while len(self._entries) > self._max:
            self._entries.popitem(last=False)

    def pop(self, key: Any) -> None:
        self._entries.pop(key, None)

    def clear(self) -> None:
        self._entries.clear()

    def __len__(self) -> int:
        return len(self._entries)


@dataclass
class Exchanger:
    """RFC 8693 exchanges of users' ``tool-gateway`` tokens, as the ``tool-gateway`` client,
    cached per (user, audience)."""

    oauth: OidcOAuth2Client
    tokens: _TtlMap = field(default_factory=_TtlMap)
    refused: _TtlMap = field(default_factory=_TtlMap)
    _locks: dict[tuple[str, str], asyncio.Lock] = field(default_factory=dict)
    _warned: set[str] = field(default_factory=set)

    async def exchange(self, user_id: str, subject_token: str, audience: str) -> str:
        key = (user_id, audience)
        if (hit := self.tokens.get(key)) is not None:
            return hit
        if self.refused.get(key) is not None:
            raise GatewayIdentityRefused(audience)
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            if (hit := self.tokens.get(key)) is not None:
                return hit
            try:
                token = await self.oauth.exchange_token(subject_token=subject_token, target_client_id=audience)
            except TokenExchangeError as e:
                self._refused(audience, e)
                self.refused.put(key, True, time.time() + REFUSED_EXCHANGE_TTL_S)
                raise GatewayIdentityRefused(audience) from None
            exp = unverified_claims(token).get("exp")
            expires_at = float(exp) if isinstance(exp, (int, float)) else time.time() + 60.0
            self.tokens.put(key, token, expires_at - REFRESH_MARGIN_S)
            if len(self._locks) > 8192:
                self._locks.clear()
            return token

    def _refused(self, audience: str, error: Exception) -> None:
        cause = type(error.__cause__).__name__ if error.__cause__ is not None else type(error).__name__
        if audience in self._warned:
            logger.debug("Token exchange for audience %s refused again (%s)", audience, cause)
            return
        self._warned.add(audience)
        logger.warning(
            "The identity provider refused to exchange a user's token for audience %s (%s): the tools that "
            "need it are left out until it allows client tool-gateway to exchange into it (logged once)",
            audience,
            cause,
        )


@dataclass(frozen=True, slots=True)
class TradedToken:
    user_id: str
    access_token: str
    expires_at: float


class UserIdentity:
    """The user behind one request, as the gateways see them: their Nannos id, their
    ``tool-gateway`` token (``subject_token``, whose ``sub`` keys the SDK's per-user caches)
    and ``get(audience)``, the exchange (a :data:`ringier_a2a_sdk.tools.TokenSource`)."""

    def __init__(self, user_id: str, subject_token: str, exchanger: Exchanger) -> None:
        self.user_id = user_id
        self.subject_token = subject_token
        self._exchanger = exchanger

    async def get(self, audience: str) -> str:
        return await self._exchanger.exchange(self.user_id, self.subject_token, audience)

    def __repr__(self) -> str:  # never the token
        return f"UserIdentity(user_id={self.user_id!r})"


#: What console-backend's refusals are shown as when it sends no message of its own.
_FALLBACK_MESSAGES = {
    "invalid_front_door_token": "Nannos could not accept this sign-in; sign in to the app again.",
    "user_unknown": "Nannos needs you to sign in to its console once before your tools work here.",
    "sign_in_required": "Nannos needs you to sign in to its console once before your tools work here.",
    "user_inactive": "Your Nannos account is not active.",
    "identity_provider_unavailable": "Nannos could not reach its identity provider; try again shortly.",
}
_UNREACHABLE = "Nannos could not reach its console to identify you; try again shortly."


class FrontDoorTrade:
    """Trades a front-door token at console-backend for the user's ``tool-gateway`` token."""

    def __init__(
        self,
        *,
        console_backend_url: str,
        console_audience: str,
        oauth: OidcOAuth2Client,
        exchanger: Exchanger,
        http_client: httpx.AsyncClient | None = None,
        timeout_seconds: float = 10.0,
        sign_in_url: str = "",
    ) -> None:
        self._url = console_backend_url.rstrip("/") + TRADE_ROUTE
        self._audience = console_audience
        self._oauth = oauth
        self._exchanger = exchanger
        self._client = http_client
        self._timeout = timeout_seconds
        self._sign_in_url = sign_in_url
        self._cache = _TtlMap()
        self._locks: dict[str, asyncio.Lock] = {}

    async def identity(self, front_door_token: str) -> UserIdentity:
        """The user behind ``front_door_token``; raises :class:`IdentityRefusal`."""
        traded = await self.trade(front_door_token)
        return UserIdentity(traded.user_id, traded.access_token, self._exchanger)

    async def trade(self, front_door_token: str) -> TradedToken:
        """The user's ``tool-gateway`` token for ``front_door_token``, which the front door has
        already verified (signature, issuer, audience, expiry) on this request. Reused per user
        and app (the token's ``sub`` and ``azp``) for at most :data:`TRADE_REUSE_MAX_S`."""
        claims = unverified_claims(front_door_token)
        sub, azp = claims.get("sub"), claims.get("azp")
        key = token_hash(f"{sub}\x00{azp}") if sub and azp else token_hash(front_door_token)
        if (hit := self._cache.get(key)) is not None:
            return hit
        lock = self._locks.setdefault(key, asyncio.Lock())
        try:
            async with lock:
                if (hit := self._cache.get(key)) is not None:
                    return hit
                traded = await self._fetch(front_door_token)
                self._cache.put(key, traded, min(traded.expires_at - REFRESH_MARGIN_S, time.time() + TRADE_REUSE_MAX_S))
                # Which user and app (a hash prefix, never a token) and how long the trade is reused.
                logger.info(
                    "Front door: traded %s for user %s, reused for %.0f s",
                    key[:12],
                    traded.user_id,
                    max(0.0, min(traded.expires_at - REFRESH_MARGIN_S - time.time(), TRADE_REUSE_MAX_S)),
                )
                return traded
        finally:
            if not lock.locked():
                self._locks.pop(key, None)

    async def _fetch(self, front_door_token: str) -> TradedToken:
        try:
            bearer = await self._oauth.get_token(audience=self._audience)
        except ClientCredentialsError as e:
            logger.warning("Front door: no client-credentials token for console-backend (%s)", type(e).__name__)
            raise IdentityRefusal(_FALLBACK_MESSAGES["identity_provider_unavailable"]) from None
        headers = {"Authorization": f"Bearer {bearer}"}
        body = {"token": front_door_token}
        try:
            if self._client is not None:
                response = await self._client.post(self._url, json=body, headers=headers, timeout=self._timeout)
            else:
                async with httpx.AsyncClient(timeout=self._timeout) as client:
                    response = await client.post(self._url, json=body, headers=headers)
        except httpx.HTTPError as e:
            logger.warning("Front door: console-backend unreachable for the token trade (%s)", type(e).__name__)
            raise IdentityRefusal(_UNREACHABLE) from None
        if response.status_code == 200:
            try:
                data = response.json()
                token, user_id = data["access_token"], data["user_id"]
                expires_in = float(data.get("expires_in") or 0)
            except (ValueError, KeyError, TypeError):
                logger.warning("Front door: console-backend's token trade answered without a token")
                raise IdentityRefusal(_UNREACHABLE) from None
            if not isinstance(token, str) or not token or not user_id:
                raise IdentityRefusal(_UNREACHABLE)
            return TradedToken(user_id=str(user_id), access_token=token, expires_at=time.time() + expires_in)
        code, message = _refusal(response)
        if code.startswith("caller_"):
            # console-backend refused the gateway itself (its client, secret or audience
            # mapper): a deployment problem, not the user's.
            logger.error("Front door: console-backend refused this service as a caller (%s)", code)
            clear = getattr(self._oauth, "clear_cache", None)
            if callable(clear):
                clear(self._audience)
            raise IdentityRefusal(_UNREACHABLE, code)
        if response.status_code in (401, 403, 404, 409, 502) and code:
            logger.info("Front door: console-backend refused the token trade (%s, %s)", response.status_code, code)
            text = message or _FALLBACK_MESSAGES.get(code) or _UNREACHABLE
            if code in ("user_unknown", "sign_in_required") and not message and self._sign_in_url:
                text = f"{text} {self._sign_in_url}"
            raise IdentityRefusal(text, code)
        logger.warning("Front door: console-backend's token trade answered %s", response.status_code)
        raise IdentityRefusal(_UNREACHABLE)

    def clear(self) -> None:
        self._cache.clear()


def _refusal(response: httpx.Response) -> tuple[str, str]:
    """``(code, message)`` of a refusal body; either may be empty. Never logged whole."""
    try:
        data = response.json()
    except ValueError:
        return "", ""
    if not isinstance(data, dict):
        return "", ""
    detail = data.get("detail") if isinstance(data.get("detail"), dict) else data
    code = detail.get("code")
    message = detail.get("message")
    return (code if isinstance(code, str) else ""), (message[:500] if isinstance(message, str) else "")
