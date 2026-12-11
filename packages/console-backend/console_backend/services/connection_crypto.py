"""Encryption at rest for Nannos-held connections: the same KMS envelope encryption, key
and blob layout as the vaulted offline tokens (``scheduler_token_service``, ADR-0011).

Layout: ``[2-byte big-endian len][KMS-encrypted DEK][12-byte nonce][AES-256-GCM ciphertext+tag]``.

Behind a small protocol so the connections service can be tested without KMS.
"""

from __future__ import annotations

import struct
from typing import Protocol

from . import scheduler_token_service as _vault


class TokenCrypto(Protocol):
    async def seal(self, plaintext: str) -> bytes: ...

    async def unseal(self, blob: bytes) -> str: ...


class KmsEnvelopeCrypto:
    """``TokenCrypto`` on the vault's KMS key (``KMS_VAULT_KEY_ID``)."""

    async def seal(self, plaintext: str) -> bytes:
        async with _vault._get_kms_client() as kms:
            response = await kms.generate_data_key(KeyId=_vault._KMS_KEY_ID, KeySpec="AES_256")
            plaintext_dek: bytes = response["Plaintext"]
            encrypted_dek: bytes = response["CiphertextBlob"]
        return struct.pack(">H", len(encrypted_dek)) + encrypted_dek + _vault._encrypt_token(plaintext_dek, plaintext)

    async def unseal(self, blob: bytes) -> str:
        (encrypted_dek_len,) = struct.unpack(">H", blob[:2])
        encrypted_dek = blob[2 : 2 + encrypted_dek_len]
        async with _vault._get_kms_client() as kms:
            response = await kms.decrypt(CiphertextBlob=encrypted_dek, KeyId=_vault._KMS_KEY_ID)
        return _vault._decrypt_token(response["Plaintext"], blob[2 + encrypted_dek_len :])
