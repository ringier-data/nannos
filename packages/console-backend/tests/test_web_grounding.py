"""Web grounding: SSRF guard, structured search, passage selection, extraction, the fetcher
and the two MCP endpoints (console_web_query / console_web_fetch).

No network: search providers are exercised against responses recorded from a local
LiteLLM v1.111.1 proxy in front of a self-hosted SearXNG (tests/fixtures/web_grounding), the
fetcher against an ``httpx.MockTransport``, and the connect-time guard against a fake
network backend and a real loopback server that it must refuse to reach.
"""

from __future__ import annotations

import asyncio
import json
import socket
import threading
from datetime import date
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpcore
import httpx
import pytest

import console_backend.routers.web_grounding_mcp_tools as endpoint
from console_backend.config import WebGroundingConfig
from console_backend.services import web_grounding
from console_backend.services.web_grounding import extract, passages, search, ssrf
from console_backend.services.web_grounding.fetch import FetchSettings, WebFetcher

FIXTURES = Path(__file__).parent / "fixtures" / "web_grounding"


# --- SSRF: URL policy ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "ftp://example.com/x",
        "gopher://example.com/",
        "https://user:pw@example.com/",
        "https://token@example.com/",
        "https://example.com:8443/",
        "http://localhost/",
        "http://LOCALHOST./admin",
        "http://metadata.google.internal/computeMetadata/v1/",
        "http://api.default.svc/",
        "http://console-backend.nannos.svc.cluster.local/",
        "http://printer.local/",
        "http://intranet/",
        "http://127.0.0.1/",
        "http://127.1/",
        "http://2130706433/",
        "http://0177.0.0.1/",
        "http://0x7f000001/",
        "http://0.0.0.0/",
        "http://10.1.2.3/",
        "http://172.16.0.1/",
        "http://192.168.1.1/",
        "http://100.64.0.1/",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/",
        "http://[::ffff:169.254.169.254]/",
        "http://[::ffff:7f00:1]/",
        "http://[64:ff9b::a9fe:a9fe]/",
        "http://[2002:a9fe:a9fe::]/",
        "http://[fd00:ec2::254]/",
        "http://[fe80::1]/",
        "http:///nohost",
        "not a url",
    ],
)
def test_check_url_refuses(url):
    with pytest.raises(ssrf.BlockedURLError):
        ssrf.check_url(url)


@pytest.mark.parametrize(
    "url", ["https://example.com/a?b=c", "http://www.admin.ch/", "https://[2606:4700::1111]/", "https://1.1.1.1/"]
)
def test_check_url_allows_public(url):
    assert ssrf.check_url(url)


def test_check_url_error_never_echoes_credentials():
    with pytest.raises(ssrf.BlockedURLError) as e:
        ssrf.check_url("https://alice:s3cret@example.com/")
    assert "s3cret" not in str(e.value) and "alice" not in str(e.value)


def test_allowed_ports_are_configurable():
    assert ssrf.check_url("https://example.com:8443/", allowed_ports=(443, 8443))


# --- SSRF: resolution + connect-time pinning ----------------------------------------------


def _resolver(mapping: dict[str, list[str]]):
    async def resolve(host: str, port: int) -> list[str]:
        if host not in mapping:
            raise socket.gaierror("no such host")
        return mapping[host]

    return resolve


@pytest.mark.asyncio
async def test_resolve_public_refuses_any_private_answer():
    resolver = _resolver({"mixed.example": ["93.184.215.14", "10.0.0.5"]})
    with pytest.raises(ssrf.BlockedURLError):
        await ssrf.resolve_public("mixed.example", 443, resolver)


@pytest.mark.asyncio
async def test_resolve_public_refuses_unresolvable():
    with pytest.raises(ssrf.BlockedURLError):
        await ssrf.resolve_public("nx.example", 443, _resolver({}))


class _RecordingBackend(httpcore.AsyncNetworkBackend):
    def __init__(self):
        self.connected: list[tuple[str, int]] = []

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        self.connected.append((host, port))
        raise httpcore.ConnectError("recorded, not connected")

    async def sleep(self, seconds):
        await asyncio.sleep(seconds)


@pytest.mark.asyncio
async def test_backend_connects_to_the_validated_address_not_the_name():
    inner = _RecordingBackend()
    backend = ssrf.GuardedNetworkBackend(_resolver({"news.example": ["93.184.215.14"]}), inner=inner)
    with pytest.raises(httpcore.ConnectError):
        await backend.connect_tcp("news.example", 443)
    assert inner.connected == [("93.184.215.14", 443)]


@pytest.mark.asyncio
async def test_backend_never_connects_when_dns_answers_private():
    """DNS rebinding: the name passed the URL check, and resolves to the metadata service at
    connect time. The pinned connect refuses before any socket is opened."""
    inner = _RecordingBackend()
    backend = ssrf.GuardedNetworkBackend(_resolver({"rebind.example": ["169.254.169.254"]}), inner=inner)
    with pytest.raises(ssrf.BlockedURLError):
        await backend.connect_tcp("rebind.example", 80)
    assert inner.connected == []


@pytest.mark.asyncio
async def test_backend_tries_the_next_validated_address():
    class _FirstFails(_RecordingBackend):
        async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
            self.connected.append((host, port))
            if len(self.connected) == 1:
                raise httpcore.ConnectError("down")
            return "stream"

    inner = _FirstFails()
    backend = ssrf.GuardedNetworkBackend(_resolver({"two.example": ["1.1.1.1", "1.0.0.1"]}), inner=inner)
    assert await backend.connect_tcp("two.example", 443) == "stream"
    assert [h for h, _ in inner.connected] == ["1.1.1.1", "1.0.0.1"]


@pytest.fixture
def loopback_server():
    """A real HTTP server on 127.0.0.1 that the guarded transport must never reach."""
    hits: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            hits.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<html><body>internal secret</body></html>")

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server.server_address[1], hits
    server.shutdown()


@pytest.mark.asyncio
async def test_real_transport_refuses_a_public_name_that_resolves_to_loopback(loopback_server):
    port, hits = loopback_server
    fetcher = WebFetcher(
        FetchSettings(allowed_ports=(port,), respect_robots=False),
        resolver=_resolver({"public-looking.example": ["127.0.0.1"]}),
    )
    try:
        [page] = await fetcher.fetch([f"http://public-looking.example:{port}/"], "secret", max_chars=500)
    finally:
        await fetcher.aclose()
    assert page.status == "blocked"
    assert hits == []


@pytest.mark.asyncio
async def test_real_transport_ignores_env_proxies(monkeypatch, loopback_server):
    """An HTTP(S)_PROXY in the environment would hand the connect to the proxy and bypass the
    pinned resolution; the guarded client never reads it."""
    port, hits = loopback_server
    monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{port}")
    monkeypatch.setenv("HTTPS_PROXY", f"http://127.0.0.1:{port}")
    fetcher = WebFetcher(FetchSettings(respect_robots=False), resolver=_resolver({"site.example": ["10.9.9.9"]}))
    try:
        [page] = await fetcher.fetch(["http://site.example/"], "x", max_chars=500)
    finally:
        await fetcher.aclose()
    assert page.status == "blocked"
    assert hits == []


# --- search: dates, URLs, fan-out ---------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("2026-11-20T08:00:00Z", "2026-11-20"),
        ("2026-11-20", "2026-11-20"),
        ("Thu, 20 Nov 2026 08:00:00 GMT", "2026-11-20"),
        ("3 days ago", "2026-11-28"),
        ("2 weeks ago", "2026-11-17"),
        (1795000000, "2026-11-18"),
        ("", None),
        (None, None),
        ("garbage", None),
    ],
)
def test_normalize_date(raw, expected):
    assert search.normalize_date(raw, today=date(2026, 12, 1)) == expected


def test_within_freshness_keeps_undated_and_drops_old():
    today = date(2026, 12, 1)
    assert search.within_freshness(None, "week", today=today)
    assert search.within_freshness("2026-11-28", "week", today=today)
    assert not search.within_freshness("2026-10-01", "week", today=today)
    assert search.within_freshness("2026-10-01", None, today=today)


def test_canonical_url_dedupes_tracking_and_www():
    a = search.canonical_url("https://www.nzz.ch/wirtschaft/x/?utm_source=t&id=3#top")
    b = search.canonical_url("https://nzz.ch/wirtschaft/x?id=3")
    assert a == b


class _FakeProvider:
    name = "fake"

    def __init__(self, by_query):
        self.by_query = by_query

    async def search(self, query, options):
        result = self.by_query[query]
        if isinstance(result, Exception):
            raise result
        return [search.SearchHit(**h) for h in result]


@pytest.mark.asyncio
async def test_run_searches_merges_interleaves_and_reports_errors():
    provider = _FakeProvider(
        {
            "a": [
                {"title": "A1", "url": "https://x.ch/1", "snippet": "", "date": "2026-11-30"},
                {"title": "A2", "url": "https://x.ch/2?utm_source=z", "snippet": ""},
            ],
            "b": [
                {"title": "B1", "url": "https://www.x.ch/2", "snippet": "", "date": "2026-11-29"},
                {"title": "B-old", "url": "https://x.ch/old", "snippet": "", "date": "2020-01-01"},
            ],
            "c": search.SearchProviderError("search gateway answered HTTP 429"),
        }
    )
    run = await search.run_searches(provider, ["a", "b", "c"], search.SearchOptions(freshness="month"))
    # x.ch/2 was found by both queries (A2 at rank 2 of "a", B1 at rank 1 of "b"): one
    # result, keeping the first sighting, listing both queries, with the date only "b" had
    assert [h.title for h in run.hits] == ["A1", "A2"]
    merged = {h.url: h for h in run.hits}
    dup = run.hits[1]
    assert dup.queries == ["a", "b"]
    assert dup.date == "2026-11-29"
    assert len(merged) == 2
    assert run.dropped_stale == 1
    assert run.errors == {"c": "search gateway answered HTTP 429"}


@pytest.mark.asyncio
async def test_run_searches_hides_unexpected_exception_text():
    provider = _FakeProvider({"a": RuntimeError("secret upstream detail")})
    run = await search.run_searches(provider, ["a"], search.SearchOptions())
    assert run.errors == {"a": "search failed"}


@pytest.mark.parametrize(
    ("backend", "expected"),
    [
        ("brave", {"freshness": "pw", "search_lang": "de"}),
        ("perplexity", {"search_recency_filter": "week", "search_language_filter": ["de"]}),
        ("tavily", {"time_range": "week", "topic": "news"}),
        # news: no time_range (SearXNG would skip the news engines without one)
        ("searxng", {"language": "de-CH", "categories": "news"}),
        ("you_com", {"freshness": "week", "language": "DE"}),
        ("", {}),
    ],
)
def test_backend_params_map_the_tool_filters(backend, expected):
    opts = search.SearchOptions(freshness="week", country="CH", language="de", news=True)
    assert search._litellm_backend_params(backend, opts) == expected


def test_searxng_general_search_keeps_the_time_range():
    p = search._litellm_backend_params("searxng", search.SearchOptions(freshness="week"))
    assert p == {"time_range": "month"}


def test_exa_freshness_is_a_start_date():
    p = search._litellm_backend_params("exa_ai", search.SearchOptions(freshness="day", news=True))
    assert p["category"] == "news" and p["startPublishedDate"].endswith("T00:00:00.000Z")


@pytest.mark.asyncio
async def test_litellm_provider_against_recorded_gateway_response():
    recorded = json.loads((FIXTURES / "litellm_v1_111_search_searxng.json").read_text())
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json=recorded)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = search.LiteLLMSearchProvider(
            client=client,
            base_url="http://gw/",
            tool="web-search",
            backend="brave",
            headers={"Authorization": "Bearer app-key"},
        )
        hits = await provider.search(
            "swiss premiums", search.SearchOptions(freshness="month", country="CH", sites=("admin.ch",))
        )
    assert seen["url"] == "http://gw/v1/search/web-search"
    assert seen["body"] == {
        "query": "swiss premiums",
        "max_results": 8,
        "search_domain_filter": ["admin.ch"],
        "country": "CH",
        "freshness": "pm",
    }
    assert seen["auth"] == "Bearer app-key"
    assert len(hits) == len(recorded["results"])
    assert all(h.url.startswith("http") for h in hits)
    # LiteLLM's SearXNG adapter returns date "" for undated results: normalised to None
    assert hits[0].date is None


@pytest.mark.asyncio
async def test_litellm_provider_truncates_to_max_results():
    """LiteLLM's SearXNG adapter ignores max_results and returns the engine's whole page."""
    many = {"results": [{"title": f"t{i}", "url": f"https://x.ch/{i}", "snippet": ""} for i in range(30)]}
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=many))) as c:
        provider = search.LiteLLMSearchProvider(client=c, base_url="http://gw", tool="t", backend="searxng", headers={})
        hits = await provider.search("q", search.SearchOptions(max_results=5))
    assert len(hits) == 5


@pytest.mark.asyncio
async def test_litellm_provider_error_is_safe():
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(401, text="bad key sk-1"))
    ) as c:
        provider = search.LiteLLMSearchProvider(client=c, base_url="http://gw", tool="t", backend="", headers={})
        with pytest.raises(search.SearchProviderError) as e:
            await provider.search("q", search.SearchOptions())
    assert "sk-1" not in str(e.value) and "401" in str(e.value)


@pytest.mark.asyncio
async def test_searxng_provider_against_recorded_response():
    recorded = json.loads((FIXTURES / "searxng_search_news.json").read_text())
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["params"] = dict(request.url.params)
        return httpx.Response(200, json=recorded)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = search.SearxngSearchProvider(client=client, base_url="http://searx:8080")
        hits = await provider.search(
            "swiss premiums", search.SearchOptions(freshness="month", language="de", news=True, sites=("nzz.ch",))
        )
    assert seen["params"]["q"] == "swiss premiums site:nzz.ch"
    assert seen["params"]["format"] == "json" and seen["params"]["categories"] == "news"
    assert "time_range" not in seen["params"]  # news relies on the engines' own dates
    assert hits[0].date == recorded["results"][0]["publishedDate"][:10]
    assert hits[0].snippet == recorded["results"][0]["content"].strip()


# --- passages -----------------------------------------------------------------------------

_FILLER_WEATHER = " ".join(["Das Wetter in Zürich bleibt neblig und kalt, am Wochenende wird Schnee erwartet."] * 6)
_FILLER_SPORT = " ".join(
    ["Im Sport gewinnt Ambri das Eishockey-Derby, der Ski-Weltcup in Lake Louise ist abgesagt."] * 6
)
_ARTICLE = f"""Musterkasse ernennt neuen CEO
Zürich, 20. November 2026 – Der Verwaltungsrat der Musterkasse hat Anna Muster zur neuen CEO ernannt.

{_FILLER_WEATHER}

Die Versicherung kämpft mit steigenden Prämien. Für 2027 steigen die Prämien der Grundversicherung um 5 Prozent.

{_FILLER_SPORT}

Kontakt und Impressum der Redaktion, Datenschutz, Cookies, Newsletter abonnieren."""


def test_select_passages_keeps_lead_and_relevant_drops_noise():
    sel = passages.select_passages("Musterkasse Prämien 2027", _ARTICLE, max_chars=400)
    joined = "\n".join(sel.passages)
    assert sel.matched
    assert "Musterkasse ernennt" in joined  # the lead
    assert "Prämien der Grundversicherung" in joined
    assert "Eishockey" not in joined and "Impressum" not in joined
    assert len(joined) <= 400 + 10


def test_prefix_stemming_matches_german_inflection():
    scores = passages.bm25_scores("Versicherungen Prämie", ["Die Versicherung erhöht die Prämien.", "Fussball."])
    assert scores[0] > 0 and scores[1] == 0


def test_no_match_returns_the_start_of_the_page():
    sel = passages.select_passages("quantum chromodynamics", _ARTICLE, max_chars=200)
    assert not sel.matched
    assert sel.passages and sel.passages[0].startswith("Musterkasse ernennt")


def test_budget_is_respected_for_one_huge_paragraph():
    text = "Musterkasse " + ("Prämien steigen stark. " * 400)
    sel = passages.select_passages("Musterkasse Prämien", text, max_chars=300)
    assert sum(len(p) for p in sel.passages) <= 301


def test_chunking_splits_long_paragraphs_on_sentences():
    para = " ".join(f"Satz {i} über Prämien." for i in range(300))
    chunks = passages.chunk_text(para, target_chars=500)
    assert len(chunks) > 5 and all(len(c) <= 600 for c in chunks)


@pytest.mark.asyncio
async def test_embedding_rerank_prefers_semantic_match_in_one_call():
    pages = [["Alpha unrelated words.", "CEO appointment at the insurer."], ["Beta text."]]
    lexical = [[0.5, 0.4], [0.1]]
    calls = []

    async def embed(texts):
        calls.append(texts)
        return [[1.0, 0.0]] + [[1.0, 0.0] if "CEO" in t else [0.0, 1.0] for t in texts[1:]]

    scores = await passages.rerank_with_embeddings("new chief executive", pages, lexical, embed)
    assert len(calls) == 1 and calls[0][0] == "new chief executive"
    assert scores[0][1] > scores[0][0]


# --- extraction ---------------------------------------------------------------------------

_HTML = """<html><head><title>Musterkasse ernennt neue CEO | Beispiel News</title>
<link rel="canonical" href="https://news.example/musterkasse-ceo">
<meta property="article:published_time" content="2026-11-20T08:00:00+01:00"></head>
<body><nav><a href="/">Home</a> <a href="/sport">Sport</a></nav>
<article><h1>Musterkasse ernennt neue CEO</h1>
<p>Der Verwaltungsrat der Musterkasse hat Anna Muster zur neuen CEO ernannt. Sie tritt ihr Amt im Februar 2027 an.</p>
<p>Die Versicherung kämpft mit steigenden Prämien. Für 2027 steigen die Prämien um 5 Prozent.</p>
</article><footer>Impressum Datenschutz</footer><script>var x = 1;</script></body></html>""".encode()


def test_extract_html_returns_text_title_date_canonical():
    doc = extract.extract_html(_HTML, "https://news.example/musterkasse-ceo?utm_source=x")
    assert "Anna Muster" in doc.text and "var x" not in doc.text and "Impressum" not in doc.text
    assert doc.date == "2026-11-20"
    assert doc.canonical_url == "https://news.example/musterkasse-ceo"
    assert doc.title and "Musterkasse" in doc.title


def test_extract_html_falls_back_on_pages_without_main_content():
    doc = extract.extract_html(
        b"<html><head><title>Liste</title></head><body><li>Eins</li></body></html>", "https://x.ch"
    )
    assert doc.title == "Liste"


def test_structured_publish_date_beats_a_date_in_the_url():
    """htmldate reads "…-01-12-2026-08-12-2026" in the URL as 12 August; the page's JSON-LD
    says it was published on 1 December. The page's own statement wins."""
    html = (
        '<html><head><title>Wochenvorschau</title><script type="application/ld+json">'
        '{"@type":"NewsArticle","datePublished":"2026-11-30T05:29:26.000Z","headline":"Wochenvorschau"}'
        "</script></head><body><article><p>"
        + "Die wichtigsten Wirtschafts- und Finanztermine der kommenden Woche im Überblick. " * 5
        + "</p></article></body></html>"
    ).encode()
    doc = extract.extract_html(html, "https://news.example/ticker/wochenvorschau-01-12-2026-08-12-2026")
    assert doc.date == "2026-11-30"


@pytest.mark.parametrize(
    ("markup", "expected"),
    [
        ('<meta property="article:published_time" content="2026-11-20T08:00:00+01:00">', "2026-11-20"),
        ('<meta content="2026-11-21" itemprop="datePublished">', "2026-11-21"),
        ('<time itemprop="datePublished" datetime="2026-11-22T10:00">22.11.</time>', "2026-11-22"),
        ("<p>no markup</p>", None),
    ],
)
def test_structured_published_date_forms(markup, expected):
    assert extract.structured_published_date(markup) == expected


def test_future_dates_are_dropped():
    assert extract._plausible("2099-01-01") is None
    assert extract._plausible("2026-11-30") == "2026-11-30"


def _minimal_pdf(text: str) -> bytes:
    """A one-page PDF with ``text`` in Helvetica, written by hand (no PDF writer dependency)."""
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Title (Quarterly report) /CreationDate (D:20261115090000Z) >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{o:010d} 00000 n \n".encode() for o in offsets)
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R /Info 6 0 R >>\nstartxref\n{xref}\n%%EOF".encode()
    return bytes(out)


def test_extract_pdf_text_title_date():
    doc = extract.extract_pdf(_minimal_pdf("Revenue grew 12 percent in Q3"))
    assert "Revenue grew 12 percent" in doc.text
    assert doc.title == "Quarterly report" and doc.date == "2026-11-15" and doc.kind == "pdf"


# --- the fetcher (MockTransport: no network) ----------------------------------------------


def _fetcher(handler, **settings) -> WebFetcher:
    return WebFetcher(FetchSettings(**settings), transport=httpx.MockTransport(handler))


def _html(body: bytes = _HTML, status: int = 200, **headers) -> httpx.Response:
    return httpx.Response(status, content=body, headers={"content-type": "text/html; charset=utf-8", **headers})


@pytest.mark.asyncio
async def test_fetch_returns_passages_title_date_and_canonical_url():
    def handler(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return _html()

    fetcher = _fetcher(handler)
    [page] = await fetcher.fetch(["https://news.example/musterkasse-ceo?utm_source=x"], "Prämien 2027", max_chars=600)
    assert page.status == "ok"
    assert page.date == "2026-11-20"
    assert page.final_url == "https://news.example/musterkasse-ceo"
    assert any("5 Prozent" in p for p in page.passages)
    assert sum(len(p) for p in page.passages) <= 600


@pytest.mark.asyncio
async def test_fetch_runs_urls_in_parallel():
    active = {"now": 0, "max": 0}

    async def handler(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        active["now"] += 1
        active["max"] = max(active["max"], active["now"])
        await asyncio.sleep(0.05)
        active["now"] -= 1
        return _html()

    fetcher = _fetcher(handler)
    urls = [f"https://site{i}.example/a" for i in range(5)]
    pages = await fetcher.fetch(urls, "Musterkasse", max_chars=300)
    assert [p.status for p in pages] == ["ok"] * 5
    assert active["max"] >= 4


@pytest.mark.asyncio
async def test_redirect_to_internal_address_is_refused():
    def handler(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(302, headers={"location": "http://169.254.169.254/latest/meta-data/"})

    [page] = await _fetcher(handler).fetch(["https://news.example/r"], "x", max_chars=300)
    assert page.status == "blocked"


@pytest.mark.asyncio
async def test_redirects_are_followed_and_capped():
    calls = []

    def handler(request):
        calls.append(str(request.url))
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        if request.url.path == "/start":
            return httpx.Response(301, headers={"location": "/final"})
        if request.url.path == "/final":
            return _html()
        return httpx.Response(302, headers={"location": request.url.path + "x"})

    fetcher = _fetcher(handler, max_redirects=3)
    ok, loop = await fetcher.fetch(["https://a.example/start", "https://b.example/loop"], "Prämien", max_chars=300)
    assert ok.status == "ok"
    assert loop.status == "error" and "redirects" in loop.note


@pytest.mark.asyncio
async def test_unsupported_type_and_oversize_are_refused():
    def handler(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        if request.url.path == "/img":
            return httpx.Response(200, content=b"\x89PNG", headers={"content-type": "image/png"})
        return httpx.Response(200, content=b"<p>" + b"x" * 5000 + b"</p>", headers={"content-type": "text/html"})

    img, big = await _fetcher(handler, max_bytes=1000).fetch(
        ["https://a.example/img", "https://a.example/big"], "x", max_chars=300
    )
    assert img.status == "unsupported" and "image/png" in img.note
    assert big.status == "unsupported"


@pytest.mark.asyncio
async def test_robots_disallow_is_honoured_and_cached():
    robots_calls = []

    def handler(request):
        if request.url.path == "/robots.txt":
            robots_calls.append(1)
            return httpx.Response(200, text="User-agent: Nannos-User\nDisallow: /private/\n")
        return _html()

    fetcher = _fetcher(handler)
    blocked, allowed = await fetcher.fetch(
        ["https://a.example/private/x", "https://a.example/public"], "Musterkasse", max_chars=300
    )
    assert blocked.status == "robots"
    assert allowed.status == "ok"
    await fetcher.fetch(["https://a.example/private/y"], "Musterkasse", max_chars=300)
    assert len(robots_calls) <= 2  # one per origin, cached (two only if the parallel lookups raced)


@pytest.mark.asyncio
async def test_robots_server_error_means_disallow():
    def handler(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(503)
        return _html()

    [page] = await _fetcher(handler).fetch(["https://a.example/x"], "x", max_chars=300)
    assert page.status == "robots"


@pytest.mark.asyncio
async def test_robots_can_be_switched_off():
    def handler(request):
        assert request.url.path != "/robots.txt"
        return _html()

    [page] = await _fetcher(handler, respect_robots=False).fetch(["https://a.example/x"], "x", max_chars=300)
    assert page.status == "ok"


@pytest.mark.asyncio
async def test_second_fetch_of_a_page_is_served_from_cache_with_a_new_question():
    hits = []

    def handler(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        hits.append(1)
        return _html()

    fetcher = _fetcher(handler)
    await fetcher.fetch(["https://news.example/a"], "Prämien", max_chars=300)
    [page] = await fetcher.fetch(["https://news.example/a"], "CEO Februar", max_chars=300)
    assert hits == [1]
    assert page.cached and any("Februar" in p for p in page.passages)


@pytest.mark.asyncio
async def test_slow_page_times_out_without_failing_the_others():
    async def handler(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        if request.url.host == "slow.example":
            await asyncio.sleep(2)
        return _html()

    slow, fast = await _fetcher(handler, timeout_seconds=0.2).fetch(
        ["https://slow.example/", "https://fast.example/"], "Musterkasse", max_chars=300
    )
    assert slow.status == "timeout" and fast.status == "ok"


@pytest.mark.asyncio
async def test_pdf_is_extracted():
    def handler(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(
            200,
            content=_minimal_pdf(
                "Revenue grew 12 percent in the third quarter, driven by advertising and subscriptions"
            ),
            headers={"content-type": "application/pdf"},
        )

    [page] = await _fetcher(handler).fetch(["https://ir.example/q3.pdf"], "revenue growth", max_chars=300)
    assert page.status == "ok" and page.date == "2026-11-15"
    assert any("12 percent" in p for p in page.passages)


@pytest.mark.asyncio
async def test_javascript_shell_is_reported_empty():
    def handler(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return _html(
            b"<html><head><title>MSN</title></head><body><div id=root></div><script>app()</script></body></html>"
        )

    [page] = await _fetcher(handler).fetch(["https://portal.example/a"], "Musterkasse", max_chars=300)
    assert page.status == "empty" and "JavaScript" in page.note and page.passages == []


@pytest.mark.asyncio
async def test_http_error_status_is_reported():
    def handler(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(403, text="denied", headers={"content-type": "text/html"})

    [page] = await _fetcher(handler).fetch(["https://paywall.example/"], "x", max_chars=300)
    assert page.status == "error" and "403" in page.note


# --- config + tool visibility -------------------------------------------------------------


def test_hidden_tools_follow_config():
    off = WebGroundingConfig(enabled=False)
    on = WebGroundingConfig(enabled=True)
    on_hide = WebGroundingConfig(enabled=True, hide_legacy_search=True)
    assert web_grounding.hidden_console_tools(off) == {"console_web_query", "console_web_fetch"}
    assert web_grounding.hidden_console_tools(on) == set()
    assert web_grounding.hidden_console_tools(on_hide) == {"console_web_search"}


@pytest.mark.asyncio
async def test_backend_is_read_from_the_gateway_when_not_configured():
    web_grounding._backend_cache.clear()
    resp = httpx.Response(200, json={"data": [{"search_tool_name": "web-search", "search_provider": "brave"}]})
    client = SimpleNamespace(get=AsyncMock(return_value=resp))
    with patch("console_backend.services.llm_gateway.gateway_client", return_value=client):
        cfg = WebGroundingConfig(enabled=True, search_backend="", search_tool="web-search")
        assert await web_grounding._gateway_search_backend(cfg) == "brave"
        assert await web_grounding._gateway_search_backend(cfg) == "brave"
    assert client.get.await_count == 1


@pytest.mark.asyncio
async def test_search_cache_shares_identical_queries():
    provider = _FakeProvider({"a": [{"title": "A", "url": "https://x.ch/1", "snippet": ""}]})
    provider.search = AsyncMock(wraps=provider.search)
    cfg = WebGroundingConfig(enabled=True, search_cache_ttl_seconds=60)
    web_grounding._search_caches.clear()
    _, c1 = await web_grounding.cached_search(cfg, provider, ["a"], search.SearchOptions())
    _, c2 = await web_grounding.cached_search(cfg, provider, ["A "], search.SearchOptions())
    assert (c1, c2) == (False, True) and provider.search.await_count == 1


# --- endpoints ----------------------------------------------------------------------------


def _req(headers: dict | None = None):
    return SimpleNamespace(headers=headers or {}, app=SimpleNamespace(state=SimpleNamespace()))


_USER = SimpleNamespace(sub="real-user", id="u-1")


@pytest.mark.asyncio
async def test_endpoints_answer_disabled_when_off():
    with patch.object(endpoint.config, "web_grounding", WebGroundingConfig(enabled=False)):
        q = await endpoint.web_query_mcp(_req(), endpoint.WebQueryRequest(queries=["a"]), db=None, user=_USER)
        f = await endpoint.web_fetch_mcp(
            _req(), endpoint.WebFetchRequest(urls=["https://x.ch"], question="abc"), db=None, user=_USER
        )
    assert "not enabled" in q.note and "not enabled" in f.note
    assert q.results == [] and f.pages == []


@pytest.mark.asyncio
async def test_query_endpoint_caps_queries_and_forwards_attribution():
    captured = {}

    async def fake_build(cfg, *, attribution=None):
        captured["attribution"] = attribution
        return _FakeProvider(
            {
                q: [{"title": q, "url": f"https://x.ch/{i}", "snippet": "s", "date": "2026-11-30"}]
                for i, q in enumerate(["q1", "q2", "q3"])
            }
        )

    header = json.dumps({"conversation_id": "conv-1", "user_sub": "spoofed"})
    cfg = WebGroundingConfig(enabled=True, max_queries=2, search_cache_ttl_seconds=0)
    with (
        patch.object(endpoint.config, "web_grounding", cfg),
        patch.object(endpoint, "build_search_provider", fake_build),
    ):
        out = await endpoint.web_query_mcp(
            _req({"x-nannos-context": header}),
            endpoint.WebQueryRequest(queries=["q1", "q2", "q3"], country="ch", language="DE"),
            db=None,
            user=_USER,
        )
    assert [r.title for r in out.results] == ["q1", "q2"]
    assert out.results[0].source == "x.ch" and out.results[0].date == "2026-11-30"
    assert "first 2 queries" in out.note
    assert captured["attribution"]["user_sub"] == "real-user"
    assert captured["attribution"]["conversation_id"] == "conv-1"


@pytest.mark.asyncio
async def test_query_endpoint_reports_unavailable_provider():
    async def broken(cfg, *, attribution=None):
        raise search.SearchProviderError("unknown WEB_SEARCH_PROVIDER 'x'")

    with (
        patch.object(endpoint.config, "web_grounding", WebGroundingConfig(enabled=True)),
        patch.object(endpoint, "build_search_provider", broken),
    ):
        out = await endpoint.web_query_mcp(_req(), endpoint.WebQueryRequest(queries=["a"]), db=None, user=_USER)
    assert out.note.startswith("Web search is unavailable")


@pytest.mark.asyncio
async def test_fetch_endpoint_caps_urls_and_shapes_pages():
    def handler(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return _html()

    fetcher = _fetcher(handler)
    cfg = WebGroundingConfig(enabled=True, fetch_max_urls=2)
    with patch.object(endpoint.config, "web_grounding", cfg), patch.object(endpoint, "get_fetcher", lambda c: fetcher):
        out = await endpoint.web_fetch_mcp(
            _req(),
            endpoint.WebFetchRequest(
                urls=["https://a.example/1", "https://a.example/1", "https://b.example/2", "https://c.example/3"],
                question="Prämien 2027",
                max_chars_per_url=500,
            ),
            db=None,
            user=_USER,
        )
    assert len(out.pages) == 2 and "first 2 URLs" in out.note
    assert out.pages[0].status == "ok" and out.pages[0].date == "2026-11-20"
    assert out.pages[0].final_url == "https://news.example/musterkasse-ceo"
