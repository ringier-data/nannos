"""Google Slides extraction for sales master decks: section dividers, hidden slides, slide positions,
and the sync's size/page limits and change hash for native Slides.

The deck shape follows a real sales master deck: a cover and section dividers on the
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
        name="Formatpräsentationen_DE",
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
    _divider("cover", "Onepager & Formatpräsentation.", "Ringier Advertising"),  # 0: the cover
    _content("intro", "Übersicht Werbeformate", "Klick auf ein Werbeformat"),  # 1: before any divider
    _divider("blick-div", "Blick.", "Die Nr. 1"),  # 2
    _content("blick-1", "Blick Display", "Formats"),  # 3
    _divider("yaleo-div", "Yaleo.", "Nur den Klick bezahlen"),  # 4
    _content("yaleo-1", "Yaleo", "CPC"),  # 5
    _content("yaleo-old", "Yaleo Collect", "Retired", hidden=True),  # 6
    _content("yaleo-2", "Yaleo Hunt", "Recruiting"),  # 7
    _divider("old-div", "Archiv.", "Alt", hidden=True),  # 8
    _content("old-1", "Old format", "Still visible"),  # 9
]


class TestSlidesSections:
    @pytest.mark.asyncio
    async def test_divider_title_is_read_from_centered_title(self):
        pages = await _extract(DECK)
        divider = next(p for p in pages if p.source_ref["page_object_id"] == "yaleo-div")
        assert divider.title == "Yaleo."
        assert "Nur den Klick bezahlen" in divider.text_content

    @pytest.mark.asyncio
    async def test_hidden_slides_are_left_out_and_pages_numbered_by_visible_position(self):
        pages = await _extract(DECK)
        ids = [p.source_ref["page_object_id"] for p in pages]
        assert "yaleo-old" not in ids and "old-div" not in ids
        assert [p.page_number for p in pages] == list(range(1, len(pages) + 1))

    @pytest.mark.asyncio
    async def test_slide_index_is_the_position_in_the_whole_deck(self):
        pages = await _extract(DECK)
        by_id = {p.source_ref["page_object_id"]: p for p in pages}
        # Hidden slides still count: the Slides tools address the deck as it is.
        assert by_id["yaleo-2"].source_ref["slide_index"] == 7
        assert by_id["old-1"].source_ref["slide_index"] == 9

    @pytest.mark.asyncio
    async def test_every_page_of_a_section_lists_its_visible_slides_divider_first(self):
        pages = await _extract(DECK)
        by_id = {p.source_ref["page_object_id"]: p for p in pages}
        expected = {"title": "Yaleo.", "start_page_object_id": "yaleo-div", "slide_indices": [4, 5, 7]}
        for object_id in ("yaleo-div", "yaleo-1", "yaleo-2"):
            assert by_id[object_id].source_ref["section"] == expected
        assert by_id["blick-1"].source_ref["section"]["slide_indices"] == [2, 3]

    @pytest.mark.asyncio
    async def test_the_cover_and_the_slides_before_the_first_divider_have_no_section(self):
        # The cover uses the dividers' title layout; it must not turn the overview into a section.
        pages = await _extract(DECK)
        assert pages[0].title == "Onepager & Formatpräsentation."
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
        # Its slides do not join the Yaleo section; the section has no visible front page.
        assert old.source_ref["section"] == {
            "title": "Archiv.",
            "start_page_object_id": "old-div",
            "slide_indices": [9],
        }

    @pytest.mark.asyncio
    async def test_section_lists_are_not_shared_between_pages(self):
        pages = await _extract(DECK)
        a, b = (p for p in pages if p.source_ref.get("section", {}).get("title") == "Blick.")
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


class TestSlidesChangeHash:
    def test_a_slide_whose_section_changed_is_reindexed(self):
        ref = {"type": "google_slides", "slide_index": 4, "section": {"slide_indices": [3, 4]}}
        grown = {"type": "google_slides", "slide_index": 4, "section": {"slide_indices": [3, 4, 5]}}
        assert sync._content_hash("t", "n", ref) != sync._content_hash("t", "n", grown)

    def test_other_files_hash_only_their_text(self):
        # Unchanged hashes for PDF/.pptx pages: deploying this does not re-index them.
        assert sync._content_hash("t", "n", {"type": "pptx", "slide_index": 1}) == sync._content_hash("t", "n")


class TestRemovedPages:
    @pytest.mark.asyncio
    async def test_removed_pages_lose_their_vectors_too(self):
        # A deck that shrinks (slides deleted, or now hidden) must not keep old pages in search.
        pipeline = object.__new__(sync.CatalogSyncPipeline)
        store = MagicMock(adelete=AsyncMock())
        pipeline._get_vector_store = MagicMock(return_value=store)
        result = MagicMock()
        result.mappings.return_value = [{"page_number": 9}, {"page_number": 10}]
        db = MagicMock(execute=AsyncMock(return_value=result))

        await pipeline._remove_extra_pages(db, "cat-1", "file-db-1", "deck-1", 8)

        pipeline._get_vector_store.assert_called_once_with("cat-1", for_delete=True)
        store.adelete.assert_awaited_once_with(ids=["deck-1#page_9", "deck-1#page_10"])
        select, delete = (str(call.args[0]) for call in db.execute.await_args_list)
        assert select.startswith("SELECT") and delete.startswith("DELETE")
        assert db.execute.await_args.args[1] == {"file_id": "file-db-1", "max_page": 8}

    @pytest.mark.asyncio
    async def test_a_failed_vector_delete_keeps_the_rows(self):
        # The rows are what lets a later sync name those vectors again.
        pipeline = object.__new__(sync.CatalogSyncPipeline)
        pipeline._get_vector_store = MagicMock(return_value=MagicMock(adelete=AsyncMock(side_effect=RuntimeError)))
        result = MagicMock()
        result.mappings.return_value = [{"page_number": 9}]
        db = MagicMock(execute=AsyncMock(return_value=result))

        await pipeline._remove_extra_pages(db, "cat-1", "file-db-1", "deck-1", 8)

        assert db.execute.await_count == 1  # the SELECT only

    @pytest.mark.asyncio
    async def test_nothing_removed_touches_no_vectors(self):
        pipeline = object.__new__(sync.CatalogSyncPipeline)
        pipeline._get_vector_store = MagicMock()
        result = MagicMock()
        result.mappings.return_value = []
        await pipeline._remove_extra_pages(MagicMock(execute=AsyncMock(return_value=result)), "c", "f", "s", 3)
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
