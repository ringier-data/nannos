"""Code mode of the MCP front door (ADR-0018 Amendment 9): ``<resource>/code``.

A user's full listing (every tool of every server they may use) is far too large for an
outside client to load: ChatGPT refuses an app of 1190 tools. Code mode serves five tools
instead, and the user's tools behind them:

* ``search`` finds tools for a task, ranked as ``console_grep_mcp_tools`` ranks them, with
  their input schemas and whether they only read. An empty query lists the services.
* ``call_read`` runs one tool its server marks read-only; ``call`` runs any one tool. The
  client confirms ``call`` as it confirms any write, and sees which tool and arguments.
* ``execute_read`` / ``execute`` run JavaScript that combines calls (``tools.call(name, args)``)
  and returns only what it needs, so intermediate results never reach the model. The script
  runs in QuickJS compiled to WebAssembly (``quickjs_rs``, the engine the agents' PTC uses): no
  network, files, packages or state between runs. ``execute_read`` may call read-only tools
  only. Approving ``execute`` approves the whole script, not each call in it.

Every tool call, inside a script or not, goes through :meth:`FrontDoorService.call_tool`:
as the user, audited and counted per call, a missing connection as an error with the connect
link. A script is recorded too (its length and how many calls it started, never its code).
Limits follow LiteLLM's MCP code mode (BerriAI/litellm#49201). A failed script may have made
some of its calls; nothing is retried.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import Counter
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import mcp.types as mcp_types
from sqlalchemy.ext.asyncio import AsyncSession

from .front_door_service import FrontDoorCaller, FrontDoorService, FrontDoorUnknownTool, ListedTool, tool_error

logger = logging.getLogger(__name__)

SessionFactory = Callable[[], AbstractAsyncContextManager[AsyncSession]]


@dataclass(frozen=True, slots=True)
class CodeLimits:
    """One script's limits (LiteLLM's code mode, BerriAI/litellm#49201)."""

    #: Wall-clock seconds for the whole script, tool calls included: room for a clear error
    #: inside a client's 30-second wait.
    timeout_seconds: float = 25.0
    memory_bytes: int = 64 * 1024 * 1024
    code_bytes: int = 128 * 1024
    #: One tool result handed to the script.
    result_bytes: int = 2 * 1024 * 1024
    #: What the script returns, as JSON.
    output_bytes: int = 256 * 1024
    max_calls: int = 100
    max_concurrent_calls: int = 8
    #: Scripts running at once in this process; more are refused as busy.
    max_scripts: int = 4


LIMITS = CodeLimits()
#: Most tools ``search`` returns.
MAX_SEARCH_RESULTS = 25
DEFAULT_SEARCH_RESULTS = 8
#: Characters of a tool description ``search`` returns.
_MAX_DESCRIPTION = 1200
#: Characters of ``console.log`` output a script keeps.
_MAX_LOGS = 16 * 1024

SEARCH, CALL_READ, CALL, EXECUTE_READ, EXECUTE = "search", "call_read", "call", "execute_read", "execute"

_PRELUDE = (
    """
const __out = [];
const __logs = [];
let __logChars = 0;
const tools = Object.freeze({
  call: async (name, args) => JSON.parse(await __nannos_call(String(name), JSON.stringify(args ?? {}))),
});
function text(value) { __out.push(value === undefined ? null : value); }
function __log(...args) {
  const line = args.map((a) => (typeof a === "string" ? a : JSON.stringify(a))).join(" ");
  if (__logChars < %d) { __logs.push(line); __logChars += line.length; }
}
const console = Object.freeze({ log: __log, info: __log, warn: __log, error: __log });
"""
    % _MAX_LOGS
)


INSTRUCTIONS = (
    "Nannos gives you the user's own tools from many services (for example GitHub, Salesforce, "
    "scheduled jobs). Find tools with search first; then run one with call_read (reads) or call "
    "(may change data), or combine several with execute_read / execute (JavaScript: "
    "await tools.call(name, args)). Use the tool names search returns."
)


def code_mode_tools(services: list[tuple[str, int]], total: int) -> list[mcp_types.Tool]:
    """The five tools, with the user's services named in ``search`` so a client can tell
    what the app covers before searching."""
    shown = ", ".join(f"{name} ({count})" for name, count in services[:40])
    more = f", and {len(services) - 40} more" if len(services) > 40 else ""
    catalogue = f" The user has {total} tools in these services: {shown}{more}." if services else ""
    name_arg = {"type": "string", "description": "A tool name exactly as search returned it."}
    args_arg = {"type": "object", "description": "The tool's arguments, as its inputSchema describes."}
    code_arg = {
        "type": "string",
        "description": (
            "JavaScript (top-level await). Call tools with `await tools.call(name, args)`, which returns "
            "the MCP result {content, structuredContent, isError}; check isError. Return the result with "
            "`return value` or `text(value)`; console.log is kept. Run calls in parallel with Promise.all."
        ),
    }
    script_doc = (
        " No network, files, packages or state between runs; at most "
        f"{LIMITS.max_calls} calls, {int(LIMITS.timeout_seconds)} s. Returns {{output, error, calls_started}}."
    )
    return [
        mcp_types.Tool(
            name=SEARCH,
            title="Find tools",
            description=(
                "Use this first to find the user's tools for a task: describe the task in a few words "
                "(for example 'github pull requests'). Returns the best matches with their input schema "
                "and whether they only read. An empty query lists the services." + catalogue
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "What the tool should do, in a few words."},
                    "limit": {"type": "integer", "minimum": 1, "maximum": MAX_SEARCH_RESULTS},
                },
            },
            annotations=mcp_types.ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True),
        ),
        mcp_types.Tool(
            name=CALL_READ,
            title="Read with a tool",
            description=(
                "Use this to run one tool that only reads (search shows readOnly: true). Returns the tool's own result."
            ),
            input_schema={
                "type": "object",
                "properties": {"name": name_arg, "arguments": args_arg},
                "required": ["name"],
            },
            annotations=mcp_types.ToolAnnotations(read_only_hint=True, destructive_hint=False),
        ),
        mcp_types.Tool(
            name=CALL,
            title="Run a tool",
            description=(
                "Use this to run one tool that may change data (create, update, send, delete). "
                "Returns the tool's own result."
            ),
            input_schema={
                "type": "object",
                "properties": {"name": name_arg, "arguments": args_arg},
                "required": ["name"],
            },
            annotations=mcp_types.ToolAnnotations(read_only_hint=False, destructive_hint=True),
        ),
        mcp_types.Tool(
            name=EXECUTE_READ,
            title="Combine reads",
            description=(
                "Use this when a lookup needs several read-only tool calls, loops or filtering of large "
                "results: write JavaScript that makes the calls and returns only what is needed. Only "
                "read-only tools can be called." + script_doc
            ),
            input_schema={"type": "object", "properties": {"code": code_arg}, "required": ["code"]},
            annotations=mcp_types.ToolAnnotations(read_only_hint=True, destructive_hint=False),
        ),
        mcp_types.Tool(
            name=EXECUTE,
            title="Combine tool calls",
            description=(
                "Use this when a task needs several tool calls, some of which may change data: write "
                "JavaScript that makes the calls. Approving it approves every call in the script. A failed "
                "script may have made some of its calls: check before running writes again." + script_doc
            ),
            input_schema={"type": "object", "properties": {"code": code_arg}, "required": ["code"]},
            annotations=mcp_types.ToolAnnotations(read_only_hint=False, destructive_hint=True),
        ),
    ]


def _read_only(tool: ListedTool) -> bool:
    annotations = tool.annotations()
    return bool(annotations is not None and annotations.read_only_hint)


def _result(data: dict[str, Any], *, is_error: bool = False) -> mcp_types.CallToolResult:
    return mcp_types.CallToolResult(
        content=[mcp_types.TextContent(type="text", text=json.dumps(data, ensure_ascii=False, default=str))],
        structured_content=data,
        is_error=is_error,
    )


class CodeModeService:
    """The code-mode tools for one caller, over :class:`FrontDoorService`."""

    def __init__(self, service: FrontDoorService, session_factory: SessionFactory) -> None:
        self._service = service
        self._sessions = session_factory
        self._scripts = asyncio.Semaphore(LIMITS.max_scripts)

    # ---------------------------------------------------------------------- listing

    async def tools(self, db: AsyncSession, caller: FrontDoorCaller) -> list[mcp_types.Tool]:
        listed = await self._service.list_tools(db, caller)
        counts = Counter(t.ref.server for t in listed)
        return code_mode_tools(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])), len(listed))

    # ----------------------------------------------------------------------- search

    async def search(
        self, db: AsyncSession, caller: FrontDoorCaller, query: str, limit: int | None
    ) -> mcp_types.CallToolResult:
        from ..routers.mcp_router import rank_mcp_tools

        listed = await self._service.list_tools(db, caller)
        query = (query or "").strip()
        if not query:
            counts = Counter(t.ref.server for t in listed)
            services = [{"service": s, "tools": n} for s, n in sorted(counts.items())]
            return _result({"services": services, "total": len(listed)})
        top_k = max(1, min(int(limit or DEFAULT_SEARCH_RESULTS), MAX_SEARCH_RESULTS))
        by_name = {t.name: t for t in listed}
        candidates = [
            SimpleNamespace(
                name=t.name,
                description=t.raw.get("description") or "",
                input_schema=t.raw.get("inputSchema"),
                output_schema=t.raw.get("outputSchema"),
                server=t.ref.server,
            )
            for t in listed
        ]
        hits = [by_name[c.name] for c in rank_mcp_tools(candidates, query, top_k)]  # type: ignore[arg-type]
        return _result({"tools": [self._describe(t) for t in hits], "total": len(listed)})

    @staticmethod
    def _describe(tool: ListedTool) -> dict[str, Any]:
        annotations = tool.annotations()
        description = str(tool.raw.get("description") or "")
        entry: dict[str, Any] = {
            "name": tool.name,
            "service": tool.ref.server,
            "description": description[:_MAX_DESCRIPTION],
            "readOnly": bool(annotations and annotations.read_only_hint),
            "inputSchema": tool.raw.get("inputSchema") or {"type": "object"},
        }
        if annotations is not None and annotations.destructive_hint is not None:
            entry["destructive"] = annotations.destructive_hint
        if tool.raw.get("outputSchema"):
            entry["outputSchema"] = tool.raw["outputSchema"]
        return entry

    # ------------------------------------------------------------------------- call

    async def call(
        self, db: AsyncSession, caller: FrontDoorCaller, name: str, arguments: dict[str, Any], *, read_only: bool
    ) -> mcp_types.CallToolResult:
        """One tool call as :meth:`FrontDoorService.call_tool` runs it; ``read_only`` refuses a
        tool its server does not mark read-only."""
        if not isinstance(arguments, dict):
            return tool_error("arguments must be an object.")
        listed = await self._service.list_tools(db, caller)
        tool = next((t for t in listed if t.name == name), None)
        if tool is None:
            return tool_error(f"Unknown tool '{name}'. Find tools with search and use the name it returns.")
        if read_only and not _read_only(tool):
            return tool_error(f"'{name}' may change data; run it with {CALL} (or {EXECUTE}).")
        try:
            return await self._service.call_tool(db, caller, name, arguments)
        except FrontDoorUnknownTool:
            return tool_error(f"Unknown tool '{name}'. Find tools with search and use the name it returns.")

    # ---------------------------------------------------------------------- execute

    async def execute(
        self, db: AsyncSession, caller: FrontDoorCaller, code: str, *, read_only: bool
    ) -> mcp_types.CallToolResult:
        """Run one script; ``{output, error, calls_started}``. Recorded with its length and the
        calls it started, never its code."""
        started = time.perf_counter()
        progress = {"calls": 0}
        outcome: dict[str, Any] = {"output": [], "error": None, "calls_started": 0}
        if not isinstance(code, str) or not code.strip():
            return _result({**outcome, "error": "code is empty."}, is_error=True)
        if len(code.encode()) > LIMITS.code_bytes:
            return _result({**outcome, "error": f"code is longer than {LIMITS.code_bytes // 1024} KiB."}, is_error=True)
        if self._scripts.locked():
            return _result(
                {**outcome, "error": "Nannos is running too many scripts right now; try again shortly."}, is_error=True
            )

        async with self._scripts:
            try:
                outcome = await asyncio.wait_for(
                    self._run(caller, code, progress, read_only=read_only), timeout=LIMITS.timeout_seconds
                )
            except TimeoutError:
                calls = progress["calls"]
                outcome = {
                    "output": [],
                    "error": f"The script did not finish within {int(LIMITS.timeout_seconds)} s."
                    + (f" {calls} tool call(s) had started; check before running writes again." if calls else ""),
                    "calls_started": calls,
                }
        await self._service.record(
            db,
            caller,
            {
                "oauth_client": caller.oauth_client_id,
                "tool": EXECUTE_READ if read_only else EXECUTE,
                "server": "code",
                "outcome": "script_error" if outcome["error"] else "ok",
                "code_chars": len(code),
                "calls_started": outcome["calls_started"],
                "elapsed_ms": int((time.perf_counter() - started) * 1000),
            },
            forwarded=False,
        )
        return _result(outcome, is_error=bool(outcome["error"]))

    async def _run(
        self, caller: FrontDoorCaller, code: str, progress: dict[str, int], *, read_only: bool
    ) -> dict[str, Any]:
        import quickjs_rs as qjs

        in_flight = asyncio.Semaphore(LIMITS.max_concurrent_calls)

        async def host_call(name: str, args_json: str) -> str:
            if progress["calls"] >= LIMITS.max_calls:
                raise RuntimeError(f"more than {LIMITS.max_calls} tool calls in one script")
            progress["calls"] += 1
            try:
                arguments = json.loads(args_json)
            except ValueError:
                arguments = None
            async with in_flight:
                # Each call has its own session: a script runs calls in parallel, and one
                # session must never be used concurrently.
                async with self._sessions() as session:
                    result = await self.call(session, caller, name, arguments, read_only=read_only)
            payload = json.dumps(result.model_dump(mode="json", by_alias=True, exclude_none=True), default=str)
            if len(payload.encode()) > LIMITS.result_bytes:
                payload = json.dumps(
                    {
                        "isError": True,
                        "content": [
                            {
                                "type": "text",
                                "text": f"The result of '{name}' is larger than "
                                f"{LIMITS.result_bytes // (1024 * 1024)} MiB; call it directly or narrow it.",
                            }
                        ],
                    }
                )
            return payload

        runtime = qjs.Runtime(memory_limit=LIMITS.memory_bytes)
        context = runtime.new_context(timeout=LIMITS.timeout_seconds)
        error: str | None = None
        output: list[Any] = []
        logs: list[str] = []
        try:
            context.register("__nannos_call", host_call, is_async=True)
            context.eval(_PRELUDE)
            wrapped = (
                "const __ret = await (async () => {\n" + code + "\n})();\n"
                "if (__ret !== undefined) __out.push(__ret);\n"
                "JSON.stringify({output: __out, logs: __logs});"
            )
            raw = await context.eval_async(wrapped, timeout=LIMITS.timeout_seconds)
            data = json.loads(raw) if isinstance(raw, str) else {"output": [], "logs": []}
            output, logs = data.get("output") or [], data.get("logs") or []
        except qjs.MemoryLimitError:
            error = f"The script used more than {LIMITS.memory_bytes // (1024 * 1024)} MiB."
        except qjs.TimeoutError:
            error = f"The script ran longer than {int(LIMITS.timeout_seconds)} s."
        except qjs.JSError as e:
            error = str(e)[:2000] or "The script failed."
        except qjs.QuickJSError as e:
            error = f"The script failed ({type(e).__name__}): {str(e)[:500]}"
        except Exception as e:  # noqa: BLE001 - a host-side refusal (e.g. the call limit) fails the script
            error = str(e)[:500] or f"The script failed ({type(e).__name__})."
        finally:
            context.close()
            runtime.close()
        calls = progress["calls"]
        outcome: dict[str, Any] = {"output": output, "error": error, "calls_started": calls}
        if logs:
            outcome["logs"] = logs
        if len(json.dumps(outcome, default=str).encode()) > LIMITS.output_bytes:
            outcome = {
                "output": [],
                "error": f"The script's output is larger than {LIMITS.output_bytes // 1024} KiB: return less.",
                "calls_started": calls,
            }
        if error and calls:
            outcome["error"] = f"{error} {calls} tool call(s) had started; check before running writes again."
        return outcome
