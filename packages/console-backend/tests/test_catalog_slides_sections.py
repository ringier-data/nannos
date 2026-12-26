"""Google Slides extraction for large master decks: section dividers, hidden slides, slide positions,
and the sync's size/page limits and change hash for native Slides.

The deck shape follows a typical master deck: a cover and section dividers on the
title layout (``CENTERED_TITLE`` + ``SUBTITLE``), product slides on a titled layout, hidden slides.
"""

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from console_backend.catalog import sync
from console_backend.catalog.adapters.base import ExtractedPage, SourceFile
from console_backend.catalog.adapters.google_drive import (
    DECK_HAS_HIDDEN_SLIDES,
    GOOGLE_SLIDES_MIME,
    PPTX_MIME,
    GoogleDriveAdapter,
)


def _shape(text: str, placeholder: str | None = None) -> dict:
    shape: dict = {"text": {"textElements": [{"textRun": {"content": f"{text}\n"}}]}}
    if placeholder:
        shape["placeholder"] = {"type": placeholder}
    return {"shape": shape}


def _divider(object_id: str, title: str, subtitle: str, hidden: bool = False) -> dict:
    slide = {
        "objectId": object_id,
        "pageElements": [_shape(title, "CENTERED_TITLE"), _shape(subtitle, "SUBTITLE"), _shape("Stand 01/2025")],
    }
    if hidden:
        slide["slideProperties"] = {"isSkipped": True}
    return slide


def _content(object_id: str, title: str, body: str, hidden: bool = False) -> dict:
    slide = {"objectId": object_id, "pageElements": [_shape(title, "TITLE"), _shape(body)]}
    if hidden:
        slide["slideProperties"] = {"isSkipped": True}
    return slide


async def _extract(slides: list[dict]) -> list[ExtractedPage]:
    service = MagicMock()
    service.presentations.return_value.get.return_value.execute.return_value = {"slides": slides}
    file = SourceFile(
        id="deck-1",
        name="Catalog_DE",
        mime_type=GOOGLE_SLIDES_MIME,
        modified_at=datetime.now(timezone.utc),
    )
    with (
        patch("console_backend.catalog.adapters.google_drive._build_slides_service", return_value=service),
        patch(
            "console_backend.catalog.adapters.google_drive._run_in_executor",
            side_effect=lambda func, *args: func(*args) if not args else func(),
        ),
    ):
        return await GoogleDriveAdapter().extract_pages(file, MagicMock())


DECK = [
    _divider("cover", "Product catalog.", "Example Media"),  # 0: the cover
    _content("intro", "Format overview", "Click a format"),  # 1: before any divider
    _divider("beta-div", "Beta.", "Display formats"),  # 2
    _content("beta-1", "Beta Display", "Formats"),  # 3
    _divider("alpha-div", "Alpha.", "Pay per click"),  # 4
    _content("alpha-1", "Alpha", "CPC"),  # 5
    _content("alpha-old", "Alpha Classic", "Retired", hidden=True),  # 6
    _content("alpha-2", "Alpha Plus", "Recruiting"),  # 7
    _divider("old-div", "Archiv.", "Alt", hidden=True),  # 8
    _content("old-1", "Old format", "Still visible"),  # 9
]


class TestSlidesSections:
    @pytest.mark.asyncio
    async def test_divider_title_is_read_from_centered_title(self):
        pages = await _extract(DECK)
        divider = next(p for p in pages if p.source_ref["page_object_id"] == "alpha-div")
        assert divider.title == "Alpha."
        assert "Pay per click" in divider.text_content

    @pytest.mark.asyncio
    async def test_hidden_slides_are_left_out_and_pages_numbered_by_visible_position(self):
        pages = await _extract(DECK)
        ids = [p.source_ref["page_object_id"] for p in pages]
        assert "alpha-old" not in ids and "old-div" not in ids
        assert [p.page_number for p in pages] == list(range(1, len(pages) + 1))

    @pytest.mark.asyncio
    async def test_slide_index_is_the_position_in_the_whole_deck(self):
        pages = await _extract(DECK)
        by_id = {p.source_ref["page_object_id"]: p for p in pages}
        # Hidden slides still count: the Slides tools address the deck as it is.
        assert by_id["alpha-2"].source_ref["slide_index"] == 7
        assert by_id["old-1"].source_ref["slide_index"] == 9

    @pytest.mark.asyncio
    async def test_every_page_of_a_section_lists_its_visible_slides_divider_first(self):
        pages = await _extract(DECK)
        by_id = {p.source_ref["page_object_id"]: p for p in pages}
        expected = {"title": "Alpha.", "start_page_object_id": "alpha-div", "slide_indices": [4, 5, 7]}
        for object_id in ("alpha-div", "alpha-1", "alpha-2"):
            assert by_id[object_id].source_ref["section"] == expected
        assert by_id["beta-1"].source_ref["section"]["slide_indices"] == [2, 3]

    @pytest.mark.asyncio
    async def test_the_cover_and_the_slides_before_the_first_divider_have_no_section(self):
        # The cover uses the dividers' title layout; it must not turn the overview into a section.
        pages = await _extract(DECK)
        assert pages[0].title == "Product catalog."
        assert "section" not in pages[0].source_ref
        assert "section" not in pages[1].source_ref

    @pytest.mark.asyncio
    async def test_the_cover_is_the_first_visible_slide(self):
        # A hidden "how to use this deck" slide before the cover must not turn the cover into a section.
        pages = await _extract([_content("howto", "How to use", "x", hidden=True), *DECK])
        assert pages[0].source_ref["page_object_id"] == "cover"
        assert "section" not in pages[0].source_ref and "section" not in pages[1].source_ref

    @pytest.mark.asyncio
    async def test_a_hidden_title_slide_before_the_cover_starts_no_section(self):
        # An old cover kept hidden in front of the current one must not pull the overview into a section.
        pages = await _extract([_divider("old-cover", "Alt.", "x", hidden=True), *DECK])
        assert pages[0].source_ref["page_object_id"] == "cover"
        assert "section" not in pages[0].source_ref and "section" not in pages[1].source_ref

    @pytest.mark.asyncio
    async def test_a_hidden_divider_still_starts_its_section(self):
        pages = await _extract(DECK)
        old = next(p for p in pages if p.source_ref["page_object_id"] == "old-1")
        # Its slides do not join the Alpha section; the section has no visible front page.
        assert old.source_ref["section"] == {
            "title": "Archiv.",
            "start_page_object_id": "old-div",
            "slide_indices": [9],
        }

    @pytest.mark.asyncio
    async def test_section_lists_are_not_shared_between_pages(self):
        pages = await _extract(DECK)
        a, b = (p for p in pages if p.source_ref.get("section", {}).get("title") == "Beta.")
        a.source_ref["section"]["slide_indices"].append(99)
        assert b.source_ref["section"]["slide_indices"] == [2, 3]

    @pytest.mark.asyncio
    async def test_hidden_slides_are_flagged_on_every_page(self):
        assert all(p.metadata.get(DECK_HAS_HIDDEN_SLIDES) for p in await _extract(DECK))
        visible_only = await _extract([_divider("d", "A.", "a"), _content("c", "B", "b")])
        assert not any(p.metadata.get(DECK_HAS_HIDDEN_SLIDES) for p in visible_only)


class TestSlidesThumbnails:
    @pytest.mark.asyncio
    async def test_deck_with_hidden_slides_uses_slides_api_not_pdf_export(self, tmp_path):
        adapter = GoogleDriveAdapter()
        file = SourceFile(id="deck-1", name="d", mime_type=GOOGLE_SLIDES_MIME, modified_at=datetime.now(timezone.utc))
        page = ExtractedPage(1, "t", "", source_ref={"page_object_id": "s"}, metadata={DECK_HAS_HIDDEN_SLIDES: True})
        with (
            patch.object(adapter, "_get_all_slides_thumbnails", AsyncMock(return_value={1: b"png"})) as per_slide,
            patch.object(adapter, "_export_to_path", AsyncMock()) as export,
            patch("console_backend.catalog.adapters.google_drive.tempfile.mkdtemp", return_value=str(tmp_path)),
        ):
            assert await adapter.get_all_thumbnails(file, [page], MagicMock()) == {1: b"png"}
        per_slide.assert_awaited_once()
        export.assert_not_awaited()


def _file(mime_type: str, size: int | None) -> SourceFile:
    return SourceFile(
        id="f", name="f", mime_type=mime_type, modified_at=datetime.now(timezone.utc), metadata={"size": size}
    )


class TestLargeDeckThumbnails:
    @pytest.mark.asyncio
    async def test_a_large_deck_without_hidden_slides_skips_the_pdf_export(self, tmp_path):
        # Its PDF export would be hundreds of MB on the render volume.
        adapter = GoogleDriveAdapter()
        file = _file(GOOGLE_SLIDES_MIME, 411_876_690)
        page = ExtractedPage(1, "t", "", source_ref={"page_object_id": "s"})
        with (
            patch.object(adapter, "_get_all_slides_thumbnails", AsyncMock(return_value={})) as per_slide,
            patch.object(adapter, "_export_to_path", AsyncMock()) as export,
            patch("console_backend.catalog.adapters.google_drive.tempfile.mkdtemp", return_value=str(tmp_path)),
        ):
            await adapter.get_all_thumbnails(file, [page], MagicMock())
        per_slide.assert_awaited_once()
        export.assert_not_awaited()


class TestSyncLimits:
    def test_native_slides_have_no_size_limit(self):
        # Drive reports ~412 MB for the 535-slide DE master; it is read through the Slides API.
        assert sync._size_limit_error(_file(GOOGLE_SLIDES_MIME, 411_876_690)) is None

    def test_google_docs_keep_the_size_limit(self):
        # A Doc is exported as PDF (Drive caps that export): over the limit it is skipped, not failed.
        assert "exceeds limit" in sync._size_limit_error(_file("application/vnd.google-apps.document", 411_876_690))

    def test_downloaded_files_keep_the_size_limit(self):
        assert "exceeds limit" in sync._size_limit_error(_file(PPTX_MIME, 411_876_690))
        assert sync._size_limit_error(_file(PPTX_MIME, 10 * 1024 * 1024)) is None
        assert sync._size_limit_error(_file(PPTX_MIME, None)) is None

    def test_native_slides_have_their_own_page_limit(self):
        assert sync._page_limit(GOOGLE_SLIDES_MIME) == sync.MAX_SLIDES_PAGE_COUNT
        assert sync._page_limit("application/pdf") == sync.MAX_PAGE_COUNT
        assert sync.MAX_SLIDES_PAGE_COUNT >= 535


class TestPageKeys:
    def test_a_slide_is_keyed_by_its_id_and_other_pages_by_number(self):
        slide = ExtractedPage(3, "t", "", source_ref={"type": "google_slides", "page_object_id": "g1"})
        pptx = ExtractedPage(3, "t", "", source_ref={"type": "pptx", "slide_index": 2, "slide_id": 258})
        pdf = ExtractedPage(3, "t", "", source_ref={"type": "pdf", "page_number": 3})
        assert sync._page_key(slide) == "g1" and sync._page_key(pptx) == "s258" and sync._page_key(pdf) == "3"
        # A .pptx page indexed before slide ids were recorded keeps its number.
        assert sync._page_key(ExtractedPage(3, "t", "", source_ref={"type": "pptx", "slide_index": 2})) == "3"
        # A numbered page keeps the vector id pages always had: no re-index for PDFs and .pptx.
        assert sync._vector_id("f", sync._page_key(pdf)) == "f#page_3"

    def test_a_slide_heading_holds_no_position(self):
        # A moved slide keeps its embedding: its embedded text must not change when it moves.
        assert sync._page_heading("google_slides", 5, 10, "Yaleo") == 'Slide: "Yaleo"'
        assert sync._page_heading("google_slides", 5, 10, "Slide 5") == "Slide"  # untitled: fallback title
        assert sync._page_heading("pptx", 5, 10, "Pricing") == 'Slide: "Pricing"'
        assert sync._page_heading("pdf", 5, 10, "Page 5") == 'Page 5 of 10: "Page 5"'

    def test_the_hash_is_the_content_only(self):
        assert sync._content_hash("t", "n") == sync._content_hash("t", "n")
        assert sync._content_hash("t", "n") != sync._content_hash("t", "other notes")

    def test_a_stored_page_moved_when_its_number_or_position_changed(self):
        ref = {"type": "google_slides", "page_object_id": "g1", "slide_index": 4}
        stored = sync._StoredPage("h", "k.png", page_number=3, source_ref=ref, vector_id="f#page_g1")
        assert not stored.moved(ExtractedPage(3, "t", "", source_ref=ref))
        assert stored.moved(ExtractedPage(4, "t", "", source_ref=ref))
        assert stored.moved(ExtractedPage(3, "t", "", source_ref=dict(ref, slide_index=5)))

    def test_row_vector_ids_cover_the_written_id_and_the_keyed_one(self):
        rows = [{"page_key": "g1", "vector_id": "f#page_7"}, {"page_key": "g2", "vector_id": None}]
        assert sync._row_vector_ids("f", rows) == ["f#page_7", "f#page_g1", "f#page_g2"]


def _pipeline_for_removal(adelete: AsyncMock) -> sync.CatalogSyncPipeline:
    pipeline = object.__new__(sync.CatalogSyncPipeline)
    pipeline._get_vector_store = MagicMock(return_value=MagicMock(adelete=adelete))
    pipeline._delete_thumbnails = AsyncMock()
    return pipeline


class TestRemovedPages:
    @pytest.mark.asyncio
    async def test_removed_pages_lose_their_vectors_and_thumbnails(self):
        # A deck that shrinks (slides deleted, or now hidden) must not keep old pages in search.
        adelete = AsyncMock()
        pipeline = _pipeline_for_removal(adelete)
        result = MagicMock()
        result.mappings.return_value = [
            {"page_key": "g9", "vector_id": "deck-1#page_9", "thumbnail_s3_key": "c/f/page_9.png"},
            {"page_key": "g10", "vector_id": None, "thumbnail_s3_key": None},
        ]
        db = MagicMock(execute=AsyncMock(return_value=result))

        thumbnails = await pipeline._remove_missing_pages(db, "cat-1", "file-db-1", "deck-1", ["g1", "g2"])

        pipeline._get_vector_store.assert_called_once_with("cat-1", for_delete=True)
        adelete.assert_awaited_once_with(ids=["deck-1#page_9", "deck-1#page_g10", "deck-1#page_g9"])
        select, delete = (str(call.args[0]) for call in db.execute.await_args_list)
        assert select.startswith("SELECT") and delete.startswith("DELETE")
        assert db.execute.await_args.args[1] == {"file_id": "file-db-1", "keys": ["g1", "g2"]}
        # Returned, not deleted: the caller deletes them once the removal is committed.
        assert thumbnails == ["c/f/page_9.png"]
        pipeline._delete_thumbnails.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_failed_vector_delete_keeps_the_rows(self):
        # The rows are what lets a later sync name those vectors again.
        pipeline = _pipeline_for_removal(AsyncMock(side_effect=RuntimeError))
        result = MagicMock()
        result.mappings.return_value = [{"page_key": "9", "vector_id": "deck-1#page_9", "thumbnail_s3_key": None}]
        db = MagicMock(execute=AsyncMock(return_value=result))

        assert await pipeline._remove_missing_pages(db, "cat-1", "file-db-1", "deck-1", ["1"]) == []
        assert db.execute.await_count == 1  # the SELECT only

    @pytest.mark.asyncio
    async def test_nothing_removed_touches_no_vectors(self):
        pipeline = _pipeline_for_removal(AsyncMock())
        result = MagicMock()
        result.mappings.return_value = []
        await pipeline._remove_missing_pages(MagicMock(execute=AsyncMock(return_value=result)), "c", "f", "s", ["1"])
        pipeline._get_vector_store.assert_not_called()


class TestIncrementalChanges:
    @pytest.mark.asyncio
    async def test_a_changed_file_carries_its_size_like_a_full_listing(self):
        # Without it, an edited large deck skipped the slide-by-slide thumbnail route and its stored
        # metadata was blanked on every incremental sync.
        service = MagicMock()
        changes = service.changes.return_value
        changes.list.return_value.execute.return_value = {
            "changes": [
                {
                    "fileId": "deck-1",
                    "file": {
                        "id": "deck-1",
                        "name": "Deck",
                        "mimeType": GOOGLE_SLIDES_MIME,
                        "modifiedTime": "2026-12-26T10:00:00.000Z",
                        "size": "411876690",
                        "webViewLink": "https://docs.google.com/presentation/d/deck-1",
                    },
                }
            ],
            "newStartPageToken": "t2",
        }
        with (
            patch("console_backend.catalog.adapters.google_drive._build_drive_service", return_value=service),
            patch(
                "console_backend.catalog.adapters.google_drive._run_in_executor",
                side_effect=lambda func, *args: func(*args) if not args else func(),
            ),
        ):
            result = await GoogleDriveAdapter().detect_changes(
                {"type": "shared_drive", "drive_id": "d", "credentials": MagicMock()}, since_token="t1"
            )
        [changed] = result.modified
        assert changed.metadata["size"] == "411876690"
        assert changed.metadata["web_view_link"].endswith("deck-1")
        assert "size" in changes.list.call_args.kwargs["fields"]
