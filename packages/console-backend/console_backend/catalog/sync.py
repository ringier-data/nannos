"""Catalog sync pipeline — orchestrates file extraction, thumbnail upload, and indexing.

Full sync:
  1. Create sync job (status=running)
  2. List files from source adapter
  3. For each file (concurrent, bounded): extract pages, upload thumbnails, generate summary, upsert DB records
  4. Two-pass contextualization: document summary → contextualized page content
  5. Index pages into vector store
  6. Remove deleted files and their pages
  7. Complete sync job

Performance:
  - Files processed concurrently (bounded by RENDER_SLIDE_BUDGET weighted semaphore)
  - Thumbnails fetched & uploaded concurrently (THUMB_CONCURRENCY)
  - Content hashes checked in batch (single query per file)
  - All external calls have retry with exponential backoff
  - PDF/Docs thumbnails: download once, render all pages from cached bytes

Incremental sync:
  Same as full sync but uses adapter.detect_changes() to only process changed files.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import random
import re
import time
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any, Awaitable, Callable, TypeVar
from uuid import uuid4

import aiobotocore.session
from langchain_core.documents import Document
from langchain_core.vectorstores import VectorStore
from ringier_a2a_sdk.embeddings import GatewayEmbeddings
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..catalog.adapters.base import CatalogSourceAdapter, ExtractedPage, ExtractionResourceError, SourceFile
from ..catalog.adapters.google_drive import (
    SECTION,
    _PPTX_THUMBNAILS_ENABLED,
    GOOGLE_SLIDES_MIME,
    PPTX_MIME,
    ExportTimeoutError,
)
from ..catalog.executor import get_io_executor
from ..services.llm_gateway import gateway_chat
from ..catalog.task_queue import (
    FileTaskPayload,
    FileTaskProcessor,
    FileTaskResult,
    InMemoryFileTaskProcessor,
)
from ..catalog.vectorstore.factory import CatalogVectorStoreFactory
from ..catalog.vectorstore.s3_vectors import IMAGE_METADATA_KEY
from ..config import config

if TYPE_CHECKING:
    from ..services.llm_cost_tracking import InternalCostLogger

logger = logging.getLogger(__name__)

_AWS_REGION = os.environ.get("AWS_REGION", "eu-central-1")

# --- Concurrency limits ---
THUMB_CONCURRENCY = int(os.environ.get("CATALOG_THUMB_CONCURRENCY", "10"))
# Slide-weighted budget for file processing.  Each file consumes its page
# count from this budget — many small decks can run in parallel, while a
# single very large deck runs alone.  Gates the entire heavy pipeline
# (extraction + summarization + thumbnail render + indexing).  Choose this
# so the worst-case total live set fits comfortably in the pod's memory
# limit (e.g. 100 slides at ~10 MB peak each ≈ 1 GB).
RENDER_SLIDE_BUDGET = int(os.environ.get("CATALOG_RENDER_SLIDE_BUDGET", "100"))

# --- Memory instrumentation ---
# Set CATALOG_LOG_MEMORY=1 to log RSS at key pipeline stages.
_LOG_MEMORY = os.environ.get("CATALOG_LOG_MEMORY", "0") == "1"


def _log_memory(stage: str, detail: str = "") -> None:
    """Log current process RSS and total cgroup memory for memory debugging.

    Reads /proc/self/status (Python-process VmRSS) and the cgroup memory
    counter (all processes in the container, including pdftoppm / soffice
    subprocesses) on Linux. Silent no-op on other platforms.
    Enabled only when CATALOG_LOG_MEMORY=1 to avoid log noise.
    """
    if not _LOG_MEMORY:
        return
    try:
        rss_mb: int | None = None
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    rss_mb = int(line.split()[1]) // 1024
                    break

        # Try cgroup v2 first, fall back to v1.
        cgroup_mb: int | None = None
        for cgroup_path in (
            "/sys/fs/cgroup/memory.current",
            "/sys/fs/cgroup/memory/memory.usage_in_bytes",
        ):
            try:
                with open(cgroup_path) as f:
                    cgroup_mb = int(f.read().strip()) // (1024 * 1024)
                break
            except OSError:
                pass

        if rss_mb is not None:
            parts = [f"RSS={rss_mb} MB"]
            if cgroup_mb is not None:
                parts.append(f"CGROUP={cgroup_mb} MB")
            mem_str = ", ".join(parts)
            if detail:
                logger.info("MEM[%s] %s: %s", stage, detail, mem_str)
            else:
                logger.info("MEM[%s]: %s", stage, mem_str)
    except Exception:
        pass


# --- File size limits ---
# Files exceeding these limits are marked as "skipped" and not processed.
# The size limit is for files the sync downloads (.pptx, PDF). Drive reports a size for
# Google-native files too, but those are read through the Slides API or exported, so their
# stored size (images included: a 535-slide deck is ~400 MB) says nothing about the work.
MAX_FILE_SIZE_MB = int(os.environ.get("CATALOG_MAX_FILE_SIZE_MB", "100"))
MAX_PAGE_COUNT = int(os.environ.get("CATALOG_MAX_PAGE_COUNT", "500"))
#: Native Google Slides: text comes from one Slides API read and thumbnails slide by slide, so a
#: large master deck (500+ slides) is indexable where a PDF of that size would not be.
MAX_SLIDES_PAGE_COUNT = int(os.environ.get("CATALOG_MAX_SLIDES_PAGE_COUNT", "1000"))


def _page_limit(mime_type: str) -> int:
    return MAX_SLIDES_PAGE_COUNT if mime_type == GOOGLE_SLIDES_MIME else MAX_PAGE_COUNT


def _size_limit_error(file: SourceFile) -> str | None:
    """Why ``file`` is too large to sync, or None. Native Slides have none: they are read through the
    Slides API. A Google Doc keeps it: it is exported as PDF, which Drive caps."""
    raw_size = file.metadata.get("size")
    if raw_size is None or file.mime_type == GOOGLE_SLIDES_MIME:
        return None
    size_mb = int(raw_size) / (1024 * 1024)
    if size_mb > MAX_FILE_SIZE_MB:
        return f"File size {size_mb:.0f} MB exceeds limit of {MAX_FILE_SIZE_MB} MB"
    return None


# Budget floor for unknown files (prev_page_count=0).  With budget=100 and
# floor=50, at most 2 unknown files run concurrently, bounding the worst-case
# memory when page counts are unknown (before the first extract completes).
# After extract, upgrade() adjusts the hold to the real page count.
_BUDGET_FLOOR = int(os.environ.get("CATALOG_BUDGET_FLOOR", "50"))

# --- Retry configuration ---
MAX_RETRIES = 3
RETRY_BASE_DELAY = 1.0  # seconds
RETRY_MAX_DELAY = 30.0  # seconds


class _WeightedSemaphore:
    """FIFO weighted semaphore with two-tier priority.

    Each ``acquire(weight)`` removes ``weight`` units from a fixed
    ``capacity``.  If ``weight`` exceeds the capacity it is capped, so a
    single oversized job runs alone (no other waiters can be granted
    while it holds the full budget).

    Two priority tiers:
    - **High** (upgrade waiters): served first when budget is released.
    - **Normal** (initial-acquire waiters): served only after all
      high-priority waiters that can be satisfied are granted.

    This prevents priority inversion where new tasks steal budget from
    tasks that already have pages in memory and need to upgrade.
    """

    def __init__(self, capacity: int) -> None:
        self._capacity = max(1, capacity)
        self._available = self._capacity
        # Normal-priority queue (initial acquires)
        self._waiters: deque[tuple[int, asyncio.Future[None]]] = deque()
        # High-priority queue (upgrades — served first)
        self._upgrade_waiters: deque[tuple[int, asyncio.Future[None]]] = deque()

    @property
    def capacity(self) -> int:
        return self._capacity

    @property
    def available(self) -> int:
        return self._available

    async def acquire(self, weight: int) -> int:
        """Acquire ``weight`` units (capped at capacity).  Normal priority.

        Returns the number of units actually held — callers must pass
        the same value back to :meth:`release`.
        """
        effective = max(1, min(int(weight), self._capacity))
        # Fast path: room is available and no higher-priority or same-priority waiter is queued.
        if not self._upgrade_waiters and not self._waiters and self._available >= effective:
            self._available -= effective
            return effective
        loop = asyncio.get_event_loop()
        fut: asyncio.Future[None] = loop.create_future()
        entry = (effective, fut)
        self._waiters.append(entry)
        try:
            await fut
        except BaseException:
            if entry in self._waiters:
                self._waiters.remove(entry)
            elif fut.done() and not fut.cancelled():
                self.release(effective)
            self._wake_waiters()
            raise
        return effective

    async def _acquire_priority(self, weight: int) -> int:
        """Acquire ``weight`` units with HIGH priority (upgrade path)."""
        effective = max(1, min(int(weight), self._capacity))
        # Fast path: no upgrade waiter ahead of us and budget available.
        if not self._upgrade_waiters and self._available >= effective:
            self._available -= effective
            return effective
        loop = asyncio.get_event_loop()
        fut: asyncio.Future[None] = loop.create_future()
        entry = (effective, fut)
        self._upgrade_waiters.append(entry)
        try:
            await fut
        except BaseException:
            if entry in self._upgrade_waiters:
                self._upgrade_waiters.remove(entry)
            elif fut.done() and not fut.cancelled():
                self.release(effective)
            self._wake_waiters()
            raise
        return effective

    def release(self, weight: int) -> None:
        self._available += weight
        if self._available > self._capacity:
            self._available = self._capacity
        self._wake_waiters()

    def adjust_down(self, current_held: int, new_weight: int) -> int:
        """Release excess budget immediately (non-blocking).

        Only decreases the hold — if *new_weight* >= *current_held*, the
        hold is unchanged.  Returns the new held amount.
        """
        effective_new = max(1, min(int(new_weight), self._capacity))
        if effective_new < current_held:
            self.release(current_held - effective_new)
            return effective_new
        return current_held

    async def upgrade(self, current_held: int, new_weight: int) -> int:
        """Resize hold to *new_weight*, blocking with HIGH priority if more needed.

        If *new_weight* <= *current_held*, releases the excess (non-blocking).
        If *new_weight* > *current_held*, enqueues itself in the high-priority
        queue FIRST, then releases the current hold.  This guarantees that when
        release triggers _wake_waiters(), this upgrade entry is visible and
        will be served before any normal-priority waiter.

        High priority ensures that freed units flow to upgrading tasks (which
        already have pages in memory) before new tasks that haven't started
        extraction yet.  This prevents unbounded pile-up.

        Deadlock-free because:
        - Release-after-enqueue ensures units circulate among upgraders.
        - High-priority queue ensures upgraders are served before new entrants.
        - At least one upgrader can always be satisfied (FIFO within tier).

        Returns the new held amount (equal to min(new_weight, capacity)).
        """
        effective_new = max(1, min(int(new_weight), self._capacity))
        if effective_new <= current_held:
            if effective_new < current_held:
                self.release(current_held - effective_new)
            return effective_new

        # Enqueue in the high-priority queue BEFORE releasing current hold.
        # This ensures _wake_waiters() (triggered by release below) sees
        # this entry and serves it before any normal-priority waiter.
        loop = asyncio.get_event_loop()
        fut: asyncio.Future[None] = loop.create_future()
        entry = (effective_new, fut)
        self._upgrade_waiters.append(entry)

        # Now release — _wake_waiters() will try to grant us immediately
        # if enough budget is available after release.
        self.release(current_held)

        try:
            await fut
        except BaseException:
            if entry in self._upgrade_waiters:
                self._upgrade_waiters.remove(entry)
            elif fut.done() and not fut.cancelled():
                self.release(effective_new)
            self._wake_waiters()
            raise
        return effective_new

    def _wake_waiters(self) -> None:
        """Grant budget to waiters: upgrade (high-priority) first, then normal.

        STRICT PRIORITY: if any unsatisfied upgrade waiter exists, normal
        waiters are completely blocked — even if enough budget is available
        for them.  This prevents new files from entering the pipeline while
        existing files are waiting to upgrade after extraction.
        """
        # Serve upgrade waiters first (FIFO within tier)
        while self._upgrade_waiters:
            head_weight, head_fut = self._upgrade_waiters[0]
            if head_fut.done():
                self._upgrade_waiters.popleft()
                continue
            if self._available < head_weight:
                # Can't satisfy the head upgrade waiter — block ALL normal waiters too.
                return
            self._upgrade_waiters.popleft()
            self._available -= head_weight
            head_fut.set_result(None)
        # Only serve normal waiters when NO upgrade waiters are pending.
        while self._waiters:
            head_weight, head_fut = self._waiters[0]
            if head_fut.done():
                self._waiters.popleft()
                continue
            if self._available < head_weight:
                break
            self._waiters.popleft()
            self._available -= head_weight
            head_fut.set_result(None)

    @asynccontextmanager
    async def slot(self, weight: int):
        held = await self.acquire(weight)
        try:
            yield held
        finally:
            self.release(held)


class FileSkippedError(Exception):
    """Raised when a file exceeds hard limits and should be marked as skipped."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


_T = TypeVar("_T")


async def _retry_async(
    coro_factory: Any,
    *,
    max_retries: int = MAX_RETRIES,
    base_delay: float = RETRY_BASE_DELAY,
    max_delay: float = RETRY_MAX_DELAY,
    operation: str = "operation",
) -> _T:  # type: ignore[type-var]
    """Retry an async operation with exponential backoff and jitter.

    Args:
        coro_factory: A callable that returns a new coroutine each call.
        max_retries: Maximum number of retry attempts.
        base_delay: Initial delay in seconds.
        max_delay: Maximum delay in seconds.
        operation: Description for logging.
    """
    for attempt in range(max_retries + 1):
        try:
            return await coro_factory()
        except (ExportTimeoutError, ExtractionResourceError):
            # These are structural failures — retrying the same file won't help.
            raise
        except Exception:
            if attempt == max_retries:
                raise
            delay = min(base_delay * (2**attempt), max_delay)
            jitter = random.uniform(0, delay * 0.5)
            total_delay = delay + jitter
            logger.warning(
                "Retry %d/%d for %s after %.1fs",
                attempt + 1,
                max_retries,
                operation,
                total_delay,
            )
            await asyncio.sleep(total_delay)


def _content_hash(text_content: str, speaker_notes: str) -> str:
    """Compute sha256 hash of text content + speaker notes: whether the page itself changed (a
    changed page is thumbnailed again). Its position is compared with its stored row instead, and
    what its vector was embedded from with ``embed_hash`` (see ``plan_pages``)."""
    combined = f"{text_content}\n---\n{speaker_notes}"
    return hashlib.sha256(combined.encode()).hexdigest()


def _json_dict(raw: Any) -> dict[str, Any]:
    """A jsonb column as a dict (drivers hand it over parsed or as text)."""
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _page_key(page: ExtractedPage) -> str:
    """What identifies a page across syncs of its file: a slide's id, which it keeps when slides are
    added, moved or hidden around it (a native Google Slides page's object id; a .pptx slide's id,
    prefixed so it never reads as a page number), else the page number (PDF, Google Docs: a page has
    no identity of its own)."""
    ref = page.source_ref
    if ref.get("type") == "google_slides" and ref.get("page_object_id"):
        return str(ref["page_object_id"])
    if ref.get("type") == "pptx" and ref.get("slide_id") is not None:
        return f"s{ref['slide_id']}"
    return str(page.page_number)


#: Source types whose pages are keyed by slide id (see ``_page_key``).
_KEYED_BY_SLIDE = {"google_slides", "pptx"}
#: The title a slide without one gets from extraction (``google_drive._extract_google_slides``,
#: ``pptx_text.extract_slides``).
_UNTITLED_SLIDE = re.compile(r"Slide \d+")
#: Part of every embed hash. ``_embed_hash`` hashes ``_embedded_text``'s output, so a change to the
#: text re-embeds by itself; bump this for a change the text does not show (the embedding model's
#: input format, how the image is attached).
EMBED_RECIPE_VERSION = "2"
#: Prefix of the ``embed_hash`` the one-time vector copy writes (see ``copied_vector_mark``).
COPIED_VECTOR_MARK = "copied:"


def copied_vector_mark(title: str | None) -> str:
    """The ``embed_hash`` of a page whose vector predates page keys and was copied, unchanged, to the
    page's slide-id key by the one-time upgrade job (which writes it with this function's twin). Such a
    vector was embedded by an older recipe and is kept while the slide keeps the title it had when it
    was copied; a retitle re-embeds it. An untitled slide's "Slide <n>" counts as no title, so a move
    keeps the vector, and whitespace is folded as extraction folds it."""
    title = "" if _UNTITLED_SLIDE.fullmatch(title or "") else " ".join((title or "").split())
    return COPIED_VECTOR_MARK + hashlib.sha256(title.encode()).hexdigest()


def _page_heading(source_type: str | None, page_number: int, title: str) -> str:
    """The page's line in its embedded text. A slide's holds no position (it moves within its deck
    without its content changing, and its vector is then kept); a numbered page's holds its number,
    which is its identity, but not the page count, which changes whenever a page is appended."""
    if source_type in _KEYED_BY_SLIDE:
        # An untitled slide's title is its fallback "Slide <n>": a position, so it is left out.
        return "Slide" if _UNTITLED_SLIDE.fullmatch(title or "") else f'Slide: "{title}"'
    return f'Page {page_number}: "{title}"'


def _embedded_text(
    *,
    file_name: str,
    folder_path: str,
    summary: str,
    source_type: str | None,
    page_number: int,
    title: str,
    text_content: str,
    speaker_notes: str,
) -> str:
    """What a page's vector is embedded from: the one builder, for the sync and the re-index."""
    parts = [
        f'Document: "{file_name}" ({folder_path})',
        f"Summary: {summary}",
        "",
        _page_heading(source_type, page_number, title),
        "",
        text_content,
    ]
    if speaker_notes:
        parts.append(f"\nSpeaker notes: {speaker_notes}")
    return "\n".join(parts)


def _embed_hash(
    *,
    file_name: str,
    folder_path: str,
    source_type: str | None,
    page_number: int,
    title: str,
    text_content: str,
    speaker_notes: str,
    with_image: bool,
) -> str:
    """A hash of what a page's vector is embedded from: ``_embedded_text``'s own output, with the
    summary left blank, and whether an image was embedded. Equal hashes mean the stored vector
    still fits the page, so it is kept; any change to the builder changes the hash by itself.

    The summary is still embedded (it gives a sparse slide its document's context), but it is left
    out of this hash on purpose: it is regenerated whenever any page of the file changes, and a page
    whose own input did not change keeps its vector, embedded with the summary of its last embed
    (as unchanged pages always have). Bump ``EMBED_RECIPE_VERSION`` to re-embed every page.
    """
    embedded = _embedded_text(
        file_name=file_name,
        folder_path=folder_path,
        summary="",
        source_type=source_type,
        page_number=page_number,
        title=title,
        text_content=text_content,
        speaker_notes=speaker_notes,
    )
    marker = "image" if with_image else "text"
    return hashlib.sha256(f"{EMBED_RECIPE_VERSION}\n{marker}\n{embedded}".encode()).hexdigest()


def _vector_id(source_file_id: str, page_key: str) -> str:
    """The vector id a page is written under. For a numbered page it is the id pages always had."""
    return f"{source_file_id}#page_{page_key}"


def _page_key_of_vector(vector_id: str) -> str | None:
    """The page key a vector id names (``_vector_id``'s inverse)."""
    _, sep, key = vector_id.rpartition("#page_")
    return key if sep else None


def _vector_metadata(
    *, catalog_id: str, file_db_id: str, mime_type: str, folder_path: str, content_type: str, page_key: str
) -> dict[str, Any]:
    """A page vector's metadata: its identity and the filterable keys, nothing a search shows.
    Search reads a hit's page, position, section and text from Postgres (``search.py``), so a
    page that moves or is retitled changes a row, not its vector."""
    return {
        "catalog_id": catalog_id,
        "file_id": file_db_id,
        "page_key": page_key,
        "mime_type": mime_type,
        "folder_path": folder_path,
        "content_type": content_type,
    }


def _section_of(page: ExtractedPage) -> dict[str, Any] | None:
    """The page's section as extraction reported it (``google_drive.SECTION``), or None."""
    section = page.metadata.get(SECTION)
    return section if isinstance(section, dict) and section.get("key") else None


def _stored_metadata(page: ExtractedPage) -> dict[str, Any]:
    """The page's metadata as stored with its row: without its section, which has a table."""
    return {k: v for k, v in page.metadata.items() if k != SECTION}


async def _fetch_thumbnail(s3: Any, bucket: str, key: str, semaphore: asyncio.Semaphore) -> bytes | None:
    """One stored thumbnail from S3, or None (logged) when it cannot be read."""
    async with semaphore:
        try:
            resp = await s3.get_object(Bucket=bucket, Key=key)
            return await resp["Body"].read()
        except Exception:
            logger.warning("Failed to load stored thumbnail %s", key)
            return None


@dataclass(frozen=True)
class _StoredPage:
    """What the database holds of one page, to decide what a sync has to redo for it."""

    content_hash: str | None
    thumbnail_s3_key: str | None
    page_number: int
    source_ref: dict[str, Any]
    title: str | None = None
    section_key: str | None = None
    embed_hash: str | None = None
    indexed: bool = False

    @property
    def has_thumbnail(self) -> bool:
        return self.thumbnail_s3_key is not None


@dataclass
class PagePlan:
    """What a sync does with each page of a file (``plan_pages``)."""

    #: New, changed content, or a thumbnail to retry: thumbnailed from the source, then embedded.
    fetch: list[tuple[ExtractedPage, str]] = field(default_factory=list)
    #: Same content and thumbnail, but its vector no longer fits (or was never written): embedded
    #: again with the stored thumbnail. Its row is updated too.
    embed: list[tuple[ExtractedPage, str, _StoredPage]] = field(default_factory=list)
    #: Same content and vector, but a stored field moved (position, section, title): the row is
    #: updated, the vector left as it is.
    update: list[tuple[ExtractedPage, str, _StoredPage]] = field(default_factory=list)
    #: Keys of stored pages the file no longer has: removed with their vectors and thumbnails.
    remove: list[str] = field(default_factory=list)
    unchanged: int = 0

    @property
    def has_work(self) -> bool:
        return bool(self.fetch or self.embed or self.update)


def plan_pages(
    stored: dict[str, _StoredPage],
    pages: list[ExtractedPage],
    *,
    file_name: str,
    folder_path: str,
    thumbnails_expected: bool,
) -> PagePlan:
    """Decide, per page, what a sync redoes: the one place that reads stored state against the
    extracted pages. Pure, so it is tested on its own.

    A vector is kept when its ``embed_hash`` matches what the page would be embedded from now. A row
    written before the hash existed has none: its vector is trusted only where it is still under the
    page's key, which is so for a page keyed by its number (PDF, Docs). A slide-keyed page's old vector
    sits under its old page number: the one-time copy moves it and marks the row (``copied_vector_mark``),
    and a row it did not reach (not run yet, failed, run after the new worker renumbered the deck) is
    embedded again from its stored image.
    """
    plan = PagePlan()
    for page in pages:
        content_hash = _content_hash(page.text_content, page.speaker_notes)
        key = _page_key(page)
        row = stored.get(key)
        if row is None or row.content_hash != content_hash or (thumbnails_expected and not row.has_thumbnail):
            plan.fetch.append((page, content_hash))
            continue
        wanted = _embed_hash(
            file_name=file_name,
            folder_path=folder_path,
            source_type=page.source_ref.get("type"),
            page_number=page.page_number,
            title=page.title,
            text_content=page.text_content,
            speaker_notes=page.speaker_notes,
            with_image=row.has_thumbnail,
        )
        if row.embed_hash is None:
            vector_fits = row.indexed and key == str(row.page_number)
        elif row.embed_hash.startswith(COPIED_VECTOR_MARK):
            vector_fits = row.indexed and row.embed_hash == copied_vector_mark(page.title)
        else:
            vector_fits = row.indexed and row.embed_hash == wanted
        section = _section_of(page)
        row_moved = (
            row.page_number != page.page_number
            or row.source_ref != page.source_ref
            or row.title != page.title
            or row.section_key != (section["key"] if section else None)
        )
        if not vector_fits:
            plan.embed.append((page, content_hash, row))
        elif row_moved:
            plan.update.append((page, content_hash, row))
        else:
            plan.unchanged += 1
    current = {_page_key(page) for page in pages}
    plan.remove = sorted(key for key in stored if key not in current)
    return plan


def _legacy_vector_ids(source_file_id: str, stored: dict[str, _StoredPage], keys: Iterable[str]) -> list[str]:
    """The vector ids, under their old page numbers, of the given pages that were indexed before
    page keys: a slide-keyed row with no ``embed_hash`` (the one-time copy marks the rows it moved)."""
    return [
        _vector_id(source_file_id, str(row.page_number))
        for key in keys
        if (row := stored.get(key)) is not None and row.embed_hash is None and key != str(row.page_number)
    ]


def _sections_of(pages: list[ExtractedPage]) -> list[dict[str, Any]]:
    """A file's sections in deck order, from its extracted pages (a hidden divider's section is
    known from its visible slides)."""
    seen: dict[str, dict[str, Any]] = {}
    for page in pages:
        section = _section_of(page)
        if section and section["key"] not in seen:
            seen[section["key"]] = section
    return list(seen.values())


def normalize_source_config(source_config: dict[str, Any]) -> list[dict[str, Any]]:
    """Return a list of source dicts from a source_config.

    Handles both the new ``{"sources": [...]}`` format and the legacy
    flat ``{"shared_drive_id": "...", "folder_id": "..."}`` format.
    """
    if "sources" in source_config:
        return list(source_config["sources"])
    # Legacy flat format → convert to single-source list
    if source_config.get("shared_drive_id"):
        source: dict[str, Any] = {
            "id": str(uuid4()),
            "drive_id": source_config["shared_drive_id"],
            "drive_name": source_config.get("shared_drive_name", ""),
        }
        if source_config.get("folder_id"):
            source["type"] = "drive_folder"
            source["folder_id"] = source_config["folder_id"]
            source["folder_name"] = source_config.get("folder_name", "")
        else:
            source["type"] = "shared_drive"
        if source_config.get("change_token"):
            source["change_token"] = source_config["change_token"]
        return [source]
    return []


# --- Cooperative state check polling ---
_STATE_CHECK_INTERVAL = 2.0  # seconds between checks when paused
_STATE_CHECK_THROTTLE = 5.0  # minimum seconds between DB checks when running
_MAX_PAUSE_DURATION = 3600.0  # seconds (1 hour) — auto-cancel if paused longer


class SyncCancelled(Exception):
    """Raised when the sync job has been cancelled by the user."""


@dataclass
class _SyncJobState:
    """Per-sync-job state — isolates concurrent syncs from each other.

    Embeddings are required and always built by ``setup_job`` from the resolved default
    alias — there is no default-constructed fallback (indexing without a configured model
    is blocked upstream, not silently embedded with a guessed alias)."""

    index_embeddings: GatewayEmbeddings
    query_embeddings: GatewayEmbeddings
    user_sub: str | None = None
    catalog_id: str | None = None
    progress_callback: Callable[[str, dict[str, Any]], Awaitable[None]] | None = None
    # Concrete gateway alias for document summarization, resolved once per job from the
    # 'chat:low' fleet default (falling back to 'chat'). ``None`` when no chat tier is set,
    # in which case summarization degrades to the filename fallback rather than failing.
    summarization_model: str | None = None


class CatalogSyncPipeline:
    """Orchestrates the catalog synchronization process."""

    def __init__(
        self,
        adapter: CatalogSourceAdapter,
        db_session_factory: Any,
        file_processor: FileTaskProcessor | None = None,
        cost_logger: InternalCostLogger | None = None,
    ) -> None:
        self._adapter = adapter
        self._db_session_factory = db_session_factory
        self._file_processor: FileTaskProcessor = file_processor or InMemoryFileTaskProcessor()
        self._s3_session = aiobotocore.session.get_session()
        self._cost_logger = cost_logger
        # Slide-weighted budget — gates the entire heavy pipeline
        # (extraction + summarization + thumbnail render + indexing) by
        # total slides in flight.  A large deck (>= budget) runs alone;
        # many small decks can run in parallel.
        self._render_budget = _WeightedSemaphore(RENDER_SLIDE_BUDGET)
        # Per-job state — keyed by sync_job_id to isolate concurrent syncs
        self._job_state: dict[str, _SyncJobState] = {}
        # Document summarization goes through the Model Gateway (see gateway_chat).

    async def resolve_embedding_readiness(self) -> tuple[str, str | None, str | None]:
        """Whether this pipeline can embed → ``(status, alias, reason)``.

        Makes the SAME decision as the System Status page
        (``feature_status.resolve_embedding_readiness``), so the worker and the UI never
        disagree: ``ready`` only when a default embedding alias is set AND registered on the
        gateway. ``disabled`` when none is set; ``degraded`` when the set alias is retired/
        unregistered (the silent-misconfiguration case the worker used to walk into and fail
        mid-sync). Fails open to ``ready`` when the gateway list is unreadable.
        """
        from ..repositories.model_defaults_repository import ModelDefaultsRepository
        from ..services.feature_status import resolve_embedding_readiness
        from ..services.llm_gateway import gateway_registered_aliases

        async with self._db_session_factory() as db:
            defaults = await ModelDefaultsRepository().get_all(db)
        registered = await gateway_registered_aliases()
        return resolve_embedding_readiness(defaults, registered)

    async def resolve_embedding_provider(self, alias: str) -> str | None:
        """The ``litellm_provider`` family for the resolved embedding alias, or ``None``.

        Selects the request profile the adapter uses (Gemini prefixes/fusion vs generic) — read
        from the virtual-key ``/model/info`` so the worker needs no master key (see
        ``gateway_model_provider``). ``None`` (gateway unreadable / unknown) degrades to the
        generic profile rather than blocking the job; the prior readiness check already gates a
        genuinely missing model.
        """
        from ..services.llm_gateway import gateway_model_provider

        return await gateway_model_provider(alias)

    async def resolve_summarization_alias(self) -> str | None:
        """Concrete gateway alias for document summarization, or ``None`` if none is set.

        Summarization is high-volume and cost-sensitive, so it rides the cheap ``chat:low``
        fleet default (falling back to standard ``chat``) — the same model_defaults source of
        truth indexing uses (``model_factory.get_default_indexing_model``), with no env-pinned
        alias. Unlike embeddings this is best-effort: a missing/retired alias degrades to the
        filename-fallback summary rather than blocking the job, so no gateway registration
        check is needed here (a dead alias surfaces as a caught gateway error downstream).
        """
        from ..repositories.model_defaults_repository import ModelDefaultsRepository

        async with self._db_session_factory() as db:
            defaults = await ModelDefaultsRepository().get_all(db)
        return defaults.get("chat:low") or defaults.get("chat")

    def setup_job(
        self,
        sync_job_id: str,
        embedding_model: str,
        embedding_provider: str | None = None,
        summarization_model: str | None = None,
        user_sub: str | None = None,
        catalog_id: str | None = None,
        progress_callback: Callable[[str, dict[str, Any]], Awaitable[None]] | None = None,
    ) -> None:
        """Register per-job state (cost attribution, embeddings, progress callback).

        Must be called before ``run_full_sync`` / ``run_incremental_sync`` /
        ``reindex_unindexed_pages`` and cleaned up via ``teardown_job()`` when the sync
        finishes. `embedding_model` is the resolved default alias (see
        ``resolve_embedding_readiness``) and is required — callers must block the job when
        embeddings aren't ready rather than relying on a fallback. `embedding_provider` is that
        alias's ``litellm_provider`` family (see ``resolve_embedding_provider``); it selects the
        request profile (Gemini prefixes/fusion vs generic), and ``None`` falls back to the
        conservative generic profile. `summarization_model` is the alias resolved once via
        ``resolve_summarization_alias`` and cached for the job (``None`` falls back to a
        filename-only summary).
        """

        def _emb(role: str) -> GatewayEmbeddings:
            return GatewayEmbeddings(
                role=role,
                model_id=embedding_model,
                provider=embedding_provider,
                cost_logger=self._cost_logger,
                user_sub=user_sub,
                catalog_id=catalog_id,
                executor=get_io_executor(),
            )

        self._job_state[sync_job_id] = _SyncJobState(
            user_sub=user_sub,
            catalog_id=catalog_id,
            index_embeddings=_emb("document"),
            query_embeddings=_emb("query"),
            progress_callback=progress_callback,
            summarization_model=summarization_model,
        )

    def teardown_job(self, sync_job_id: str) -> None:
        """Remove per-job state after a sync finishes."""
        self._job_state.pop(sync_job_id, None)

    async def _check_should_continue(self, sync_job_id: str) -> None:
        """Check the DB for pause/cancel requests. Called between files.

        Throttled: skips the DB query if less than _STATE_CHECK_THROTTLE
        seconds have passed since the last check (avoids excessive DB
        round-trips when processing hundreds of files quickly).

        - running → continue
        - paused  → poll until resumed (running) or cancelled (max 1 hour)
        - cancelling/cancelled → raise SyncCancelled
        """
        now = time.monotonic()
        state = self._job_state.get(sync_job_id)
        if state is not None:
            last_check = getattr(state, "_last_state_check", 0.0)
            if now - last_check < _STATE_CHECK_THROTTLE:
                return  # recently checked, skip DB query
            state._last_state_check = now  # type: ignore[attr-defined]

        async with self._db_session_factory() as db:
            pause_started: float | None = None
            while True:
                result = await db.execute(
                    text("SELECT status FROM catalog_sync_jobs WHERE id = :id"),
                    {"id": sync_job_id},
                )
                row = result.mappings().first()
                if not row:
                    logger.warning("Sync job %s not found in DB, treating as cancelled", sync_job_id)
                    raise SyncCancelled()

                status = row["status"]
                if status == "running":
                    return  # proceed
                if status in ("cancelling", "cancelled"):
                    raise SyncCancelled()
                if status == "paused":
                    if pause_started is None:
                        pause_started = time.monotonic()
                    elif time.monotonic() - pause_started > _MAX_PAUSE_DURATION:
                        logger.warning(
                            "Sync job %s paused for > %ds, auto-cancelling",
                            sync_job_id,
                            int(_MAX_PAUSE_DURATION),
                        )
                        raise SyncCancelled()
                    logger.info("Sync job %s paused, waiting for resume...", sync_job_id)
                    await asyncio.sleep(_STATE_CHECK_INTERVAL)
                    continue
                # Any unexpected status — treat as cancelled
                logger.warning("Sync job %s has unexpected status '%s', treating as cancelled", sync_job_id, status)
                raise SyncCancelled()

    def _get_vector_store(
        self, catalog_id: str, sync_job_id: str | None = None, *, for_delete: bool = False
    ) -> VectorStore:
        """Get or create a vector store for a catalog.

        Indexing/search callers pass a ``sync_job_id`` whose job state carries embeddings
        resolved from the configured default alias (built in ``setup_job``).

        Delete-only callers pass ``for_delete=True`` to get an embedding-less store:
        ``adelete`` removes by vector ID and never invokes an embedding model, so file/vector
        cleanup keeps working even when no default embedding model is configured. The store
        raises if anyone tries to add through it.
        """
        if for_delete:
            return CatalogVectorStoreFactory.create(catalog_id=catalog_id, index_embedding=None, query_embedding=None)
        state = self._job_state.get(sync_job_id) if sync_job_id else None
        if state is None:
            raise RuntimeError(
                f"No embedding job state for sync_job_id={sync_job_id!r}; setup_job must run "
                "before indexing (requires a configured default embedding model)."
            )
        return CatalogVectorStoreFactory.create(
            catalog_id=catalog_id,
            index_embedding=state.index_embeddings,
            query_embedding=state.query_embeddings,
        )

    async def run_full_sync(
        self,
        catalog_id: str,
        source_config: dict[str, Any],
        sync_job_id: str,
        credentials: Any,
    ) -> None:
        """Run a full sync for a catalog with concurrent file processing."""
        async with self._db_session_factory() as db:
            try:
                await self._update_sync_job(db, sync_job_id, status="running", started_at=datetime.now(timezone.utc))

                # Collect files from all configured sources
                sources = normalize_source_config(source_config)
                all_files: list[SourceFile] = []
                seen_file_ids: set[str] = set()
                await self._emit_sync_progress(sync_job_id, current_file_name="Scanning sources...")

                _last_progress_time = 0.0
                _PROGRESS_INTERVAL = 0.5  # seconds — at most 2 DB writes/sec

                async def _scan_progress(msg: str) -> None:
                    nonlocal _last_progress_time
                    now = asyncio.get_event_loop().time()
                    if now - _last_progress_time < _PROGRESS_INTERVAL:
                        return
                    _last_progress_time = now
                    # Use a dedicated session — this callback may be invoked
                    # concurrently from asyncio.gather and a single AsyncSession
                    # does not support concurrent operations.
                    await self._emit_sync_progress(sync_job_id, current_file_name=msg)

                for source in sources:
                    src_config = {**source, "credentials": credentials}
                    src_files = await self._adapter.list_files(src_config, progress_callback=_scan_progress)
                    for f in src_files:
                        if f.id not in seen_file_ids:
                            seen_file_ids.add(f.id)
                            all_files.append(f)
                    await self._emit_sync_progress(
                        sync_job_id,
                        current_file_name=f"Scanning sources... ({len(all_files):,} files found)",
                    )

                total_files = len(all_files)

                # Bulk-register discovered files so the UI shows them immediately
                await self._emit_sync_progress(
                    sync_job_id,
                    current_file_name=f"Registering {total_files:,} files...",
                )
                await self._bulk_register_files(db, catalog_id, all_files)

                # Emit total_files AFTER bulk-register so the frontend knows
                # the file list is ready to be fetched.
                await self._update_sync_job(db, sync_job_id, total_files=total_files)

                logger.info("Sync job %s: processing %d files for catalog %s", sync_job_id, total_files, catalog_id)

                # Build file-level payloads
                payloads = [FileTaskPayload.from_source_file(catalog_id, sync_job_id, f) for f in all_files]

                # Handler closure — captures credentials and db factory.
                # Budget is acquired BEFORE opening a DB session so that at
                # most budget/_BUDGET_FLOOR files hold a connection at once,
                # preventing QueuePool exhaustion.
                async def _handle_file(payload: FileTaskPayload) -> FileTaskResult:
                    file = payload.to_source_file()
                    held = await self._render_budget.acquire(_BUDGET_FLOOR)
                    try:
                        try:
                            async with self._db_session_factory() as file_db:
                                await self._set_file_sync_status(file_db, catalog_id, file.id, "syncing")
                                held = await self._process_file(
                                    file_db, catalog_id, file, credentials, sync_job_id, held
                                )
                                await self._set_file_sync_status(
                                    file_db, catalog_id, file.id, "synced", processed_version=file.modified_at
                                )
                        except FileSkippedError as skip_exc:
                            logger.warning(
                                "File %s skipped: %s",
                                file.name,
                                skip_exc.reason,
                            )
                            async with self._db_session_factory() as skip_db:
                                await self._set_file_sync_status(
                                    skip_db,
                                    catalog_id,
                                    file.id,
                                    "skipped",
                                    skip_reason=skip_exc.reason,
                                    # A skip is decided by the file itself (too large, no pages,
                                    # unreadable): not retried until the file changes.
                                    processed_version=file.modified_at,
                                )
                            # Not a failure — file was intentionally skipped
                            return FileTaskResult(
                                file_id=payload.source_file_id,
                                file_name=payload.source_file_name,
                                success=True,
                            )
                        except Exception:
                            async with self._db_session_factory() as err_db:
                                await self._set_file_sync_status(err_db, catalog_id, file.id, "failed")
                            raise
                        return FileTaskResult(
                            file_id=payload.source_file_id,
                            file_name=payload.source_file_name,
                            success=True,
                        )
                    finally:
                        self._render_budget.release(held)

                # Throttled progress callback — emit at most every 0.5s to
                # avoid flooding the DB and Socket.IO when many files complete
                # rapidly on the fast-path.
                _progress_last_emit = 0.0
                _PROGRESS_EMIT_INTERVAL = 0.5  # seconds

                async def _on_progress(processed: int, failed: int) -> None:
                    nonlocal _progress_last_emit
                    now = time.monotonic()
                    if now - _progress_last_emit < _PROGRESS_EMIT_INTERVAL:
                        return  # skip — will catch up on next call
                    _progress_last_emit = now
                    await self._update_sync_job(
                        db,
                        sync_job_id,
                        processed_files=processed,
                        failed_files=failed,
                    )

                # Fan-out / fan-in via pluggable processor
                batch = await self._file_processor.process_batch(
                    payloads,
                    handler=_handle_file,
                    on_progress=_on_progress,
                    check_cancelled=lambda: self._check_should_continue(sync_job_id),
                )

                # Emit final accurate count (throttle may have skipped the last update)
                await self._emit_sync_progress(
                    sync_job_id,
                    processed_files=batch.processed,
                    failed_files=batch.failed,
                )

                # Remove catalog_files that are no longer in the source
                source_file_ids = {f.id for f in all_files}
                await self._remove_deleted_files(db, catalog_id, source_file_ids)

                # Complete
                await self._update_sync_job(
                    db,
                    sync_job_id,
                    status="completed",
                    completed_at=datetime.now(timezone.utc),
                    processed_files=batch.processed,
                    failed_files=batch.failed,
                    **({"error_details": batch.errors} if batch.errors else {}),
                )
                await self._update_catalog_synced(db, catalog_id)
                await db.commit()

                logger.info(
                    "Sync job %s completed: %d processed, %d failed out of %d total",
                    sync_job_id,
                    batch.processed,
                    batch.failed,
                    total_files,
                )

            except SyncCancelled:
                logger.info("Sync job %s cancelled for catalog %s", sync_job_id, catalog_id)
                await self._update_sync_job(
                    db,
                    sync_job_id,
                    status="cancelled",
                    completed_at=datetime.now(timezone.utc),
                )
                await db.commit()

            except Exception as exc:
                logger.exception("Sync job %s failed for catalog %s", sync_job_id, catalog_id)
                await self._update_sync_job(
                    db,
                    sync_job_id,
                    status="failed",
                    completed_at=datetime.now(timezone.utc),
                    error_details={"error": str(exc)},
                )
                await db.commit()

    async def run_incremental_sync(
        self,
        catalog_id: str,
        source_config: dict[str, Any],
        sync_job_id: str,
        credentials: Any,
    ) -> dict[str, str | None]:
        """Run an incremental sync with concurrent file processing.

        Returns a dict mapping source ``id`` → new change token (or None).
        """
        async with self._db_session_factory() as db:
            try:
                await self._update_sync_job(db, sync_job_id, status="running", started_at=datetime.now(timezone.utc))

                # Gather changes from all sources
                sources = normalize_source_config(source_config)
                all_changed: list[SourceFile] = []
                all_deleted: list[str] = []
                new_tokens: dict[str, str | None] = {}
                seen_file_ids: set[str] = set()
                await self._emit_sync_progress(sync_job_id, current_file_name="Detecting changes...")

                for source in sources:
                    src_config = {**source, "credentials": credentials}
                    since_token = source.get("change_token")
                    changeset = await self._adapter.detect_changes(src_config, since_token=since_token)
                    new_tokens[source["id"]] = changeset.new_page_token
                    for f in changeset.added + changeset.modified:
                        if f.id not in seen_file_ids:
                            seen_file_ids.add(f.id)
                            all_changed.append(f)
                    all_deleted.extend(changeset.deleted_ids)

                total_files = len(all_changed) + len(all_deleted)
                await self._update_sync_job(db, sync_job_id, total_files=total_files)

                # Build file-level payloads
                payloads = [FileTaskPayload.from_source_file(catalog_id, sync_job_id, f) for f in all_changed]

                # Handler closure — acquires budget BEFORE opening a DB session
                # so that at most budget/_BUDGET_FLOOR files hold a connection
                # at once, preventing QueuePool exhaustion.
                async def _handle_file(payload: FileTaskPayload) -> FileTaskResult:
                    file = payload.to_source_file()
                    held = await self._render_budget.acquire(_BUDGET_FLOOR)
                    try:
                        try:
                            async with self._db_session_factory() as file_db:
                                await self._set_file_sync_status(file_db, catalog_id, file.id, "syncing")
                                held = await self._process_file(
                                    file_db, catalog_id, file, credentials, sync_job_id, held
                                )
                                await self._set_file_sync_status(
                                    file_db, catalog_id, file.id, "synced", processed_version=file.modified_at
                                )
                        except FileSkippedError as skip_exc:
                            logger.warning(
                                "File %s skipped: %s",
                                file.name,
                                skip_exc.reason,
                            )
                            async with self._db_session_factory() as skip_db:
                                await self._set_file_sync_status(
                                    skip_db,
                                    catalog_id,
                                    file.id,
                                    "skipped",
                                    skip_reason=skip_exc.reason,
                                    # A skip is decided by the file itself (too large, no pages,
                                    # unreadable): not retried until the file changes.
                                    processed_version=file.modified_at,
                                )
                            return FileTaskResult(
                                file_id=payload.source_file_id,
                                file_name=payload.source_file_name,
                                success=True,
                            )
                        except Exception:
                            async with self._db_session_factory() as err_db:
                                await self._set_file_sync_status(err_db, catalog_id, file.id, "failed")
                            raise
                        return FileTaskResult(
                            file_id=payload.source_file_id,
                            file_name=payload.source_file_name,
                            success=True,
                        )
                    finally:
                        self._render_budget.release(held)

                # Throttled progress callback — emit at most every 0.5s
                _progress_last_emit = 0.0
                _PROGRESS_EMIT_INTERVAL = 0.5

                async def _on_progress(processed: int, failed: int) -> None:
                    nonlocal _progress_last_emit
                    now = time.monotonic()
                    if now - _progress_last_emit < _PROGRESS_EMIT_INTERVAL:
                        return
                    _progress_last_emit = now
                    await self._update_sync_job(
                        db,
                        sync_job_id,
                        processed_files=processed,
                        failed_files=failed,
                    )

                # Fan-out / fan-in via pluggable processor
                batch = await self._file_processor.process_batch(
                    payloads,
                    handler=_handle_file,
                    on_progress=_on_progress,
                    check_cancelled=lambda: self._check_should_continue(sync_job_id),
                )

                # Delete removed files
                processed = batch.processed
                for deleted_id in all_deleted:
                    await self._check_should_continue(sync_job_id)
                    await self._delete_file_by_source_id(db, catalog_id, deleted_id)
                    processed += 1

                await self._update_sync_job(
                    db,
                    sync_job_id,
                    status="completed",
                    completed_at=datetime.now(timezone.utc),
                    processed_files=processed,
                    failed_files=batch.failed,
                    **({"error_details": batch.errors} if batch.errors else {}),
                )
                await self._update_catalog_synced(db, catalog_id)
                await db.commit()

                return new_tokens

            except SyncCancelled:
                logger.info("Incremental sync job %s cancelled", sync_job_id)
                await self._update_sync_job(
                    db,
                    sync_job_id,
                    status="cancelled",
                    completed_at=datetime.now(timezone.utc),
                )
                await db.commit()
                return {}

            except Exception as exc:
                logger.exception("Incremental sync job %s failed", sync_job_id)
                await self._update_sync_job(
                    db,
                    sync_job_id,
                    status="failed",
                    completed_at=datetime.now(timezone.utc),
                    error_details={"error": str(exc)},
                )
                await db.commit()
                return {}

    async def reindex_unindexed_pages(
        self,
        catalog_id: str,
        progress_callback: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        sync_job_id: str | None = None,
    ) -> dict[str, int]:
        """Re-index all pages that have indexed_at = NULL.

        All data (text, summary, thumbnails) is already in the DB —
        this only re-builds the embeddings and writes to the vector store.
        Thumbnails are loaded concurrently per batch to avoid blocking.
        Returns {"total": N, "indexed": M, "failed": F}.
        """
        async with self._db_session_factory() as db:
            # Fetch unindexed pages with their file info
            result = await db.execute(
                text("""
                    SELECT cp.id AS page_id, cp.file_id, cp.page_key, cp.page_number, cp.title,
                           cp.text_content, cp.speaker_notes, cp.content_hash,
                           cp.thumbnail_s3_key, cp.source_ref,
                           cf.source_file_id, cf.source_file_name, cf.mime_type,
                           cf.folder_path, cf.page_count, cf.summary
                    FROM catalog_pages cp
                    JOIN catalog_files cf ON cf.id = cp.file_id
                    WHERE cp.catalog_id = :catalog_id
                      AND cp.indexed_at IS NULL
                      AND cf.indexing_excluded = FALSE
                    ORDER BY cf.source_file_name, cp.page_number
                """),
                {"catalog_id": catalog_id},
            )
            rows = [dict(r) for r in result.mappings().all()]

        total = len(rows)
        if total == 0:
            return {"total": 0, "indexed": 0, "failed": 0}

        logger.info("Re-indexing %d unindexed pages for catalog %s", total, catalog_id)

        vector_store = self._get_vector_store(catalog_id, sync_job_id)

        batch_size = 20
        indexed = 0
        failed_count = 0
        thumb_semaphore = asyncio.Semaphore(THUMB_CONCURRENCY)
        bucket = config.catalog.thumbnails_s3_bucket

        # Reuse a single S3 client for all thumbnail loads to avoid
        # per-request TLS handshake overhead (O(n) connections → 1).
        async with self._s3_session.create_client("s3", region_name=_AWS_REGION) as s3_client:

            async def _load_thumbnail(s3_key: str) -> bytes | None:
                return await _fetch_thumbnail(s3_client, bucket, s3_key, thumb_semaphore)

            for i in range(0, total, batch_size):
                batch_rows = rows[i : i + batch_size]

                # Load thumbnails concurrently for this batch
                thumb_coros = []
                for row in batch_rows:
                    if row["thumbnail_s3_key"]:
                        thumb_coros.append(_load_thumbnail(row["thumbnail_s3_key"]))
                    else:
                        fut: asyncio.Future[bytes | None] = asyncio.get_running_loop().create_future()
                        fut.set_result(None)
                        thumb_coros.append(fut)
                thumb_results = await asyncio.gather(*thumb_coros)

                # Build documents for this batch (the sync's own builders)
                batch_docs: list[Document] = []
                hashes_by_file: dict[str, dict[str, str]] = {}
                for row, thumb_bytes in zip(batch_rows, thumb_results):
                    source_type = _json_dict(row["source_ref"]).get("type")
                    embedded = dict(
                        file_name=row["source_file_name"],
                        folder_path=row["folder_path"] or "",
                        source_type=source_type,
                        page_number=row["page_number"],
                        title=row["title"] or "",
                        text_content=row["text_content"] or "",
                        speaker_notes=row["speaker_notes"] or "",
                    )
                    meta = _vector_metadata(
                        catalog_id=catalog_id,
                        file_db_id=str(row["file_id"]),
                        mime_type=row["mime_type"],
                        folder_path=row["folder_path"] or "",
                        content_type=source_type or "",
                        page_key=row["page_key"],
                    )
                    if thumb_bytes:
                        meta[IMAGE_METADATA_KEY] = thumb_bytes
                    batch_docs.append(
                        Document(
                            id=_vector_id(row["source_file_id"], row["page_key"]),
                            page_content=_embedded_text(**embedded, summary=row["summary"] or ""),
                            metadata=meta,
                        )
                    )
                    hashes_by_file.setdefault(str(row["file_id"]), {})[row["page_key"]] = _embed_hash(
                        **embedded, with_image=bool(thumb_bytes)
                    )

                # Index batch and update DB
                try:
                    await vector_store.aadd_documents(batch_docs)
                    for file_id, embed_hashes in hashes_by_file.items():
                        await self._mark_indexed(file_id, embed_hashes)
                    indexed += len(batch_docs)
                    logger.info("Re-indexed batch %d-%d of %d", i + 1, i + len(batch_docs), total)
                    if progress_callback:
                        await progress_callback({"indexed": indexed, "failed": failed_count, "total": total})
                except Exception:
                    logger.exception("Failed to re-index batch %d-%d", i + 1, i + len(batch_docs))
                    failed_count += len(batch_docs)
                    if progress_callback:
                        await progress_callback({"indexed": indexed, "failed": failed_count, "total": total})

        logger.info(
            "Re-index complete for catalog %s: %d total, %d indexed, %d failed",
            catalog_id,
            total,
            indexed,
            failed_count,
        )
        return {"total": total, "indexed": indexed, "failed": failed_count}

    async def _process_file(
        self,
        db: AsyncSession,
        catalog_id: str,
        file: SourceFile,
        credentials: Any,
        sync_job_id: str | None = None,
        held: int = _BUDGET_FLOOR,
    ) -> int:
        """Process a single file with concurrent thumbnails and batch DB ops.

        **Fast-path for unchanged files**: if ``source_modified_at`` has not
        changed since the last sync AND pages are already stored, the file
        is skipped without calling the Google API or Bedrock — saving ~2-3 s
        per file.

        Returns the (possibly upgraded) budget weight held, so the caller can
        release the correct amount.
        """
        # Upsert catalog_files record (also tells us if the source changed)
        file_db_id, content_changed, existing_summary, prev_page_count = await self._upsert_catalog_file(
            db,
            catalog_id,
            file,
            0,  # page_count updated below once known
        )

        # --- Fast-path: file unchanged at the source level -----------------
        if not content_changed:
            # File was already synced and source_modified_at hasn't changed.
            # Verify we actually have pages stored (first sync may have failed).
            stored_pages = await self._get_stored_pages(db, file_db_id)
            if stored_pages:
                # Also check if any pages are missing thumbnails — if so, fall
                # through to full processing so thumbnails can be retried.
                # Skip retry for PPTX when thumbnails are disabled — they'll
                # never be generated so retrying is pointless.
                all_have_thumbs = all(p.has_thumbnail for p in stored_pages.values())
                if not all_have_thumbs and file.mime_type == PPTX_MIME and not _PPTX_THUMBNAILS_ENABLED:
                    logger.info(
                        "File %s unchanged, %d pages missing thumbnails but PPTX thumbnails disabled, skipping",
                        file.name,
                        sum(1 for p in stored_pages.values() if not p.has_thumbnail),
                    )
                    all_have_thumbs = True
                if all_have_thumbs:
                    logger.info("File %s unchanged (source_modified_at match), skipping", file.name)
                    await db.commit()
                    return held
                logger.info(
                    "File %s unchanged but %d pages missing thumbnails, retrying",
                    file.name,
                    sum(1 for p in stored_pages.values() if not p.has_thumbnail),
                )
            else:
                # No pages yet — fall through to full processing
                logger.debug("File %s unchanged but no pages stored, processing", file.name)

        # --- Full processing path ------------------------------------------
        t_file_start = time.monotonic()

        # Gate 1: file-size check, for the files the sync downloads (see MAX_FILE_SIZE_MB)
        size_error = _size_limit_error(file)
        if size_error:
            raise FileSkippedError(size_error)

        # --- Budget is already held by the caller (_handle_file) -----------
        # Release excess if prev_page_count is actually smaller than the floor.
        if prev_page_count and prev_page_count < held:
            held = self._render_budget.adjust_down(held, prev_page_count)
        _log_memory("budget_acquired", f"{file.name} held={held}/{self._render_budget.capacity}")

        # No transaction stays open across the extraction and the budget wait below: either can
        # take minutes (a large deck waits for another deck's slide-by-slide thumbnails), longer
        # than the sync connections' idle-in-transaction limit (db/connection.py: 5 minutes),
        # which then closes the connection under the next statement.
        await db.commit()

        # Extract pages (with retry).
        # ExtractionResourceError (e.g. soffice not found, ODP parse failure)
        # is not retryable — convert immediately to FileSkippedError.
        t0 = time.monotonic()
        try:
            pages = await _retry_async(
                lambda: self._adapter.extract_pages(file, credentials),
                operation=f"extract_pages({file.name})",
            )
        except ExtractionResourceError as exc:
            raise FileSkippedError(f"PPTX extraction failed (resource error): {exc}") from exc
        page_count = len(pages)
        logger.info("extract_pages(%s): %d pages in %.1fs", file.name, page_count, time.monotonic() - t0)
        _log_memory("after_extract", file.name)

        if page_count == 0:
            raise FileSkippedError("Extraction returned 0 pages (empty or corrupted file)")

        # Upgrade budget hold to actual page_count.  Blocks if the budget
        # doesn't have enough free units — this is the key mechanism that
        # prevents too many large decks from being in memory simultaneously.
        # Deadlock-free: files already holding their full budget continue to
        # make forward progress (summary → render → release).
        held = await self._render_budget.upgrade(held, page_count)
        _log_memory("budget_upgraded", f"{file.name} held={held}/{self._render_budget.capacity}")

        # Gate 2: page-count check (works for all file types including Google-native)
        page_limit = _page_limit(file.mime_type)
        if page_count > page_limit:
            await db.execute(
                text("UPDATE catalog_files SET page_count = :pc, updated_at = :now WHERE id = :fid"),
                {"pc": page_count, "now": datetime.now(timezone.utc), "fid": file_db_id},
            )
            await db.commit()
            raise FileSkippedError(f"Page count {page_count} exceeds limit of {page_limit}")

        # Update page_count now that we know it
        await db.execute(
            text("UPDATE catalog_files SET page_count = :pc, updated_at = :now WHERE id = :fid"),
            {"pc": page_count, "now": datetime.now(timezone.utc), "fid": file_db_id},
        )

        if sync_job_id:
            await self._emit_sync_progress(
                sync_job_id,
                current_file_name=file.name,
                current_file_pages_total=page_count,
                current_file_pages_done=0,
            )

        await self._process_file_inner(
            db,
            catalog_id,
            file_db_id,
            file,
            credentials,
            sync_job_id,
            pages,
            page_count,
            existing_summary,
        )

        logger.info(
            "Processed file %s (%d pages) in %.1fs",
            file.name,
            page_count,
            time.monotonic() - t_file_start,
        )

        return held

    async def _process_file_inner(
        self,
        db: AsyncSession,
        catalog_id: str,
        file_db_id: str,
        file: SourceFile,
        credentials: Any,
        sync_job_id: str | None,
        pages: list[ExtractedPage],
        page_count: int,
        existing_summary: str | None,
    ) -> None:
        """Run summarization, thumbnail render, uploads, and indexing.

        Called inside the slide-budget context manager so memory is bounded.
        """
        # --- What to redo, page by page (plan_pages) ---
        stored_pages = await self._get_stored_pages(db, file_db_id)
        # A .pptx gets no thumbnails while they are off: a missing one is then not a reason to redo
        # the page (the file-level fast path above makes the same exemption).
        thumbnails_expected = not (file.mime_type == PPTX_MIME and not _PPTX_THUMBNAILS_ENABLED)
        plan = plan_pages(
            stored_pages,
            pages,
            file_name=file.name,
            folder_path=file.folder_path,
            thumbnails_expected=thumbnails_expected,
        )
        current_keys = [_page_key(page) for page in pages]
        logger.info(
            "plan(%s): %d fetch, %d embed, %d row-only, %d unchanged, %d removed",
            file.name,
            len(plan.fetch),
            len(plan.embed),
            len(plan.update),
            plan.unchanged,
            len(plan.remove),
        )

        # Removed pages go first, before anything that can fail on the way (summary, thumbnails):
        # a removed page must not stay searchable.
        removed_thumbnails = await self._remove_missing_pages(db, catalog_id, file_db_id, file.id, current_keys)
        await db.commit()
        await self._delete_thumbnails(removed_thumbnails)

        # --- Pass 1: Document summary (once per file, with retry) ---
        # Pages that only moved leave the content as it was: the stored summary still holds. A new,
        # changed or removed page does not.
        if plan.fetch or plan.remove or not existing_summary:
            t0 = time.monotonic()
            summary = await _retry_async(
                lambda: self._generate_document_summary(file, pages, sync_job_id),
                operation=f"summary({file.name})",
            )
            await self._update_file_summary(db, file_db_id, summary)
            await db.commit()  # Release row lock before the long thumbnail pipeline
            logger.info("summary(%s): %.1fs", file.name, time.monotonic() - t0)
            _log_memory("after_summary", file.name)
        else:
            summary = existing_summary

        if not plan.has_work:
            await self._upsert_sections(db, file_db_id, pages)
            await self._delete_stale_sections(db, file_db_id, pages)
            await db.commit()
            logger.info("All %d pages of %s unchanged, skipping", page_count, file.name)
            return

        # --- Batch fetch thumbnails of the fetched pages (download PDF/PPTX once, render all) ---
        all_thumbnails: dict[int, bytes] = {}
        if plan.fetch:
            t0 = time.monotonic()
            fetch_list = [page for page, _ in plan.fetch]
            _log_memory("before_thumbnails", file.name)
            try:
                all_thumbnails = await _retry_async(
                    lambda: self._adapter.get_all_thumbnails(file, fetch_list, credentials),
                    operation=f"get_all_thumbnails({file.name})",
                )
            except Exception:
                logger.warning("Failed to get thumbnails for %s, continuing without", file.name, exc_info=True)
            logger.info("thumbnails(%s): %d thumbs in %.1fs", file.name, len(all_thumbnails), time.monotonic() - t0)
            _log_memory("after_thumbnails", file.name)

        # --- Concurrent S3 thumbnail uploads ---
        thumb_semaphore = asyncio.Semaphore(THUMB_CONCURRENCY)

        async def _upload_thumbnail_for_page(
            page: ExtractedPage, content_hash: str
        ) -> tuple[ExtractedPage, str, str | None, bytes | None]:
            async with thumb_semaphore:
                thumbnail_bytes = all_thumbnails.get(page.page_number)
                thumbnail_s3_key = None
                if thumbnail_bytes:
                    try:
                        thumbnail_s3_key = await _retry_async(
                            lambda p=page, tb=thumbnail_bytes: self._upload_thumbnail(
                                catalog_id, file_db_id, _page_key(p), tb
                            ),
                            operation=f"upload_thumb({file.name}#p{page.page_number})",
                        )
                    except Exception:
                        logger.warning("Failed to upload thumbnail for page %d of %s", page.page_number, file.name)
                return page, content_hash, thumbnail_s3_key, thumbnail_bytes

        fetched = await asyncio.gather(*[_upload_thumbnail_for_page(page, ch) for page, ch in plan.fetch])
        # Free the bulk thumbnail dict — individual bytes are still
        # referenced in the fetched tuples for vector indexing. clear(), not del: the
        # upload closure above reads the name, and a del makes it an undefined name (F821).
        all_thumbnails.clear()
        _log_memory("after_s3_upload", file.name)

        # --- Batch DB upserts (single multi-row INSERT) ---
        # Fetched and re-embedded pages are left unindexed until their vector is written; a row-only
        # page keeps its vector, so it stays indexed with its embed hash.
        now = datetime.now(timezone.utc)
        rows: list[tuple[ExtractedPage, str, str | None, datetime | None, str | None]] = [
            *((page, ch, key, None, None) for page, ch, key, _ in fetched),
            *((page, ch, stored.thumbnail_s3_key, None, None) for page, ch, stored in plan.embed),
            *((page, ch, stored.thumbnail_s3_key, now, stored.embed_hash) for page, ch, stored in plan.update),
        ]
        # Sections first, in their own commit: the page upsert's per-row fallback rolls back, and
        # the pages it then writes reference these sections.
        await self._upsert_sections(db, file_db_id, pages)
        await db.commit()
        await self._batch_upsert_catalog_pages(db, catalog_id=catalog_id, file_id=file_db_id, rows=rows)
        await self._delete_stale_sections(db, file_db_id, pages)
        if sync_job_id:
            await self._emit_sync_progress(
                sync_job_id,
                current_file_name=file.name,
                current_file_pages_done=len(rows),
                current_file_pages_total=page_count,
            )
        await db.commit()

        # An image replaced under a new name (a slide's number-named image from before slide ids).
        # Nothing but the row links an image (search signs links from rows), so it goes now.
        await self._delete_thumbnails(
            [
                stored.thumbnail_s3_key
                for page, _, new_key, _ in fetched
                if new_key
                and (stored := stored_pages.get(_page_key(page)))
                and stored.thumbnail_s3_key
                and stored.thumbnail_s3_key != new_key
            ]
        )

        # --- Pass 2: embed the fetched and re-embedded pages ---
        stored_images = await self._load_stored_thumbnails([stored.thumbnail_s3_key for _, _, stored in plan.embed])
        to_embed: list[tuple[ExtractedPage, bytes | None]] = [
            *((page, image) for page, _, _, image in fetched),
            *((page, stored_images.get(stored.thumbnail_s3_key or "")) for page, _, stored in plan.embed),
        ]
        if not to_embed:
            return
        vector_store = self._get_vector_store(catalog_id, sync_job_id)
        docs: list[Document] = []
        embed_hashes: dict[str, str] = {}
        for page, image in to_embed:
            key = _page_key(page)
            source_type = page.source_ref.get("type")
            meta = _vector_metadata(
                catalog_id=catalog_id,
                file_db_id=file_db_id,
                mime_type=file.mime_type,
                folder_path=file.folder_path,
                content_type=source_type or "",
                page_key=key,
            )
            # Attach thumbnail bytes for multimodal embedding.
            # MultimodalS3Vectors.add_texts() consumes & strips this key.
            if image:
                meta[IMAGE_METADATA_KEY] = image
            embedded = dict(
                file_name=file.name,
                folder_path=file.folder_path,
                source_type=source_type,
                page_number=page.page_number,
                title=page.title,
                text_content=page.text_content,
                speaker_notes=page.speaker_notes,
            )
            embed_hashes[key] = _embed_hash(**embedded, with_image=bool(image))
            docs.append(
                Document(
                    id=_vector_id(file.id, key), page_content=_embedded_text(**embedded, summary=summary), metadata=meta
                )
            )
        try:
            await vector_store.aadd_documents(docs)
            await self._mark_indexed(file_db_id, embed_hashes)
            logger.info("Indexed %d pages from %s into vector store", len(docs), file.name)
        except Exception:
            logger.exception("Failed to index pages from %s into vector store", file.name)
        else:
            # A slide indexed before page keys still has its vector under its page number. Embedded
            # under its key now, that old vector would stay as a hit search drops (its key names no
            # row), taking a top-k slot: delete it. Best effort; one left behind costs a slot, no more.
            await self._delete_vectors(
                catalog_id, _legacy_vector_ids(file.id, stored_pages, embed_hashes), "superseded page numbers"
            )
        _log_memory("after_index", file.name)

    async def _bulk_register_files(
        self,
        db: AsyncSession,
        catalog_id: str,
        files: list[SourceFile],
    ) -> None:
        """Insert all discovered files with sync_status='pending'.

        Uses ON CONFLICT to update metadata for files that already exist
        while resetting their sync_status to pending for the new sync.
        Batches inserts for performance (500 rows per statement).
        """
        if not files:
            return
        now = datetime.now(timezone.utc)
        batch_size = 500

        for batch_start in range(0, len(files), batch_size):
            batch = files[batch_start : batch_start + batch_size]
            # Build multi-row VALUES clause
            value_clauses = []
            params: dict[str, Any] = {"catalog_id": catalog_id, "now": now}
            for idx, file in enumerate(batch):
                prefix = f"f{idx}"
                value_clauses.append(
                    f"(:{prefix}_id, :catalog_id, :{prefix}_sfid, :{prefix}_name, :{prefix}_mime,"
                    f" :{prefix}_folder, 0, CAST(:{prefix}_meta AS jsonb), NULL, 'pending', :now, :now)"
                )
                params[f"{prefix}_id"] = str(uuid4())
                params[f"{prefix}_sfid"] = file.id
                params[f"{prefix}_name"] = file.name
                params[f"{prefix}_mime"] = file.mime_type
                params[f"{prefix}_folder"] = file.folder_path
                params[f"{prefix}_meta"] = json.dumps(file.metadata)

            values_sql = ",\n".join(value_clauses)
            await db.execute(
                text(f"""
                    INSERT INTO catalog_files (id, catalog_id, source_file_id, source_file_name, mime_type,
                        folder_path, page_count, metadata, source_modified_at, sync_status, created_at, updated_at)
                    VALUES {values_sql}
                    ON CONFLICT (catalog_id, source_file_id)
                    DO UPDATE SET
                        source_file_name = EXCLUDED.source_file_name,
                        mime_type = EXCLUDED.mime_type,
                        folder_path = EXCLUDED.folder_path,
                        metadata = EXCLUDED.metadata,
                        -- Not source_modified_at: it is the version last processed, which
                        -- _upsert_catalog_file compares the source's against to see whether the
                        -- file changed. Writing the new one here made every changed file look
                        -- unchanged to a full sync. A new file starts with none: changed until
                        -- processed once.
                        sync_status = 'pending',
                        updated_at = EXCLUDED.updated_at
                """),
                params,
            )

        await db.commit()
        logger.info("Bulk-registered %d files for catalog %s", len(files), catalog_id)

    async def _set_file_sync_status(
        self,
        db: AsyncSession,
        catalog_id: str,
        source_file_id: str,
        status: str,
        *,
        skip_reason: str | None = None,
        processed_version: datetime | None = None,
    ) -> None:
        """Update sync_status (and optionally skip_reason) for a single file.

        ``processed_version`` is the source version a run finished with (processed, or skipped
        for a reason in the file itself): only then is it recorded as ``source_modified_at``, the
        version a later sync compares against. A file whose run failed, or was cancelled or killed,
        keeps the version it had, so the next sync processes it again."""
        await db.execute(
            text("""
                UPDATE catalog_files
                SET sync_status = :status,
                    skip_reason = :skip_reason,
                    source_modified_at = CASE WHEN :record THEN :version ELSE source_modified_at END,
                    updated_at = :now
                WHERE catalog_id = :catalog_id AND source_file_id = :source_file_id
            """),
            {
                "status": status,
                "record": processed_version is not None,
                "version": processed_version,
                "catalog_id": catalog_id,
                "source_file_id": source_file_id,
                "skip_reason": skip_reason,
                "now": datetime.now(timezone.utc),
            },
        )
        await db.commit()

    async def _upsert_catalog_file(
        self,
        db: AsyncSession,
        catalog_id: str,
        file: SourceFile,
        page_count: int,
    ) -> tuple[str, bool, str | None, int]:
        """Upsert a catalog_files record.

        Returns ``(db_id, content_changed, existing_summary, prev_page_count)``
        where *content_changed* is ``True`` when the file's
        ``source_modified_at`` differs from the value already stored in the
        DB (i.e. the source has been modified since the last sync).
        *prev_page_count* is the previously-stored page count (0 for new files).
        """
        # Fetch the existing row (if any) BEFORE upserting so we can detect
        # whether source_modified_at actually changed.
        existing = await db.execute(
            text(
                "SELECT id, source_modified_at, summary, page_count FROM catalog_files WHERE catalog_id = :cid AND source_file_id = :sfid"
            ),
            {"cid": catalog_id, "sfid": file.id},
        )
        existing_row = existing.mappings().first()

        now = datetime.now(timezone.utc)
        result = await db.execute(
            text("""
                INSERT INTO catalog_files (id, catalog_id, source_file_id, source_file_name, mime_type,
                    folder_path, page_count, metadata, source_modified_at, sync_status, synced_at, created_at, updated_at)
                VALUES (:id, :catalog_id, :source_file_id, :name, :mime_type,
                    :folder_path, :page_count, CAST(:metadata AS jsonb), NULL, 'syncing', :now, :now, :now)
                ON CONFLICT (catalog_id, source_file_id)
                DO UPDATE SET
                    source_file_name = EXCLUDED.source_file_name,
                    mime_type = EXCLUDED.mime_type,
                    folder_path = EXCLUDED.folder_path,
                    page_count = catalog_files.page_count,
                    metadata = EXCLUDED.metadata,
                    -- Not source_modified_at: the version last processed, recorded only when a run
                    -- succeeds (_set_file_sync_status), so a failed or cancelled run is retried.
                    sync_status = 'syncing',
                    synced_at = EXCLUDED.synced_at,
                    updated_at = EXCLUDED.updated_at
                RETURNING id
            """),
            {
                "id": str(uuid4()),
                "catalog_id": catalog_id,
                "source_file_id": file.id,
                "name": file.name,
                "mime_type": file.mime_type,
                "folder_path": file.folder_path,
                "page_count": page_count,
                "metadata": __import__("json").dumps(file.metadata),
                "now": now,
            },
        )
        row = result.mappings().first()
        db_id = str(row["id"])

        if existing_row is None:
            # Brand new file — always process
            return db_id, True, None, 0

        existing_summary: str | None = existing_row["summary"]
        prev_page_count: int = existing_row["page_count"] or 0
        prev_modified = existing_row["source_modified_at"]
        # Compare timestamps: if source reports the same modified_at, file is unchanged
        content_changed = prev_modified is None or prev_modified != file.modified_at
        return db_id, content_changed, existing_summary, prev_page_count

    @staticmethod
    def _page_row_params(
        catalog_id: str,
        file_id: str,
        page: ExtractedPage,
        content_hash: str,
        thumbnail_s3_key: str | None,
        indexed_at: datetime | None,
        embed_hash: str | None,
        now: datetime,
    ) -> dict[str, Any]:
        section = _section_of(page)
        return {
            "id": str(uuid4()),
            "catalog_id": catalog_id,
            "file_id": file_id,
            "page_key": _page_key(page),
            "page_number": page.page_number,
            "title": page.title,
            "text_content": page.text_content,
            "speaker_notes": page.speaker_notes,
            "content_hash": content_hash,
            "thumbnail_s3_key": thumbnail_s3_key,
            "source_ref": json.dumps(page.source_ref),
            "metadata": json.dumps(_stored_metadata(page)),
            "section_key": section["key"] if section else None,
            "embed_hash": embed_hash,
            "indexed_at": indexed_at,
            "now": now,
        }

    #: The page upsert's columns, in VALUES order (``_page_row_params`` keys, ``now`` twice).
    _PAGE_COLUMNS = (
        "id, catalog_id, file_id, page_key, page_number, title, text_content, speaker_notes, content_hash, "
        "thumbnail_s3_key, source_ref, metadata, section_key, embed_hash, indexed_at, created_at, updated_at"
    )
    #: What an upsert of an existing page sets. ``indexed_at`` and ``embed_hash`` come from the
    #: caller: NULL for a page whose vector is about to be written, kept for a row-only update.
    _PAGE_ON_CONFLICT = """
        ON CONFLICT (file_id, page_key)
        DO UPDATE SET
            page_number = EXCLUDED.page_number,
            title = EXCLUDED.title,
            text_content = EXCLUDED.text_content,
            speaker_notes = EXCLUDED.speaker_notes,
            content_hash = EXCLUDED.content_hash,
            -- The old image only for the same content: a page whose content changed (another page now
            -- at this number, in a numbered file) and whose new thumbnail failed keeps none, so the
            -- missing-thumbnail retry restores it the next time the file is processed.
            thumbnail_s3_key = CASE WHEN catalog_pages.content_hash = EXCLUDED.content_hash
                THEN COALESCE(EXCLUDED.thumbnail_s3_key, catalog_pages.thumbnail_s3_key)
                ELSE EXCLUDED.thumbnail_s3_key END,
            source_ref = EXCLUDED.source_ref,
            metadata = EXCLUDED.metadata,
            section_key = EXCLUDED.section_key,
            embed_hash = EXCLUDED.embed_hash,
            indexed_at = EXCLUDED.indexed_at,
            updated_at = EXCLUDED.updated_at
    """

    @staticmethod
    def _page_values(suffix: str = "") -> str:
        return (
            f"(:id{suffix}, :catalog_id{suffix}, :file_id{suffix}, :page_key{suffix}, :page_number{suffix}, "
            f":title{suffix}, :text_content{suffix}, :speaker_notes{suffix}, :content_hash{suffix}, "
            f":thumbnail_s3_key{suffix}, CAST(:source_ref{suffix} AS jsonb), CAST(:metadata{suffix} AS jsonb), "
            f":section_key{suffix}, :embed_hash{suffix}, :indexed_at{suffix}, :now{suffix}, :now{suffix})"
        )

    async def _upsert_catalog_page(self, db: AsyncSession, params: dict[str, Any]) -> None:
        """Upsert one catalog_pages row (``_page_row_params``)."""
        await db.execute(
            text(
                f"INSERT INTO catalog_pages ({self._PAGE_COLUMNS}) VALUES {self._page_values()} {self._PAGE_ON_CONFLICT}"
            ),
            params,
        )

    async def _batch_upsert_catalog_pages(
        self,
        db: AsyncSession,
        catalog_id: str,
        file_id: str,
        rows: list[tuple[ExtractedPage, str, str | None, datetime | None, str | None]],
    ) -> None:
        """Upsert pages in one multi-row INSERT: ``(page, content_hash, thumbnail_s3_key,
        indexed_at, embed_hash)`` each.

        Falls back to individual inserts if the batch fails (e.g. a single row
        has bad data), so one corrupt page cannot lose an entire file.
        """
        if not rows:
            return
        now = datetime.now(timezone.utc)
        params = [
            self._page_row_params(catalog_id, file_id, page, ch, key, indexed_at, embed_hash, now)
            for page, ch, key, indexed_at, embed_hash in rows
        ]
        flat: dict[str, Any] = {}
        values = []
        for i, p in enumerate(params):
            values.append(self._page_values(f"_{i}"))
            flat.update({f"{k}_{i}": v for k, v in p.items()})
        sql = text(
            f"INSERT INTO catalog_pages ({self._PAGE_COLUMNS}) VALUES {', '.join(values)} {self._PAGE_ON_CONFLICT}"
        )
        try:
            await db.execute(sql, flat)
        except Exception:
            logger.warning(
                "Batch upsert failed for file %s (%d pages), falling back to individual inserts",
                file_id,
                len(rows),
                exc_info=True,
            )
            # Rollback the failed statement, then insert one by one
            await db.rollback()
            for p in params:
                try:
                    await self._upsert_catalog_page(db, p)
                except Exception:
                    logger.error("Failed to upsert page %s of file %s", p["page_key"], file_id, exc_info=True)

    async def _upsert_sections(self, db: AsyncSession, file_id: str, pages: list[ExtractedPage]) -> None:
        """Insert or update the file's current sections (``catalog_sections``). Runs before its pages
        are written, since a page's ``section_key`` references its section."""
        sections = _sections_of(pages)
        if not sections:
            return
        params: dict[str, Any] = {"file_id": file_id}
        values = []
        for i, section in enumerate(sections):
            values.append(f"(:file_id, :key_{i}, :title_{i}, {i}, :hidden_{i})")
            params.update(
                {
                    f"key_{i}": section["key"],
                    f"title_{i}": section.get("title") or "",
                    f"hidden_{i}": bool(section.get("divider_hidden")),
                }
            )
        await db.execute(
            text(
                "INSERT INTO catalog_sections (file_id, section_key, title, position, divider_hidden) "
                f"VALUES {', '.join(values)} "
                "ON CONFLICT (file_id, section_key) DO UPDATE SET "
                "title = EXCLUDED.title, position = EXCLUDED.position, divider_hidden = EXCLUDED.divider_hidden"
            ),
            params,
        )

    async def _delete_stale_sections(self, db: AsyncSession, file_id: str, pages: list[ExtractedPage]) -> None:
        """Delete the sections the file no longer has. Runs after its pages are written: a page still
        naming one (its own write failed) loses its section_key (the foreign key's SET NULL)."""
        await db.execute(
            text("DELETE FROM catalog_sections WHERE file_id = :file_id AND NOT (section_key = ANY(:keys))"),
            {"file_id": file_id, "keys": [section["key"] for section in _sections_of(pages)]},
        )

    async def _get_stored_pages(self, db: AsyncSession, file_id: str) -> dict[str, _StoredPage]:
        """A file's stored pages by page key (1 query instead of N)."""
        result = await db.execute(
            text(
                "SELECT page_key, page_number, content_hash, thumbnail_s3_key, source_ref, title, section_key, "
                "embed_hash, indexed_at FROM catalog_pages WHERE file_id = :file_id"
            ),
            {"file_id": file_id},
        )
        return {
            row["page_key"]: _StoredPage(
                content_hash=row["content_hash"],
                thumbnail_s3_key=row["thumbnail_s3_key"],
                page_number=row["page_number"],
                source_ref=_json_dict(row["source_ref"]),
                title=row["title"],
                section_key=row["section_key"],
                embed_hash=row["embed_hash"],
                indexed=row["indexed_at"] is not None,
            )
            for row in result.mappings()
        }

    async def _remove_missing_pages(
        self, db: AsyncSession, catalog_id: str, file_id: str, source_file_id: str, current_keys: list[str]
    ) -> list[str]:
        """Remove the pages the file no longer has (slides deleted or hidden), with their vectors.
        Returns their thumbnails' S3 keys, for the caller to delete once the removal is committed.

        The vectors go first: when their delete fails the rows stay, so a later sync of the file can
        still name and remove them (a hit whose row is gone is dropped by search anyway).
        """
        result = await db.execute(
            text(
                "SELECT page_key, thumbnail_s3_key FROM catalog_pages "
                "WHERE file_id = :file_id AND NOT (page_key = ANY(:keys))"
            ),
            {"file_id": file_id, "keys": current_keys},
        )
        rows = [dict(r) for r in result.mappings()]
        if not rows:
            return []
        vector_ids = [_vector_id(source_file_id, r["page_key"]) for r in rows]
        if not await self._delete_vectors(catalog_id, vector_ids, "removed pages"):
            return []
        await db.execute(
            text("DELETE FROM catalog_pages WHERE file_id = :file_id AND NOT (page_key = ANY(:keys))"),
            {"file_id": file_id, "keys": current_keys},
        )
        return [r["thumbnail_s3_key"] for r in rows if r["thumbnail_s3_key"]]

    async def _delete_vectors(self, catalog_id: str, vector_ids: list[str], what: str) -> bool:
        """Delete vectors by id; False (logged) when the store refused. No ids: nothing to do."""
        if not vector_ids:
            return True
        try:
            vector_store = self._get_vector_store(catalog_id, for_delete=True)
            await vector_store.adelete(ids=vector_ids)
            logger.info("Deleted %d vectors for %s in catalog %s", len(vector_ids), what, catalog_id)
            return True
        except Exception as e:
            # A missing index holds no vectors (a catalog being rebuilt, or never indexed): done.
            code = (getattr(e, "response", None) or {}).get("Error", {}).get("Code", "")
            if code in ("NotFoundException", "ResourceNotFoundException"):
                # S3 Vectors answers a missing bucket the same way: say so, in case it is that.
                logger.info(
                    "No vector index for catalog %s: %d vectors for %s count as deleted",
                    catalog_id,
                    len(vector_ids),
                    what,
                )
                return True
            logger.warning("Failed to delete vectors for %s in catalog %s", what, catalog_id, exc_info=True)
            return False

    async def _delete_thumbnails(self, keys: list[str]) -> None:
        """Delete page thumbnails from S3, best effort: an orphaned image is served by nothing."""
        if not keys:
            return
        bucket = config.catalog.thumbnails_s3_bucket
        try:
            async with self._s3_session.create_client("s3", region_name=_AWS_REGION) as s3:
                for start in range(0, len(keys), 1000):
                    await s3.delete_objects(
                        Bucket=bucket,
                        Delete={"Objects": [{"Key": k} for k in keys[start : start + 1000]], "Quiet": True},
                    )
        except Exception:
            logger.warning("Failed to delete %d page thumbnails", len(keys), exc_info=True)

    async def _load_stored_thumbnails(self, keys: list[str | None]) -> dict[str, bytes]:
        """Thumbnails already in our bucket, by S3 key, for embedding a page again (best effort)."""
        wanted = sorted({k for k in keys if k})
        if not wanted:
            return {}
        bucket = config.catalog.thumbnails_s3_bucket
        semaphore = asyncio.Semaphore(THUMB_CONCURRENCY)
        async with self._s3_session.create_client("s3", region_name=_AWS_REGION) as s3:
            loaded = await asyncio.gather(*[_fetch_thumbnail(s3, bucket, k, semaphore) for k in wanted])
        return {k: b for k, b in zip(wanted, loaded) if b}

    async def _mark_indexed(self, file_id: str, embed_hashes: dict[str, str]) -> None:
        """Record that these pages' vectors are written, and what they were embedded from."""
        if not embed_hashes:
            return
        now = datetime.now(timezone.utc)
        async with self._db_session_factory() as index_db:
            await index_db.execute(
                text("""
                    UPDATE catalog_pages AS cp
                    SET indexed_at = :now, embed_hash = v.embed_hash
                    FROM unnest(CAST(:keys AS text[]), CAST(:hashes AS text[])) AS v(page_key, embed_hash)
                    WHERE cp.file_id = :file_id AND cp.page_key = v.page_key
                """),
                {"now": now, "file_id": file_id, "keys": list(embed_hashes), "hashes": list(embed_hashes.values())},
            )
            await index_db.commit()

    async def file_vector_ids(self, db: AsyncSession, file_id: str, source_file_id: str) -> list[str]:
        """The vector ids of a file's pages (for removing the file from the index)."""
        result = await db.execute(
            text("SELECT page_key FROM catalog_pages WHERE file_id = :file_id"),
            {"file_id": file_id},
        )
        return [_vector_id(source_file_id, row["page_key"]) for row in result.mappings()]

    async def _remove_deleted_files(self, db: AsyncSession, catalog_id: str, current_source_ids: set[str]) -> None:
        """Remove files that no longer exist in the source, including their vectors."""
        result = await db.execute(
            text("SELECT id, source_file_id FROM catalog_files WHERE catalog_id = :catalog_id"),
            {"catalog_id": catalog_id},
        )
        vector_ids_to_delete: list[str] = []
        for row in result.mappings():
            if row["source_file_id"] not in current_source_ids:
                # Collect vector IDs before deleting DB rows
                vector_ids_to_delete += await self.file_vector_ids(db, row["id"], row["source_file_id"])
                # CASCADE handles pages
                await db.execute(
                    text("DELETE FROM catalog_files WHERE id = :id"),
                    {"id": row["id"]},
                )

        # Remove vectors for deleted files
        if vector_ids_to_delete:
            try:
                vector_store = self._get_vector_store(catalog_id, for_delete=True)
                await vector_store.adelete(ids=vector_ids_to_delete)
                logger.info("Deleted %d vectors for removed files in catalog %s", len(vector_ids_to_delete), catalog_id)
            except Exception:
                logger.warning("Failed to delete vectors for removed files in catalog %s", catalog_id, exc_info=True)

    async def _delete_file_by_source_id(self, db: AsyncSession, catalog_id: str, source_file_id: str) -> None:
        """Delete a specific file by its source ID, including its vectors."""
        # Collect the pages' vector ids before the rows go
        file_result = await db.execute(
            text("SELECT id FROM catalog_files WHERE catalog_id = :catalog_id AND source_file_id = :source_file_id"),
            {"catalog_id": catalog_id, "source_file_id": source_file_id},
        )
        file_row = file_result.mappings().first()
        vector_ids: list[str] = []
        if file_row:
            vector_ids = await self.file_vector_ids(db, file_row["id"], source_file_id)

        await db.execute(
            text("DELETE FROM catalog_files WHERE catalog_id = :catalog_id AND source_file_id = :source_file_id"),
            {"catalog_id": catalog_id, "source_file_id": source_file_id},
        )

        if vector_ids:
            try:
                vector_store = self._get_vector_store(catalog_id, for_delete=True)
                await vector_store.adelete(ids=vector_ids)
                logger.info("Deleted %d vectors for file %s in catalog %s", len(vector_ids), source_file_id, catalog_id)
            except Exception:
                logger.warning(
                    "Failed to delete vectors for file %s in catalog %s", source_file_id, catalog_id, exc_info=True
                )

    async def _upload_thumbnail(
        self,
        catalog_id: str,
        file_id: str,
        page_key: str,
        image_bytes: bytes,
    ) -> str:
        """Upload a thumbnail to S3 and return the S3 key. Named by page key: a slide's image keeps
        its name when the slide moves, and no other slide's image can take it."""
        bucket = config.catalog.thumbnails_s3_bucket
        key = f"{catalog_id}/{file_id}/page_{page_key}.png"

        async with self._s3_session.create_client("s3", region_name=_AWS_REGION) as s3:
            await s3.put_object(
                Bucket=bucket,
                Key=key,
                Body=image_bytes,
                ContentType="image/png",
            )

        return key

    async def _update_sync_job(self, db: AsyncSession, job_id: str, **fields: Any) -> None:
        """Update a sync job record with the given fields."""
        set_clauses = []
        params: dict[str, Any] = {"job_id": job_id}
        for key, value in fields.items():
            if key == "error_details":
                set_clauses.append(f"{key} = CAST(:{key} AS jsonb)")
                params[key] = json.dumps(value)
            else:
                set_clauses.append(f"{key} = :{key}")
                params[key] = value

        if set_clauses:
            sql = f"UPDATE catalog_sync_jobs SET {', '.join(set_clauses)} WHERE id = :job_id"
            await db.execute(text(sql), params)
            await db.commit()

        # Push update via Socket.IO if callback is set
        await self._emit_sync_progress(job_id, **fields)

    async def _emit_sync_progress(self, job_id: str, **fields: Any) -> None:
        """Push progress via Socket.IO without writing to the database."""
        state = self._job_state.get(job_id)
        callback = state.progress_callback if state else None
        if callback:
            try:
                await callback(job_id, fields)
            except Exception:
                logger.debug("Failed to emit sync progress for job %s", job_id)

    async def _update_catalog_synced(self, db: AsyncSession, catalog_id: str) -> None:
        """Update catalog's last_synced_at timestamp."""
        now = datetime.now(timezone.utc)
        await db.execute(
            text("UPDATE catalogs SET last_synced_at = :now, status = 'active', updated_at = :now WHERE id = :id"),
            {"now": now, "id": catalog_id},
        )

    # --- Summarization & Contextualization ---

    async def _generate_document_summary(
        self, file: SourceFile, pages: list[ExtractedPage], sync_job_id: str | None = None
    ) -> str:
        """Generate a 2-3 sentence document summary via the cheap chat tier (Pass 1).

        Concatenates page texts (capped at ~8K chars) and asks the per-job summarization
        model (see ``resolve_summarization_alias``) to summarize.
        """
        # Resolve per-job cost attribution
        state = self._job_state.get(sync_job_id) if sync_job_id else None
        job_user_sub = state.user_sub if state else None
        job_catalog_id = state.catalog_id if state else None

        # Concatenate page texts, capping at ~8K chars to keep the summary prompt cheap
        combined = ""
        for page in pages:
            chunk = f"--- Page {page.page_number}: {page.title} ---\n{page.text_content}\n"
            if len(combined) + len(chunk) > 8000:
                break
            combined += chunk

        if not combined.strip():
            return f"Document: {file.name}"

        # Alias resolved once per job from the chat:low/chat fleet default (see
        # resolve_summarization_alias). None when no chat tier is set — degrade gracefully.
        model_id = state.summarization_model if state else None
        if not model_id:
            logger.warning("No summarization model configured, using fallback for %s", file.name)
            return f"Document: {file.name}"

        prompt = (
            "Summarize this document in 2-3 sentences. Include: document type, "
            "subject matter, time period if mentioned, and key topics covered.\n\n"
            f"Document name: {file.name}\n\n{combined}"
        )

        # Summarize via the Model Gateway. Cost is captured proxy-side from
        # the spend_logs_metadata below — no in-app cost logging needed.
        try:
            text = await gateway_chat(
                prompt,
                model=model_id,
                max_tokens=200,
                metadata={"user_sub": job_user_sub, "catalog_id": job_catalog_id},
            )
            # Empty content (refusal / no text) is a successful-but-useless response now that
            # gateway_chat returns "" instead of None — fall back rather than store a blank summary.
            return text.strip() or f"Document: {file.name}"
        except Exception:
            logger.warning("Failed to generate summary for %s, using fallback", file.name)
            return f"Document: {file.name}"

    async def _update_file_summary(self, db: AsyncSession, file_id: str, summary: str) -> None:
        """Update the summary field on a catalog_files record."""
        await db.execute(
            text("UPDATE catalog_files SET summary = :summary, updated_at = :now WHERE id = :id"),
            {"summary": summary, "now": datetime.now(timezone.utc), "id": file_id},
        )
