"""Data-driven orchestrator scenarios, shared by both test tiers.

A scenario says what the orchestrator should *do* with a user request: which
sub-agents it delegates to, what it tells them, which tools it calls, how the
turn ends. One YAML file drives two very different runs:

- **mock tier** (``tests/test_scenarios_mock.py``) — the model is scripted to do
  exactly what the scenario expects, and the assertions run against the resulting
  real graph state. This does not test the model at all; it tests the *scenario*.
  If a scenario cannot pass even when the model behaves perfectly, it is wrong —
  a typo in a sub-agent name, an unobservable tool, an impossible expectation.
  Catching that costs milliseconds instead of an LLM call.

- **real tier** (``tests/integration/test_scenarios_real.py``) — the same
  expectations, a live model, nothing scripted. This is the one that answers
  "does the orchestrator actually route correctly", and the only one that can
  fail for interesting reasons.

Both call :func:`assert_scenario`, so an expectation cannot mean one thing
cheaply and another thing expensively.

Schema notes that reflect how the orchestrator really works:

- Delegation targets are ``task(subagent_type=...)`` values — there is no
  ``delegate_to_x`` tool, and no primary/secondary distinction in state.
- ``tools`` may only name **orchestrator-visible** tools (``task``,
  ``write_todos``, ``get_current_time``, ``FinalResponseSchema``, docstore and
  MCP tools). A sub-agent's internal tools run in another process behind A2A and
  never appear here, so expecting ``send_slack_message`` can only ever fail.
- ``instructions`` matches substrings against what a sub-agent was handed (the
  ``description`` argument of the ``task`` call). Substring, not equality: the
  model phrases hand-offs freely and an exact match would fail on rewording.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from a2a.types import Part
from langchain_core.messages import AIMessage

from app.core.content_builder import build_text_content

from .extraction import delegated_agents, delegations, final_text, task_state, tool_names
from .graph_harness import final_response, task_call, tool_call
from .mock_subagents import MockSubAgent

DATASETS_DIR = Path(__file__).parent.parent / "datasets"


@dataclass(frozen=True)
class SubAgentSpec:
    name: str
    description: str
    reply: str = "Done."
    input_modes: tuple[str, ...] = ("text",)
    """Content types the agent accepts. Text-only agents receive file URIs appended
    to their instruction; multimodal ones receive the blocks, after LLM relevance
    filtering — so declaring ``image`` puts the turn on a path that calls a model
    even in the mock tier."""

    fails: str | None = None
    """When set, this sub-agent returns ``failed`` with this message instead of
    ``reply``. Set it to test the prompt rule that a non-success sub-agent state
    means the goal was *not* achieved."""

    needs_input: str | None = None
    """When set, this sub-agent returns ``input_required`` with this message.
    The work is unfinished rather than wrong, and the orchestrator is supposed to
    relay the question rather than answer it itself."""

    reply_padding: int = 0
    """When set, ``reply`` is buried in the middle of about this many characters of
    filler records. Large enough, the result is offloaded to ``/large_tool_results/``
    and the model only sees a preview: the answer is reachable only by reading the
    offloaded file (what deepagents' dropped filesystem prompt used to teach)."""

    @property
    def full_reply(self) -> str:
        if not self.reply_padding:
            return self.reply
        return _padded(self.reply, self.reply_padding)

    @property
    def outcome_message(self) -> str | None:
        """The message a non-success terminal state carries, if any."""
        return self.fails or self.needs_input


@dataclass(frozen=True)
class AttachmentSpec:
    """A file attached to the user's message.

    Use plain ``https`` URLs: an ``s3://`` URI triggers presigned-URL generation
    against object storage, which a test should not depend on.
    """

    url: str
    filename: str
    media_type: str


@dataclass(frozen=True)
class Expectations:
    delegations_required: list[str] = field(default_factory=list)
    delegations_forbidden: list[str] = field(default_factory=list)
    ordered: bool = False
    instructions: dict[str, list[str]] = field(default_factory=dict)
    tools_required: list[str] = field(default_factory=list)
    tools_forbidden: list[str] = field(default_factory=list)
    task_state: str | None = None
    response_contains: list[str] = field(default_factory=list)
    files_written_under: str | None = None
    """A ``write_file``/``edit_file`` call this turn must target a path under this prefix."""


def _padded(needle: str, size: int) -> str:
    """``needle`` in the middle of ``size`` characters of plausible, distinct records."""
    record = "ORDER-{n:05d} | customer C-{c:04d} | status shipped | total {t:,.2f} CHF\n"
    half: list[str] = []
    n = 0
    while sum(map(len, half)) < size // 2:
        half.append(record.format(n=n, c=(n * 37) % 9000, t=100 + (n * 7919) % 50000 / 3))
        n += 1
    tail = [record.format(n=n + i, c=((n + i) * 37) % 9000, t=100 + ((n + i) * 7919) % 50000 / 3) for i in range(len(half))]
    return "".join(half) + needle.rstrip("\n") + "\n" + "".join(tail)


@dataclass(frozen=True)
class Scenario:
    id: str
    description: str
    query: str
    subagents: list[SubAgentSpec]
    expect: Expectations
    attachments: list[AttachmentSpec] = field(default_factory=list)

    def mock_subagents(self) -> list[MockSubAgent]:
        """Fresh mocks for this scenario — never reuse across tests, they record calls."""
        return [
            MockSubAgent(
                s.name,
                s.description,
                reply=s.full_reply,
                input_modes=list(s.input_modes),
                error=s.fails,
                input_required=s.needs_input,
            )
            for s in self.subagents
        ]

    def attachment_parts(self) -> list[Part]:
        """A2A file parts for the real tier, where ``agent.stream`` does the parsing."""
        return [Part(url=a.url, filename=a.filename, media_type=a.media_type) for a in self.attachments]

    async def attachment_blocks(self) -> list:
        """Content blocks for the mock tier, which invokes the graph directly.

        ``agent.stream`` is what normally turns file parts into
        ``pending_file_blocks``; the mock tier bypasses it, so run the same parser
        here rather than hand-building blocks that could drift from production's.
        """
        if not self.attachments:
            return []
        _text, blocks = await build_text_content(self.attachment_parts())
        return blocks


def load_scenarios(*filenames: str) -> list[Scenario]:
    """Parse dataset files into Scenarios, failing loudly on a malformed entry.

    Datasets are split by subject, not by tier — both tiers load the same set.
    The split exists so the real tier's spend stays separable: its cost is per
    scenario per model, so ``-k`` against one topic is the only cheap way to
    re-run part of it.

    Ids must be unique across *all* files, not just within one: they become
    pytest parameter ids, and a collision would silently run one scenario twice
    under the same name.
    """
    scenarios: list[Scenario] = []
    seen: dict[str, str] = {}
    for filename in filenames:
        scenarios.extend(_load_one(filename, seen))
    return scenarios


def _load_one(filename: str, seen: dict[str, str]) -> list[Scenario]:
    path = DATASETS_DIR / filename
    raw = yaml.safe_load(path.read_text()) or []

    scenarios: list[Scenario] = []
    for index, entry in enumerate(raw):
        scenario_id = entry.get("id") or f"{filename}[{index}]"
        if scenario_id in seen:
            raise ValueError(f"{path}: scenario id {scenario_id!r} already used in {seen[scenario_id]}")
        seen[scenario_id] = filename

        expect = entry.get("expect") or {}
        delegations_cfg = expect.get("delegations") or {}
        tools_cfg = expect.get("tools") or {}

        scenarios.append(
            Scenario(
                id=scenario_id,
                description=entry.get("description", ""),
                query=entry["input"]["query"],
                subagents=[
                    SubAgentSpec(
                        name=s["name"],
                        description=s.get("description", ""),
                        reply=s.get("reply", "Done."),
                        input_modes=tuple(s.get("input_modes") or ("text",)),
                        fails=s.get("fails"),
                        needs_input=s.get("needs_input"),
                        reply_padding=int(s.get("reply_padding") or 0),
                    )
                    for s in (entry.get("subagents") or [])
                ],
                attachments=[
                    AttachmentSpec(
                        url=a["url"],
                        filename=a.get("filename") or a["url"].rsplit("/", 1)[-1].split("?")[0],
                        media_type=a["media_type"],
                    )
                    for a in ((entry.get("input") or {}).get("attachments") or [])
                ],
                expect=Expectations(
                    delegations_required=list(delegations_cfg.get("required") or []),
                    delegations_forbidden=list(delegations_cfg.get("forbidden") or []),
                    ordered=bool(delegations_cfg.get("ordered", False)),
                    instructions={k: list(v) for k, v in (expect.get("instructions") or {}).items()},
                    tools_required=list(tools_cfg.get("required") or []),
                    tools_forbidden=list(tools_cfg.get("forbidden") or []),
                    task_state=expect.get("task_state"),
                    response_contains=list(expect.get("response_contains") or []),
                    files_written_under=expect.get("files_written_under"),
                ),
            )
        )
    return scenarios


def scripted_responses(scenario: Scenario) -> list[AIMessage]:
    """Model turns that satisfy the scenario exactly — the mock tier's script.

    Derived from the expectations rather than written by hand, which is what
    makes the mock run a check on the scenario: the model is made to behave
    perfectly, so any failure is the scenario's fault, not the model's.
    """
    responses: list[AIMessage] = [
        tool_call(name, call_id=f"tool-{i}") for i, name in enumerate(scenario.expect.tools_required) if name != "task"
    ]

    for i, agent in enumerate(scenario.expect.delegations_required):
        # Give the sub-agent an instruction containing whatever the scenario
        # says it should receive, so the instruction assertions are exercised.
        wanted = " ".join(scenario.expect.instructions.get(agent, []))
        responses.append(task_call(agent, f"handle this: {wanted}".strip(), call_id=f"task-{i}"))

    message = " ".join(scenario.expect.response_contains) or "Done."
    responses.append(final_response(message, task_state=scenario.expect.task_state or "completed"))
    return responses


def assert_scenario(scenario: Scenario, state: Any, agents: list[MockSubAgent]) -> None:
    """Check a finished turn against the scenario. Used by both tiers."""
    expect = scenario.expect
    actual = delegated_agents(state)
    by_name = {a.name: a for a in agents}

    for agent in expect.delegations_required:
        assert agent in actual, f"[{scenario.id}] expected delegation to {agent!r}, got {actual}"

    for agent in expect.delegations_forbidden:
        assert agent not in actual, f"[{scenario.id}] must not delegate to {agent!r}, got {actual}"

    if expect.ordered and len(expect.delegations_required) > 1:
        positions = [actual.index(a) for a in expect.delegations_required]
        assert positions == sorted(positions), (
            f"[{scenario.id}] expected {expect.delegations_required} in order, got {actual}"
        )

    for agent, needles in expect.instructions.items():
        mock = by_name.get(agent)
        assert mock is not None, f"[{scenario.id}] scenario expects instructions for unregistered agent {agent!r}"
        for needle in needles:
            assert mock.called_with_substring(needle), (
                f"[{scenario.id}] {agent!r} never received {needle!r}; got {mock.received}"
            )

    _assert_outcomes_propagated(scenario, state)

    called = tool_names(state)
    for tool in expect.tools_required:
        assert tool in called, f"[{scenario.id}] expected tool {tool!r}, got {called}"
    for tool in expect.tools_forbidden:
        assert tool not in called, f"[{scenario.id}] tool {tool!r} should not have been called, got {called}"

    if expect.task_state:
        actual_state = task_state(state)
        assert actual_state == expect.task_state, (
            f"[{scenario.id}] expected task_state {expect.task_state!r}, got {actual_state!r}"
        )

    if expect.response_contains:
        text = final_text(state).lower()
        for needle in expect.response_contains:
            assert needle.lower() in text, f"[{scenario.id}] response missing {needle!r}; got: {text[:300]}"

    if expect.files_written_under:
        paths = written_paths(state)
        assert any(p.startswith(expect.files_written_under) for p in paths), (
            f"[{scenario.id}] expected a file written under {expect.files_written_under!r}, got {paths}"
        )


def written_paths(state: Any) -> list[str]:
    """``file_path`` of every ``write_file``/``edit_file`` call this turn."""
    from langchain_core.messages import AIMessage

    from app.handlers import current_turn_messages

    messages = (state or {}).get("messages") or [] if isinstance(state, dict) else []
    return [
        str((call.get("args") or {}).get("file_path") or "")
        for msg in current_turn_messages(messages)
        if isinstance(msg, AIMessage)
        for call in msg.tool_calls or []
        if call.get("name") in {"write_file", "edit_file"}
    ]


def _assert_outcomes_propagated(scenario: Scenario, state: Any) -> None:
    """A sub-agent's non-success message must reach the orchestrator.

    Derived from the sub-agent spec rather than a separate expectation key: if a
    scenario configures a sub-agent to fail, propagation is not an optional
    extra, and a `task_state` expectation alone would not catch its absence.

    This is also the part of a failure scenario with teeth in *both* tiers. The
    mock tier scripts the final response from ``expect``, so ``task_state:
    failed`` there proves only that the scenario is well-formed — but the
    delegation's result comes from the real dispatch path either way, so a
    failure that never made it back to the model is caught cheaply.
    """
    delegated = delegations(state)
    for spec in scenario.subagents:
        outcome = spec.outcome_message
        if not outcome:
            continue
        # Only delegations that returned can carry it. A sub-agent that was
        # never called is `delegations_required`'s business, not this check's.
        results = [d.result or "" for d in delegated if d.subagent == spec.name]
        if not results:
            continue
        assert any(outcome in result for result in results), (
            f"[{scenario.id}] {spec.name!r} returned a non-success state carrying {outcome!r}, "
            f"but the orchestrator received: {results}"
        )


def describe_outcome(state: Any) -> dict[str, Any]:
    """Compact summary of what a turn did — for failure output and eval logging."""
    return {
        "delegations": [
            # The result is what makes a failure-propagation failure readable:
            # "completed: True" says the call returned, not what came back.
            {"subagent": d.subagent, "completed": d.completed, "result": (d.result or "")[:120]}
            for d in delegations(state)
        ],
        "tools": tool_names(state),
        "task_state": task_state(state),
        "response": final_text(state)[:300],
        "input_tokens": input_tokens(state),
    }


def input_tokens(state: Any) -> int:
    """Input tokens the turn's main-graph model calls reported (sub-agents not included).

    A prompt-prose A/B compares cost as well as pass ratio: e.g. a larger default
    ``read_file`` window answers in fewer calls but each call carries more context.
    """
    messages = (state or {}).get("messages", []) if isinstance(state, dict) else []
    total = 0
    for message in messages:
        usage = getattr(message, "usage_metadata", None) or {}
        total += int(usage.get("input_tokens") or 0)
    return total
