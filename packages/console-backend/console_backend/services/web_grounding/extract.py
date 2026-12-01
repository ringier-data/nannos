"""Main-content extraction for fetched pages: HTML via trafilatura, PDF via pypdf.

trafilatura (Apache-2.0) scores best of the open-source extractors on its own 2026
benchmark and returns the metadata a dated citation needs: title, publication date (through
htmldate) and the page's canonical URL. Extraction is CPU-bound (tens of milliseconds per
page), so callers run it in a worker thread.

JavaScript-only pages come back empty here; rendering them needs a browser, which is a
separate service with its own egress policy (see the web-grounding note), not part of the
backend image.
"""

from __future__ import annotations

import io
import logging
import re
from dataclasses import dataclass

logger = logging.getLogger(__name__)

#: Pages beyond this are cut before extraction; a news article is far below it.
MAX_PDF_PAGES = 40


@dataclass
class ExtractedDocument:
    text: str
    title: str | None = None
    date: str | None = None  # ISO date
    canonical_url: str | None = None
    kind: str = "html"


def extract_html(html: bytes | str, url: str) -> ExtractedDocument:
    import trafilatura

    doc = trafilatura.bare_extraction(
        html,
        url=url,
        with_metadata=True,
        include_comments=False,
        include_tables=True,
        include_links=False,
        include_images=False,
        favor_recall=True,
    )
    if doc is None or not (getattr(doc, "text", None) or "").strip():
        return ExtractedDocument(text=_fallback_text(html), title=_fallback_title(html))
    date = structured_published_date(html) or getattr(doc, "date", None)
    return ExtractedDocument(
        text=doc.text,
        title=getattr(doc, "title", None),
        date=_plausible(date),
        canonical_url=getattr(doc, "url", None),
    )


# The page's own statement of when it was published, in the markup publishers fill for
# search engines: JSON-LD ``datePublished``, Open Graph / article meta tags, a ``<time>`` or
# element carrying ``datePublished``. Checked before trafilatura's date because htmldate
# prefers a date in the URL, and "…-01-12-2026-08-12-2026" (a week-ahead calendar published
# on 1 December) reads as 12 August.
_STRUCTURED_DATE = [
    re.compile(r'"datePublished"\s*:\s*"(\d{4}-\d{2}-\d{2})'),
    re.compile(
        r'<meta[^>]+(?:property|name|itemprop)=["\'](?:article:published_time|og:published_time|datePublished|'
        r'pubdate|publishdate|date|dc\.date|dcterms\.created)["\'][^>]*content=["\'](\d{4}-\d{2}-\d{2})',
        re.I,
    ),
    re.compile(
        r'<meta[^>]+content=["\'](\d{4}-\d{2}-\d{2})[^"\']*["\'][^>]+(?:property|name|itemprop)=["\']'
        r"(?:article:published_time|og:published_time|datePublished)",
        re.I,
    ),
    re.compile(r'<[^>]+(?:itemprop|property)=["\']datePublished["\'][^>]*datetime=["\'](\d{4}-\d{2}-\d{2})', re.I),
    re.compile(r'<[^>]+datetime=["\'](\d{4}-\d{2}-\d{2})[^>]*(?:itemprop|property)=["\']datePublished', re.I),
]


def structured_published_date(html: bytes | str) -> str | None:
    head = (html.decode("utf-8", "ignore") if isinstance(html, bytes) else html)[:400_000]
    for pattern in _STRUCTURED_DATE:
        m = pattern.search(head)
        if m:
            return m.group(1)
    return None


def _plausible(value: str | None) -> str | None:
    """An ISO date that is not in the future (a misread date is worse than none)."""
    from datetime import UTC, date, datetime, timedelta

    if not value or not re.match(r"\d{4}-\d{2}-\d{2}", value):
        return None
    try:
        d = date.fromisoformat(value[:10])
    except ValueError:
        return None
    if d > datetime.now(UTC).date() + timedelta(days=1) or d.year < 1995:
        return None
    return d.isoformat()


def _fallback_text(html: bytes | str) -> str:
    """Visible text of a page trafilatura found no main content in (a listing page, a short
    notice). Scripts and styles dropped; better than nothing for a question-focused pick."""
    try:
        import lxml.html

        tree = lxml.html.fromstring(html)
        for bad in tree.xpath("//script|//style|//noscript|//template"):
            bad.drop_tree()
        text = tree.text_content()
    except Exception:  # malformed markup: give up on this page, not on the call
        return ""
    return "\n".join(line.strip() for line in text.splitlines() if line.strip())


def _fallback_title(html: bytes | str) -> str | None:
    raw = html.decode("utf-8", "ignore") if isinstance(html, bytes) else html
    m = re.search(r"<title[^>]*>(.*?)</title>", raw, re.I | re.S)
    return re.sub(r"\s+", " ", m.group(1)).strip() if m else None


def extract_pdf(data: bytes) -> ExtractedDocument:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    pages = []
    for page in reader.pages[:MAX_PDF_PAGES]:
        try:
            pages.append(page.extract_text() or "")
        except Exception:  # one broken page must not lose the document
            pages.append("")
    title = None
    date = None
    try:
        meta = reader.metadata
        if meta:
            title = (meta.title or "").strip() or None
            created = meta.creation_date
            date = _plausible(created.date().isoformat()) if created else None
    except Exception:
        logger.debug("pdf metadata unreadable", exc_info=True)
    text = "\n\n".join(p.strip() for p in pages if p.strip())
    return ExtractedDocument(text=text, title=title, date=date, kind="pdf")


def extract_plain(data: bytes, charset: str | None) -> ExtractedDocument:
    return ExtractedDocument(text=data.decode(charset or "utf-8", "replace"), kind="text")
