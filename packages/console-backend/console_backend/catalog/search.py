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
from typing import Any

from langchain_core.embeddings import Embeddings

from ..config import config

logger = logging.getLogger(__name__)

#: Native Google Slides: the only pages an agent can rebuild as editable slides through the
#: Google Slides API (a .pptx or PDF page cannot). ``mime_type`` is filterable index metadata.
GOOGLE_SLIDES_MIME = "application/vnd.google-apps.presentation"
#: The metadata key ``AmazonS3Vectors`` keeps a document's text under (the contextualised page).
_PAGE_CONTENT_KEY = "_page_content"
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


def _int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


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


def _hit(catalog_id: str, vector: dict[str, Any]) -> CatalogHit:
    meta = vector.get("metadata") or {}
    return CatalogHit(
        catalog_id=str(meta.get("catalog_id") or catalog_id),
        file_name=meta.get("source_file_name") or "",
        folder_path=meta.get("folder_path") or "",
        document_summary=meta.get("document_summary") or "",
        mime_type=meta.get("mime_type") or "",
        page_number=_int(meta.get("page_number")),
        page_count=_int(meta.get("page_count")) or None,
        title=meta.get("title") or "",
        # The page's own text; the contextualised text repeats the file, summary and title.
        content=_cap(meta.get("content") or meta.get(_PAGE_CONTENT_KEY) or ""),
        distance=float(vector.get("distance") or 0.0),
        source_ref=_source_ref(meta.get("source_ref")),
        thumbnail_key=meta.get("thumbnail_s3_key") or "",
    )


def _query_index(catalog_id: str, vector: list[float], top_k: int, slides_only: bool) -> list[dict[str, Any]]:
    request: dict[str, Any] = {
        "vectorBucketName": config.catalog.vector_bucket_name,
        "indexName": f"catalog-{catalog_id}",
        "topK": top_k,
        "queryVector": {"float32": vector},
        "returnMetadata": True,
        "returnDistance": True,
    }
    if slides_only:
        request["filter"] = {"mime_type": GOOGLE_SLIDES_MIME}
    return _client("s3vectors").query_vectors(**request)["vectors"]


async def search_catalogs(
    query: str,
    catalog_ids: list[str],
    *,
    embeddings: Embeddings,
    top_k: int = 10,
    slides_only: bool = False,
    thumbnails: bool = False,
) -> CatalogSearchRun:
    """The ``top_k`` pages nearest to ``query`` across ``catalog_ids``, nearest first.

    ``embeddings`` must be the query-role embeddings of the model the indexes were built
    with. A catalog without an index contributes nothing and is reported in
    ``missing_catalog_ids``; one whose index cannot be queried in ``failed_catalog_ids``.
    ``thumbnails`` signs a preview link per hit (see :data:`THUMBNAIL_URL_SECONDS`): a link
    anyone holding it can open, and close to 2,000 characters each, so only on request.
    Raises only when the query cannot be embedded.
    """
    if not catalog_ids:
        return CatalogSearchRun()
    # to_thread copies the context, so the caller's attribution scope reaches the gateway call.
    vector = await asyncio.to_thread(embeddings.embed_query, query)
    answers = await asyncio.gather(
        *(asyncio.to_thread(_query_index, cid, vector, top_k, slides_only) for cid in catalog_ids),
        return_exceptions=True,
    )

    run = CatalogSearchRun()
    found: list[CatalogHit] = []
    for catalog_id, answer in zip(catalog_ids, answers):
        if isinstance(answer, BaseException):
            if isinstance(answer, Exception) and _is_missing_index(answer):
                run.missing_catalog_ids.append(catalog_id)
                continue
            logger.warning("Catalog search failed for catalog %s: %s", catalog_id, answer)
            run.failed_catalog_ids.append(catalog_id)
            continue
        found.extend(_hit(catalog_id, vector) for vector in answer)

    # Cosine distance: lower is nearer.
    found.sort(key=lambda hit: hit.distance)
    run.hits = found[:top_k]
    if thumbnails:
        # Off the event loop: building the S3 client and refreshing credentials both block.
        await asyncio.to_thread(_sign_thumbnails, run.hits)
    return run
