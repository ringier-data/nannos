"""Semantic search over catalog indexes: the one implementation behind ``console_catalog_search``.

A catalog's pages live in its own S3 Vectors index (``catalog-<id>``, written by
``sync.CatalogSyncPipeline``). A search embeds the query once with the query-role profile
of the default embedding model (the model the indexes were built with), asks every given
index for its nearest pages in parallel and merges them by distance.

Which catalogs a caller may search is the route's decision; this module searches the ids
it is given.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
from dataclasses import dataclass, field
from collections import Counter
from collections.abc import Awaitable, Callable
from typing import Any

from langchain_core.embeddings import Embeddings
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import config

logger = logging.getLogger(__name__)

#: Native Google Slides: the only pages an agent can rebuild as editable slides through the
#: Google Slides API (a .pptx or PDF page cannot). ``mime_type`` is filterable index metadata.
GOOGLE_SLIDES_MIME = "application/vnd.google-apps.presentation"
#: A hit's text is cut to this: a result list is for choosing pages, and it is re-read by
#: every later model call of the turn.
CONTENT_CHARS = 600
#: How long a thumbnail link works.
THUMBNAIL_URL_SECONDS = 3600

_AWS_REGION = os.environ.get("AWS_REGION", "eu-central-1")
_clients: dict[str, Any] = {}
_clients_lock = threading.Lock()


def _client(service: str) -> Any:
    """One boto3 client per service for the process. A client is thread-safe to use, but the
    default session is not safe to build clients on from several threads at once (the first
    search queries its catalogs in parallel), hence the lock."""
    if service not in _clients:
        with _clients_lock:
            if service not in _clients:
                import boto3

                _clients[service] = boto3.client(service, region_name=_AWS_REGION)
    return _clients[service]


@dataclass
class CatalogHit:
    catalog_id: str
    file_name: str
    folder_path: str
    document_summary: str
    mime_type: str
    page_number: int | None
    page_count: int | None
    title: str
    content: str
    distance: float
    source_ref: dict[str, Any]
    #: Where the page's preview image is stored; signed into ``thumbnail_url`` for the hits kept.
    thumbnail_key: str = ""
    thumbnail_url: str | None = None


@dataclass
class CatalogSearchRun:
    hits: list[CatalogHit] = field(default_factory=list)
    #: Catalogs whose index could not be queried (the search of the others still counts).
    failed_catalog_ids: list[str] = field(default_factory=list)
    #: Catalogs that have no index. The store gives the same answer for a vector bucket that
    #: does not exist, so the caller decides what it means: nothing indexed yet, or a fault.
    missing_catalog_ids: list[str] = field(default_factory=list)
    #: Fewer hits than asked although a catalog returned its whole candidate window: nearby
    #: slides were folded into their sections, and more sections may lie past the window.
    short_after_folding: bool = False


def _is_missing_index(error: Exception) -> bool:
    """Whether ``error`` says the index does not exist. A missing vector bucket is the same
    ``NotFoundException`` with the same message (checked against S3 Vectors, 2026-12-18)."""
    code = (getattr(error, "response", None) or {}).get("Error", {}).get("Code", "")
    return code in ("NotFoundException", "ResourceNotFoundException")


def _cap(text: str) -> str:
    return text if len(text) <= CONTENT_CHARS else text[: CONTENT_CHARS - 1].rstrip() + "…"


def _source_ref(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _thumbnail_url(key: str) -> str | None:
    if not key:
        return None
    try:
        return _client("s3").generate_presigned_url(
            "get_object",
            Params={"Bucket": config.catalog.thumbnails_s3_bucket, "Key": key},
            ExpiresIn=THUMBNAIL_URL_SECONDS,
        )
    except Exception:
        logger.warning("Could not sign a catalog thumbnail link", exc_info=True)
        return None


def _sign_thumbnails(hits: list[CatalogHit]) -> None:
    for hit in hits:
        hit.thumbnail_url = _thumbnail_url(hit.thumbnail_key)


class CatalogPagesError(RuntimeError):
    """The pages a search matched could not be read from Postgres (the vectors were queried)."""


@dataclass(frozen=True)
class PageRef:
    """What a vector names: the page it was embedded from."""

    catalog_id: str
    file_id: str
    page_key: str


@dataclass
class PageRow:
    """A page as Postgres holds it, everything a hit shows (``PageLoader``)."""

    catalog_id: str
    file_name: str
    folder_path: str
    document_summary: str
    mime_type: str
    page_number: int | None
    page_count: int | None
    title: str
    content: str
    source_ref: dict[str, Any]
    thumbnail_key: str = ""


#: Reads the pages a set of vectors name. Search shows a page as Postgres holds it now, so a page
#: that moved or was retitled since its vector was written is shown as it is; a page no longer
#: there (removed since) is left out.
PageLoader = Callable[[list[PageRef]], Awaitable[dict[PageRef, PageRow]]]


def _page_ref(catalog_id: str, vector: dict[str, Any]) -> PageRef | None:
    """The page a vector names: its file from metadata, its key from its id (``sync._vector_id``)."""
    meta = vector.get("metadata") or {}
    _, sep, page_key = str(vector.get("key") or "").rpartition("#page_")
    file_id = meta.get("file_id")
    if not sep or not page_key or not file_id:
        return None
    return PageRef(catalog_id=str(catalog_id), file_id=str(file_id), page_key=page_key)


def postgres_pages(db: AsyncSession) -> PageLoader:
    """The pages a search's vectors name, with their position and section, from Postgres."""

    async def load(refs: list[PageRef]) -> dict[PageRef, PageRow]:
        if not refs:
            return {}
        rows = (
            (
                await db.execute(
                    text("""
                    SELECT cf.catalog_id::text AS catalog_id, cp.file_id::text AS file_id, cp.page_key,
                           cp.page_number, cp.title, cp.text_content, cp.thumbnail_s3_key, cp.source_ref,
                           cp.section_key, cf.source_file_name, cf.folder_path, cf.mime_type, cf.page_count,
                           cf.summary
                    FROM unnest(CAST(:catalog_ids AS uuid[]), CAST(:file_ids AS uuid[]), CAST(:keys AS text[]))
                        AS h(catalog_id, file_id, page_key)
                    JOIN catalog_pages cp ON cp.file_id = h.file_id AND cp.page_key = h.page_key
                    JOIN catalog_files cf ON cf.id = cp.file_id AND cf.catalog_id = h.catalog_id
                """),
                    {
                        "catalog_ids": [r.catalog_id for r in refs],
                        "file_ids": [r.file_id for r in refs],
                        "keys": [r.page_key for r in refs],
                    },
                )
            )
            .mappings()
            .all()
        )
        sections = await _sections(db, {(r["file_id"], r["section_key"]) for r in rows if r["section_key"]})
        out: dict[PageRef, PageRow] = {}
        for r in rows:
            source_ref = dict(_source_ref(r["source_ref"]))
            section = sections.get((r["file_id"], r["section_key"])) if r["section_key"] else None
            if section is not None:
                source_ref["section"] = section
            out[PageRef(r["catalog_id"], r["file_id"], r["page_key"])] = PageRow(
                catalog_id=r["catalog_id"],
                file_name=r["source_file_name"] or "",
                folder_path=r["folder_path"] or "",
                document_summary=r["summary"] or "",
                mime_type=r["mime_type"] or "",
                page_number=r["page_number"],
                page_count=r["page_count"] or None,
                title=r["title"] or "",
                content=r["text_content"] or "",
                source_ref=source_ref,
                thumbnail_key=r["thumbnail_s3_key"] or "",
            )
        return out

    return load


#: A section's visible slides in deck order, as a column expression for a query whose ``s`` is a
#: catalog_sections row: a JSON array of ``{"slide_index", "page_object_id", "title"}`` (one element
#: per slide, so a position, its id and its title cannot come apart), or NULL for a section with none. An untitled slide
#: (its title is the extraction's fallback "Slide <n>", a counter) shows its text's first line. The order is total:
#: page_number is not unique (pages trade numbers within a sync), so page_key breaks ties. A page
#: without a deck position (indexed before positions were recorded) is left out.
SECTION_SLIDES_SQL = """(
    SELECT jsonb_agg(
               jsonb_build_object(
                   'slide_index', (p.source_ref->>'slide_index')::int,
                   'page_object_id', p.source_ref->>'page_object_id',
                   'title', CASE WHEN COALESCE(p.title, '') ~ '^Slide [0-9]+$'
                                 THEN left(split_part(COALESCE(p.text_content, ''), E'\n', 1), 80)
                                 ELSE COALESCE(p.title, '') END
               )
               ORDER BY p.page_number, p.page_key
           )
    FROM catalog_pages p
    WHERE p.file_id = s.file_id AND p.section_key = s.section_key AND p.source_ref ? 'slide_index'
)"""


def section_slides(raw: Any) -> list[dict[str, Any]]:
    """``SECTION_SLIDES_SQL``'s value as a list of ``{"slide_index", "page_object_id", "title"}``."""
    if isinstance(raw, str):
        raw = json.loads(raw)
    return list(raw or [])


async def _sections(db: AsyncSession, wanted: set[tuple[str, str]]) -> dict[tuple[str, str], dict[str, Any]]:
    """Each wanted section as a hit shows it: title, divider id, and its visible slides' deck
    positions and ids in order (the divider's first, unless it is hidden). Read from the deck's pages."""
    if not wanted:
        return {}
    pairs = sorted(wanted)
    rows = (
        (
            await db.execute(
                text(f"""
                SELECT s.file_id::text AS file_id, s.section_key, s.title,
                       {SECTION_SLIDES_SQL} AS slides
                FROM unnest(CAST(:file_ids AS uuid[]), CAST(:keys AS text[])) AS q(file_id, section_key)
                JOIN catalog_sections s ON s.file_id = q.file_id AND s.section_key = q.section_key
            """),
                {"file_ids": [f for f, _ in pairs], "keys": [k for _, k in pairs]},
            )
        )
        .mappings()
        .all()
    )
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for r in rows:
        slides = section_slides(r["slides"])
        out[(r["file_id"], r["section_key"])] = {
            "title": r["title"],
            "start_page_object_id": r["section_key"],
            "slide_indices": [slide["slide_index"] for slide in slides],
            "slide_ids": [slide.get("page_object_id") or "" for slide in slides],
        }
    return out


def _query_index(
    catalog_id: str, vector: list[float], top_k: int, slides_only: bool, file_ids: list[str] | None = None
) -> list[dict[str, Any]]:
    request: dict[str, Any] = {
        "vectorBucketName": config.catalog.vector_bucket_name,
        "indexName": f"catalog-{catalog_id}",
        "topK": top_k,
        "queryVector": {"float32": vector},
        "returnMetadata": True,
        "returnDistance": True,
    }
    clauses: list[dict[str, Any]] = []
    if slides_only:
        clauses.append({"mime_type": GOOGLE_SLIDES_MIME})
    if file_ids is not None:
        clauses.append({"file_id": {"$in": file_ids}})
    if clauses:
        request["filter"] = clauses[0] if len(clauses) == 1 else {"$and": clauses}
    return _client("s3vectors").query_vectors(**request)["vectors"]


#: Nearest pages fetched per catalog for each result asked for: several hits of one section are
#: folded into one result, so more are fetched to fill ``top_k`` with different sections.
_CANDIDATES_PER_RESULT = 3
_MAX_CANDIDATES = 100


def _one_per_section(hits: list[tuple[PageRef, "CatalogHit"]]) -> list["CatalogHit"]:
    """``hits`` (nearest first) with each deck section kept once, as its nearest hit; that hit's
    ``source_ref.section`` lists every slide of the section that matched, in deck order, as
    ``matched_slide_indices`` and the slide ids beside them, ``matched_slide_ids``. Hits outside a
    section are kept as they are."""
    kept: list[CatalogHit] = []
    by_section: dict[tuple[str, str], CatalogHit] = {}
    matched: dict[tuple[str, str], dict[int, str]] = {}
    for ref, hit in hits:
        section = hit.source_ref.get("section") if isinstance(hit.source_ref, dict) else None
        key = section.get("start_page_object_id") if isinstance(section, dict) else None
        if not key:
            kept.append(hit)
            continue
        index = hit.source_ref.get("slide_index")
        if index is not None:
            matched.setdefault((ref.file_id, key), {})[index] = hit.source_ref.get("page_object_id") or ""
        if (ref.file_id, key) not in by_section:
            hit.source_ref = {**hit.source_ref, "section": dict(section)}
            by_section[(ref.file_id, key)] = hit
            kept.append(hit)
    for group, hit in by_section.items():
        slides = sorted(matched.get(group, {}).items())
        hit.source_ref["section"]["matched_slide_indices"] = [index for index, _ in slides]
        hit.source_ref["section"]["matched_slide_ids"] = [slide_id for _, slide_id in slides]
    return kept


async def search_catalogs(
    query: str,
    catalog_ids: list[str],
    *,
    embeddings: Embeddings,
    pages: PageLoader,
    top_k: int = 10,
    slides_only: bool = False,
    thumbnails: bool = False,
    file_ids: dict[str, list[str]] | None = None,
) -> CatalogSearchRun:
    """The ``top_k`` pages nearest to ``query`` across ``catalog_ids``, nearest first.

    ``embeddings`` must be the query-role embeddings of the model the indexes were built
    with. ``pages`` reads what each hit shows (``postgres_pages`` in production): a vector holds
    only its embedding and identity. A catalog without an index contributes nothing and is reported in
    ``missing_catalog_ids``; one whose index cannot be queried in ``failed_catalog_ids``.
    ``thumbnails`` signs a preview link per hit (see :data:`THUMBNAIL_URL_SECONDS`): a link
    anyone holding it can open, and close to 2,000 characters each, so only on request.
    ``file_ids`` limits each catalog to the given files (catalog id -> file ids); a catalog not in
    it is not queried. Several hits of one deck section count as one result (``_one_per_section``).
    Raises ``CatalogPagesError`` when the matched pages cannot be read, and the embedding call's
    own error when the query cannot be embedded.
    """
    if not catalog_ids:
        return CatalogSearchRun()
    # to_thread copies the context, so the caller's attribution scope reaches the gateway call.
    if file_ids is not None:
        catalog_ids = [cid for cid in catalog_ids if file_ids.get(cid)]
        if not catalog_ids:
            return CatalogSearchRun()
    vector = await asyncio.to_thread(embeddings.embed_query, query)
    candidates = min(top_k * _CANDIDATES_PER_RESULT, _MAX_CANDIDATES)
    answers = await asyncio.gather(
        *(
            asyncio.to_thread(
                _query_index, cid, vector, candidates, slides_only, None if file_ids is None else file_ids[cid]
            )
            for cid in catalog_ids
        ),
        return_exceptions=True,
    )

    run = CatalogSearchRun()
    matched: list[tuple[PageRef, float]] = []
    for catalog_id, answer in zip(catalog_ids, answers):
        if isinstance(answer, BaseException):
            if isinstance(answer, Exception) and _is_missing_index(answer):
                run.missing_catalog_ids.append(catalog_id)
                continue
            logger.warning("Catalog search failed for catalog %s: %s", catalog_id, answer)
            run.failed_catalog_ids.append(catalog_id)
            continue
        for vector in answer:
            ref = _page_ref(catalog_id, vector)
            if ref is not None:
                matched.append((ref, float(vector.get("distance") or 0.0)))

    try:
        rows = await pages([ref for ref, _ in matched])
    except Exception as e:
        raise CatalogPagesError("the matching pages could not be read") from e
    dropped = Counter(ref.catalog_id for ref, _ in matched if ref not in rows)
    for catalog_id, count in dropped.items():
        # A vector whose page is gone: removed since, or its vector outlived a failed delete.
        logger.warning("Catalog search dropped %d hits of catalog %s: their pages are gone", count, catalog_id)
    found = [
        (
            ref,
            CatalogHit(
                catalog_id=row.catalog_id,
                file_name=row.file_name,
                folder_path=row.folder_path,
                document_summary=row.document_summary,
                mime_type=row.mime_type,
                page_number=row.page_number,
                page_count=row.page_count,
                title=row.title,
                content=_cap(row.content),
                distance=distance,
                source_ref=row.source_ref,
                thumbnail_key=row.thumbnail_key,
            ),
        )
        for ref, distance in matched
        if (row := rows.get(ref)) is not None
    ]
    # Cosine distance: lower is nearer.
    found.sort(key=lambda pair: pair[1].distance)
    run.hits = _one_per_section(found)[:top_k]
    window_full = any(not isinstance(a, BaseException) and len(a) >= candidates for a in answers)
    run.short_after_folding = len(run.hits) < top_k and window_full and len(run.hits) < len(found)
    if thumbnails:
        # Off the event loop: building the S3 client and refreshing credentials both block.
        await asyncio.to_thread(_sign_thumbnails, run.hits)
    return run
