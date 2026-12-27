"""A long tool call must keep the stream watchdog fed, or the turn is replayed.

An MCP call sends a keepalive only once it has waited half the watchdog's inter-chunk
budget (``await_with_keepalive``), and each call starts that count afresh. A code-mode
script that makes several calls, each shorter than that, sends none at all however long
the script runs: five section copies of ~15 s in one ``eval`` were silent for over a
minute, the watchdog took the stream for hung, aborted the turn and auto-resumed from
the checkpoint taken before the tool, which ran the script, and its copies, a second
time. A native tool that runs silently that long (a sandbox command) is replayed the
same way. ``ToolStatusMiddleware`` now feeds the watchdog for every tool call.

The model is scripted; everything under it is the production stack (the real
middleware, the ``ptc_guard`` wrapper, a real QuickJS sandbox), streamed through the
real ``watch_stream``.
"""

from __future__ import annotations

import asyncio
from collections import deque

from langchain.agents.factory import create_agent
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import StructuredTool
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import BaseModel

from agent_common.core import graph_utils
from agent_common.core.graph_utils import _PTCToleranceCodeInterpreterMiddleware
from agent_common.core.stream_watchdog import KEEPALIVE_EVENT, await_with_keepalive, watch_stream
from agent_common.middleware.loop_detection_middleware import RepeatedToolCallMiddleware
from agent_common.middleware.ptc_guard import wrap_tool_for_ptc
from agent_common.middleware.tool_status import ToolStatusMiddleware

from tests.test_ptc_parallel_eval import _ScriptedModel, _scorer

#: The watchdog's inter-chunk budget for the test: a keepalive is due every 1 s.
_BUDGET = 2.0
#: Each copy is well under the keepalive tick; together they outlast the budget.
_COPY_S = 0.5
_COPIES = 6


class _CopyArgs(BaseModel):
    section: int  # each copy its own section: identical calls are answered from the guard's cache


class _NoArgs(BaseModel):
    pass


def _model(*steps: AIMessage) -> _ScriptedModel:
    model = _ScriptedModel()
    model.responses = deque([*steps, AIMessage(content="done", id="ai-final")])
    return model


def _eval_agent(executed: list[str]):
    async def _copy(section: int) -> str:
        # Waits the way an MCP call does: its own keepalive, due only after a whole tick.
        await await_with_keepalive(asyncio.sleep(_COPY_S), source="mcp:slides")
        executed.append(f"section {section}")
        return "copied"

    inner = StructuredTool.from_function(
        coroutine=_copy, name="copy_slides", description="slow write", args_schema=_CopyArgs
    )
    loop_detection = RepeatedToolCallMiddleware()
    middleware = _PTCToleranceCodeInterpreterMiddleware(
        static_ptc_tools=[
            wrap_tool_for_ptc(
                inner, risk_scorer=_scorer(0.1), default_risk_threshold=0.8, loop_detection=loop_detection
            )
        ],
        risk_scorer=_scorer(0.1),
        default_risk_threshold=0.8,
        loop_detection=loop_detection,
    )
    code = f"for (let i = 0; i < {_COPIES}; i++) {{ await tools.copySlides({{section: i}}); }}"
    call = {"id": "call-copy", "name": "eval", "args": {"code": code}}
    return create_agent(
        model=_model(AIMessage(content="", id="ai-1", tool_calls=[call])),
        tools=[],
        middleware=[ToolStatusMiddleware(), loop_detection, middleware],
        checkpointer=InMemorySaver(),
    )


async def _run(agent) -> list:
    stream = agent.astream(
        {"messages": [HumanMessage("go")]},
        {"configurable": {"thread_id": "keepalive"}},
        stream_mode=["custom", "updates"],
    )
    return [p async for p in watch_stream(stream, first_timeout=30, chunk_timeout=_BUDGET, label="test")]


def _keepalive_sources(parts: list) -> set[str]:
    return {data[1]["source"] for mode, data in parts if mode == "custom" and data and data[0] == KEEPALIVE_EVENT}


async def test_a_long_eval_keeps_the_watchdog_fed(monkeypatch):
    monkeypatch.setenv("LLM_INTER_CHUNK_TIMEOUT", str(_BUDGET))  # keepalive every max(1, budget/2) s
    executed: list[str] = []

    parts = await _run(_eval_agent(executed))

    assert _keepalive_sources(parts) == {"tool:eval"}  # no single copy waited long enough to send one
    assert executed == [f"section {i}" for i in range(_COPIES)]  # each once: no stall, no resume


async def test_a_long_native_tool_keeps_the_watchdog_fed(monkeypatch):
    monkeypatch.setenv("LLM_INTER_CHUNK_TIMEOUT", str(_BUDGET))
    runs: list[str] = []

    async def _command() -> str:  # a sandbox command: silent, no keepalive of its own
        await asyncio.sleep(2 * _BUDGET)
        runs.append("ran")
        return "done"

    tool = StructuredTool.from_function(coroutine=_command, name="execute", description="cmd", args_schema=_NoArgs)
    call = {"id": "call-exec", "name": "execute", "args": {}}
    agent = create_agent(
        model=_model(AIMessage(content="", id="ai-1", tool_calls=[call])),
        tools=[tool],
        middleware=[ToolStatusMiddleware()],
        checkpointer=InMemorySaver(),
    )

    parts = await _run(agent)

    assert "tool:execute" in _keepalive_sources(parts)
    assert runs == ["ran"]


async def test_an_eval_past_its_wall_clock_cap_is_stopped_with_a_tool_error(monkeypatch):
    monkeypatch.setattr(graph_utils, "PTC_EVAL_WALL_TIMEOUT_SECONDS", 1.0)
    executed: list[str] = []
    agent = _eval_agent(executed)

    result = await agent.ainvoke({"messages": [HumanMessage("go")]}, {"configurable": {"thread_id": "cap"}})

    [stopped] = [m for m in result["messages"] if getattr(m, "name", None) == "eval"]
    assert stopped.status == "error" and "was stopped" in stopped.content
    assert len(executed) < _COPIES
