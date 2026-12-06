"""Scheduler token service — KMS envelope encryption for offline refresh tokens.

Encryption format (BYTEA column layout):
    [2 bytes big-endian: encrypted_dek_len]
    [encrypted_dek_len bytes: AWS-KMS-encrypted data encryption key]
    [12 bytes: AES-256-GCM nonce]
    [remaining bytes: ciphertext + 16-byte GCM auth tag]

Decryption:
    1. kms:Decrypt(encrypted_dek) → plaintext 32-byte DEK
    2. AES-256-GCM decrypt(ciphertext, nonce, dek) → refresh token
"""

import asyncio
import logging
import os
import struct
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timedelta, timezone

import httpx
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..db.connection import get_async_session_factory

logger = logging.getLogger(__name__)

# KMS key alias reused from SecretsService — already has GenerateDataKey/Decrypt IAM perms
_KMS_KEY_ID = os.environ.get("KMS_VAULT_KEY_ID", "alias/dev-nannos-sensitive-data-kms-key")
_TOKEN_ENDPOINT_SUFFIX = "/protocol/openid-connect/token"

# How old the vaulted token must be before a refresh stores the rotated one in its place:
# this, or a third of the rotated token's lifetime (``refresh_expires_in``) when that is
# shorter; 0 or none means the token does not expire, so this applies.
# Keycloak (26.8+) gives an offline refresh token a fixed expiry at the realm's offline
# session idle timeout, counted from when that token was issued, and every refresh returns
# a new one with a new expiry. Each store costs a KMS GenerateDataKey and a row write that a
# frequent minter must not pay on every refresh, so it happens at most about once a day.
# Not exactly 24 h: a daily job's runs land about 24 h apart, give or take scheduler jitter,
# so a run just under 24 h after the last store would skip it, and daily jobs would store
# only every other day (at an idle timeout near 48 h, refreshing a token with seconds left).
# A store stays safe while gate + job interval < idle timeout: 20 h makes every daily run
# store, and a third of the lifetime keeps that margin down to an idle of about 36 h. Between
# 24 h and 36 h a daily job alone still stores at every run, but another store landing shortly
# before a run makes that run skip; below an idle of 24 h a daily job fails whatever the gate.
# Skipping a store is safe because a refresh does not revoke the token it was made with.
# A realm set to revoke refresh tokens on use is unsupported: the console session and the vault
# start from the same sign-in token and refresh it independently, so storing every rotation
# would not save it.
_ROTATED_TOKEN_STORE_AFTER = timedelta(hours=20)

# A rotation store is best effort and runs on interactive paths (a chat or MCP request's
# session refresh, a broker mint), so its KMS call is bounded: its own client with short
# timeouts and few retries, and a hard limit on top. Sign-in and decryption keep the default.
_ROTATION_KMS_TIMEOUT_SECONDS = 5.0


def _rotation_due(stored_at: datetime, refresh_expires_in: object) -> bool:
    """Whether a vaulted token stored at *stored_at* is old enough to be replaced by a rotated
    one that lives *refresh_expires_in* seconds (see ``_ROTATED_TOKEN_STORE_AFTER``)."""
    threshold = _ROTATED_TOKEN_STORE_AFTER
    if isinstance(refresh_expires_in, (int, float)) and refresh_expires_in > 0:
        threshold = min(threshold, timedelta(seconds=refresh_expires_in / 3))
    return datetime.now(timezone.utc) - stored_at >= threshold


def _get_kms_client(config=None):  # type: ignore[no-untyped-def]
    """Return an aiobotocore KMS client (lazy import to avoid heavy startup cost)."""
    import aiobotocore.session  # type: ignore[import]

    session = aiobotocore.session.get_session()
    return session.create_client("kms", region_name=os.environ.get("AWS_REGION", "eu-central-1"), config=config)


def _rotation_kms_config():  # type: ignore[no-untyped-def]
    """Client config for the rotation store's KMS call (see ``_ROTATION_KMS_TIMEOUT_SECONDS``)."""
    from aiobotocore.config import AioConfig  # type: ignore[import]

    return AioConfig(connect_timeout=2, read_timeout=3, retries={"max_attempts": 2, "mode": "standard"})


def _encrypt_token(plaintext_dek: bytes, refresh_token: str) -> bytes:
    """Encrypt *refresh_token* with *plaintext_dek* using AES-256-GCM.

    Returns the nonce + ciphertext blob (ciphertext includes the 16-byte GCM tag).
    """
    aesgcm = AESGCM(plaintext_dek)
    nonce = os.urandom(12)
    ciphertext = aesgcm.encrypt(nonce, refresh_token.encode(), None)
    return nonce + ciphertext


def _decrypt_token(plaintext_dek: bytes, nonce_and_ciphertext: bytes) -> str:
    """Decrypt the nonce+ciphertext blob produced by _encrypt_token."""
    nonce = nonce_and_ciphertext[:12]
    ciphertext = nonce_and_ciphertext[12:]
    aesgcm = AESGCM(plaintext_dek)
    return aesgcm.decrypt(nonce, ciphertext, None).decode()


class NoOfflineTokenError(ValueError):
    """The user has no offline token in the vault: they never signed in through a flow
    that stores one. A ``ValueError`` so existing callers keep working."""


class OfflineTokenExpiredError(NoOfflineTokenError):
    """The vaulted offline token is dead: Keycloak refused it (``invalid_grant``: 30 days
    idle, revoked, or its offline session ended), now or on an earlier attempt.

    A ``NoOfflineTokenError`` because the remedy is the same, a sign-in, and every caller
    that handles a missing token must handle this one the same way. A caller that acts on
    it persists it with ``mark_expired(db, user_id, error.stored_at)``, so the token counts
    as absent from then on.

    *stored_at* is the refused row's ``updated_at``: it names the token that was refused,
    so a sign-in that stored a fresh one in the meantime is not marked with it.
    """

    def __init__(self, message: str, stored_at: datetime) -> None:
        super().__init__(message)
        self.stored_at = stored_at


def _is_invalid_grant(exc: httpx.HTTPStatusError) -> bool:
    """Keycloak's answer for a refresh token that will never work again."""
    if exc.response.status_code != 400:
        return False
    try:
        return exc.response.json().get("error") == "invalid_grant"
    except ValueError:
        return False


class SchedulerTokenService:
    """Manages Keycloak offline refresh tokens encrypted via AWS KMS envelope encryption."""

    def __init__(self, oidc_issuer: str, oidc_client_id: str, oidc_client_secret: str) -> None:
        self._issuer = oidc_issuer.rstrip("/")
        self._client_id = oidc_client_id
        self._client_secret = oidc_client_secret
        self._token_endpoint = self._issuer + _TOKEN_ENDPOINT_SUFFIX
        # Users whose rotated token this process is storing right now (see ``_one_store_at_a_time``).
        self._storing: set[str] = set()

    async def store_offline_token(
        self,
        db: AsyncSession,
        user_id: str,
        refresh_token: str,
        token_expiry: datetime | None = None,
    ) -> None:
        """Encrypt *refresh_token* with KMS envelope encryption and upsert into DB."""
        blob = await self._encrypt_blob(refresh_token)

        now = datetime.now(timezone.utc)
        await db.execute(
            text("""
                INSERT INTO user_offline_tokens (user_id, encrypted_token, token_expiry, created_at, updated_at)
                VALUES (:user_id, :blob, :token_expiry, :now, :now)
                ON CONFLICT (user_id)
                DO UPDATE SET
                    encrypted_token = EXCLUDED.encrypted_token,
                    token_expiry    = EXCLUDED.token_expiry,
                    expired_at      = NULL,
                    updated_at      = EXCLUDED.updated_at
            """),
            {"user_id": user_id, "blob": blob, "token_expiry": token_expiry, "now": now},
        )
        await db.commit()
        logger.info("Stored offline token for user %s", user_id)

    async def revoke_token(self, db: AsyncSession, user_id: str) -> None:
        """Delete the stored offline token for a user."""
        await db.execute(
            text("DELETE FROM user_offline_tokens WHERE user_id = :user_id"),
            {"user_id": user_id},
        )
        await db.commit()
        logger.info("Revoked offline token for user %s", user_id)

    async def mark_expired(self, db: AsyncSession, user_id: str, stored_at: datetime) -> None:
        """Record that Keycloak refused *user_id*'s vaulted token (see
        ``OfflineTokenExpiredError``). Kept, not deleted, so an expired sign-in stays
        distinguishable from none; the next ``store_offline_token`` clears it.

        Only the token stored at *stored_at* is marked: one the user stored by signing in
        between the refusal and this call is live, and must stay so."""
        await db.execute(
            text("""
                UPDATE user_offline_tokens SET expired_at = :now
                WHERE user_id = :user_id AND updated_at = :stored_at AND expired_at IS NULL
            """),
            {"user_id": user_id, "stored_at": stored_at, "now": datetime.now(timezone.utc)},
        )
        await db.commit()
        logger.info("Marked the offline token of user %s expired", user_id)

    async def has_consent(self, db: AsyncSession, user_id: str) -> bool:
        """Return True if *user_id* has a live offline token: stored and not expired."""
        return bool(await self.users_with_consent(db, [user_id]))

    async def users_with_consent(self, db: AsyncSession, user_ids: list[str]) -> set[str]:
        """The subset of *user_ids* that have a live offline token. One query for a list."""
        if not user_ids:
            return set()
        result = await db.execute(
            text("SELECT user_id FROM user_offline_tokens WHERE user_id = ANY(:ids) AND expired_at IS NULL"),
            {"ids": list(user_ids)},
        )
        return {row[0] for row in result.all()}

    async def _load_encrypted_blob(self, db: AsyncSession, user_id: str) -> tuple[bytes, datetime, bool]:
        """The user's live vaulted token, when it was stored, and whether the user is active
        (only an active user's vault takes a rotated token). Raises ``NoOfflineTokenError``
        when none is stored, ``OfflineTokenExpiredError`` when the stored one was already refused."""
        result = await db.execute(
            text("""
                SELECT t.encrypted_token, t.expired_at, t.updated_at,
                       COALESCE(u.status = 'active' AND u.deleted_at IS NULL, FALSE) AS user_active
                FROM user_offline_tokens t LEFT JOIN users u ON u.id = t.user_id
                WHERE t.user_id = :user_id
            """),
            {"user_id": user_id},
        )
        row = result.mappings().first()
        if row is None:
            raise NoOfflineTokenError(f"No offline token stored for user {user_id}. User must grant consent first.")
        if row["expired_at"] is not None:
            raise OfflineTokenExpiredError(
                f"The offline token of user {user_id} has expired; they must sign in again.", row["updated_at"]
            )
        return bytes(row["encrypted_token"]), row["updated_at"], bool(row["user_active"])

    async def _encrypt_blob(self, refresh_token: str, kms_config=None) -> bytes:  # type: ignore[no-untyped-def]
        """Encrypt *refresh_token* into the KMS-envelope blob layout the vault stores."""
        async with _get_kms_client(kms_config) as kms:
            response = await kms.generate_data_key(KeyId=_KMS_KEY_ID, KeySpec="AES_256")
            plaintext_dek: bytes = response["Plaintext"]
            encrypted_dek: bytes = response["CiphertextBlob"]

        nonce_and_ciphertext = _encrypt_token(plaintext_dek, refresh_token)

        # Layout: [2-byte length][encrypted_dek][nonce+ciphertext]
        encrypted_dek_len = struct.pack(">H", len(encrypted_dek))
        return encrypted_dek_len + encrypted_dek + nonce_and_ciphertext

    @contextmanager
    def _one_store_at_a_time(self, user_id: str) -> Iterator[bool]:
        """Whether this caller may store *user_id*'s rotated token: refreshes that arrive together
        at the due moment would each pay a KMS data key for one winning write. Held around the
        encryption and the compare-and-set only, never a read, so a caller that turns out not to
        store cannot make one that would skip. Per process and best effort; several replicas may
        still each store once, which the compare-and-set settles."""
        if user_id in self._storing:
            yield False
            return
        self._storing.add(user_id)
        try:
            yield True
        finally:
            self._storing.discard(user_id)

    @staticmethod
    @asynccontextmanager
    async def _short_session(db: AsyncSession | None) -> AsyncIterator[AsyncSession]:
        """*db* when given (its caller holds no transaction open), else a session of our own."""
        if db is not None:
            yield db
            return
        async with get_async_session_factory()() as own_db:
            yield own_db

    async def _store_rotated_token(
        self, user_id: str, rotated_token: str, stored_at: datetime, *, db: AsyncSession | None = None
    ) -> None:
        """Replace the vaulted token stored at *stored_at* with *rotated_token*, the one the
        refresh returned. Best effort: the access token is good either way, so a failure is
        logged and swallowed, and the stored token keeps working until its own expiry.

        No DB connection is held across the KMS call: the token is encrypted first (bounded,
        see ``_ROTATION_KMS_TIMEOUT_SECONDS``), then a short transaction runs the update. *db*,
        when given, must hold no transaction open.

        Only the row this refresh loaded is replaced, and only for an active user: a token the
        user stored by signing in meanwhile is newer than this rotation and stays, one marked
        expired stays marked, and a suspended or deleted user's vault is never renewed.
        Of two concurrent refreshes the first to commit stores its token and the other matches no
        row; both rotated tokens are valid, so either outcome is fine. Within a process,
        ``_one_store_at_a_time`` keeps callers that overlap from encrypting at once; one that
        arrives after the winner committed may still pay one extra data key, at most once per
        user each time a store falls due.
        """
        with self._one_store_at_a_time(user_id) as mine:
            if mine:
                await self._encrypt_and_store(user_id, rotated_token, stored_at, db)

    async def _encrypt_and_store(
        self, user_id: str, rotated_token: str, stored_at: datetime, db: AsyncSession | None
    ) -> None:
        try:
            blob = await asyncio.wait_for(
                self._encrypt_blob(rotated_token, _rotation_kms_config()), timeout=_ROTATION_KMS_TIMEOUT_SECONDS
            )
        except Exception as exc:  # noqa: BLE001 — the refresh itself has succeeded
            logger.warning("Could not encrypt the rotated offline token of user %s (%s)", user_id, type(exc).__name__)
            return
        try:
            async with self._short_session(db) as session:
                try:
                    result = await session.execute(
                        text("""
                            UPDATE user_offline_tokens SET encrypted_token = :blob, updated_at = :now
                            WHERE user_id = :user_id AND updated_at = :stored_at AND expired_at IS NULL
                              AND EXISTS (
                                  SELECT 1 FROM users
                                  WHERE id = :user_id AND status = 'active' AND deleted_at IS NULL
                              )
                        """),
                        {"user_id": user_id, "blob": blob, "stored_at": stored_at, "now": datetime.now(timezone.utc)},
                    )
                    await session.commit()
                except Exception:
                    await self._rollback_quietly(session, user_id)
                    raise
        except Exception as exc:  # noqa: BLE001 — the refresh itself has succeeded
            logger.warning("Could not store the rotated offline token of user %s (%s)", user_id, type(exc).__name__)
            return
        if result.rowcount:
            logger.info("Stored the rotated offline token of user %s", user_id)
        else:
            logger.info(
                "Did not store the rotated offline token of user %s: the vaulted row was replaced or marked "
                "expired since it was read, or the user is not active",
                user_id,
            )

    @staticmethod
    async def _rollback_quietly(db: AsyncSession, user_id: str) -> None:
        """Roll back after a failed best-effort store; a rollback that raises itself (a dead
        connection) must not fail the refresh that already succeeded."""
        try:
            await db.rollback()
        except Exception as exc:  # noqa: BLE001
            logger.debug(
                "Rollback after a failed offline token store failed for user %s (%s)", user_id, type(exc).__name__
            )

    async def store_session_rotation(
        self,
        user_id: str,
        refresh_token: str,
        refresh_expires_in: object = None,
        *,
        db: AsyncSession | None = None,
    ) -> None:
        """Feed the vault from the console session's own refresh.

        At sign-in the session and the vault get the same offline token (one token response,
        scope ``offline_access``), and the session refreshes its copy whenever the user works
        in the console. Without this, a user active every day but with no scheduled run or
        broker mint inside an idle-timeout window (a monthly job, say) would find the vaulted
        token expired. The same gate and the same compare-and-set as the refresh path apply;
        there is no ``stored_at`` from a load here, so this reads it first, in a short read
        that ends before any KMS call.

        Call it through ``services.session_refresh.refresh_session_tokens``. *user_id* is the
        owner of the session whose token was refreshed, never the request's user: while an
        admin impersonates, those differ. The caller passes only a token Keycloak actually
        rotated, never the one it refreshed with, which may be older than the vaulted one.
        Session refreshes happen outside any request transaction, so this uses short sessions
        of its own unless given *db*. Best effort: never raises, logs the user id and exception
        type only.
        """
        try:
            async with self._short_session(db) as session:
                row = (
                    (
                        await session.execute(
                            text("""
                                SELECT t.updated_at, t.expired_at FROM user_offline_tokens t
                                JOIN users u ON u.id = t.user_id
                                WHERE t.user_id = :user_id AND u.status = 'active' AND u.deleted_at IS NULL
                            """),
                            {"user_id": user_id},
                        )
                    )
                    .mappings()
                    .first()
                )
                # End the read: no connection is held across the KMS call that may follow.
                await session.commit()
        except Exception as exc:  # noqa: BLE001 — the session refresh itself has succeeded
            logger.warning(
                "Could not read the vaulted token of user %s for the session feed (%s)",
                user_id,
                type(exc).__name__,
            )
            return
        # No row: the user never vaulted a token (only a sign-in may create one, and it also
        # releases held subscriptions), or is not active. Marked expired: only a sign-in
        # clears the mark.
        if row is None or row["expired_at"] is not None:
            return
        if _rotation_due(row["updated_at"], refresh_expires_in):
            await self._store_rotated_token(user_id, refresh_token, row["updated_at"], db=db)

    async def _decrypt_blob(self, blob: bytes) -> str:
        """Decrypt the stored KMS-envelope blob and return the plaintext refresh token."""
        # Parse layout
        (encrypted_dek_len,) = struct.unpack(">H", blob[:2])
        encrypted_dek = blob[2 : 2 + encrypted_dek_len]
        nonce_and_ciphertext = blob[2 + encrypted_dek_len :]

        async with _get_kms_client() as kms:
            response = await kms.decrypt(CiphertextBlob=encrypted_dek, KeyId=_KMS_KEY_ID)
            plaintext_dek: bytes = response["Plaintext"]

        return _decrypt_token(plaintext_dek, nonce_and_ciphertext)

    async def _refresh_access_token(self, db: AsyncSession, user_id: str) -> str:
        """Refresh the user's stored offline token into a fresh Keycloak access token.

        Keycloak rotates the refresh token on every refresh; the rotated one replaces the
        vaulted one once that is old enough (``_ROTATED_TOKEN_STORE_AFTER``, see there).

        Raises NoOfflineTokenError if no token is stored for the user, and its subclass
        OfflineTokenExpiredError if Keycloak refuses it (``invalid_grant``), which the
        caller persists with ``mark_expired``. Raises httpx.HTTPStatusError on any other
        Keycloak error: that says nothing about the token.
        """
        blob, stored_at, user_active = await self._load_encrypted_blob(db, user_id)
        # End the read so the caller's session holds no connection across KMS and Keycloak.
        # Every caller has only read so far; a commit would keep anything else it had done.
        await db.commit()

        refresh_token = await self._decrypt_blob(blob)

        async with httpx.AsyncClient() as client:
            resp = await client.post(
                self._token_endpoint,
                data={
                    "grant_type": "refresh_token",
                    "client_id": self._client_id,
                    "client_secret": self._client_secret,
                    "refresh_token": refresh_token,
                    "scope": "openid profile email offline_access",
                },
            )
            try:
                resp.raise_for_status()
            except httpx.HTTPStatusError as exc:
                if _is_invalid_grant(exc):
                    raise OfflineTokenExpiredError(
                        f"Keycloak refused the offline token of user {user_id} (invalid_grant); "
                        "they must sign in again.",
                        stored_at,
                    ) from exc
                raise
            data = resp.json()

        logger.debug("Refreshed access token for user %s", user_id)
        rotated = data.get("refresh_token")
        # Only an active user's vault takes a rotated token: checked here before the store's KMS
        # GenerateDataKey (the Decrypt and the refresh above run for every user), and again by
        # the store's compare-and-set against a status change meanwhile.
        if (
            user_active
            and rotated
            and rotated != refresh_token
            and _rotation_due(stored_at, data.get("refresh_expires_in"))
        ):
            await self._store_rotated_token(user_id, rotated, stored_at, db=db)
        return data["access_token"]

    async def mint_user_access_token(self, db: AsyncSession, user_id: str) -> str:
        """Return a fresh, *un-exchanged* nannos access token for the user from their
        vaulted offline token — the mint step of the cross-IdP federated-exchange
        (ADR-0002 Amendment 2). Un-exchanged on purpose: the embedded widget presents
        it on the socket, and OrchestratorAuth performs the audience exchange itself.

        Raises NoOfflineTokenError if the user has no stored offline token (not enrolled).
        """
        return await self._refresh_access_token(db, user_id)

    async def get_exchanged_token(self, db: AsyncSession, user_id: str, audience: str) -> str:
        """Refresh the user's offline token and exchange it for *audience* (RFC 8693).

        Lets a service act on behalf of the user against a specific audience (e.g.
        the MCP gateway) using only the user_id — no live user session required.
        """
        return (await self.get_exchanged_token_response(db, user_id, audience))["access_token"]

    async def get_exchanged_token_response(
        self, db: AsyncSession, user_id: str, audience: str | list[str], scope: str | None = None
    ) -> dict:
        """Like ``get_exchanged_token``, but the whole Keycloak token response.

        The token broker needs ``expires_in`` so its clients can cache what they are given.

        Raises NoOfflineTokenError if no token is stored for the user.
        Raises httpx.HTTPStatusError on Keycloak errors.
        """
        access_token = await self._refresh_access_token(db, user_id)
        return await self.exchange_token_response(access_token, audience=audience, scope=scope)

    async def get_access_token(self, db: AsyncSession, user_id: str) -> str:
        """Return a fresh access token exchanged for the agent-runner audience.

        Used by the scheduler so agent-runner's own OAuth client can perform
        downstream token exchanges (e.g. agent-runner → voice-agent).
        """
        return await self.get_exchanged_token(db, user_id, audience="agent-runner")

    async def exchange_token(self, access_token: str, audience: str) -> str:
        """RFC 8693 token exchange — obtain a token for *audience* on behalf of the user.

        Used so agent-runner can call MCP tools on behalf of the scheduled job owner.
        """
        return (await self.exchange_token_response(access_token, audience))["access_token"]

    async def exchange_token_response(
        self, access_token: str, audience: str | list[str], scope: str | None = None
    ) -> dict:
        """RFC 8693 token exchange, returning the whole Keycloak token response.

        Several audiences go as repeated ``audience`` parameters (standard token exchange
        accepts more than one); the token then carries exactly those. ``scope`` requests
        optional client scopes of the requester; Keycloak refuses the exchange if one is
        not available."""
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                self._token_endpoint,
                data={
                    "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
                    "client_id": self._client_id,
                    "client_secret": self._client_secret,
                    "subject_token": access_token,
                    "subject_token_type": "urn:ietf:params:oauth:token-type:access_token",
                    "requested_token_type": "urn:ietf:params:oauth:token-type:access_token",
                    "audience": audience,
                    **({"scope": scope} if scope else {}),
                },
            )
            resp.raise_for_status()
            return resp.json()
