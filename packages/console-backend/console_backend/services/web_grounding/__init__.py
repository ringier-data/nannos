"""Web grounding: structured multi-query search and question-focused parallel fetch.

Two console MCP tools sit on top of this package (routers/web_grounding_mcp_tools.py):

- ``console_web_query``: several queries in one call → deduped, dated results with the
  real source URLs, from the deployment's search provider (``search.py``).
- ``console_web_fetch``: several URLs in one call → only the passages that answer the
  agent's question, with title, date and canonical URL (``fetch.py``), behind the SSRF
  guard (``ssrf.py``).

The pattern they replace, one grounded-model completion per question, costs a model call
plus a per-search fee each time and returns undated prose with opaque redirect links. Here
search is a plain index lookup (fractions of a cent, or free self-hosted) and the agent
fetches only the few pages it decides are worth reading. See
docs/web-grounding.md for the research, cost model and measurements.
"""

from __future__ import annotations

import json
import logging
from functools import lru_cache

from cachetools import TTLCache

from ...config import WebGroundingConfig
from .fetch import FetchSettings, WebFetcher
from .search import (
    LiteLLMSearchProvider,
    SearchOptions,
    SearchProvider,
    SearchProviderError,
    SearchRun,
    SearxngSearchProvider,
    run_searches,
)

logger = logging.getLogger(__name__)

WEB_QUERY_TOOL = "console_web_query"
WEB_FETCH_TOOL = "console_web_fetch"
LEGACY_SEARCH_TOOL = "console_web_search"
SEARCH_PROVIDERS = ("litellm", "searxng")


def hidden_console_tools(cfg: WebGroundingConfig) -> set[str]:
    """Console MCP tools this deployment's web-grounding config hides from listings."""
    if not cfg.enabled:
        return {WEB_QUERY_TOOL, WEB_FETCH_TOOL}
    return {LEGACY_SEARCH_TOOL} if cfg.hide_legacy_search else set()


_backend_cache: TTLCache[str, str] = TTLCache(maxsize=16, ttl=600)


async def _gateway_search_backend(cfg: WebGroundingConfig) -> str:
    """The provider behind the gateway's search tool, from ``GET /v1/search/tools``
    (cached 10 minutes). Empty when the gateway does not list it: filters then go out as
    LiteLLM's unified parameters only, and the freshness post-filter still applies."""
    if cfg.search_backend:
        return cfg.search_backend
    if cfg.search_tool in _backend_cache:
        return _backend_cache[cfg.search_tool]
    from ..llm_gateway import gateway_base_url, gateway_client, gateway_headers

    backend = ""
    try:
        resp = await gateway_client().get(
            f"{gateway_base_url()}/v1/search/tools", headers=gateway_headers(), timeout=5.0
        )
        if resp.status_code < 400:
            for tool in resp.json().get("data") or []:
                if tool.get("search_tool_name") == cfg.search_tool:
                    backend = (tool.get("search_provider") or "").lower()
    except Exception as e:  # unknown backend degrades the filters, it does not fail the search
        logger.warning("web search: gateway search tool list unreadable (%s)", type(e).__name__)
        return ""
    if not backend:
        logger.warning("web search: gateway lists no search tool named %r", cfg.search_tool)
    _backend_cache[cfg.search_tool] = backend
    return backend


async def build_search_provider(cfg: WebGroundingConfig, *, attribution: dict | None = None) -> SearchProvider:
    """The deployment's search provider. ``attribution`` rides on the gateway call so the
    proxy books the query's cost to the calling user and conversation."""
    from ..llm_gateway import gateway_base_url, gateway_client, gateway_headers

    if cfg.search_provider == "litellm":
        return LiteLLMSearchProvider(
            client=gateway_client(),
            base_url=gateway_base_url(),
            tool=cfg.search_tool,
            backend=await _gateway_search_backend(cfg),
            headers=gateway_headers(attribution),
        )
    if cfg.search_provider == "searxng":
        return SearxngSearchProvider(client=gateway_client(), base_url=cfg.searxng_url)
    raise SearchProviderError(f"unknown WEB_SEARCH_PROVIDER {cfg.search_provider!r}")


_search_caches: dict[int, TTLCache[str, SearchRun]] = {}


async def cached_search(
    cfg: WebGroundingConfig, provider: SearchProvider, queries: list[str], options: SearchOptions
) -> tuple[SearchRun, bool]:
    """``run_searches`` with a per-process cache keyed on provider + queries + filters.
    A cached run is shared across users: search results are public data, not per-user."""
    if cfg.search_cache_ttl_seconds <= 0:
        return await run_searches(provider, queries, options), False
    key = json.dumps(
        [cfg.search_provider, cfg.search_tool, sorted(q.strip().lower() for q in queries), repr(options)],
        sort_keys=True,
    )
    cache = _search_caches.setdefault(
        cfg.search_cache_ttl_seconds, TTLCache(maxsize=1024, ttl=cfg.search_cache_ttl_seconds)
    )
    hit = cache.get(key)
    if hit is not None:
        return hit, True
    run = await run_searches(provider, queries, options)
    if not run.errors:
        cache[key] = run
    return run, False


@lru_cache(maxsize=1)
def _fetcher_for(settings: FetchSettings) -> WebFetcher:
    return WebFetcher(settings)


def get_fetcher(cfg: WebGroundingConfig) -> WebFetcher:
    """The process-wide fetcher (one connection pool, one page cache, one robots cache)."""
    return _fetcher_for(
        FetchSettings(
            timeout_seconds=cfg.fetch_timeout_seconds,
            max_bytes=cfg.fetch_max_bytes,
            respect_robots=cfg.fetch_respect_robots,
            cache_ttl_seconds=cfg.fetch_cache_ttl_seconds,
            user_agent=cfg.fetch_user_agent,
            robots_token=cfg.fetch_robots_token,
            concurrency=max(1, cfg.fetch_max_urls),
        )
    )


__all__ = [
    "LEGACY_SEARCH_TOOL",
    "SEARCH_PROVIDERS",
    "WEB_FETCH_TOOL",
    "WEB_QUERY_TOOL",
    "SearchOptions",
    "SearchProviderError",
    "build_search_provider",
    "cached_search",
    "get_fetcher",
    "hidden_console_tools",
]
