"""Web grounding MCP tools: ``console_web_query`` (search) and ``console_web_fetch`` (read).

Both are console tools (the ``console_`` prefix routes them to console-backend's MCP
server) and both are off unless ``WEB_GROUNDING_ENABLED`` is set: when off they are hidden
from every tool listing and answer with a plain "not enabled" message.

The intended loop for an agent is the one cheap assistants use: one ``console_web_query``
with every query the task needs (batched, run in parallel), a look at the dated snippets,
then one ``console_web_fetch`` for the few pages worth reading, with the question that
decides what to keep from each page.
"""

from __future__ import annotations

import logging
import time
from typing import Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from ..config import config
from ..db.session import DbSession
from ..dependencies import require_auth_or_bearer_token
from ..models.user import User
from ..services.forwarded_attribution import forwarded_attribution
from ..services.web_grounding import (
    SearchOptions,
    SearchProviderError,
    build_search_provider,
    cached_search,
    get_fetcher,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/web-grounding")

_DISABLED_NOTE = "Web grounding is not enabled on this deployment. Use console_web_search if it is available."


class WebQueryRequest(BaseModel):
    queries: list[str] = Field(
        ...,
        min_length=1,
        description=(
            "One or more short keyword queries, run in parallel. Put every query the task needs in ONE "
            "call (e.g. one per client or per angle), not one call per query."
        ),
    )
    freshness: Literal["day", "week", "month", "year"] | None = Field(
        None, description="Only results published within this window (dated results outside it are dropped)."
    )
    country: str | None = Field(None, description="ISO country code to bias results, e.g. 'CH'.")
    language: str | None = Field(None, description="ISO language code of the results, e.g. 'de'.")
    sites: list[str] = Field(default_factory=list, description="Restrict to these domains, e.g. ['nzz.ch'].")
    news: bool = Field(False, description="Prefer news sources (where the search provider has a news vertical).")
    max_results: int = Field(6, ge=1, le=10, description="Results per query.")


class WebResult(BaseModel):
    title: str
    url: str
    source: str
    date: str | None = Field(None, description="Publication (or last-update) date, YYYY-MM-DD; null when unknown.")
    snippet: str
    queries: list[str]


class WebQueryResponse(BaseModel):
    results: list[WebResult] = Field(default_factory=list)
    undated: int = 0
    dropped_outside_window: int = 0
    errors: dict[str, str] = Field(default_factory=dict)
    note: str | None = None


class WebFetchRequest(BaseModel):
    urls: list[str] = Field(..., min_length=1, description="Pages to read, fetched in parallel (from search results).")
    question: str = Field(
        ...,
        min_length=3,
        description="What you need from these pages. Only the passages that answer it are returned.",
    )
    max_chars_per_url: int | None = Field(
        None, ge=300, le=12000, description="Character budget per page for the returned passages (default 2500)."
    )


class WebPage(BaseModel):
    url: str
    status: Literal["ok", "blocked", "robots", "unsupported", "error", "timeout", "empty"]
    final_url: str | None = None
    title: str | None = None
    date: str | None = None
    passages: list[str] = Field(default_factory=list)
    note: str | None = None


class WebFetchResponse(BaseModel):
    pages: list[WebPage] = Field(default_factory=list)
    note: str | None = None


#: Snippets beyond this are cut: a search result is for deciding what to read, and the
#: result list is re-read by every later model call of the turn.
_SNIPPET_CHARS = 300


def _cap(text: str) -> str:
    return text if len(text) <= _SNIPPET_CHARS else text[: _SNIPPET_CHARS - 1].rstrip() + "…"


def _attribution(request: Request, user: User) -> dict:
    metadata = forwarded_attribution(request)
    metadata["user_sub"] = user.sub
    return metadata


@router.post(
    "/mcp-query",
    response_model=WebQueryResponse,
    response_model_exclude_none=True,
    tags=["MCP"],
    operation_id="console_web_query",
    summary="Search the web: dated results with source URLs, several queries per call.",
    description=(
        "Runs every query in parallel and returns deduplicated results (title, real URL, source, date, "
        "snippet). Snippets are often enough to answer; read full pages only when needed, with "
        "console_web_fetch. Use freshness for recent news and cite the url and date of what you use."
    ),
)
async def web_query_mcp(
    request: Request,
    body: WebQueryRequest,
    db: DbSession = None,
    user: User = Depends(require_auth_or_bearer_token),
) -> WebQueryResponse:
    cfg = config.web_grounding
    if not cfg.enabled:
        return WebQueryResponse(note=_DISABLED_NOTE)
    queries = list(dict.fromkeys(q.strip() for q in body.queries if q.strip()))[: cfg.max_queries]
    note = None
    if len(body.queries) > cfg.max_queries:
        note = f"Only the first {cfg.max_queries} queries were run."
    options = SearchOptions(
        freshness=body.freshness,
        country=(body.country or "").upper() or None,
        language=(body.language or "").lower() or None,
        sites=tuple(s.strip().lower() for s in body.sites if s.strip()),
        max_results=min(body.max_results, cfg.max_results_per_query),
        news=body.news,
    )
    started = time.monotonic()
    try:
        provider = await build_search_provider(cfg, attribution=_attribution(request, user))
        run, cached = await cached_search(cfg, provider, queries, options)
    except SearchProviderError as e:
        return WebQueryResponse(note=f"Web search is unavailable: {e}")
    logger.info(
        "console_web_query user=%s provider=%s queries=%d results=%d errors=%d cached=%s ms=%d",
        user.id,
        cfg.search_provider,
        len(queries),
        len(run.hits),
        len(run.errors),
        cached,
        int((time.monotonic() - started) * 1000),
    )
    return WebQueryResponse(
        results=[
            WebResult(
                title=h.title, url=h.url, source=h.source, date=h.date, snippet=_cap(h.snippet), queries=h.queries
            )
            for h in run.hits
        ],
        undated=sum(1 for h in run.hits if not h.date),
        dropped_outside_window=run.dropped_stale,
        errors=run.errors,
        note=note,
    )


@router.post(
    "/mcp-fetch",
    response_model=WebFetchResponse,
    response_model_exclude_none=True,
    tags=["MCP"],
    operation_id="console_web_fetch",
    summary="Read web pages in parallel and get back only the passages that answer your question.",
    description=(
        "Fetches up to 8 URLs at once (HTML, text or PDF) and returns, per page, its title, publication "
        "date, canonical URL and the passages relevant to `question`, within a character budget. Pass "
        "URLs from search results; private, internal and non-http(s) addresses are refused."
    ),
)
async def web_fetch_mcp(
    request: Request,
    body: WebFetchRequest,
    db: DbSession = None,
    user: User = Depends(require_auth_or_bearer_token),
) -> WebFetchResponse:
    cfg = config.web_grounding
    if not cfg.enabled:
        return WebFetchResponse(note=_DISABLED_NOTE)
    urls = list(dict.fromkeys(u.strip() for u in body.urls if u.strip()))
    note = None
    if len(urls) > cfg.fetch_max_urls:
        note = f"Only the first {cfg.fetch_max_urls} URLs were fetched."
        urls = urls[: cfg.fetch_max_urls]
    embed = None
    if cfg.fetch_rerank == "embeddings":
        embed = await _embedder(request, db, _attribution(request, user))
    started = time.monotonic()
    pages = await get_fetcher(cfg).fetch(
        urls, body.question, max_chars=body.max_chars_per_url or cfg.fetch_default_chars, embed=embed
    )
    logger.info(
        "console_web_fetch user=%s urls=%d ok=%d cached=%d chars_in=%d chars_out=%d ms=%d",
        user.id,
        len(urls),
        sum(1 for p in pages if p.status == "ok"),
        sum(1 for p in pages if p.cached),
        sum(p.chars_total for p in pages),
        sum(len(x) for p in pages for x in p.passages),
        int((time.monotonic() - started) * 1000),
    )
    return WebFetchResponse(
        pages=[
            WebPage(
                url=p.url,
                status=p.status,
                final_url=p.final_url if p.final_url and p.final_url != p.url else None,
                title=p.title,
                date=p.date,
                passages=p.passages,
                note=p.note,
            )
            for p in pages
        ],
        note=note,
    )


async def _embedder(request: Request, db, attribution: dict):
    """The gateway embedder for the semantic re-rank, or None (lexical only) when no
    embedding model is configured."""
    from ..services.llm_gateway import gateway_embed

    model = config.web_grounding.fetch_embedding_model
    if not model:
        try:
            defaults = await request.app.state.model_defaults_service.get_all(db)
            model = defaults.get("embedding") or ""
        except Exception:
            logger.warning("console_web_fetch: embedding default unreadable; using lexical selection")
            model = ""
    if not model:
        return None

    async def embed(texts: list[str]) -> list[list[float]]:
        return await gateway_embed(texts, model=model, metadata=attribution)

    return embed
