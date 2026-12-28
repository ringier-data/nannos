"""Catalog MCP tools: ``console_list_catalogs`` and ``console_catalog_search``.

Both read, and both answer for the caller's own view: the catalogs they own or that are
shared with one of their groups (never the administrator's view of every catalog, which a
Bearer caller cannot ask for anyway). The search is the only implementation of catalog
retrieval: agents reach it through these tools (the search is an essential tool of the agents
the orchestrator hosts, when the user has catalogs) and outside apps through the tool-gateway.
"""

from __future__ import annotations

import dataclasses
import logging
import time
from collections.abc import Iterable
from datetime import datetime
from enum import StrEnum
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from ringier_a2a_sdk.cost_tracking.attribution import attribution_scope
from ringier_a2a_sdk.embeddings import GatewayEmbeddings
from sqlalchemy import text

from ..catalog.search import SECTION_SLIDES_SQL, CatalogPagesError, postgres_pages, search_catalogs, section_slides
from ..config import config
from ..db.session import DbSession
from ..dependencies import get_token_claims_from_request, require_auth_or_bearer_token
from ..models.catalog import Catalog
from ..models.user import User
from ..services.feature_status import get_embedding_readiness
from ..services.forwarded_attribution import forwarded_attribution
from ..services.llm_gateway import gateway_model_provider

logger = logging.getLogger(__name__)

# Its own prefix: under /api/v1/catalogs a one-segment path would be read as a catalog id.
router = APIRouter(prefix="/api/v1/catalog-tools")


class CatalogSummary(BaseModel):
    id: str
    name: str
    description: str | None = None
    owned: bool = Field(description="True when the catalog is yours, false when it is shared with you.")
    source_type: str
    status: str
    total_pages: int
    indexed_pages: int = Field(description="Pages that can be found by console_catalog_search.")
    last_synced_at: datetime | None = None


class CatalogToolListResponse(BaseModel):
    catalogs: list[CatalogSummary] = Field(default_factory=list)


class CatalogSearchRequest(BaseModel):
    query: str = Field(
        ...,
        min_length=1,
        description=(
            "What to look for, in natural language. Be specific about the content, e.g. "
            "'Q1 revenue breakdown by region' or 'customer testimonials slide'."
        ),
    )
    top_k: int = Field(10, ge=1, le=50, description="Maximum number of results.")
    slides_only: bool = Field(
        False,
        description=(
            "Only native Google Slides pages. Set it when the results are to be rebuilt as editable "
            "slides through the Google Slides API (a .pptx or PDF page cannot be)."
        ),
    )
    include_thumbnails: bool = Field(
        False,
        description=(
            "Add a preview image link to each result. Ask for it only when the images are needed (to show "
            "slide previews to the user, or to inspect a slide visually): each link is long and works for "
            "one hour for anyone who has it. Not available to outside apps."
        ),
    )
    catalog_ids: list[str] | None = Field(
        None,
        description="Search only these catalogs (ids from console_list_catalogs). Omit to search all of yours.",
    )
    presentation_ids: list[str] | None = Field(
        None,
        description=(
            "Search only these files: their presentation_id or file_id from earlier results (e.g. only the "
            "deck in the output language). Omit to search every file of the catalogs."
        ),
    )


class CatalogSection(BaseModel):
    """A section of a Google Slides deck: a divider slide and the slides up to the next divider."""

    title: str = Field(description="The section's title: the title on its divider (front page) slide.")
    start_page_object_id: str = Field(description="Slide id of the section's divider (front page).")
    slide_indices: list[int] = Field(
        default_factory=list,
        description=(
            "The section's visible slides as 0-based deck positions, in deck order, the divider first. "
            "When the divider is hidden it is not in the list (start_page_object_id then names a slide "
            "search never returns) and the section has no front page to copy."
        ),
    )
    slide_ids: list[str] = Field(
        default_factory=list,
        description="The ids of the same slides, aligned with slide_indices: prefer them where a slide tool takes ids.",
    )
    matched_slide_indices: list[int] | None = Field(
        None,
        description=(
            "The slides of this section that matched the query, in deck order (this result's slide among "
            "them): a section is returned once, as its nearest slide."
        ),
    )
    matched_slide_ids: list[str] | None = Field(
        None, description="The ids of the same slides, aligned with matched_slide_indices."
    )


class CatalogSourceRefType(StrEnum):
    """The kind of file a catalog page comes from (a named enum: a stable name in the API schema)."""

    GOOGLE_SLIDES = "google_slides"
    PPTX = "pptx"
    PDF = "pdf"
    GOOGLE_DOCS_PDF = "google_docs_pdf"


class CatalogSourceRef(BaseModel):
    """Where a result's page lives in its source file. Which fields are present depends on ``type``."""

    model_config = ConfigDict(extra="ignore")

    type: CatalogSourceRefType = Field(
        description=(
            "The kind of source: google_slides (a native Google Slides deck, the only kind whose slides can "
            "be copied with the Slides tools), pptx, pdf or google_docs_pdf (a Google Doc, read as PDF)."
        )
    )
    file_id: str | None = Field(None, description="Google Drive id of the source file.")
    presentation_id: str | None = Field(
        None, description="google_slides: the presentation id, the source deck for the slide tools."
    )
    page_object_id: str | None = Field(
        None, description="google_slides: the slide's id, which still names it after slides are added or moved."
    )
    slide_index: int | None = Field(
        None,
        description=(
            "google_slides: the slide's 0-based position in the whole deck, hidden slides counted, as "
            "the slide tools take it (unlike page_number, which counts visible slides from 1). pptx: the "
            "0-based position among visible slides."
        ),
    )
    slide_id: int | None = Field(None, description="pptx: the slide's id in the file, kept when slides move.")
    page_number: int | None = Field(None, description="pdf, google_docs_pdf: the 1-based page in the file.")
    section: CatalogSection | None = Field(
        None,
        description=(
            "google_slides, when the deck has section dividers and the slide comes after one: the section "
            "it belongs to, to copy the whole section or a part of it with its front page."
        ),
    )


def _source_ref(raw: dict[str, Any]) -> CatalogSourceRef | None:
    """The stored reference as the tool's type. One that does not fit (none stored, no ``type``, an
    older shape) is left out of its result rather than failing the whole search."""
    if not raw or not raw.get("type"):
        return None
    try:
        return CatalogSourceRef.model_validate(raw)
    except ValidationError:
        logger.warning("Catalog source_ref of type %s does not fit CatalogSourceRef", raw.get("type"))
        return None


class CatalogSearchResult(BaseModel):
    catalog_id: str
    catalog_name: str | None = None
    file_name: str
    folder_path: str
    mime_type: str
    page_number: int | None = None
    page_count: int | None = None
    title: str
    content: str = Field(description="The start of the page's text.")
    distance: float = Field(
        description=(
            "Cosine distance to the query: lower is closer. Only meaningful compared with the other results "
            "of the same search, never as an absolute score."
        )
    )
    thumbnail_url: str | None = Field(
        None, description="Preview image of the page, with include_thumbnails; the link works for one hour."
    )
    source_ref: CatalogSourceRef | None = Field(
        None,
        description="Where the page lives in its source file, to copy or extract the original. Hidden slides are never returned.",
    )


class CatalogSearchDocument(BaseModel):
    """A file the results come from, named once however many of its pages matched."""

    catalog_id: str
    file_name: str
    folder_path: str
    summary: str = Field(description="What the whole file is about.")


class CatalogSearchResponse(BaseModel):
    results: list[CatalogSearchResult] = Field(default_factory=list)
    documents: list[CatalogSearchDocument] = Field(
        default_factory=list, description="The files of the results, each once, with a summary of the file."
    )
    searched_catalogs: int = 0
    note: str | None = None


#: An embedding alias's provider family, kept briefly: it selects the request profile, and
#: reading it is a listing of every model on the gateway.
_PROVIDER_TTL_SECONDS = 300.0
_providers: dict[str, tuple[float, str]] = {}


async def _provider_of(alias: str) -> str | None:
    """``gateway_model_provider`` with a short memory. An unreadable answer is not kept, so
    the next search asks again instead of embedding with the generic profile for minutes."""
    cached = _providers.get(alias)
    if cached is not None and cached[0] > time.monotonic():
        return cached[1]
    provider = await gateway_model_provider(alias)
    if provider:
        _providers[alias] = (time.monotonic() + _PROVIDER_TTL_SECONDS, provider)
    return provider


#: Catalog ids named in one log line, then a count of the rest.
_LOGGED_IDS = 20


def _ids(ids: Iterable[str]) -> str:
    listed = list(ids)
    more = len(listed) - _LOGGED_IDS
    return ",".join(listed[:_LOGGED_IDS]) + (f",+{more} more" if more > 0 else "")


async def _from_outside_app(request: Request) -> bool:
    """Whether the call comes through the tool-gateway, which is how an outside app (the MCP
    front door) reaches console tools: the user's token was exchanged by the gateway's client.
    Nannos's own agents and a browser session call this backend themselves."""
    claims = await get_token_claims_from_request(request)
    return bool(claims) and claims.get("azp") in config.tool_gateway.front_door_token_callers


async def _own_catalogs(request: Request, db: DbSession, user: User) -> list[Catalog]:
    catalogs, _ = await request.app.state.catalog_service.get_accessible_catalogs(db, user, is_admin=False)
    return catalogs


@router.get(
    "/list",
    response_model=CatalogToolListResponse,
    response_model_exclude_none=True,
    tags=["MCP"],
    operation_id="console_list_catalogs",
    summary="List the document catalogs you can search.",
    description=(
        "Catalogs are indexed document collections (Google Drive folders: presentations, PDFs, documents). "
        "Returns the ones you own or that are shared with you, with how many of their pages are indexed. "
        "Search them with console_catalog_search."
    ),
)
async def list_catalogs_mcp(
    request: Request,
    db: DbSession,
    user: User = Depends(require_auth_or_bearer_token),
) -> CatalogToolListResponse:
    return CatalogToolListResponse(
        catalogs=[
            CatalogSummary(
                id=c.id,
                name=c.name,
                description=c.description,
                owned=c.owner_user_id == user.id,
                source_type=c.source_type.value,
                status=c.status.value,
                total_pages=c.total_pages,
                indexed_pages=c.indexed_pages,
                last_synced_at=c.last_synced_at,
            )
            for c in await _own_catalogs(request, db, user)
        ]
    )


@router.post(
    "/search",
    response_model=CatalogSearchResponse,
    response_model_exclude_none=True,
    tags=["MCP"],
    operation_id="console_catalog_search",
    summary="Search your document catalogs for relevant slides, pages and content.",
    description=(
        "Semantic search over the pages of your catalogs (indexed Google Drive presentations, PDFs and "
        "documents). Each result names its file and folder, the page number and title, the start of the "
        "page's text and a source reference for extracting the original page; `documents` summarizes each "
        "file the results come from, once. Several searches for different aspects of a request can run "
        "in parallel; presentation_ids limits a search to given files.\n\n"
        "A deck section is returned once, as its nearest slide, with source_ref.section.matched_slide_ids "
        "(and matched_slide_indices) listing all its slides that matched the query. distance only ranks the results of one search: when no "
        "result's title or text is about what you asked, the catalog does not have it, and rewording the "
        "query will not find it.\n\n"
        "source_ref, by its type:\n"
        "- google_slides: presentation_id; page_object_id (the slide's id: prefer it where a slide tool takes "
        "ids, it still names the slide after slides are added or moved); slide_index (0-based position in the "
        "whole deck, hidden slides counted, as of the last sync; unlike page_number, which counts visible slides "
        "from 1); and, when the slide comes after a section divider, section: {title, start_page_object_id (the "
        "divider), slide_ids and slide_indices (the section's visible slides in deck order, divider first; a "
        "hidden divider is not in it), matched_slide_ids and matched_slide_indices (those of them that matched "
        "the query, in deck order)}, to take the whole section or a part of it with its front page.\n"
        "- pptx: file_id, slide_index, slide_id.\n"
        "- pdf, google_docs_pdf: file_id, page_number.\n"
        "Hidden slides are never returned. Positions and sections are as of the catalog's last sync; "
        "where console_catalog_section_slides is among your tools, it lists the slides, with their titles, of "
        "the sections you pick."
    ),
)
async def catalog_search_mcp(
    request: Request,
    body: CatalogSearchRequest,
    db: DbSession,
    user: User = Depends(require_auth_or_bearer_token),
) -> CatalogSearchResponse:
    catalogs = await _own_catalogs(request, db, user)
    if not catalogs:
        return CatalogSearchResponse(note="You have no catalogs: none is yours or shared with you.")

    notes: list[str] = []
    # An empty list is "no restriction", like leaving it out: a model sends [] for "all".
    if body.catalog_ids:
        asked = set(body.catalog_ids)
        unknown = asked - {c.id for c in catalogs}
        if unknown:
            notes.append(
                f"{len(unknown)} of the given catalog ids are not catalogs of yours and were skipped "
                "(console_list_catalogs lists yours)."
            )
        catalogs = [c for c in catalogs if c.id in asked]
        if not catalogs:
            # Nothing was selected: not an indexing problem.
            return CatalogSearchResponse(note=" ".join(notes))
    # A catalog without an indexed page has nothing to find (and may have no index at all).
    searchable = [c for c in catalogs if c.indexed_pages > 0]
    if not searchable:
        notes.append("None of the catalogs to search has indexed pages yet.")
        return CatalogSearchResponse(note=" ".join(notes))
    file_ids: dict[str, list[str]] | None = None
    wanted = sorted({p.strip() for p in body.presentation_ids or [] if p.strip()})
    if wanted:
        rows = (
            (
                await db.execute(
                    text("""
                    SELECT catalog_id::text AS catalog_id, id::text AS file_id, source_file_id
                    FROM catalog_files
                    WHERE catalog_id = ANY(CAST(:catalogs AS uuid[])) AND source_file_id = ANY(CAST(:ids AS text[]))
                """),
                    {"catalogs": [c.id for c in searchable], "ids": wanted},
                )
            )
            .mappings()
            .all()
        )
        file_ids = {}
        for r in rows:
            file_ids.setdefault(r["catalog_id"], []).append(r["file_id"])
        unknown = set(wanted) - {r["source_file_id"] for r in rows}
        if unknown:
            notes.append(f"{len(unknown)} of the given presentation_ids are not files of the searched catalogs.")
        if not file_ids:
            return CatalogSearchResponse(searched_catalogs=0, note=" ".join(notes))
        # Only these catalogs are queried: counted, and an outage of theirs reported, as searched.
        searchable = [c for c in searchable if c.id in file_ids]

    status, alias, reason = await get_embedding_readiness(request, db)
    if status != "ready" or not alias:
        raise HTTPException(
            status_code=422,
            detail=f"Catalog search is unavailable: {reason or 'no usable default embedding model is configured.'}",
        )
    embeddings = GatewayEmbeddings(role="query", model_id=alias, provider=await _provider_of(alias), user_sub=user.sub)

    # A signed link is a credential of its own (no sign-in, one hour): never handed to an
    # outside app, whatever its model asks for. A server-side rule, not the caller's choice.
    thumbnails = body.include_thumbnails
    if thumbnails and await _from_outside_app(request):
        thumbnails = False
        notes.append("Thumbnail links are not available to outside apps.")

    started = time.monotonic()
    # The caller's forwarded context, not a console scope of our own: the search is a step in
    # an agent's turn that this service hosts (see services/spend_attribution). The identity
    # is the validated token's, never the header's.
    with attribution_scope(**{**forwarded_attribution(request), "user_sub": user.sub}):
        try:
            run = await search_catalogs(
                body.query,
                [c.id for c in searchable],
                embeddings=embeddings,
                pages=postgres_pages(db),
                top_k=body.top_k,
                slides_only=body.slides_only,
                thumbnails=thumbnails,
                file_ids=file_ids,
            )
        except CatalogPagesError:
            logger.exception("console_catalog_search: the matched pages could not be read")
            raise HTTPException(status_code=502, detail="Catalog search failed: the matching pages could not be read.")
        except Exception:
            logger.exception("console_catalog_search: the query could not be embedded (model=%s)", alias)
            raise HTTPException(status_code=502, detail="Catalog search failed: the query could not be embedded.")
    # Every catalog searched has indexed pages, so an index that is missing is a fault too (the
    # index was removed, or this service points at the wrong vector bucket), not "nothing yet".
    unavailable = len(run.failed_catalog_ids) + len(run.missing_catalog_ids)
    logger.info(
        "console_catalog_search user=%s catalogs=%s failed=%d missing=%d results=%d ms=%d",
        user.id,
        _ids(c.id for c in searchable),
        len(run.failed_catalog_ids),
        len(run.missing_catalog_ids),
        len(run.hits),
        int((time.monotonic() - started) * 1000),
    )
    if run.missing_catalog_ids:
        logger.warning(
            "console_catalog_search: catalogs with indexed pages have no index in the vector bucket: %s",
            ",".join(run.missing_catalog_ids),
        )
    if unavailable == len(searchable):
        # Not "nothing found": the caller must be able to tell an outage from an empty result.
        raise HTTPException(status_code=502, detail="Catalog search failed: no catalog index could be queried.")
    if unavailable:
        notes.append(
            f"{unavailable} of {len(searchable)} catalogs could not be searched; the results come from the others."
        )
    if not run.hits:
        notes.append("No relevant pages found.")
    elif run.short_after_folding:
        notes.append(
            f"Fewer results than the {body.top_k} asked: nearby slides were folded into their sections "
            "(matched_slide_ids), and more sections may lie further out. Narrow the query, or search "
            "again with a larger top_k."
        )

    names = {c.id: c.name for c in searchable}
    fields = CatalogSearchResult.model_fields
    return CatalogSearchResponse(
        results=[
            CatalogSearchResult(
                **{
                    k: v
                    for k, v in dataclasses.asdict(h).items()
                    if k in fields and k not in ("distance", "source_ref")
                },
                source_ref=_source_ref(h.source_ref),
                catalog_name=names.get(h.catalog_id),
                distance=round(h.distance, 4),
            )
            for h in run.hits
        ],
        documents=list(
            {
                (h.catalog_id, h.folder_path, h.file_name): CatalogSearchDocument(
                    catalog_id=h.catalog_id,
                    file_name=h.file_name,
                    folder_path=h.folder_path,
                    summary=h.document_summary,
                )
                for h in run.hits
                if h.document_summary
            }.values()
        ),
        searched_catalogs=len(searchable),
        note=" ".join(notes) or None,
    )


def _like_escape(value: str) -> str:
    """``value`` as literal text inside an ILIKE pattern (its % and _ match themselves)."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


#: Most decks, and most sections per deck, one call may ask for.
_MAX_PICKS = 10
_MAX_SECTIONS_PER_PICK = 20


class CatalogSectionPick(BaseModel):
    """The sections wanted from one deck."""

    presentation_id: str = Field(min_length=1, description="The deck: a search result's source_ref.presentation_id.")
    sections: list[str] = Field(
        min_length=1,
        max_length=_MAX_SECTIONS_PER_PICK,
        description=(
            'The sections: each a text its title contains (case ignored, e.g. "Pricing") or its '
            "start_page_object_id from a search result's source_ref.section (needed when several sections share a "
            "title, or one has none)."
        ),
    )


class CatalogSectionSlidesRequest(BaseModel):
    catalog_id: str = Field(description="The catalog to read (an id from console_list_catalogs).")
    picks: list[CatalogSectionPick] = Field(
        min_length=1,
        max_length=_MAX_PICKS,
        description="One entry per deck, with the sections wanted from it: every deck and section in one call.",
    )


class CatalogSlide(BaseModel):
    page_object_id: str | None = Field(None, description="The slide's id: it still names this slide after slides move.")
    slide_index: int = Field(description="The slide's 0-based position in the deck as of the last sync.")
    title: str = Field(description="The slide's title (an untitled slide: the first line of its text).")


class CatalogSectionSlides(BaseModel):
    title: str = Field(description="The section's title: the title on its divider (front page) slide.")
    start_page_object_id: str = Field(description="Slide id of the section's divider.")
    divider_hidden: bool = Field(False, description="The divider is hidden: the section has no front page to copy.")
    slides: list[CatalogSlide] = Field(
        default_factory=list,
        description="The section's visible slides in deck order, the divider first (unless hidden).",
    )


class CatalogDeckSlides(BaseModel):
    """One pick's answer: the deck and the sections of it that matched."""

    presentation_id: str = Field(description="The deck asked for, as the slide tools take it.")
    file_name: str | None = Field(None, description="The deck's file name (absent when no such deck was found).")
    sections: list[CatalogSectionSlides] = Field(default_factory=list)
    note: str | None = Field(
        None, description="Why this pick returned less than asked: deck not found, or sections named that matched none."
    )


class CatalogSectionSlidesResponse(BaseModel):
    decks: list[CatalogDeckSlides] = Field(default_factory=list, description="One entry per pick, in the order asked.")
    note: str | None = None


def _unmatched(wanted: list[str], found: list[CatalogSectionSlides]) -> list[str]:
    """The entries of ``wanted`` that picked none of the sections ``found``: an entry matched by id,
    or by being text a found section's title contains (case ignored)."""
    return [
        e for e in wanted if not any(s.start_page_object_id == e or e.casefold() in s.title.casefold() for s in found)
    ]


async def _section_slides_of(db: DbSession, file_id: str, wanted: list[str]) -> list[CatalogSectionSlides]:
    """The sections of one deck that ``wanted`` names, in deck order, each with its slides. An entry that
    is one of the deck's section ids names that section only; any other entry is a text the title
    contains (% and _ as themselves)."""
    rows = (
        (
            await db.execute(
                text(f"""
                SELECT s.section_key, s.title, s.divider_hidden, {SECTION_SLIDES_SQL} AS slides
                FROM catalog_sections s
                WHERE s.file_id = CAST(:file_id AS uuid)
                  AND EXISTS (
                    SELECT 1 FROM unnest(CAST(:entries AS text[]), CAST(:patterns AS text[])) AS e(v, pattern)
                    WHERE s.section_key = e.v
                       OR (
                         s.title ILIKE e.pattern
                         AND NOT EXISTS (
                           SELECT 1 FROM catalog_sections k WHERE k.file_id = s.file_id AND k.section_key = e.v
                         )
                       )
                  )
                ORDER BY s.position
            """),
                {"file_id": file_id, "entries": wanted, "patterns": [f"%{_like_escape(t)}%" for t in wanted]},
            )
        )
        .mappings()
        .all()
    )
    return [
        CatalogSectionSlides(
            title=r["title"],
            start_page_object_id=r["section_key"],
            divider_hidden=r["divider_hidden"],
            slides=[
                CatalogSlide(page_object_id=x.get("page_object_id"), slide_index=x["slide_index"], title=x["title"])
                for x in section_slides(r["slides"])
            ],
        )
        for r in rows
    ]


@router.post(
    "/section-slides",
    response_model=CatalogSectionSlidesResponse,
    response_model_exclude_none=True,
    tags=["MCP"],
    operation_id="console_catalog_section_slides",
    summary="The slides, with their titles, of the sections you pick in your slide decks.",
    description=(
        "For the sections you picked, in one or more decks: each section's slides in deck order, the divider "
        "first, each with its id (page_object_id), its 0-based deck position as of the catalog's last sync, and "
        "its title. A search result's source_ref.section already gives a section's positions; use this to choose "
        "which of its slides to take (front page first). Prefer the ids when a slide tool takes them: a position "
        "is wrong once slides are added or moved in the deck, an id still names its slide. Put every deck "
        "and section in one call. A deck not found, or a section not matched, is noted on that deck's entry "
        "without failing the others."
    ),
)
async def catalog_section_slides_mcp(
    request: Request,
    body: CatalogSectionSlidesRequest,
    db: DbSession,
    user: User = Depends(require_auth_or_bearer_token),
) -> CatalogSectionSlidesResponse:
    if body.catalog_id not in {c.id for c in await _own_catalogs(request, db, user)}:
        return CatalogSectionSlidesResponse(note="No such catalog among yours (see console_list_catalogs).")
    ids = sorted({p.presentation_id.strip() for p in body.picks})
    files = {
        r["source_file_id"]: r
        for r in (
            await db.execute(
                text("""
                    SELECT cf.id::text AS file_id, cf.source_file_id, cf.source_file_name
                    FROM catalog_files cf
                    WHERE cf.catalog_id = CAST(:catalog_id AS uuid) AND cf.source_file_id = ANY(CAST(:ids AS text[]))
                """),
                {"catalog_id": body.catalog_id, "ids": ids},
            )
        )
        .mappings()
        .all()
    }
    decks: list[CatalogDeckSlides] = []
    for pick in body.picks:
        pid = pick.presentation_id.strip()
        file = files.get(pid)
        if file is None:
            decks.append(
                CatalogDeckSlides(
                    presentation_id=pid,
                    note="No deck in this catalog has this presentation_id (take it from a search result).",
                )
            )
            continue
        wanted = [t.strip() for t in pick.sections if t.strip()]
        found = await _section_slides_of(db, file["file_id"], wanted) if wanted else []
        note = None
        if not wanted:
            note = "Name at least one section, by title or id."
        elif not found:
            note = "No section of this deck matches, by title or id, any of: " + ", ".join(wanted) + "."
        elif missed := _unmatched(wanted, found):
            note = "No section matched, by title or id: " + ", ".join(missed) + "."
        decks.append(
            CatalogDeckSlides(presentation_id=pid, file_name=file["source_file_name"], sections=found, note=note)
        )
    return CatalogSectionSlidesResponse(decks=decks)
