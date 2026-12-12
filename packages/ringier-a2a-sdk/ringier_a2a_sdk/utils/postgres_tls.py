"""TLS to PostgreSQL: one reading of the environment for every Python service and driver.

Two variables, the ones the TypeScript clients and the deployments already carry:

* ``POSTGRES_SSL_CA``: the server's CA certificate(s), PEM text or the path of a PEM file.
* ``POSTGRES_SSLMODE``: libpq's names (``disable``, ``allow``, ``prefer``, ``require``,
  ``verify-ca``, ``verify-full``). Unset: ``verify-full`` when a CA is given (as the TypeScript
  clients do: a CA means "verify"), otherwise the driver's own default (``prefer``: TLS when the
  server offers it, certificate unchecked), so a local stack without TLS keeps working.

``verify-ca`` / ``verify-full`` without a CA is refused at startup rather than falling back to
an unchecked connection. ``require`` never checks the certificate, even with a CA set (libpq
would otherwise quietly upgrade it to ``verify-ca``): it is the explicit "encrypt, don't
verify" escape hatch.

:func:`libpq_params` serves psycopg (libpq keywords; a PEM given as text is written once to a
private file, since libpq reads ``sslrootcert`` from a path), :func:`asyncpg_ssl` serves asyncpg
(an :class:`ssl.SSLContext`, or a mode name).
"""

from __future__ import annotations

import hashlib
import os
import ssl
import tempfile
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

MODES = ("disable", "allow", "prefer", "require", "verify-ca", "verify-full")
VERIFYING = ("verify-ca", "verify-full")


class PostgresTlsError(ValueError):
    """The TLS settings cannot be honoured (unknown mode, verify without a CA, unreadable CA)."""


@dataclass(frozen=True)
class PostgresTls:
    #: libpq's sslmode, or ``None`` for the driver's default.
    mode: str | None
    #: PEM text of the CA bundle (only kept when the mode verifies).
    ca_pem: str | None = None

    @property
    def verifies(self) -> bool:
        return self.mode in VERIFYING


def _read_ca(value: str) -> str:
    value = value.strip()
    if not value:
        return ""
    if "-----BEGIN CERTIFICATE-----" in value:
        return value + "\n"
    try:
        text = Path(value).read_text()
    except OSError as e:
        raise PostgresTlsError(f"POSTGRES_SSL_CA: not PEM text and not a readable file ({e.strerror})") from None
    if "-----BEGIN CERTIFICATE-----" not in text:
        raise PostgresTlsError(f"POSTGRES_SSL_CA: {value} holds no PEM certificate")
    return text


def resolve(sslmode: str | None = None, ca: str | None = None) -> PostgresTls:
    """The TLS settings from *sslmode* / *ca*, each defaulting to its environment variable."""
    mode = (sslmode if sslmode is not None else os.getenv("POSTGRES_SSLMODE", "")).strip().lower() or None
    ca_pem = _read_ca(ca if ca is not None else os.getenv("POSTGRES_SSL_CA", "")) or None
    if mode is not None and mode not in MODES:
        raise PostgresTlsError(f"POSTGRES_SSLMODE={mode!r}: expected one of {', '.join(MODES)}")
    if mode is None and ca_pem:
        mode = "verify-full"
    if mode in VERIFYING and not ca_pem:
        raise PostgresTlsError(f"POSTGRES_SSLMODE={mode} needs POSTGRES_SSL_CA (the server's CA certificate)")
    return PostgresTls(mode=mode, ca_pem=ca_pem if mode in VERIFYING else None)


@lru_cache(maxsize=8)
def _ca_file(ca_pem: str) -> str:
    """A private file holding *ca_pem*, written once per process and bundle."""
    digest = hashlib.sha256(ca_pem.encode()).hexdigest()[:16]
    folder = Path(tempfile.gettempdir()) / f"nannos-postgres-ca-{os.getuid() if hasattr(os, 'getuid') else 0}"
    folder.mkdir(mode=0o700, exist_ok=True)
    path = folder / f"{digest}.pem"
    if not path.exists() or path.read_text() != ca_pem:
        tmp = folder / f".{digest}.{os.getpid()}.tmp"
        tmp.write_text(ca_pem)
        tmp.replace(path)
    return str(path)


def libpq_params(tls: PostgresTls | None = None) -> dict[str, str]:
    """libpq connection keywords (psycopg: conninfo or connect kwargs). Empty = driver default."""
    tls = tls if tls is not None else resolve()
    if tls.mode is None:
        return {}
    params = {"sslmode": tls.mode}
    if tls.verifies and tls.ca_pem:
        params["sslrootcert"] = _ca_file(tls.ca_pem)
    return params


def asyncpg_ssl(tls: PostgresTls | None = None) -> ssl.SSLContext | str | None:
    """asyncpg's ``ssl`` argument. ``None`` = driver default (leave the argument out)."""
    tls = tls if tls is not None else resolve()
    if tls.mode is None:
        return None
    if not tls.verifies:
        return tls.mode
    context = ssl.create_default_context(cadata=tls.ca_pem)
    # verify-ca checks the chain only; verify-full also checks the host name (the default).
    context.check_hostname = tls.mode == "verify-full"
    context.verify_mode = ssl.CERT_REQUIRED
    return context
