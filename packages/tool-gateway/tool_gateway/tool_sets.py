"""Tool sets (ADR-0018 Amendment 12): a named selection of a user's tools, served at a URL
of its own (``<front door>/sets/<slug>``).

console-backend owns the sets and who may use them (the members of the groups a set is
assigned to). The gateway reads a set there with the user's own token, so that decision is
made in one place: an unknown set and one not assigned to the user are the same answer.

A set only narrows. What is served is the user's own listing filtered by the set's entries,
which are written as sub-agents' whitelists are: ``<server>/<tool>`` for a gateway tool, the
tool's own name for a console tool; and ``<server>/*`` for every tool of a server, including
tools it adds later. A server the user must connect first keeps its connect stand-in when the
set names one of its tools.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpx
from ringier_a2a_sdk.tools import CONSOLE_SERVER, ToolRef, sanitize_tool_name

from .gateways import console_tool_name
from .identity import UserIdentity
from .single_flight import SingleFlight

if TYPE_CHECKING:
    from .service import ListedTool

logger = logging.getLogger(__name__)

TOOL_SETS_ROUTE = "/api/v1/tool-sets"
#: Under ``TOOL_SETS_ROUTE/<slug>``: the set's entries, which console-backend gives this service
#: alone (its members read what the set is, never its entries).
ENTRIES_SUFFIX = "/entries"
#: A slug as console-backend accepts it: one plain path segment.
SLUG = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
SLUG_MAX_LENGTH = 48
#: The tool part of an entry that stands for every tool of its server.
WHOLE_SERVER = "*"
#: (user, slug) answers kept at once; the oldest goes first. A miss is an answer too, so a
#: client asking for many slugs cannot grow this without bound.
CACHE_MAX_ENTRIES = 4096
_NOT_A_SET = object()
#: The ``detail`` of console-backend's 404 for a set that does not exist or is not the user's.
NOT_FOUND_DETAIL = "Tool set not found"


def _detail(response: httpx.Response) -> object:
    try:
        body = response.json()
    except ValueError:
        return None
    return body.get("detail") if isinstance(body, dict) else None


def is_slug(value: str) -> bool:
    # fullmatch: with ``match``, ``$`` also accepts a trailing newline ("sales\n"), which
    # would then be written into a response header and a URL.
    return len(value) <= SLUG_MAX_LENGTH and SLUG.fullmatch(value) is not None


class ToolSetsUnavailable(RuntimeError):
    """console-backend could not be asked for the set (not: the set does not exist)."""


@dataclass(frozen=True)
class ToolSet:
    slug: str
    #: Gateway tools by ``<server>/<tool>`` with the tool in its exposed form (``match_key``).
    keys: frozenset[str]
    #: Entries without a ``/``, in exposed form: console tools' names (console-backend stores
    #: no other kind: a set is newer than keys, so it never holds a ``<server>_<tool>`` name).
    names: frozenset[str]
    #: Servers taken whole (``<server>/*``): every tool they serve, now and later.
    whole_servers: frozenset[str]
    #: The servers the set names anything of (their connect stand-ins stay).
    servers: frozenset[str]
    #: The front-door names of its console tools and connect stand-ins, and the name prefix
    #: of every gateway server it names anything of (:meth:`may_name`).
    _names_served: frozenset[str] = frozenset()
    _server_prefixes: tuple[str, ...] = ()

    @classmethod
    def from_entries(cls, slug: str, entries: list[str]) -> ToolSet:
        keys: set[str] = set()
        names: set[str] = set()
        whole: set[str] = set()
        for entry in entries:
            server, separator, tool = entry.partition("/")
            if separator and tool == WHOLE_SERVER and server and server != CONSOLE_SERVER:
                whole.add(server)
                continue
            try:
                keys.add(ToolRef.parse(entry).match_key)
            except ValueError:
                names.add(sanitize_tool_name(entry))
        servers = whole | {key.partition("/")[0] for key in keys}
        served = {console_tool_name(n) for n in names}
        served |= {sanitize_tool_name(f"connect_{server}") for server in servers}
        return cls(
            slug=slug,
            keys=frozenset(keys),
            names=frozenset(names),
            whole_servers=frozenset(whole),
            servers=frozenset(servers),
            _names_served=frozenset(served),
            _server_prefixes=tuple(sanitize_tool_name(f"{server}_") for server in sorted(servers)),
        )

    def may_name(self, name: str) -> bool:
        """Whether a tool of this set could be listed under the front-door ``name`` at all,
        decided before listing and so deliberately loose: a console tool the set names, the
        connect stand-in of one of its servers, or any name of a server it names anything of.
        Which tool of such a server the set takes is :meth:`selects`'s, on the listed tool:
        a stored entry has more than one spelling (``srv/1lookup`` and ``srv/_1lookup`` are
        one key), so no name derived from it can be trusted to be the listed one."""
        if name in self._names_served:
            return True
        return any(name.startswith(prefix) for prefix in self._server_prefixes)

    def selects(self, tool: ListedTool) -> bool:
        if tool.connect_first is not None:
            return tool.ref.server in self.servers
        if tool.ref.server in self.whole_servers or tool.ref.match_key in self.keys:
            return True
        # A name without a "/" is a console tool's, and only ever selects one.
        return tool.console and sanitize_tool_name(tool.ref.tool) in self.names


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
        from .service import _TtlCache  # the service's bounded cache; imported late (it types this module)

        self._url = console_backend_url.rstrip("/") + TOOL_SETS_ROUTE
        self._audience = console_audience
        self._http = http_client
        self._ttl = ttl_seconds
        self._timeout = timeout_seconds
        self._cache = _TtlCache(max_entries=CACHE_MAX_ENTRIES)
        self._reads = SingleFlight()

    async def get(self, user: UserIdentity, slug: str) -> ToolSet | None:
        """The set, or ``None`` when it does not exist or is not assigned to the user.
        Raises :class:`ToolSetsUnavailable` when console-backend cannot say (never kept).

        One read per (user, slug) at a time: requests arriving together (a client calling
        several tools at once just after the answer expired) share it, its failure included,
        so a console-backend that hangs is asked once, not once per waiting request."""
        if not is_slug(slug):
            return None
        key = (user.user_id, slug)
        kept = self._cache.get(key)
        if kept is None:
            kept = await self._reads.run(key, lambda: self._load(key, user, slug))
        return None if kept is _NOT_A_SET else kept

    async def _load(self, key: tuple[str, str], user: UserIdentity, slug: str) -> Any:
        kept = self._cache.get(key)  # answered while this load was being started
        if kept is None:
            found = await self._read(user, slug)
            kept = found if found is not None else _NOT_A_SET
            self._cache.put(key, kept, self._ttl)
        return kept

    async def _read(self, user: UserIdentity, slug: str) -> ToolSet | None:
        try:
            token = await user.get(self._audience)
            response = await self._http.get(
                f"{self._url}/{slug}{ENTRIES_SUFFIX}",
                headers={"Authorization": f"Bearer {token}"},
                timeout=self._timeout,
            )
        except Exception as e:  # noqa: BLE001 - no token for the console, or the console did not answer
            raise ToolSetsUnavailable(type(e).__name__) from e
        if response.status_code == 404:
            # The route's own answer, for a set that is not the user's. Any other 404 is a
            # console-backend without the route (an older one, a rollback): it cannot say.
            # (A 403, this service's client missing from FRONT_DOOR_TOKEN_CALLERS, cannot say
            # either: it falls to the status check below.)
            if _detail(response) != NOT_FOUND_DETAIL:
                raise ToolSetsUnavailable("console-backend does not serve tool sets")
            return None
        if response.status_code != 200:
            raise ToolSetsUnavailable(f"status {response.status_code}")
        try:
            body = response.json()
            return ToolSet.from_entries(slug, [str(e) for e in body.get("tools") or []])
        except (ValueError, AttributeError) as e:
            raise ToolSetsUnavailable("unreadable answer") from e
