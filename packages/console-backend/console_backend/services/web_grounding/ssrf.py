"""SSRF guard for server-side web fetches.

console-backend runs inside the cluster, next to the database, the model gateway, the
cloud metadata service and every other pod. A fetch tool that an agent (and so, through
prompt injection, any web page) can point at a URL must never reach those. The guard has
three layers, and the last one is the one that counts:

1. **URL policy** (``check_url``): http/https only, an allowed port, no credentials in the
   URL, no internal host names, and no IP literal that is not globally routable.
2. **Redirects** are never followed by the HTTP client. The fetcher follows them itself and
   runs ``check_url`` on every hop.
3. **Connect-time pinning** (``GuardedNetworkBackend``): the host name is resolved exactly
   once per connection, EVERY resolved address must be globally routable, and the socket is
   opened to one of those validated addresses. TLS still verifies against (and sends SNI for)
   the host name, because httpcore starts TLS with the request's origin host. Re-resolving
   between the check and the connect (DNS rebinding) is therefore impossible.

Addresses are judged by ``ipaddress``'s ``is_global`` after unwrapping the IPv6 forms that
embed an IPv4 address (IPv4-mapped, NAT64, 6to4, Teredo), so ``::ffff:169.254.169.254`` is
the metadata service it looks like. Python fixed ``is_global``/``is_private`` for several
ranges in 3.12.4 / 3.13 (CVE-2024-4032); the image runs 3.13.

Network policy (egress) is the defence in depth; this module is what makes the tool safe on
a cluster that has none.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from collections.abc import Awaitable, Callable, Iterable
from typing import Any
from urllib.parse import urlsplit

import httpcore
import httpx

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address

#: Resolves a host name to its addresses. Injected in tests; production uses getaddrinfo.
Resolver = Callable[[str, int], Awaitable[list[str]]]

_NAT64_WELL_KNOWN = ipaddress.IPv6Network("64:ff9b::/96")

# Names that are internal by construction, whatever DNS answers for them. Resolution would
# usually land on a private address and be refused anyway; refusing the name first keeps the
# refusal reason readable and covers split-horizon DNS.
_BLOCKED_HOST_SUFFIXES = (
    ".internal",
    ".local",
    ".localdomain",
    ".localhost",
    ".svc",
    ".cluster.local",
    ".home.arpa",
    ".lan",
    ".intranet",
    ".corp",
)
_BLOCKED_HOSTS = frozenset({"localhost", "metadata", "metadata.google.internal", "instance-data"})


class BlockedURLError(ValueError):
    """The URL (or an address it resolves to) is not allowed. ``str()`` is safe to show."""


def _embedded_ipv4(addr: ipaddress.IPv6Address) -> ipaddress.IPv4Address | None:
    if addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    if addr in _NAT64_WELL_KNOWN:
        return ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF)
    if addr.sixtofour is not None:
        return addr.sixtofour
    if addr.teredo is not None:
        return addr.teredo[1]
    return None


def is_public_address(addr: IPAddress | str) -> bool:
    """True when ``addr`` is globally routable, after unwrapping IPv4-in-IPv6 forms."""
    ip = ipaddress.ip_address(addr) if isinstance(addr, str) else addr
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.scope_id:
            return False
        inner = _embedded_ipv4(ip)
        if inner is not None:
            return is_public_address(inner)
    return bool(ip.is_global) and not ip.is_multicast


def _parse_ip_literal(host: str) -> IPAddress | None:
    try:
        return ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        pass
    # Legacy inet_aton forms (decimal "2130706433", octal "0177.0.0.1", short "127.1") still
    # resolve to an address in getaddrinfo; treat them as literals so they get the IP check.
    try:
        return ipaddress.IPv4Address(socket.inet_aton(host))
    except OSError:
        return None


def check_url(url: str, *, allowed_ports: Iterable[int] = (80, 443)) -> str:
    """Validate ``url`` against the URL policy and return it normalised (scheme + host
    lower-cased). Raises ``BlockedURLError`` naming the rule, never echoing secrets."""
    try:
        parts = urlsplit(url.strip())
    except ValueError as e:
        raise BlockedURLError("not a valid URL") from e
    scheme = (parts.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise BlockedURLError("only http and https URLs can be fetched")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise BlockedURLError("URLs with credentials are not fetched")
    host = (parts.hostname or "").rstrip(".").lower()
    if not host:
        raise BlockedURLError("the URL has no host")
    try:
        port = parts.port or (443 if scheme == "https" else 80)
    except ValueError as e:
        raise BlockedURLError("the URL has an invalid port") from e
    if port not in set(allowed_ports):
        raise BlockedURLError(f"port {port} is not allowed")
    literal = _parse_ip_literal(host)
    if literal is not None:
        if not is_public_address(literal):
            raise BlockedURLError("the URL points at a private or reserved address")
    else:
        if host in _BLOCKED_HOSTS or host.endswith(_BLOCKED_HOST_SUFFIXES) or "." not in host:
            raise BlockedURLError("the URL points at an internal host name")
    return parts._replace(scheme=scheme, netloc=parts.netloc.lower()).geturl()


async def system_resolver(host: str, port: int) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    # Keep resolver order (it encodes the OS's address preference), drop duplicates.
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


async def resolve_public(host: str, port: int, resolver: Resolver = system_resolver) -> list[str]:
    """Resolve ``host`` and return its addresses, refusing if ANY of them is not public.

    All-or-nothing on purpose: a name that answers with one public and one private address
    is either misconfigured or an attack, and either way not something to connect to."""
    literal = _parse_ip_literal(host)
    if literal is not None:
        if not is_public_address(literal):
            raise BlockedURLError("the URL points at a private or reserved address")
        return [str(literal)]
    try:
        addresses = await resolver(host, port)
    except (OSError, UnicodeError) as e:
        raise BlockedURLError("the host name does not resolve") from e
    if not addresses:
        raise BlockedURLError("the host name does not resolve")
    for addr in addresses:
        if not is_public_address(addr):
            raise BlockedURLError("the host name resolves to a private or reserved address")
    return addresses


class GuardedNetworkBackend(httpcore.AsyncNetworkBackend):
    """An httpcore network backend that connects only to validated public addresses.

    httpcore asks the backend for a TCP stream to ``(host, port)`` and afterwards starts TLS
    with ``server_hostname`` = the request's host, so swapping ``host`` for the validated
    address here pins the connection without weakening certificate verification."""

    def __init__(self, resolver: Resolver = system_resolver, inner: httpcore.AsyncNetworkBackend | None = None):
        self._resolver = resolver
        self._inner = inner or httpcore.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        addresses = await resolve_public(host, port, self._resolver)
        last_error: Exception | None = None
        for addr in addresses:
            try:
                return await self._inner.connect_tcp(
                    addr, port, timeout=timeout, local_address=local_address, socket_options=socket_options
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as e:
                last_error = e
        assert last_error is not None
        raise last_error

    async def connect_unix_socket(self, *args: Any, **kwargs: Any) -> httpcore.AsyncNetworkStream:
        raise BlockedURLError("unix sockets are not allowed")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class GuardedTransport(httpx.AsyncHTTPTransport):
    """``httpx.AsyncHTTPTransport`` whose connection pool uses ``GuardedNetworkBackend``.

    httpx 0.28 does not take a network backend, so the pool it builds is replaced by an
    equivalent one that does. ``_pool`` is private; the assertion below fails at import if an
    httpx upgrade renames it, instead of silently fetching unguarded."""

    def __init__(self, *, resolver: Resolver = system_resolver, **kwargs: Any):
        kwargs.setdefault("trust_env", False)  # never route through an env-configured proxy
        super().__init__(**kwargs)
        old = self._pool
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=old._ssl_context,
            max_connections=old._max_connections,
            max_keepalive_connections=old._max_keepalive_connections,
            keepalive_expiry=old._keepalive_expiry,
            http1=old._http1,
            http2=old._http2,
            retries=0,
            network_backend=GuardedNetworkBackend(resolver),
        )


assert hasattr(httpx.AsyncHTTPTransport(), "_pool"), (
    "httpx.AsyncHTTPTransport no longer has `_pool`; GuardedTransport cannot pin connections. "
    "Re-wire the SSRF guard after the httpx upgrade."
)
