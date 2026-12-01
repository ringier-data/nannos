"""Structured web search: several queries per call, dated results with real URLs.

The provider is chosen per deployment (``WEB_SEARCH_PROVIDER``), the same way the other
gateway features are (ADR-0018):

- ``litellm``: the model gateway's unified search API (``POST /v1/search/{search_tool}``,
  open-source LiteLLM since v1.7x, verified on v1.103 and v1.111). The search tool, its
  backend (Brave, Perplexity, Exa, Tavily, Parallel, Serper, Linkup, You.com, SearXNG, …)
  and its API key live in the gateway's ``search_tools`` config, next to the models. The
  backend's own freshness/locale parameters are passed through, so this module maps the
  tool's filters onto the backend named by ``WEB_SEARCH_BACKEND``.
- ``searxng``: a self-hosted SearXNG instance, called directly (no key, no gateway).

Every provider returns the same shape (title, url, snippet, ISO date or None). Dates are
normalised here and the freshness window is applied again after the provider answered,
because no provider applies it reliably to every result; an undated result is kept but
marked, so the agent can decide whether an undated hit is worth a fetch.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Literal, Protocol
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

logger = logging.getLogger(__name__)

Freshness = Literal["day", "week", "month", "year"]
FRESHNESS_DAYS: dict[str, int] = {"day": 1, "week": 7, "month": 31, "year": 366}


@dataclass(frozen=True)
class SearchOptions:
    freshness: Freshness | None = None
    country: str | None = None  # ISO 3166-1 alpha-2, e.g. "CH"
    language: str | None = None  # ISO 639-1, e.g. "de"
    sites: tuple[str, ...] = ()
    max_results: int = 8
    news: bool = False


@dataclass
class SearchHit:
    title: str
    url: str
    snippet: str
    date: str | None = None  # ISO date (YYYY-MM-DD), published or last updated
    queries: list[str] = field(default_factory=list)

    @property
    def source(self) -> str:
        host = urlsplit(self.url).hostname or ""
        return host.removeprefix("www.")


class SearchProviderError(RuntimeError):
    """The provider failed. ``str()`` is safe to show (no keys, no request bodies)."""


class SearchProvider(Protocol):
    name: str

    async def search(self, query: str, options: SearchOptions) -> list[SearchHit]: ...


# --- dates ------------------------------------------------------------------------------

_RELATIVE_AGE = re.compile(r"(\d+)\s*(minute|hour|day|week|month|year)s?\s+ago", re.I)


def normalize_date(value: object, *, today: date | None = None) -> str | None:
    """A provider's date (ISO string, timestamp, RFC 2822, '3 days ago') → ``YYYY-MM-DD``."""
    if value in (None, "", 0):
        return None
    today = today or datetime.now(UTC).date()
    if isinstance(value, int | float):
        try:
            return datetime.fromtimestamp(float(value), tz=UTC).date().isoformat()
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    m = _RELATIVE_AGE.search(text)
    if m:
        n, unit = int(m.group(1)), m.group(2).lower()
        days = {"minute": 0, "hour": 0, "day": n, "week": 7 * n, "month": 30 * n, "year": 365 * n}[unit]
        return (today - timedelta(days=days)).isoformat()
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date().isoformat()
    except ValueError:
        pass
    from email.utils import parsedate_to_datetime

    try:
        return parsedate_to_datetime(text).date().isoformat()
    except (TypeError, ValueError, IndexError):
        pass
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", text)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
        except ValueError:
            return None
    return None


def within_freshness(hit_date: str | None, freshness: str | None, *, today: date | None = None) -> bool:
    """False only when the hit is dated AND older than the window; undated hits pass."""
    if not freshness or not hit_date:
        return True
    today = today or datetime.now(UTC).date()
    try:
        return date.fromisoformat(hit_date) >= today - timedelta(days=FRESHNESS_DAYS[freshness])
    except ValueError:
        return True


# --- URL normalisation ------------------------------------------------------------------

_TRACKING_PARAMS = re.compile(r"^(utm_|fbclid$|gclid$|mc_cid$|mc_eid$|ref$|ref_src$|igshid$)", re.I)


def canonical_url(url: str) -> str:
    """Dedupe key: lower-case host without ``www.``, no fragment, no tracking parameters."""
    parts = urlsplit(url)
    query = urlencode(
        [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if not _TRACKING_PARAMS.match(k)]
    )
    host = (parts.hostname or "").lower().removeprefix("www.")
    path = parts.path.rstrip("/") or "/"
    return urlunsplit((parts.scheme.lower(), host, path, query, ""))


# --- providers --------------------------------------------------------------------------


def _litellm_backend_params(backend: str, options: SearchOptions) -> dict:
    """The backend's own parameters for the tool's filters. LiteLLM forwards parameters
    outside its unified set (``max_results``, ``search_domain_filter``, ``country``,
    ``max_tokens_per_page``) to the backend unchanged, so each backend gets its own names."""
    f = options.freshness
    p: dict = {}
    if backend == "brave":
        if f:
            p["freshness"] = {"day": "pd", "week": "pw", "month": "pm", "year": "py"}[f]
        if options.language:
            p["search_lang"] = options.language
    elif backend == "perplexity":
        if f:
            p["search_recency_filter"] = f
        if options.language:
            p["search_language_filter"] = [options.language]
    elif backend == "tavily":
        if f:
            p["time_range"] = f
        if options.news:
            p["topic"] = "news"
    elif backend == "exa_ai":
        if f:
            start = datetime.now(UTC) - timedelta(days=FRESHNESS_DAYS[f])
            p["startPublishedDate"] = start.strftime("%Y-%m-%dT00:00:00.000Z")
        if options.news:
            p["category"] = "news"
    elif backend == "searxng":
        if f and not options.news:
            # SearXNG skips every engine that has no time-range support; in the news category
            # that drops most of them (measured: DuckDuckGo News and Brave News go, Bing News
            # stays), so news relies on the post-filter over the engines' own dates. "week" is
            # not supported everywhere either: "month" is the superset the post-filter narrows.
            p["time_range"] = "month" if f == "week" else f
        if options.language:
            p["language"] = f"{options.language}-{options.country}" if options.country else options.language
        if options.news:
            p["categories"] = "news"
    elif backend == "you_com":
        if f:
            p["freshness"] = f
        if options.language:
            p["language"] = options.language.upper()
    return p


class LiteLLMSearchProvider:
    """``POST {gateway}/v1/search/{tool}`` with the app's virtual key; the gateway holds the
    backend's API key and books the per-query cost against the forwarded attribution."""

    name = "litellm"

    def __init__(
        self,
        *,
        client: httpx.AsyncClient,
        base_url: str,
        tool: str,
        backend: str,
        headers: dict[str, str],
        timeout: float = 15.0,
    ):
        self._client, self._base_url, self._tool = client, base_url.rstrip("/"), tool
        self._backend, self._headers, self._timeout = backend, headers, timeout

    async def search(self, query: str, options: SearchOptions) -> list[SearchHit]:
        body: dict = {"query": query, "max_results": options.max_results}
        if options.sites:
            body["search_domain_filter"] = list(options.sites)
        if options.country:
            body["country"] = options.country
        body.update(_litellm_backend_params(self._backend, options))
        try:
            resp = await self._client.post(
                f"{self._base_url}/v1/search/{self._tool}", json=body, headers=self._headers, timeout=self._timeout
            )
        except httpx.HTTPError as e:
            raise SearchProviderError(f"search gateway unreachable ({type(e).__name__})") from e
        if resp.status_code >= 400:
            raise SearchProviderError(f"search gateway answered HTTP {resp.status_code}")
        return [
            SearchHit(
                title=(r.get("title") or "").strip(),
                url=r.get("url") or "",
                snippet=(r.get("snippet") or "").strip(),
                date=normalize_date(r.get("date")) or normalize_date(r.get("last_updated")),
            )
            for r in (resp.json().get("results") or [])
            if r.get("url")
            # Not every LiteLLM adapter honours max_results (SearXNG returns its whole page).
        ][: options.max_results]


class SearxngSearchProvider:
    """A self-hosted SearXNG instance (``/search?format=json``). No key; the instance's own
    engine list decides the index. Its upstream engines rate-limit scrapers, so this is a
    development and fallback provider, not the recommended production default."""

    name = "searxng"

    def __init__(self, *, client: httpx.AsyncClient, base_url: str, timeout: float = 15.0):
        self._client, self._base_url, self._timeout = client, base_url.rstrip("/"), timeout

    async def search(self, query: str, options: SearchOptions) -> list[SearchHit]:
        q = query
        if options.sites:
            q += " " + " OR ".join(f"site:{s}" for s in options.sites)
        params = {"q": q, "format": "json", **_litellm_backend_params("searxng", options)}
        try:
            resp = await self._client.get(f"{self._base_url}/search", params=params, timeout=self._timeout)
        except httpx.HTTPError as e:
            raise SearchProviderError(f"search service unreachable ({type(e).__name__})") from e
        if resp.status_code >= 400:
            raise SearchProviderError(f"search service answered HTTP {resp.status_code}")
        hits = []
        for r in resp.json().get("results") or []:
            if not r.get("url"):
                continue
            hits.append(
                SearchHit(
                    title=(r.get("title") or "").strip(),
                    url=r["url"],
                    snippet=(r.get("content") or "").strip(),
                    date=normalize_date(r.get("publishedDate") or r.get("pubdate")),
                )
            )
        return hits[: options.max_results]


# --- fan-out ----------------------------------------------------------------------------


@dataclass
class SearchRun:
    hits: list[SearchHit]
    errors: dict[str, str]  # query → safe error text
    dropped_stale: int


async def run_searches(provider: SearchProvider, queries: list[str], options: SearchOptions) -> SearchRun:
    """Run ``queries`` in parallel, merge and dedupe by canonical URL (a URL found by two
    queries keeps the earliest rank and lists both queries), drop dated hits outside the
    freshness window, and interleave the queries by rank (every query's first hit, then
    every query's second, …) so one broad query cannot crowd out the others."""
    results = await asyncio.gather(*(provider.search(q, options) for q in queries), return_exceptions=True)
    merged: dict[str, SearchHit] = {}
    order: dict[str, tuple[int, int]] = {}
    errors: dict[str, str] = {}
    dropped = 0
    for qi, (query, result) in enumerate(zip(queries, results, strict=True)):
        if isinstance(result, BaseException):
            errors[query] = str(result) if isinstance(result, SearchProviderError) else "search failed"
            if not isinstance(result, SearchProviderError):
                logger.warning("web search provider %s raised %s", provider.name, type(result).__name__)
            continue
        for rank, hit in enumerate(result):
            if not within_freshness(hit.date, options.freshness):
                dropped += 1
                continue
            key = canonical_url(hit.url)
            if key in merged:
                if query not in merged[key].queries:
                    merged[key].queries.append(query)
                merged[key].date = merged[key].date or hit.date
                continue
            hit.queries = [query]
            merged[key] = hit
            order[key] = (rank, qi)
    hits = sorted(merged.values(), key=lambda h: order[canonical_url(h.url)])
    return SearchRun(hits=hits, errors=errors, dropped_stale=dropped)
