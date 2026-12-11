"""Measure the web-grounding tools on news-style tasks, outside the agent loop.

Each task is replayed as the two tool calls a well-behaved agent makes: ONE
``console_web_query`` with every query the task needs, then ONE ``console_web_fetch`` of the
few results worth reading. The agent's choice of URLs is replaced by a fixed rule (dated
results first, then rank; at most ``--per-client`` per query, at most 8), so runs compare the
tools, not a model's judgement.

Reports per run: tool calls, provider requests, latency per call, result counts, how many
results carry a date before and after the fetch, page statuses, and the characters handed
to the agent (the token cost of the tool output).

    uv run python scripts/web_grounding_bench.py --gateway http://127.0.0.1:14000 \\
        --gateway-key <key> --tool web-search --runs 3 --out results.json

``--searxng URL`` calls a SearXNG instance directly instead of a gateway search tool.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import time
from dataclasses import asdict

import httpx

from console_backend.services.web_grounding.fetch import FetchSettings, WebFetcher
from console_backend.services.web_grounding.search import (
    LiteLLMSearchProvider,
    SearchOptions,
    SearxngSearchProvider,
    run_searches,
)

# News-style tasks of a sales "client signals" agent, as the queries and the fetch question an
# agent following a client-news skill would send. The companies are neutral public examples
# with Swiss German-language coverage; swap in your own.
TASKS = {
    "news-one": {
        "queries": ["Swisscom", "Swisscom News"],
        "question": "Neuigkeiten zu Swisscom der letzten 30 Tage: Management, Strategie, Zahlen, Kampagnen",
    },
    "news-five": {
        "queries": ["Swisscom", "Swiss Re", "Lindt & Sprüngli", "SBB", "Galenica"],
        "question": "Was ist bei diesem Unternehmen in den letzten 30 Tagen passiert (Management, Zahlen, Strategie, "
        "Übernahmen, Kampagnen)?",
    },
    "meeting-prep": {
        "queries": ["Lindt & Sprüngli", "Lindt Schweiz Marketing Kampagne"],
        "question": "Aktuelle Entwicklungen bei Lindt & Sprüngli: Geschäftszahlen, Märkte, Marketing, Kampagnen",
    },
}


def pick_urls(hits, per_query: int, limit: int = 8) -> list[str]:
    chosen: list[str] = []
    for query in {q for h in hits for q in h.queries}:
        mine = [h for h in hits if h.queries and h.queries[0] == query]
        mine.sort(key=lambda h: (h.date is None,))  # dated first, rank order otherwise
        chosen += [h.url for h in mine[:per_query]]
    return list(dict.fromkeys(chosen))[:limit]


async def run_task(name: str, task: dict, provider, args) -> dict:
    opts = SearchOptions(freshness="month", country="CH", language="de", news=True, max_results=6)
    t0 = time.monotonic()
    run = await run_searches(provider, task["queries"], opts)
    search_ms = int((time.monotonic() - t0) * 1000)
    query_out = json.dumps(
        [{"title": h.title, "url": h.url, "date": h.date, "snippet": h.snippet[:300]} for h in run.hits],
        ensure_ascii=False,
    )
    # Rough relevance: the result names the company it was searched for.
    relevant = sum(
        1 for h in run.hits if any(q.split()[0].lower() in f"{h.title} {h.snippet} {h.url}".lower() for q in h.queries)
    )
    urls = pick_urls(run.hits, args.per_client)
    fetcher = WebFetcher(FetchSettings(timeout_seconds=args.fetch_timeout))
    t1 = time.monotonic()
    pages = await fetcher.fetch(urls, task["question"], max_chars=args.max_chars)
    fetch_ms = int((time.monotonic() - t1) * 1000)
    await fetcher.aclose()
    fetch_out = json.dumps([asdict(p) for p in pages], ensure_ascii=False, default=str)
    statuses: dict[str, int] = {}
    for p in pages:
        statuses[p.status] = statuses.get(p.status, 0) + 1
    dated_after = {p.url for p in pages if p.date} | {h.url for h in run.hits if h.date}
    return {
        "task": name,
        "tool_calls": 2,
        "provider_requests": len(task["queries"]),
        "search_ms": search_ms,
        "fetch_ms": fetch_ms,
        "results": len(run.hits),
        "results_dated": sum(1 for h in run.hits if h.date),
        "results_relevant": relevant,
        "dropped_outside_window": run.dropped_stale,
        "search_errors": run.errors,
        "fetched": len(pages),
        "fetch_status": statuses,
        "fetched_dated": sum(1 for p in pages if p.date),
        "fetch_failures": [f"{p.status}: {p.note}" for p in pages if p.status != "ok"],
        "dated_sources_total": len(dated_after),
        "page_chars_in": sum(p.chars_total for p in pages),
        "chars_to_agent_query": len(query_out),
        "chars_to_agent_fetch": sum(len(x) for p in pages for x in p.passages),
        "chars_to_agent_fetch_json": len(fetch_out),
        "page_ms": sorted(p.elapsed_ms for p in pages),
    }


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--gateway", default="http://127.0.0.1:14000")
    ap.add_argument("--gateway-key", default="")
    ap.add_argument("--tool", default="web-search")
    ap.add_argument("--backend", default="searxng")
    ap.add_argument("--searxng", default="")
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--per-client", type=int, default=2)
    ap.add_argument("--max-chars", type=int, default=2500)
    ap.add_argument("--fetch-timeout", type=float, default=8.0)
    ap.add_argument("--out", default="")
    args = ap.parse_args()

    async with httpx.AsyncClient() as client:
        if args.searxng:
            provider = SearxngSearchProvider(client=client, base_url=args.searxng)
        else:
            provider = LiteLLMSearchProvider(
                client=client,
                base_url=args.gateway,
                tool=args.tool,
                backend=args.backend,
                headers={"Authorization": f"Bearer {args.gateway_key}"},
            )
        rows = []
        for i in range(args.runs):
            for name, task in TASKS.items():
                row = await run_task(name, task, provider, args)
                row["run"] = i + 1
                rows.append(row)
                print(json.dumps({k: v for k, v in row.items() if k != "page_ms"}, ensure_ascii=False))
    for name in TASKS:
        mine = [r for r in rows if r["task"] == name]
        print(
            f"{name}: search median {statistics.median(r['search_ms'] for r in mine)} ms, "
            f"fetch median {statistics.median(r['fetch_ms'] for r in mine)} ms, "
            f"chars to agent median {statistics.median(r['chars_to_agent_query'] + r['chars_to_agent_fetch_json'] for r in mine)}"
        )
    if args.out:
        with open(args.out, "w") as f:
            json.dump(rows, f, ensure_ascii=False, indent=1)


if __name__ == "__main__":
    asyncio.run(main())
