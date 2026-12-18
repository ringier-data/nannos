"""Code mode of the MCP front door (ADR-0018 Amendment 9): ``<resource>/code``.

A user's full listing (every tool of every server they may use) is far too large for an
outside client to load: ChatGPT refuses an app of 1190 tools. Code mode serves two tools
instead (Cloudflare's code-mode shape), and the user's tools behind them:

* ``search`` finds tools for a task, ranked as the console's tool search ranks them (plural
  words also match their singular), with their input schemas and whether they only read. An
  empty query lists the services.
* ``execute`` runs JavaScript that calls them (``await tools.call(name, args)``) and returns
  only what it needs, so intermediate results never reach the model; a single call is a
  one-line script. The script runs in QuickJS compiled to WebAssembly (``quickjs_rs``, the
  engine the agents' PTC uses): no network, files, packages or state between runs.

There is no read/write split: ChatGPT did not ask before a call marked destructive in a
developer-mode app (2026-12-07), so splitting tools by their hints bought no confirmation.
What a client may do is what the user granted it at sign-in (Amendment 8).

Every tool call goes through :meth:`FrontDoorService.call_tool`: as the user, one row of the
tool-call log per call, a missing connection as an error with the connect link. A script is
recorded too, by its length and how many calls it started, never its code: the code can
carry personal data (names, addresses in literals) and is kept by the client in its own chat
history. A ``script_id`` on the script's row and on each of its calls' rows ties them
together. Limits follow
LiteLLM's MCP code mode (BerriAI/litellm#49201). A failed script may have made some of its
calls; nothing is retried.

Results carry their data once, in ``structuredContent``, with a one-line text summary: the
client hands both to its model, so the JSON twice would cost its tokens twice.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import mcp.types as mcp_types

from .config import CHANNEL_FRONT_DOOR
from .ranking import Candidate, rank_tools
from .service import Caller, FrontDoorService, FrontDoorUnknownTool, ListedTool, tool_error
from .tool_calls import ToolCallRecord

#: Which of a caller's tools an endpoint works on (a tool set's ``selects``); ``None``: all.
Allowed = Callable[[ListedTool], bool]

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class CodeLimits:
    """One script's limits (LiteLLM's code mode, BerriAI/litellm#49201)."""

    #: Wall-clock seconds for the whole script, tool calls included. LiteLLM's 25 s fits its
    #: 30-second transport; ours keeps the connection alive with progress notifications
    #: (``tool_gateway.keepalive``), and one slow upstream (DeepWiki) takes about 25 s itself.
    timeout_seconds: float = 60.0
    #: Seconds the script may spend running JavaScript, time awaiting tool calls excluded.
    #: The guest runs on the event loop's thread, so a busy loop stalls every other request
    #: of this replica for this long; the wall-clock limit cannot preempt it.
    cpu_seconds: float = 2.0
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
DEFAULT_SEARCH_RESULTS = 5
#: Characters of a tool description ``search`` returns.
_MAX_DESCRIPTION = 400
#: Characters of ``console.log`` output a script keeps.
_MAX_LOGS = 16 * 1024

SEARCH, EXECUTE = "search", "execute"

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
  if (__logChars < __MAX_LOGS__) { __logs.push(line); __logChars += line.length; }
}
const console = Object.freeze({ log: __log, info: __log, warn: __log, error: __log });
"""
).replace("__MAX_LOGS__", str(_MAX_LOGS))


INSTRUCTIONS = (
    "Nannos gives you the user's own tools from many services (for example GitHub, Salesforce, "
    "scheduled jobs). Find tools with search, then run them with execute: JavaScript where "
    "`await tools.call(name, args)` calls one tool. Use the names search returns."
)


def code_mode_tools(services: list[str], unavailable: tuple[str, ...] = ()) -> list[mcp_types.Tool]:
    """The two tools. ``search`` names the user's services (alphabetical, no counts: the
    definitions stay the same while the services do, so a client's prompt cache keeps them),
    and the gateways that did not answer this listing (their services are missing from it)."""
    shown = ", ".join(services[:60]) + (f", and {len(services) - 60} more" if len(services) > 60 else "")
    catalogue = f" Services: {shown}." if services else ""
    if unavailable:
        catalogue += f" {', '.join(unavailable)} is not answering now: its services are missing; search again later."
    return [
        mcp_types.Tool(
            name=SEARCH,
            title="Find tools",
            description=(
                "Find the user's tools for a task: describe it in a few words (for example 'github pull "
                "requests'). Returns the best matches with their input schema and whether they only read. "
                "An empty query lists the services with their tool counts." + catalogue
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
            name=EXECUTE,
            title="Run tools",
            description=(
                "Run the user's tools with JavaScript (top-level await). `await tools.call(name, args)` "
                "calls one tool found with search and returns its MCP result {content, structuredContent, "
                "isError}; check isError. Return what the user needs with `return value` (or text(value)); "
                "console.log is kept. One call is one line: `return await tools.call(name, args)`. Combine "
                "calls (Promise.all, loops, filtering) to return only what is needed. No network, files, "
                f"packages or state between runs; at most {LIMITS.max_calls} calls, "
                f"{int(LIMITS.timeout_seconds)} s in all and {LIMITS.cpu_seconds:g} s of computing. A failed script may have made some calls: check before "
                "running writes again."
            ),
            input_schema={
                "type": "object",
                "properties": {"code": {"type": "string", "description": "The JavaScript to run."}},
                "required": ["code"],
            },
            annotations=mcp_types.ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=True),
        ),
    ]


def _result(data: dict[str, Any], summary: str, *, is_error: bool = False) -> mcp_types.CallToolResult:
    """The data once, in ``structuredContent``, and a one-line summary as text."""
    return mcp_types.CallToolResult(
        content=[mcp_types.TextContent(type="text", text=summary)],
        structured_content=data,
        is_error=is_error,
    )


def _singulars(query: str) -> str:
    """``query`` plus the singular of each plural word, so 'repositories' also finds
    'list_repository' (the ranking matches substrings)."""
    extra: list[str] = []
    for word in query.lower().split():
        if len(word) > 4 and word.endswith("ies"):
            extra.append(word[:-3] + "y")
        elif len(word) > 4 and word.endswith(("ses", "xes", "ches", "shes")):
            extra.append(word[:-2])
        elif len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
            extra.append(word[:-1])
    return " ".join([query, *extra]) if extra else query


class CodeModeService:
    """The code-mode tools for one caller, over :class:`FrontDoorService`."""

    def __init__(self, service: FrontDoorService) -> None:
        self._service = service
        self._scripts = asyncio.Semaphore(LIMITS.max_scripts)

    # ---------------------------------------------------------------------- listing

    async def _view(self, caller: Caller, allowed: Allowed | None) -> tuple[list[ListedTool], tuple[str, ...]]:
        """The caller's tools this endpoint works on (all of them, or a tool set's: ``allowed``),
        and the gateways that did not answer the listing."""
        listed = await self._service.list_tools(caller)
        failed = tuple(getattr(listed, "failed", ()))
        return [t for t in listed if allowed is None or allowed(t)], failed

    async def tools(self, caller: Caller, *, allowed: Allowed | None = None) -> list[mcp_types.Tool]:
        listed, failed = await self._view(caller, allowed)
        return code_mode_tools(sorted({t.ref.server for t in listed}), failed)

    # ----------------------------------------------------------------------- search

    async def search(
        self, caller: Caller, query: str, limit: int | None, *, allowed: Allowed | None = None
    ) -> mcp_types.CallToolResult:
        listed, failed = await self._view(caller, allowed)
        # A listing that missed a gateway says so: its tools are not "missing", just not listed now.
        unavailable = list(failed)
        missing = (
            f" {', '.join(unavailable)} did not answer: its tools are missing from this result; try again shortly."
            if unavailable
            else ""
        )
        extra: dict[str, Any] = {"unavailable": unavailable} if unavailable else {}
        query = (query or "").strip()
        if not query:
            counts = Counter(t.ref.server for t in listed)
            services = [{"service": s, "tools": n} for s, n in sorted(counts.items())]
            logger.info("Front door search by user %s: services (%d)", caller.user_id, len(services))
            return _result(
                {"services": services, "total": len(listed), **extra},
                f"{len(services)} services, {len(listed)} tools.{missing}",
            )
        top_k = max(1, min(int(limit or DEFAULT_SEARCH_RESULTS), MAX_SEARCH_RESULTS))
        by_name = {t.name: t for t in listed}
        candidates = [
            Candidate(
                name=t.name,
                description=t.raw.get("description") or "",
                input_schema=t.raw.get("inputSchema"),
                output_schema=t.raw.get("outputSchema"),
                server=t.ref.server,
            )
            for t in listed
        ]
        # The query as written first (its phrase match ranks highest), then with singulars.
        names: list[str] = []
        for variant in dict.fromkeys([query, _singulars(query)]):
            for hit in rank_tools(candidates, variant, top_k):
                if hit.name not in names:
                    names.append(hit.name)
        hits = [by_name[n] for n in names[:top_k]]
        logger.info(
            "Front door search by user %s: %d word(s), %d hit(s)", caller.user_id, len(query.split()), len(hits)
        )
        return _result(
            {"tools": [self._describe(t) for t in hits], "total": len(listed), **extra},
            (f"{len(hits)} matching tool(s) of {len(listed)}." if hits else "No matching tools; try other words.")
            + missing,
        )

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
        self, caller: Caller, name: str, arguments: Any, *, script_id: str, allowed: Allowed | None = None
    ) -> mcp_types.CallToolResult:
        """One tool call of script ``script_id``, as :meth:`FrontDoorService.call_tool` runs it
        (within ``allowed``: a script on a tool set's endpoint calls that set's tools only)."""
        if not isinstance(arguments, dict):
            return tool_error("arguments must be an object.")
        try:
            return await self._service.call_tool(caller, name, arguments, script_id=script_id, allowed=allowed)
        except FrontDoorUnknownTool:
            return tool_error(f"Unknown tool '{name}'. Find tools with search and use the name it returns.")

    # ---------------------------------------------------------------------- execute

    async def execute(self, caller: Caller, code: Any, *, allowed: Allowed | None = None) -> mcp_types.CallToolResult:
        """Run one script; ``{output, error, calls_started}``. Recorded with its length and the
        calls it started, never its code."""
        started = time.perf_counter()
        # Links the script's record to each call it made (they are recorded on their own).
        script_id = uuid.uuid4().hex
        progress = {"calls": 0}
        outcome: dict[str, Any] = {"output": [], "error": None, "calls_started": 0}
        refusal = None
        if not isinstance(code, str) or not code.strip():
            refusal = "code is empty."
        elif len(code.encode()) > LIMITS.code_bytes:
            refusal = f"code is longer than {LIMITS.code_bytes // 1024} KiB."
        elif self._scripts.locked():
            refusal = "Nannos is running too many scripts right now; try again shortly."
        if refusal is not None:
            return _result({**outcome, "error": refusal}, refusal, is_error=True)

        async with self._scripts:
            try:
                outcome = await asyncio.wait_for(
                    self._run(caller, code, progress, script_id, allowed), timeout=LIMITS.timeout_seconds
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
            ToolCallRecord(
                channel=CHANNEL_FRONT_DOOR,
                outcome="script_error" if outcome["error"] else "ok",
                user_id=caller.user_id,
                client=caller.oauth_client_id,
                conversation=caller.conversation,
                client_request=caller.client_request,
                script_id=script_id,
                server="code",
                tool=EXECUTE,
                code_chars=len(code),
                calls_started=outcome["calls_started"],
                elapsed_ms=int((time.perf_counter() - started) * 1000),
            )
        )
        calls = outcome["calls_started"]
        summary = (
            f"The script failed after starting {calls} tool call(s): {outcome['error']}"
            if outcome["error"]
            else f"The script finished; {calls} tool call(s)."
        )
        return _result(outcome, summary, is_error=bool(outcome["error"]))

    async def _run(
        self, caller: Caller, code: str, progress: dict[str, int], script_id: str, allowed: Allowed | None = None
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
                result = await self.call(caller, name, arguments, script_id=script_id, allowed=allowed)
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
        context = runtime.new_context(timeout=LIMITS.cpu_seconds)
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
            raw = await context.eval_async(wrapped, timeout=LIMITS.cpu_seconds)
            data = json.loads(raw) if isinstance(raw, str) else {"output": [], "logs": []}
            output, logs = data.get("output") or [], data.get("logs") or []
        except qjs.MemoryLimitError:
            error = f"The script used more than {LIMITS.memory_bytes // (1024 * 1024)} MiB."
        except qjs.TimeoutError:
            error = (
                f"The script computed for longer than {LIMITS.cpu_seconds:g} s (waiting for tool calls "
                "excluded); move heavy work into fewer, narrower calls."
            )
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
