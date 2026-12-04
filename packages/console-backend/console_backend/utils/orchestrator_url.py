"""The configured orchestrator, and the one test of whether a URL points at it.

The console attaches the user's orchestrator token (and the orchestrator session cookie) to
requests for the orchestrator only (``OrchestratorAuth``), and fetches agent cards for chat
sockets from the orchestrator only. A string prefix test is not enough:
``https://orchestrator.example.com.attacker.tld/`` and ``https://orchestrator.example.com@attacker.tld/``
both start with ``https://orchestrator.example.com``. The URL is parsed and its scheme,
host and port compared for equality; userinfo is refused.
"""

from __future__ import annotations

import httpx

from ..config import config

_DEFAULT_PORTS = {"http": 80, "https": 443}
#: Extra hosts a local orchestrator is reached at (its own card may name 0.0.0.0).
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "0.0.0.0"})


def orchestrator_url() -> str:
    """The orchestrator's base URL, derived as for the frontend config (``/api/v1/config``):
    http for a localhost domain, https otherwise."""
    domain = config.orchestrator.base_domain
    scheme = "http" if "localhost" in domain or "127.0.0.1" in domain else "https"
    return f"{scheme}://{domain}" if domain else ""


def _origin(url: httpx.URL) -> tuple[str, str, int | None]:
    host = url.raw_host.decode("ascii", errors="replace").lower()
    return url.scheme, host, url.port or _DEFAULT_PORTS.get(url.scheme)


def is_orchestrator_url(url: str | httpx.URL) -> bool:
    """Whether ``url`` points at the configured orchestrator: same scheme, the exact host
    (case-insensitive; IDNA and a trailing dot are other hosts), the same port, and no
    userinfo. A local orchestrator is also reached at localhost, 127.0.0.1 and 0.0.0.0 on
    its configured port."""
    base = orchestrator_url()
    if not base:
        return False
    try:
        candidate = url if isinstance(url, httpx.URL) else httpx.URL(str(url))
        target = httpx.URL(base)
    except (httpx.InvalidURL, TypeError, ValueError):
        return False
    if candidate.userinfo:
        return False
    scheme, host, port = _origin(candidate)
    want_scheme, want_host, want_port = _origin(target)
    if not host or scheme != want_scheme or port != want_port:
        return False
    if host == want_host:
        return True
    return config.orchestrator.is_local() and host in _LOCAL_HOSTS
