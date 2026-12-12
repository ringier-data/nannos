"""POSTGRES_SSLMODE / POSTGRES_SSL_CA → psycopg and asyncpg TLS settings."""

from __future__ import annotations

import os
import ssl
import subprocess
from pathlib import Path

import pytest

from ringier_a2a_sdk.utils import postgres_tls
from ringier_a2a_sdk.utils.postgres_tls import (
    PostgresTlsError,
    asyncpg_connect_args,
    asyncpg_ssl,
    libpq_params,
    resolve,
)


@pytest.fixture(scope="module")
def ca_pem(tmp_path_factory) -> str:
    """A real self-signed CA certificate (ssl.create_default_context parses cadata)."""
    folder = tmp_path_factory.mktemp("ca")
    key, cert = folder / "ca.key", folder / "ca.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=test-ca"]
        + ["-keyout", str(key), "-out", str(cert)],
        check=True,
        capture_output=True,
    )
    return cert.read_text()


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv("POSTGRES_SSLMODE", raising=False)
    monkeypatch.delenv("POSTGRES_SSL_CA", raising=False)


def test_nothing_set_leaves_the_driver_default():
    tls = resolve()
    assert tls.mode is None
    assert libpq_params(tls) == {}
    assert asyncpg_ssl(tls) is None


def test_a_ca_alone_means_verify_full(monkeypatch, ca_pem):
    monkeypatch.setenv("POSTGRES_SSL_CA", ca_pem)
    tls = resolve()
    assert tls.mode == "verify-full"

    params = libpq_params(tls)
    assert params["sslmode"] == "verify-full"
    assert Path(params["sslrootcert"]).read_text().strip() == ca_pem.strip()
    assert oct(Path(params["sslrootcert"]).parent.stat().st_mode & 0o777) == "0o700"

    context = asyncpg_ssl(tls)
    assert isinstance(context, ssl.SSLContext)
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname


def test_the_ca_may_be_a_file_path(monkeypatch, ca_pem, tmp_path):
    path = tmp_path / "rds.pem"
    path.write_text(ca_pem)
    monkeypatch.setenv("POSTGRES_SSL_CA", str(path))
    assert resolve().ca_pem.strip() == ca_pem.strip()
    # libpq reads the mounted file itself: no copy.
    assert libpq_params(resolve())["sslrootcert"] == str(path.resolve())


def test_verify_ca_checks_the_chain_but_not_the_host_name(ca_pem):
    context = asyncpg_ssl(resolve("verify-ca", ca_pem))
    assert context.verify_mode == ssl.CERT_REQUIRED and not context.check_hostname
    assert libpq_params(resolve("verify-ca", ca_pem))["sslmode"] == "verify-ca"


def test_require_never_verifies_even_with_a_ca(ca_pem):
    """libpq turns require + sslrootcert into verify-ca: no root cert is passed for require."""
    tls = resolve("require", ca_pem)
    assert libpq_params(tls) == {"sslmode": "require"}
    assert asyncpg_ssl(tls) == "require"


@pytest.mark.parametrize("mode", ["disable", "prefer"])
def test_non_verifying_modes_pass_through(mode):
    assert libpq_params(resolve(mode, "")) == {"sslmode": mode}
    assert asyncpg_ssl(resolve(mode, "")) == mode


def test_verify_without_a_ca_is_refused():
    with pytest.raises(PostgresTlsError, match="needs POSTGRES_SSL_CA"):
        resolve("verify-full", "")


def test_an_unknown_mode_is_refused():
    with pytest.raises(PostgresTlsError, match="expected one of"):
        resolve("strict", "")


def test_a_ca_that_is_neither_pem_nor_a_file_is_refused(tmp_path):
    with pytest.raises(PostgresTlsError, match="not PEM text"):
        resolve(None, str(tmp_path / "missing.pem"))
    empty = tmp_path / "empty.pem"
    empty.write_text("nothing here")
    with pytest.raises(PostgresTlsError, match="holds no PEM"):
        resolve(None, str(empty))


def test_the_ca_file_is_written_once_per_bundle(ca_pem):
    postgres_tls._ca_file.cache_clear()
    first = libpq_params(resolve(None, ca_pem))["sslrootcert"]
    assert libpq_params(resolve(None, ca_pem))["sslrootcert"] == first


def test_pem_text_goes_to_a_private_folder_of_this_process(ca_pem):
    postgres_tls._ca_file.cache_clear()
    path = Path(libpq_params(resolve(None, ca_pem))["sslrootcert"])
    folder = path.parent
    assert folder.name.startswith("nannos-postgres-ca-")
    assert folder.stat().st_uid == os.getuid() and folder.stat().st_mode & 0o077 == 0


def test_asyncpg_connect_args():
    assert asyncpg_connect_args(resolve("", "")) == {}
    assert asyncpg_connect_args(resolve("require", "")) == {"ssl": "require"}
