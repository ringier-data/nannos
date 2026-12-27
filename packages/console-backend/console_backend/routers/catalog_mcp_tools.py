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

from fastapi import APIRouter, Depends, HTTPException, Query, Request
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


class CatalogSection(BaseModel):
    """A section of a Google Slides deck: a divider slide and the slides up to the next divider."""

    title: str = Field(description="The section's title: the title on its divider (front page) slide.")
    start_page_object_id: str = Field(description="Slide id of the section's divider (front page).")
    slide_indices: list[int] = Field(
        default_factory=list,
        description=(
            "The section's visible slides as 0-based deck positions, in deck order, the divider first. "
            "When the divider is hidden it is not in the list (start_page_object_id then names a slide "
            "search never returns) and the section has no front page to copy. Pass them, or a part that "
            "keeps the divider first, to copy_slides to copy the section."
        ),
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
        None, description="google_slides: the presentation id, the source_presentation_id for copy_slides."
    )
    page_object_id: str | None = Field(None, description="google_slides: the slide's id.")
    slide_index: int | None = Field(
        None,
        description=(
            "google_slides: the slide's 0-based position in the whole deck, hidden slides counted, as "
            "copy_slides takes it (unlike page_number, which counts visible slides from 1). pptx: the "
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
    distance: float = Field(description="Cosine distance to the query: lower is closer.")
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
        "in parallel.\n\n"
        "source_ref, by its type:\n"
        "- google_slides: presentation_id; page_object_id (the slide's id); slide_index (0-based position "
        "in the whole deck, hidden slides counted: what copy_slides takes, unlike page_number, which counts "
        "visible slides from 1); and, when the slide comes after a section divider, section: {title, "
        "start_page_object_id (the divider), slide_indices (the section's visible slides in deck order, "
        "divider first; a hidden divider is not in it)}, to copy the whole section or a part of it with its "
        "front page.\n"
        "- pptx: file_id, slide_index, slide_id.\n"
        "- pdf, google_docs_pdf: file_id, page_number.\n"
        "Hidden slides are never returned. Positions and sections are as of the catalog's last sync; "
        "where console_catalog_deck_outline and console_catalog_section_slides are among your tools, they "
        "list a deck's sections, and the slides of the sections you pick, without searching."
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


class CatalogDeckRef(BaseModel):
    file_name: str
    presentation_id: str = Field(description="The deck's id, the source_presentation_id for copy_slides.")


class CatalogOutlineSection(BaseModel):
    title: str = Field(description="The section's title: the title on its divider (front page) slide.")
    start_page_object_id: str = Field(description="Slide id of the section's divider; names it in sections.")
    divider_hidden: bool = Field(False, description="The divider is hidden: the section has no front page to copy.")
    slide_indices: list[int] = Field(
        default_factory=list,
        description="The section's visible slides as 0-based deck positions, in order, the divider first (unless hidden).",
    )


class CatalogDeckOutlineResponse(BaseModel):
    deck: CatalogDeckRef | None = None
    sections: list[CatalogOutlineSection] = Field(default_factory=list)
    matching_decks: list[CatalogDeckRef] | None = Field(
        None, description="When `deck` named more than one deck: the decks it matched, to call again with one id."
    )
    note: str | None = None


class CatalogSlide(BaseModel):
    slide_index: int = Field(description="The slide's 0-based position in the deck, as copy_slides takes it.")
    title: str = Field(description="The slide's title (an untitled slide: the first line of its text).")


class CatalogSectionSlides(BaseModel):
    title: str = Field(description="The section's title: the title on its divider (front page) slide.")
    start_page_object_id: str = Field(description="Slide id of the section's divider.")
    divider_hidden: bool = Field(False, description="The divider is hidden: the section has no front page to copy.")
    slides: list[CatalogSlide] = Field(
        default_factory=list,
        description="The section's visible slides in deck order, the divider first (unless hidden).",
    )


class CatalogSectionSlidesResponse(BaseModel):
    deck: CatalogDeckRef | None = None
    sections: list[CatalogSectionSlides] = Field(default_factory=list)
    matching_decks: list[CatalogDeckRef] | None = Field(
        None, description="When `deck` named more than one deck: the decks it matched, to call again with one id."
    )
    note: str | None = None


#: Decks named in an ambiguity note, at most.
_DECK_CANDIDATES = 20


def _deck_query() -> Any:
    """The ``deck`` argument both deck tools take (a fresh ``Query`` per route)."""
    return Query(
        description=(
            "The deck: its presentation_id (a search result's source_ref.presentation_id), or text its file name "
            "contains (case ignored). A text that matches more than one deck returns their names and ids, to call "
            "again with one."
        )
    )


@dataclasses.dataclass
class _DeckLookup:
    """The one deck a ``deck`` argument names, or why there is none (a note, the decks it matched)."""

    file_id: str | None = None
    ref: CatalogDeckRef | None = None
    matching: list[CatalogDeckRef] | None = None
    note: str | None = None


async def _find_deck(request: Request, db: DbSession, user: User, catalog_id: str, deck: str) -> _DeckLookup:
    """Resolve ``deck`` in one of the user's catalogs: an exact presentation id wins, else the decks
    with sections whose file name contains the text; more than one is returned, not guessed."""
    if catalog_id not in {c.id for c in await _own_catalogs(request, db, user)}:
        return _DeckLookup(note="No such catalog among yours (see console_list_catalogs).")
    deck = deck.strip()
    if not deck:
        return _DeckLookup(note="Name the deck: its presentation_id or text its file name contains.")
    candidates = (
        (
            await db.execute(
                text("""
                    SELECT cf.id::text AS file_id, cf.source_file_id, cf.source_file_name,
                           cf.source_file_id = :deck AS exact
                    FROM catalog_files cf
                    WHERE cf.catalog_id = CAST(:catalog_id AS uuid)
                      AND (cf.source_file_id = :deck OR cf.source_file_name ILIKE :name)
                      AND EXISTS (SELECT 1 FROM catalog_sections s WHERE s.file_id = cf.id)
                    ORDER BY exact DESC, cf.source_file_name
                    LIMIT :limit
                """),
                {
                    "catalog_id": catalog_id,
                    "deck": deck,
                    "name": f"%{_like_escape(deck)}%",
                    "limit": _DECK_CANDIDATES + 1,
                },
            )
        )
        .mappings()
        .all()
    )
    if candidates and candidates[0]["exact"]:
        candidates = candidates[:1]
    if not candidates:
        return _DeckLookup(note=f"No deck with sections in this catalog matches {deck!r}.")
    refs = [CatalogDeckRef(file_name=c["source_file_name"], presentation_id=c["source_file_id"]) for c in candidates]
    if len(candidates) > 1:
        shown = refs[:_DECK_CANDIDATES]
        more = " (and more: name it more precisely)" if len(refs) > _DECK_CANDIDATES else ""
        return _DeckLookup(
            matching=shown, note=f"{len(shown)} decks match {deck!r}{more}: call again with one presentation_id."
        )
    return _DeckLookup(file_id=candidates[0]["file_id"], ref=refs[0])


async def _deck_sections(db: DbSession, file_id: str, wanted: list[str]) -> list[Any]:
    """A deck's sections in order, with their slides: all of them, or those ``wanted`` names. An
    entry that is one of the deck's section ids names that section only; any other entry is a text
    the title contains (% and _ as themselves)."""
    return list(
        (
            await db.execute(
                text(f"""
                SELECT s.section_key, s.title, s.divider_hidden, {SECTION_SLIDES_SQL} AS slides
                FROM catalog_sections s
                WHERE s.file_id = CAST(:file_id AS uuid)
                  AND (
                    cardinality(CAST(:entries AS text[])) = 0
                    OR EXISTS (
                      SELECT 1 FROM unnest(CAST(:entries AS text[]), CAST(:patterns AS text[])) AS e(v, pattern)
                      WHERE s.section_key = e.v
                         OR (
                           s.title ILIKE e.pattern
                           AND NOT EXISTS (
                             SELECT 1 FROM catalog_sections k WHERE k.file_id = s.file_id AND k.section_key = e.v
                           )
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


@router.get(
    "/deck-outline",
    response_model=CatalogDeckOutlineResponse,
    response_model_exclude_none=True,
    tags=["MCP"],
    operation_id="console_catalog_deck_outline",
    summary="Outline one slide deck in your catalogs: its sections and their slide positions.",
    description=(
        "Every section of one deck, in order, as of the catalog's last sync: its title, its divider slide's id "
        "and its slides as 0-based deck positions, the divider first. Use it to see what a deck offers; to "
        "choose slides within the sections you pick, console_catalog_section_slides gives their titles. "
        "Only native Google Slides decks with section dividers have sections."
    ),
)
async def catalog_deck_outline_mcp(
    request: Request,
    db: DbSession,
    catalog_id: str = Query(description="The catalog to read (an id from console_list_catalogs)."),
    deck: str = _deck_query(),
    user: User = Depends(require_auth_or_bearer_token),
) -> CatalogDeckOutlineResponse:
    found = await _find_deck(request, db, user, catalog_id, deck)
    if found.file_id is None:
        return CatalogDeckOutlineResponse(matching_decks=found.matching, note=found.note)
    rows = await _deck_sections(db, found.file_id, [])
    return CatalogDeckOutlineResponse(
        deck=found.ref,
        sections=[
            CatalogOutlineSection(
                title=r["title"],
                start_page_object_id=r["section_key"],
                divider_hidden=r["divider_hidden"],
                slide_indices=[slide["slide_index"] for slide in section_slides(r["slides"])],
            )
            for r in rows
        ],
    )


@router.get(
    "/section-slides",
    response_model=CatalogSectionSlidesResponse,
    response_model_exclude_none=True,
    tags=["MCP"],
    operation_id="console_catalog_section_slides",
    summary="The slides, with their titles, of the sections you name in one slide deck.",
    description=(
        "For the sections you picked in one deck: each section's slides in deck order, the divider first, each "
        "with its 0-based deck position and title, as of the catalog's last sync. Use it to choose which slides "
        "of a section to take (front page first) and copy them with copy_slides from the deck's "
        "presentation_id. Name all the sections in one call."
    ),
)
async def catalog_section_slides_mcp(
    request: Request,
    db: DbSession,
    catalog_id: str = Query(description="The catalog to read (an id from console_list_catalogs)."),
    deck: str = _deck_query(),
    sections: list[str] = Query(
        description=(
            'The sections: each a text its title contains (case ignored, e.g. "Pricing") or its '
            "start_page_object_id, from console_catalog_deck_outline or a search result's source_ref.section "
            "(needed when several sections share a title, or one has none)."
        )
    ),
    user: User = Depends(require_auth_or_bearer_token),
) -> CatalogSectionSlidesResponse:
    found = await _find_deck(request, db, user, catalog_id, deck)
    if found.file_id is None:
        return CatalogSectionSlidesResponse(matching_decks=found.matching, note=found.note)
    wanted = [t.strip() for t in sections if t.strip()]
    if not wanted:
        return CatalogSectionSlidesResponse(deck=found.ref, note="Name at least one section, by title or id.")
    rows = await _deck_sections(db, found.file_id, wanted)
    picked = [
        CatalogSectionSlides(
            title=r["title"],
            start_page_object_id=r["section_key"],
            divider_hidden=r["divider_hidden"],
            slides=[CatalogSlide(slide_index=x["slide_index"], title=x["title"]) for x in section_slides(r["slides"])],
        )
        for r in rows
    ]
    note = None if picked else "No section of this deck matches, by title or id, any of: " + ", ".join(wanted) + "."
    return CatalogSectionSlidesResponse(deck=found.ref, sections=picked, note=note)
