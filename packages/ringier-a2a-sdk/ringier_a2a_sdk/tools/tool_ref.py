"""Tool identity: a gateway tool is the pair ``(server, tool)`` (ADR-0018).

What is stored
--------------
The canonical stored key of a gateway tool is the string ``"<server>/<tool>"``:

* ``server`` is the server slug. A name two gateways serve is ONE server: the copy of the
  gateway Nannos administers takes it over for the users granted it (the takeover rule,
  :mod:`ringier_a2a_sdk.tools.gateway`), so a stored key keeps working across the move;
* ``tool`` is the tool's name as the upstream MCP server declares it — never a
  gateway-prefixed name (``<slug>_<tool>``, ``<slug>_<method>_<path>``, ``<server>-<tool>``).

MCP tool names cannot contain ``/``, so the split is unambiguous: split on the FIRST ``/``.

Console tools (``console_*``, ``scheduler_*``) are not gateway tools. They keep their
existing names and are stored as such — an entry without a ``/`` is a console tool name
(or, read from data written before the migration, a legacy model-facing name; see
:func:`entry_matches`).

What the model sees
-------------------
The name the model is shown is derived at the edge, from the gateway that serves the tool,
and is never stored. :meth:`ToolRef.model_name` is the derivation the Gatana gateway uses
(``<server>_<tool>``, folded to PTC-safe characters), which is today's name.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

#: The server slug of the tools console-backend serves on its own ``/mcp`` mount.
CONSOLE_SERVER = "console"

#: Tool-name prefixes served by console-backend (FastAPI routes tagged ``MCP``).
CONSOLE_TOOL_PREFIXES = ("console_", "scheduler_")

#: Separator between server and tool in a stored key.
KEY_SEPARATOR = "/"

# Characters a tool name may keep when it is exposed to an agent; everything else is
# folded to "_". A PTC agent reaches its tools as ``tools.<camelCase(name)>`` and
# ``langchain_quickjs`` skips any tool whose camelCase name is not a valid JS identifier —
# its only word separators are "-" and "_". A gateway can serve dotted names
# (``okrs.v1.search_okrs``), which camelCase to something that is not an identifier.
_UNSAFE_NAME_CHARS = re.compile(r"[^A-Za-z0-9_-]")


def sanitize_tool_name(name: str) -> str:
    """The name a tool is exposed under: ``name`` with PTC-hostile characters folded to "_".

    Idempotent, so a name that is already exposed-form passes through untouched.
    """
    safe = _UNSAFE_NAME_CHARS.sub("_", name)
    # A JS identifier may not start with a digit, and a leading "-" survives camelCasing
    # only when a lowercase letter follows.
    if safe[:1].isdigit():
        safe = f"_{safe}"
    elif safe.startswith("-"):
        safe = f"_{safe[1:]}"
    return safe


def is_console_tool_name(name: str) -> bool:
    """Whether ``name`` is a tool served by console-backend (not a gateway tool)."""
    return name.startswith(CONSOLE_TOOL_PREFIXES)


def is_tool_key(entry: str) -> bool:
    """Whether ``entry`` is a ``"<server>/<tool>"`` key (as opposed to a console tool name)."""
    return KEY_SEPARATOR in entry


@dataclass(frozen=True, slots=True)
class ToolRef:
    """A gateway tool: the server that serves it and its upstream name."""

    server: str
    tool: str

    def __post_init__(self) -> None:
        if not self.server or KEY_SEPARATOR in self.server:
            raise ValueError(f"invalid server slug {self.server!r}")
        if not self.tool:
            raise ValueError("tool name must not be empty")

    @property
    def key(self) -> str:
        """The canonical stored key, ``"<server>/<tool>"``."""
        return f"{self.server}{KEY_SEPARATOR}{self.tool}"

    @property
    def match_key(self) -> str:
        """The key with the tool part folded to its exposed form.

        Stored keys written from an exposed name (``okrs_v1_search``) and keys read from the
        upstream (``okrs.v1.search``) compare equal through this.
        """
        return f"{self.server}{KEY_SEPARATOR}{sanitize_tool_name(self.tool)}"

    @classmethod
    def parse(cls, key: str) -> ToolRef:
        """Parse a stored key. Splits on the FIRST ``/``; raises ``ValueError`` when not a key."""
        server, sep, tool = key.partition(KEY_SEPARATOR)
        if not sep:
            raise ValueError(f"not a tool key (expected '<server>/<tool>'): {key!r}")
        return cls(server=server, tool=tool)

    @classmethod
    def try_parse(cls, key: str) -> ToolRef | None:
        try:
            return cls.parse(key)
        except ValueError:
            return None

    def model_name(self) -> str:
        """The model-facing name in the ``<server>_<tool>`` convention (Gatana's, today's names)."""
        return sanitize_tool_name(f"{self.server}_{self.tool}")

    def __str__(self) -> str:  # pragma: no cover - convenience
        return self.key


def normalize_tool_entry(entry: str) -> str:
    """Fold a stored whitelist entry to the form comparisons use.

    A key keeps its server and folds its tool part (:attr:`ToolRef.match_key`); any other
    entry (a console tool name, a legacy name) is folded whole. Idempotent.
    """
    entry = entry.strip()
    ref = ToolRef.try_parse(entry)
    if ref is not None:
        return ref.match_key
    return sanitize_tool_name(entry)


def entry_matches(entry: str, *, key: str, model_name: str) -> bool:
    """Whether a stored whitelist ``entry`` selects the tool with ``key`` / ``model_name``.

    ``key`` is the tool's stored identity (``"<server>/<tool>"`` for a gateway tool, the
    name for a console tool). An entry without a ``/`` additionally matches the tool's
    model-facing name: that is a console tool name (whose key IS its name) or a name the
    migration could not split (see console-backend migration 118), which keeps meaning
    what it meant before. A key never matches a model-facing name.
    """
    normalized = normalize_tool_entry(entry)
    if is_tool_key(normalized):
        return normalized == normalize_tool_entry(key)
    return normalized == normalize_tool_entry(key) or normalized == sanitize_tool_name(model_name)


def split_prefixed_name(name: str, slugs: Iterable[str]) -> ToolRef | None:
    """Split a ``<slug>_<tool>`` name using a known slug list (the LONGEST matching slug wins).

    Slugs can contain ``-`` and ``_``, so a name alone is ambiguous (``a_b_c`` may be slug
    ``a`` or ``a_b``); with the list of slugs actually served it is not, except when two
    served slugs are both prefixes of the name, where the longer one is the more specific
    reading. Returns ``None`` when no slug matches.
    """
    best: str | None = None
    for slug in slugs:
        if not slug or KEY_SEPARATOR in slug:
            continue
        fits = name.startswith(f"{slug}_") and len(name) > len(slug) + 1
        if fits and (best is None or len(slug) > len(best)):
            best = slug
    if best is None:
        return None
    return ToolRef(server=best, tool=name[len(best) + 1 :])


# --------------------------------------------------------------------------- LiteLLM names
#
# The LiteLLM proxy refuses to start when an MCP server's name contains "-" (checked
# against v1.103.0), and its per-server credential header is ``x-mcp-<name>-authorization``.
# Nannos server slugs may contain "-", so the LiteLLM side of a ToolRef translates the slug
# to a LiteLLM server name and back. The default translation is "-" -> "_"; it is not
# reversible on its own ("a-b" and "a_b" both become "a_b"), so the way back goes through
# the slugs actually configured, and two slugs landing on one name is a configuration error.
# An explicit name per slug (``overrides``) covers anything else.
#
# The LiteLLM gateway (``gateway.LiteLLMGateway``) derives its endpoints, credential
# header and listed names through this class; explicit names come from
# ``LITELLM_SERVER_NAMES``.


def default_litellm_server_name(server: str) -> str:
    """The LiteLLM server name a slug gets unless configured otherwise: ``-`` folded to ``_``."""
    return server.replace("-", "_")


class LiteLLMServerNames:
    """Server slug <-> LiteLLM server name, for the slugs a deployment routes through LiteLLM."""

    def __init__(self, slugs: Iterable[str], overrides: Mapping[str, str] | None = None) -> None:
        overrides = dict(overrides or {})
        self._to_litellm: dict[str, str] = {}
        self._to_slug: dict[str, str] = {}
        for slug in dict.fromkeys([*slugs, *overrides]):
            name = overrides.get(slug) or default_litellm_server_name(slug)
            if "-" in name or KEY_SEPARATOR in name or not name:
                raise ValueError(f"LiteLLM server name {name!r} (for server {slug!r}) may not contain '-' or '/'")
            if name in self._to_slug and self._to_slug[name] != slug:
                raise ValueError(
                    f"servers {self._to_slug[name]!r} and {slug!r} both map to LiteLLM server name {name!r}; "
                    "give one of them an explicit name"
                )
            self._to_litellm[slug] = name
            self._to_slug[name] = slug

    def litellm_name(self, server: str) -> str:
        """The LiteLLM server name of ``server`` (the default translation for an unknown slug)."""
        return self._to_litellm.get(server) or default_litellm_server_name(server)

    def server(self, litellm_name: str) -> str | None:
        """The slug behind a LiteLLM server name, or ``None`` when no configured slug maps to it."""
        return self._to_slug.get(litellm_name)

    def credential_header(self, server: str) -> str:
        """The header LiteLLM forwards to ``server`` as its ``Authorization``."""
        return f"x-mcp-{self.litellm_name(server)}-authorization"
