"""What may be written where a tool is named (ADR-0018).

A stored tool is either a console tool's own name (``console_*``, ``scheduler_*``) or a
gateway tool's key ``"<server>/<tool>"`` — exactly the ``name`` the tool listings
(``console_list_mcp_tools``, ``console_grep_mcp_tools``) return. Anything else is refused
with a 422 naming the field path; the submitted value is never echoed into the message
(or a log), because the request bodies these arrive in are not ours to log.

One exception: a value that is ALREADY stored on the same record is accepted unchanged.
Migration 118 left the names it could not split as they were (they still work, matched by
name), and a form that re-sends a whole list on an unrelated edit must not be refused for
an entry the user did not touch.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Annotated, Any

from fastapi import HTTPException
from pydantic import AfterValidator
from ringier_a2a_sdk.tools import ToolRef, is_console_tool_name

TOOL_ENTRY_RULE = (
    "must be a tool's name exactly as console_list_mcp_tools / console_grep_mcp_tools list it: "
    "'<server>/<tool>' for a gateway tool, or a console tool's own name"
)


class ToolEntryError(ValueError):
    """A tool entry that is neither a console tool name nor a ``"<server>/<tool>"`` key."""

    def __init__(self, loc: Sequence[str | int]) -> None:
        self.loc = tuple(loc)
        super().__init__(f"{'.'.join(str(p) for p in self.loc)}: {TOOL_ENTRY_RULE}")

    def to_http(self) -> HTTPException:
        return HTTPException(
            status_code=422,
            detail=[{"loc": ["body", *self.loc], "msg": TOOL_ENTRY_RULE, "type": "value_error.tool_entry"}],
        )


def is_valid_tool_entry(entry: Any) -> bool:
    if not isinstance(entry, str) or not entry.strip():
        return False
    entry = entry.strip()
    return is_console_tool_name(entry) or ToolRef.try_parse(entry) is not None


def check_tool_entries(
    entries: Iterable[str] | None,
    *,
    field: str,
    already_stored: Iterable[str] | None = None,
) -> None:
    """Refuse any entry that is not a valid tool entry and was not already stored.

    Raises:
        ToolEntryError: naming ``field`` and the offending index.
    """
    if entries is None:
        return
    stored = set(already_stored or ())
    for index, entry in enumerate(entries):
        if not is_valid_tool_entry(entry) and entry not in stored:
            raise ToolEntryError((field, index))


def check_tool_name(name: str | None, *, field: str, already_stored: str | None = None) -> None:
    """:func:`check_tool_entries` for a single tool name (``None`` passes)."""
    if name is None or name == already_stored:
        return
    if not is_valid_tool_entry(name):
        raise ToolEntryError((field,))


def _tool_entry(value: str) -> str:
    if not is_valid_tool_entry(value):
        raise ValueError(TOOL_ENTRY_RULE)
    return value.strip()


#: A tool entry on a model that only ever carries NEW values (nothing to grandfather).
ToolEntry = Annotated[str, AfterValidator(_tool_entry)]
