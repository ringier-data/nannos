"""Ranking tools for a task description: the weights of the console's tool search
(``console_grep_mcp_tools``), so code mode's ``search`` finds what the console would."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

_STOP_WORDS = frozenset({"the", "a", "an", "of", "in", "on", "for", "with", "and", "or", "to", "from"})


@dataclass(frozen=True, slots=True)
class Candidate:
    name: str
    description: str = ""
    input_schema: Any = None
    output_schema: Any = None
    server: str | None = None


def rank_tools(tools: list[Candidate], query: str, top_k: int) -> list[Candidate]:
    """The ``top_k`` tools most relevant to ``query``, best first; tools matching nothing are
    left out. Phrase in the name 100, in the description 50; per word: name 15 (whole word) or
    10, description 5, input or output schema 2 each, server 3."""
    query_lower = query.lower().strip()
    words = [w for w in query_lower.split() if w not in _STOP_WORDS] or query_lower.split()
    scored: list[tuple[int, Candidate]] = []
    for tool in tools:
        name = tool.name.lower()
        description = tool.description.lower() if tool.description else ""
        inputs = json.dumps(tool.input_schema).lower() if tool.input_schema else ""
        outputs = json.dumps(tool.output_schema).lower() if tool.output_schema else ""
        server = tool.server.lower() if tool.server else ""
        score = 0
        if query_lower in name:
            score += 100
        if query_lower in description:
            score += 50
        for word in words:
            if word in name:
                whole = f" {word} " in f" {name} " or name.startswith(word) or name.endswith(word)
                score += 15 if whole else 10
            if word in description:
                score += 5
            if word in inputs:
                score += 2
            if word in outputs:
                score += 2
            if word in server:
                score += 3
        if score > 0:
            scored.append((score, tool))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    return [tool for _, tool in scored[:top_k]]
