"""Lenient parsing of MCP tool results whose structured output is not a JSON object.

The MCP spec requires a tool's ``outputSchema`` to be an object schema and its
``structuredContent`` to be a JSON object. Some servers in the wild break both: a
"list" tool declares ``outputSchema: {"type": ["null", "array"], ...}`` and answers
with ``structuredContent: [...]``. The Python SDK rejects such a tool in two places,
so the call fails in our agents even though other clients run it fine:

1. ``BaseSession.send_request`` parses the reply with
   ``CallToolResult.model_validate``; ``structuredContent`` is typed
   ``dict[str, Any] | None``, so an array is a pydantic ``ValidationError``.
2. ``ClientSession.call_tool`` validates ``structuredContent`` against the output
   schema it cached from ``tools/list``; with the array dropped there is no
   structured content, and it raises ``RuntimeError`` because a schema exists.

The text ``content`` of such a reply carries the same data (spec: a tool returning
structured content SHOULD also serialise it into a text block), and the text is all
the model ever sees — langchain-mcp-adapters (0.2.x and 0.3.x) builds the ToolMessage
content from ``content`` alone and puts ``structuredContent`` only in the message's
``artifact``. So we are liberal in what we accept, at the two parse points:

* A non-object ``structuredContent`` is **dropped** (set to ``None``). It is not
  wrapped into ``{"result": [...]}``: that would be a shape no schema describes, and
  it would put an invented key in front of whoever reads the artifact. Should the
  reply have no ``content`` at all, the dropped value is serialised into a single
  text block so no data is lost.
* A tool whose ``outputSchema`` is not an object schema (``"type": "object"``) gets
  ``outputSchema=None`` in the parsed ``tools/list`` result. The session then caches
  "no schema" for it and skips result validation. Logged once per tool name.

A tool with a plain ``"type": "object"`` output schema is untouched: its object
structured content is still validated, and an invalid one still raises. A schema that
describes an object without a literal root ``"type": "object"`` (``["object", "null"]``,
a root ``$ref``, ``anyOf``) is cleared too, as the spec requires the literal form.

Both hooks wrap the public pydantic ``model_validate`` classmethod of the public
``mcp.types`` result models; no private SDK attribute is touched. They rely on the
SDK parsing replies through ``result_type.model_validate`` and filling its schema
cache from the parsed ``ListToolsResult`` — both pinned end-to-end through a real
``ClientSession`` in ``tests/test_mcp_compat.py``.

``import ringier_a2a_sdk`` calls :func:`ensure_mcp_compat` once, so every service that
uses the SDK is covered without per-module calls. It is idempotent, process-wide, and a
no-op without the ``mcp`` package.
Never log tool results or arguments here: only tool names and JSON type names.
"""

from __future__ import annotations

import json
import logging
import threading
from typing import Any

logger = logging.getLogger(__name__)

#: Marks a ``model_validate`` we installed, so a second install (or a module reload) is a no-op.
_MARKER = "__ringier_mcp_compat__"

#: Bound on the "already logged" sets: tool names are finite per deployment, but a
#: misbehaving server must not grow them without limit.
_MAX_LOGGED = 4096

_install_lock = threading.Lock()
_logged_tools: set[str] = set()
_logged_content_types: set[str] = set()


def _json_type(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__


def _is_object_schema(schema: Any) -> bool:
    """Whether ``schema`` is a plain ``"type": "object"`` schema, as the MCP spec requires for ``outputSchema``."""
    return isinstance(schema, dict) and schema.get("type") == "object"


def lenient_call_tool_result(raw: Any) -> Any:
    """Return ``raw`` (a ``tools/call`` result dict) with a non-object ``structuredContent`` dropped.

    Anything that is not a dict, or whose structured content is absent or an object, is
    returned unchanged (same object). The input is never mutated.
    """
    if not isinstance(raw, dict):
        return raw
    structured = raw.get("structuredContent")
    if structured is None or isinstance(structured, dict):
        return raw

    fixed = dict(raw)
    fixed["structuredContent"] = None
    if not fixed.get("content"):
        # Nothing else carries the data: keep it as text rather than lose it.
        fixed["content"] = [{"type": "text", "text": json.dumps(structured, ensure_ascii=False, default=str)}]

    json_type = _json_type(structured)
    if json_type not in _logged_content_types:
        _logged_content_types.add(json_type)
        logger.warning(
            "MCP tool result carried non-object structuredContent (JSON %s); dropped it, the text content is used",
            json_type,
        )
    return fixed


def lenient_list_tools_result(raw: Any) -> Any:
    """Return ``raw`` (a ``tools/list`` result dict) with non-object ``outputSchema`` values cleared.

    The input is never mutated; it is returned as-is when no tool needs a change.
    """
    if not isinstance(raw, dict):
        return raw
    tools = raw.get("tools")
    if not isinstance(tools, list):
        return raw

    fixed_tools: list[Any] | None = None
    for index, tool in enumerate(tools):
        if not isinstance(tool, dict):
            continue
        schema = tool.get("outputSchema")
        if schema is None or _is_object_schema(schema):
            continue
        if fixed_tools is None:
            fixed_tools = list(tools)
        fixed_tools[index] = {**tool, "outputSchema": None}
        _log_ignored_schema(tool.get("name"), schema)

    if fixed_tools is None:
        return raw
    return {**raw, "tools": fixed_tools}


def _log_ignored_schema(name: Any, schema: Any) -> None:
    tool_name = name if isinstance(name, str) else "<unnamed>"
    if tool_name in _logged_tools or len(_logged_tools) >= _MAX_LOGGED:
        return
    _logged_tools.add(tool_name)
    declared = schema.get("type") if isinstance(schema, dict) else _json_type(schema)
    logger.warning(
        'MCP tool %r: outputSchema is not a plain "type": "object" schema (type=%s); ignoring it for result validation',
        tool_name,
        declared,
    )


def _is_wrapped(model: type) -> bool:
    """Whether ``model.model_validate`` is the wrapper :func:`_wrap_model_validate` installed."""
    return getattr(getattr(model.__dict__.get("model_validate"), "__func__", None), _MARKER, False)


def _wrap_model_validate(model: type, preprocess: Any) -> None:
    if _is_wrapped(model):
        return
    original = model.model_validate.__func__  # type: ignore[attr-defined]

    def model_validate(cls: type, obj: Any, *args: Any, **kwargs: Any) -> Any:
        return original(cls, preprocess(obj), *args, **kwargs)

    setattr(model_validate, _MARKER, True)
    model_validate.__doc__ = original.__doc__
    model_validate.__wrapped__ = original  # type: ignore[attr-defined]
    model.model_validate = classmethod(model_validate)  # type: ignore[attr-defined]


def ensure_mcp_compat() -> bool:
    """Install the lenient parse hooks on ``mcp.types``. Idempotent; thread-safe.

    Returns True when the hooks are in place, False when the ``mcp`` package is absent.
    """
    try:
        from mcp.types import CallToolResult, ListToolsResult
    except ImportError:  # pragma: no cover - mcp is an optional dependency of the SDK
        return False
    with _install_lock:
        _wrap_model_validate(CallToolResult, lenient_call_tool_result)
        _wrap_model_validate(ListToolsResult, lenient_list_tools_result)
    return True


def is_mcp_compat_installed() -> bool:
    """Whether :func:`ensure_mcp_compat` has patched both result models in this process."""
    try:
        from mcp.types import CallToolResult, ListToolsResult
    except ImportError:  # pragma: no cover
        return False
    return all(_is_wrapped(model) for model in (CallToolResult, ListToolsResult))
