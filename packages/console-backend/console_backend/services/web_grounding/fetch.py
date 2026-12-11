"""Parallel, guarded page fetches that return only the passages relevant to a question.

One ``WebFetcher`` per process. A call fetches its URLs concurrently (bounded), each under
its own deadline, through the SSRF-guarded transport (``ssrf.py``), with:

- redirects followed by hand, every hop re-checked against the URL policy;
- a response-size cap enforced while streaming (on decoded bytes, so a gzip bomb stops at
  the cap) and a content-type allow-list (HTML, plain text, PDF);
- robots.txt honoured for the fetcher's product token (RFC 9309: 4xx = no rules,
  5xx = disallow), cached per origin;
- extracted documents cached per canonical URL for a short TTL, so a re-fetch of the same
  page with a different question costs no network.

Nothing here logs a URL's query string or a page body: query strings can carry tokens.
"""

from __future__ import annotations

import asyncio
import logging
import time
import urllib.robotparser
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlsplit

import httpx
from cachetools import TTLCache

from .extract import ExtractedDocument, extract_html, extract_pdf, extract_plain
from .passages import Selection, bm25_scores, chunk_text, rerank_with_embeddings, select_by_scores
from .ssrf import BlockedURLError, GuardedTransport, Resolver, check_url, system_resolver

logger = logging.getLogger(__name__)

_HTML_TYPES = ("text/html", "application/xhtml+xml")
_TEXT_TYPES = ("text/plain", "text/markdown")
_PDF_TYPES = ("application/pdf",)
_REDIRECT_CODES = (301, 302, 303, 307, 308)
#: Below this much extracted text a page is a JavaScript shell, a consent wall or an error
#: stub, not content: reported as ``empty`` instead of handing the agent "MSN".
_MIN_TEXT_CHARS = 80


@dataclass(frozen=True)
class FetchSettings:
    timeout_seconds: float = 8.0
    max_bytes: int = 5_000_000
    max_redirects: int = 5
    concurrency: int = 8
    allowed_ports: tuple[int, ...] = (80, 443)
    user_agent: str = "Mozilla/5.0 (compatible; Nannos-User/1.0; +https://github.com/ringier-data/nannos)"
    robots_token: str = "Nannos-User"
    respect_robots: bool = True
    cache_ttl_seconds: int = 900
    cache_size: int = 512


@dataclass
class PageResult:
    url: str
    status: str  # ok | blocked | robots | unsupported | error | timeout | empty
    final_url: str | None = None
    title: str | None = None
    date: str | None = None
    passages: list[str] = field(default_factory=list)
    matched: bool = False
    note: str | None = None
    cached: bool = False
    elapsed_ms: int = 0
    chars_total: int = 0  # extracted text size, to show what the selection saved


class _FetchFailure(Exception):
    def __init__(self, status: str, note: str):
        super().__init__(note)
        self.status, self.note = status, note


def _safe_url_for_log(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.hostname}{parts.path[:80]}"


class WebFetcher:
    def __init__(
        self,
        settings: FetchSettings | None = None,
        *,
        resolver: Resolver = system_resolver,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.settings = settings or FetchSettings()
        self._transport = transport or GuardedTransport(resolver=resolver)
        self._client = httpx.AsyncClient(
            transport=self._transport,
            follow_redirects=False,
            trust_env=False,
            headers={
                "User-Agent": self.settings.user_agent,
                "Accept": "text/html,application/xhtml+xml,application/pdf;q=0.9,text/plain;q=0.8,*/*;q=0.1",
                "Accept-Language": "de-CH,de;q=0.9,fr;q=0.8,en;q=0.7",
            },
        )
        self._docs: TTLCache[str, ExtractedDocument] = TTLCache(
            maxsize=self.settings.cache_size, ttl=self.settings.cache_ttl_seconds
        )
        self._robots: TTLCache[str, urllib.robotparser.RobotFileParser | bool] = TTLCache(maxsize=1024, ttl=3600)

    async def aclose(self) -> None:
        await self._client.aclose()

    # --- one HTTP exchange, redirects by hand -----------------------------------------

    async def _get(
        self, url: str, *, max_bytes: int, accept_any_type: bool = False
    ) -> tuple[httpx.Response, bytes, str]:
        """(response, body, final URL). The body is read in full, under ``max_bytes``."""
        current = check_url(url, allowed_ports=self.settings.allowed_ports)
        for _hop in range(self.settings.max_redirects + 1):
            async with self._client.stream("GET", current) as resp:
                if resp.status_code in _REDIRECT_CODES and resp.headers.get("location"):
                    nxt = urljoin(current, resp.headers["location"])
                    current = check_url(nxt, allowed_ports=self.settings.allowed_ports)
                    continue
                ctype = resp.headers.get("content-type", "").split(";")[0].strip().lower()
                if (
                    not accept_any_type
                    and resp.status_code < 400
                    and not ctype.startswith(_HTML_TYPES + _TEXT_TYPES + _PDF_TYPES)
                ):
                    raise _FetchFailure("unsupported", f"content type {ctype or 'unknown'} is not fetched")
                declared = resp.headers.get("content-length")
                if declared and declared.isdigit() and int(declared) > max_bytes:
                    raise _FetchFailure("unsupported", f"page is larger than {max_bytes // 1_000_000} MB")
                body = bytearray()
                async for part in resp.aiter_bytes():
                    body.extend(part)
                    if len(body) > max_bytes:
                        raise _FetchFailure("unsupported", f"page is larger than {max_bytes // 1_000_000} MB")
                return resp, bytes(body), current
        raise _FetchFailure("error", "too many redirects")

    # --- robots.txt --------------------------------------------------------------------

    async def _allowed_by_robots(self, url: str) -> bool:
        if not self.settings.respect_robots:
            return True
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        rules = self._robots.get(origin)
        if rules is None:
            try:
                resp, body, _ = await asyncio.wait_for(
                    self._get(f"{origin}/robots.txt", max_bytes=500_000, accept_any_type=True), timeout=3.0
                )
                if resp.status_code >= 500:
                    rules = False  # RFC 9309: unreachable → assume complete disallow
                elif resp.status_code >= 400:
                    rules = True  # no robots.txt → no rules
                else:
                    parser = urllib.robotparser.RobotFileParser()
                    parser.parse(body.decode("utf-8", "replace").splitlines())
                    rules = parser
            except (TimeoutError, httpx.HTTPError, _FetchFailure, BlockedURLError):
                rules = True  # robots.txt itself unreachable: the page fetch will tell
            self._robots[origin] = rules
        if isinstance(rules, bool):
            return rules
        return rules.can_fetch(self.settings.robots_token, url)

    # --- one page ----------------------------------------------------------------------

    async def _document(self, url: str) -> tuple[ExtractedDocument, str, bool]:
        """(document, final url, from cache)."""
        key = check_url(url, allowed_ports=self.settings.allowed_ports)
        if key in self._docs:
            doc = self._docs[key]
            return doc, doc.canonical_url or key, True
        if not await self._allowed_by_robots(key):
            raise _FetchFailure("robots", "the site's robots.txt disallows fetching this page")
        resp, body, final_url = await self._get(key, max_bytes=self.settings.max_bytes)
        if resp.status_code >= 400:
            raise _FetchFailure("error", f"the site answered HTTP {resp.status_code}")
        ctype = resp.headers.get("content-type", "").split(";")[0].strip().lower()
        if ctype.startswith(_PDF_TYPES):
            doc = await asyncio.to_thread(extract_pdf, body)
        elif ctype.startswith(_TEXT_TYPES):
            doc = extract_plain(body, resp.charset_encoding)
        else:
            doc = await asyncio.to_thread(extract_html, body, final_url)
        self._docs[key] = doc
        return doc, doc.canonical_url or final_url, False

    async def _one(self, url: str) -> tuple[PageResult, ExtractedDocument | None]:
        started = time.monotonic()
        result = PageResult(url=url, status="error")
        doc = None
        try:
            doc, final_url, cached = await asyncio.wait_for(self._document(url), timeout=self.settings.timeout_seconds)
            result.status, result.final_url, result.cached = "ok", final_url, cached
            result.title, result.date, result.chars_total = doc.title, doc.date, len(doc.text)
            if len(doc.text.strip()) < _MIN_TEXT_CHARS:
                result.status, result.note = "empty", "no readable text (the page may need JavaScript)"
        except BlockedURLError as e:
            result.status, result.note = "blocked", str(e)
        except _FetchFailure as e:
            result.status, result.note = e.status, e.note
        except TimeoutError:
            result.status, result.note = "timeout", f"no answer within {self.settings.timeout_seconds:g} s"
        except httpx.HTTPError as e:
            result.status, result.note = "error", f"fetch failed ({type(e).__name__})"
        except Exception as e:  # an extractor bug must cost one page, not the call
            logger.warning("web fetch: unexpected %s for %s", type(e).__name__, _safe_url_for_log(url))
            result.status, result.note = "error", "the page could not be read"
        result.elapsed_ms = int((time.monotonic() - started) * 1000)
        return result, (doc if result.status == "ok" else None)

    # --- the call ----------------------------------------------------------------------

    async def fetch(
        self,
        urls: list[str],
        question: str,
        *,
        max_chars: int,
        embed: Callable[[list[str]], Awaitable[list[list[float]]]] | None = None,
    ) -> list[PageResult]:
        sem = asyncio.Semaphore(self.settings.concurrency)

        async def bounded(u: str) -> tuple[PageResult, ExtractedDocument | None]:
            async with sem:
                return await self._one(u)

        fetched = await asyncio.gather(*(bounded(u) for u in urls))
        pages = [r for r, _ in fetched]
        docs = [(r, d) for r, d in fetched if d is not None]
        chunked = [chunk_text(d.text) for _, d in docs]
        scores = [bm25_scores(question, c) for c in chunked]
        if embed is not None and chunked:
            try:
                scores = await rerank_with_embeddings(question, chunked, scores, embed)
            except Exception as e:  # semantic re-rank is an improvement, never a dependency
                logger.warning("web fetch: embedding re-rank failed (%s); using lexical scores", type(e).__name__)
        for (result, _doc), chunks, s in zip(docs, chunked, scores, strict=True):
            sel: Selection = select_by_scores(chunks, s, max_chars)
            result.passages, result.matched = sel.passages, sel.matched
            if not sel.matched:
                result.note = "nothing on the page matched the question; the start of the page is returned"
        return pages
