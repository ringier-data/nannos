"""A long ``eval`` must keep the stream watchdog fed, or the turn is replayed.

An MCP call sends a keepalive only once it has waited half the watchdog's inter-chunk
budget (``await_with_keepalive``), and each call starts that count afresh. A code-mode
script that makes several calls, each shorter than that, sends none at all however long
the script runs: five section copies of ~15 s in one ``eval`` were silent for over a
minute, the watchdog took the stream for hung, aborted the turn and auto-resumed from
the checkpoint taken before the tool, which ran the script, and its copies, a second
time.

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

from agent_common.core.graph_utils import _PTCToleranceCodeInterpreterMiddleware
from agent_common.core.stream_watchdog import KEEPALIVE_EVENT, await_with_keepalive, watch_stream
from agent_common.middleware.loop_detection_middleware import RepeatedToolCallMiddleware
from agent_common.middleware.ptc_guard import wrap_tool_for_ptc

from tests.test_ptc_parallel_eval import _ScriptedModel, _scorer

#: The watchdog's inter-chunk budget for the test: a keepalive is due every 1 s.
_BUDGET = 2.0
#: Each copy is shorter than the keepalive tick; the four together outlast the budget.
_COPY_S = 0.8
_COPIES = 4


class _CopyArgs(BaseModel):
    section: int  # each copy its own section: identical calls are answered from the guard's cache


def _agent(executed: list[str]):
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
    call = {
        "id": "call-copy",
        "name": "eval",
        "args": {"code": f"for (let i = 0; i < {_COPIES}; i++) {{ await tools.copySlides({{section: i}}); }}"},
    }
    model = _ScriptedModel()
    model.responses = deque([AIMessage(content="", id="ai-1", tool_calls=[call]), AIMessage(content="done", id="ai-2")])
    return create_agent(model=model, tools=[], middleware=[loop_detection, middleware], checkpointer=InMemorySaver())


async def test_a_long_eval_keeps_the_watchdog_fed(monkeypatch):
    monkeypatch.setenv("LLM_INTER_CHUNK_TIMEOUT", str(_BUDGET))  # keepalive every max(1, budget/2) s
    executed: list[str] = []
    agent = _agent(executed)
    stream = agent.astream(
        {"messages": [HumanMessage("go")]},
        {"configurable": {"thread_id": "ptc-keepalive"}},
        stream_mode=["custom", "updates"],
    )

    parts = [p async for p in watch_stream(stream, first_timeout=30, chunk_timeout=_BUDGET, label="test")]

    keepalives = [data for mode, data in parts if mode == "custom" and data and data[0] == KEEPALIVE_EVENT]
    assert {k[1]["source"] for k in keepalives} == {"eval"}  # no single copy waited long enough to send one
    assert executed == [f"section {i}" for i in range(_COPIES)]  # each once: no stall, no resume
