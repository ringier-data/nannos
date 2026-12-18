"""Tool sets (ADR-0018 Amendment 12): a named selection of a user's tools, served at a URL
of its own (``<front door>/sets/<slug>``).

console-backend owns the sets and who may use them (the members of the groups a set is
assigned to). The gateway reads a set there with the user's own token, so that decision is
made in one place: an unknown set and one not assigned to the user are the same answer.

A set only narrows. What is served is the user's own listing filtered by the set's entries,
which are written as sub-agents' whitelists are: ``<server>/<tool>`` for a gateway tool, the
tool's own name for a console tool. A server the user must connect first keeps its connect
stand-in when the set names one of its tools.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

import httpx
from ringier_a2a_sdk.tools import ToolRef

from .identity import UserIdentity

if TYPE_CHECKING:
    from .service import ListedTool

logger = logging.getLogger(__name__)

TOOL_SETS_ROUTE = "/api/v1/tool-sets"
#: A slug as console-backend accepts it: one plain path segment.
SLUG = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
SLUG_MAX_LENGTH = 48


def is_slug(value: str) -> bool:
    return len(value) <= SLUG_MAX_LENGTH and SLUG.match(value) is not None


class ToolSetsUnavailable(RuntimeError):
    """console-backend could not be asked for the set (not: the set does not exist)."""


@dataclass(frozen=True)
class ToolSet:
    slug: str
    name: str
    #: Console tools by name, as the set wrote them.
    names: frozenset[str]
    #: Gateway tools by ``<server>/<tool>`` with the tool in its exposed form (``match_key``).
    keys: frozenset[str]
    #: The servers the set names a tool of (their connect stand-ins stay).
    servers: frozenset[str]

    @classmethod
    def from_entries(cls, slug: str, name: str, entries: list[str]) -> ToolSet:
        names: set[str] = set()
        keys: set[str] = set()
        servers: set[str] = set()
        for entry in entries:
            try:
                ref = ToolRef.parse(entry)
            except ValueError:
                names.add(entry)
                continue
            keys.add(ref.match_key)
            servers.add(ref.server)
        return cls(slug=slug, name=name, names=frozenset(names), keys=frozenset(keys), servers=frozenset(servers))

    def selects(self, tool: ListedTool) -> bool:
        if tool.connect_first is not None:
            return tool.ref.server in self.servers
        if tool.ref.match_key in self.keys:
            return True
        return tool.console and (tool.ref.tool in self.names or tool.name in self.names)


class ToolSets:
    """The sets a user may use, read at console-backend and kept briefly per (user, slug)."""

    def __init__(
        self,
        *,
        console_backend_url: str,
        console_audience: str,
        http_client: httpx.AsyncClient,
        ttl_seconds: float = 60.0,
        timeout_seconds: float = 10.0,
    ) -> None:
        self._url = console_backend_url.rstrip("/") + TOOL_SETS_ROUTE
        self._audience = console_audience
        self._http = http_client
        self._ttl = ttl_seconds
        self._timeout = timeout_seconds
        self._cache: dict[tuple[str, str], tuple[float, ToolSet | None]] = {}

    async def get(self, user: UserIdentity, slug: str) -> ToolSet | None:
        """The set, or ``None`` when it does not exist or is not assigned to the user.
        Raises :class:`ToolSetsUnavailable` when console-backend cannot say."""
        if not is_slug(slug):
            return None
        key = (user.user_id, slug)
        cached = self._cache.get(key)
        now = time.monotonic()
        if cached is not None and cached[0] > now:
            return cached[1]
        found = await self._read(user, slug)
        if self._ttl > 0:
            if len(self._cache) > 10_000:
                self._cache = {k: v for k, v in self._cache.items() if v[0] > now}
            self._cache[key] = (now + self._ttl, found)
        return found

    async def _read(self, user: UserIdentity, slug: str) -> ToolSet | None:
        try:
            token = await user.get(self._audience)
            response = await self._http.get(
                f"{self._url}/{slug}", headers={"Authorization": f"Bearer {token}"}, timeout=self._timeout
            )
        except Exception as e:  # noqa: BLE001 - no token for the console, or the console did not answer
            raise ToolSetsUnavailable(type(e).__name__) from e
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise ToolSetsUnavailable(f"status {response.status_code}")
        try:
            body = response.json()
            entries = [str(e) for e in body.get("tools") or []]
            return ToolSet.from_entries(slug, str(body.get("name") or slug), entries)
        except (ValueError, AttributeError) as e:
            raise ToolSetsUnavailable("unreadable answer") from e
