"""Slides pages keyed by slide id, against the database: what a sync redoes when a deck is edited.

The scenario is the one that motivated the key: a front page added at the top of a deck. Keyed by
page number, every later page got a new number and was fetched, thumbnailed and embedded again.
Keyed by slide id, only the new slide is fetched; the others are moved: their rows are updated and
they are embedded again with their stored thumbnails.
"""

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from console_backend.catalog import sync
from console_backend.catalog.adapters.base import ExtractedPage
from console_backend.catalog.adapters.google_drive import GOOGLE_SLIDES_MIME, PPTX_MIME
from console_backend.catalog.adapters.base import SourceFile
from tests.test_catalog_slides_sections import _content, _divider, _extract

DECK_ID = "deck-1"


class _Harness:
    """A pipeline whose source, vector store and S3 are recorded; its database is the test's."""

    def __init__(self, db: AsyncSession):
        self.db = db
        self.pipeline = object.__new__(sync.CatalogSyncPipeline)
        self.fetched: list[list[str]] = []  # slide ids whose thumbnails were fetched, per sync
        self.added: list[list[str]] = []  # vector ids embedded and written, per sync
        self.rewritten: list[list[tuple[str, str]]] = []  # (stored id, new id) rewritten without embedding
        self.stored_vectors: set[str] = set()  # ids the fake vector store holds
        self.deleted: list[str] = []  # vector ids deleted
        self.deleted_thumbnails: list[str] = []
        self.loaded_thumbnails: list[str] = []

        async def get_all_thumbnails(file, pages, credentials):
            self.fetched.append([sync._page_key(p) for p in pages])
            if file.mime_type == PPTX_MIME:
                return {}  # .pptx thumbnails are off by default
            return {p.page_number: b"png-" + sync._page_key(p).encode() for p in pages}

        async def aadd_documents(docs):
            self.added.append([d.id for d in docs])
            self.stored_vectors.update(d.id for d in docs)

        def rewrite_metadata(entries):
            found = [(old, new) for old, new, _, _ in entries if old in self.stored_vectors]
            self.rewritten.append(found)
            self.stored_vectors.update(new for _, new in found)
            return {new for _, new in found}

        self.fail_deletes = False
        self.unreadable_thumbnails: set[str] = set()

        async def adelete(ids):
            if self.fail_deletes:
                raise RuntimeError("S3 Vectors unavailable")
            self.deleted.extend(ids)
            self.stored_vectors.difference_update(ids)

        async def load_stored(keys):
            wanted = [k for k in keys if k]
            self.loaded_thumbnails.extend(wanted)
            return {k: b"stored" for k in wanted if k not in self.unreadable_thumbnails}

        async def delete_thumbnails(keys):
            self.deleted_thumbnails.extend(keys)

        async def upload(catalog_id, file_id, page_key, image_bytes):
            return f"{catalog_id}/{file_id}/page_{page_key}.png"

        @asynccontextmanager
        async def session_factory():
            yield db

        p = self.pipeline
        p._adapter = MagicMock(get_all_thumbnails=get_all_thumbnails)
        p._get_vector_store = MagicMock(
            return_value=MagicMock(aadd_documents=aadd_documents, adelete=adelete, rewrite_metadata=rewrite_metadata)
        )
        p._generate_document_summary = AsyncMock(return_value="A sales deck.")
        p._load_stored_thumbnails = load_stored
        p._delete_thumbnails = delete_thumbnails
        p._upload_thumbnail = upload
        p._db_session_factory = session_factory

    async def sync(
        self, catalog_id: str, file_db_id: str, slides: list[dict], summary: str | None, *, pages=None, mime=None
    ) -> None:
        pages = pages if pages is not None else await _extract(slides)
        file = SourceFile(id=DECK_ID, name="Deck", mime_type=mime or GOOGLE_SLIDES_MIME, modified_at=None)  # type: ignore[arg-type]
        await self.pipeline._process_file_inner(
            self.db, catalog_id, file_db_id, file, None, None, pages, len(pages), summary
        )

    async def summary(self, file_db_id: str) -> str | None:
        return (
            await self.db.execute(text("SELECT summary FROM catalog_files WHERE id = :f"), {"f": file_db_id})
        ).scalar_one()

    async def rows(self, file_db_id: str) -> list[dict]:
        result = await self.db.execute(
            text(
                "SELECT page_key, page_number, vector_id, thumbnail_s3_key, source_ref, indexed_at "
                "FROM catalog_pages WHERE file_id = :f ORDER BY page_number"
            ),
            {"f": file_db_id},
        )
        return [dict(r) for r in result.mappings()]


async def _seed(db: AsyncSession) -> tuple[str, str]:
    await db.execute(
        text(
            "INSERT INTO users (id, sub, email, first_name, last_name, is_administrator, role, status) "
            "VALUES ('pk-owner', 'sub-pk-owner', 'pk-owner@test.com', 'P', 'K', false, 'member', 'active')"
        )
    )
    catalog_id = (
        await db.execute(
            text(
                "INSERT INTO catalogs (name, owner_user_id, source_type) "
                "VALUES ('Deck', 'pk-owner', 'google_drive') RETURNING id"
            )
        )
    ).scalar_one()
    file_db_id = (
        await db.execute(
            text(
                "INSERT INTO catalog_files (catalog_id, source_file_id, source_file_name, mime_type) "
                "VALUES (:c, :s, 'Deck', :m) RETURNING id"
            ),
            {"c": catalog_id, "s": DECK_ID, "m": GOOGLE_SLIDES_MIME},
        )
    ).scalar_one()
    await db.commit()
    return str(catalog_id), str(file_db_id)


COVER = _divider("cover", "Formatpräsentation.", "Ringier")
YALEO = [_divider("yaleo-div", "Yaleo.", "Nur den Klick bezahlen"), _content("yaleo-1", "Yaleo", "CPC")]
BLICK = [_divider("blick-div", "Blick.", "Die Nr. 1"), _content("blick-1", "Blick Display", "Formats")]


@pytest.mark.asyncio
async def test_a_front_page_added_at_the_top_fetches_only_the_new_slide(pg_session: AsyncSession):
    catalog_id, file_db_id = await _seed(pg_session)
    h = _Harness(pg_session)

    await h.sync(catalog_id, file_db_id, [COVER, *YALEO], summary=None)
    assert h.fetched == [["cover", "yaleo-div", "yaleo-1"]]
    assert h.added == [[f"{DECK_ID}#page_cover", f"{DECK_ID}#page_yaleo-div", f"{DECK_ID}#page_yaleo-1"]]

    # A new section goes in front of Yaleo.
    await h.sync(catalog_id, file_db_id, [COVER, *BLICK, *YALEO], summary="A sales deck.")

    assert h.fetched[1] == ["blick-div", "blick-1"]  # only the new slides come from the source
    assert sorted(h.added[1]) == [f"{DECK_ID}#page_blick-1", f"{DECK_ID}#page_blick-div"]  # and are embedded
    # The Yaleo slides moved: their vectors are rewritten with new metadata, not embedded or fetched.
    assert sorted(h.rewritten[0]) == [
        (f"{DECK_ID}#page_yaleo-1", f"{DECK_ID}#page_yaleo-1"),
        (f"{DECK_ID}#page_yaleo-div", f"{DECK_ID}#page_yaleo-div"),
    ]
    assert h.loaded_thumbnails == []
    rows = await h.rows(file_db_id)
    assert [(r["page_key"], r["page_number"]) for r in rows] == [
        ("cover", 1),
        ("blick-div", 2),
        ("blick-1", 3),
        ("yaleo-div", 4),
        ("yaleo-1", 5),
    ]
    yaleo_1 = rows[4]
    assert yaleo_1["source_ref"]["slide_index"] == 4
    assert yaleo_1["source_ref"]["section"]["slide_indices"] == [3, 4]
    assert yaleo_1["thumbnail_s3_key"] == f"{catalog_id}/{file_db_id}/page_yaleo-1.png"
    assert all(r["vector_id"] == f"{DECK_ID}#page_{r['page_key']}" for r in rows)
    assert h.deleted == []  # nothing removed, nothing re-keyed


@pytest.mark.asyncio
async def test_an_unchanged_deck_redoes_nothing(pg_session: AsyncSession):
    catalog_id, file_db_id = await _seed(pg_session)
    h = _Harness(pg_session)
    await h.sync(catalog_id, file_db_id, [COVER, *YALEO], summary=None)
    await h.sync(catalog_id, file_db_id, [COVER, *YALEO], summary="A sales deck.")
    assert len(h.fetched) == 1 and len(h.added) == 1


@pytest.mark.asyncio
async def test_a_removed_slide_loses_its_row_vector_and_thumbnail(pg_session: AsyncSession):
    catalog_id, file_db_id = await _seed(pg_session)
    h = _Harness(pg_session)
    await h.sync(catalog_id, file_db_id, [COVER, *YALEO], summary=None)

    await h.sync(catalog_id, file_db_id, [COVER, YALEO[0]], summary="A sales deck.")

    assert [r["page_key"] for r in await h.rows(file_db_id)] == ["cover", "yaleo-div"]
    assert f"{DECK_ID}#page_yaleo-1" in h.deleted
    assert h.deleted_thumbnails == [f"{catalog_id}/{file_db_id}/page_yaleo-1.png"]


@pytest.mark.asyncio
async def test_a_page_indexed_under_its_number_is_re_keyed_and_its_old_vector_deleted(pg_session: AsyncSession):
    # A row as the migration leaves it: keyed by slide id, its vector still under the page number.
    catalog_id, file_db_id = await _seed(pg_session)
    h = _Harness(pg_session)
    await h.sync(catalog_id, file_db_id, [COVER, *YALEO], summary=None)
    await pg_session.execute(
        text("UPDATE catalog_pages SET vector_id = :v, page_number = 9 WHERE file_id = :f AND page_key = 'yaleo-1'"),
        {"v": f"{DECK_ID}#page_3", "f": file_db_id},
    )
    await pg_session.commit()
    h.stored_vectors.add(f"{DECK_ID}#page_3")  # the vector written under its number

    await h.sync(catalog_id, file_db_id, [COVER, *YALEO], summary="A sales deck.")

    # Its vector holds "Page N of M": embedded once under its slide id, with its stored image; not
    # fetched from the source, and not rewritten (that would keep the position for good).
    assert h.fetched[1:] == [] and h.rewritten[1:] in ([], [[]])
    assert h.added[1] == [f"{DECK_ID}#page_yaleo-1"]
    assert h.loaded_thumbnails == [f"{catalog_id}/{file_db_id}/page_yaleo-1.png"]
    assert h.deleted == [f"{DECK_ID}#page_3"]
    [row] = [r for r in await h.rows(file_db_id) if r["page_key"] == "yaleo-1"]
    assert row["vector_id"] == f"{DECK_ID}#page_yaleo-1" and row["page_number"] == 3


@pytest.mark.asyncio
async def test_a_removed_middle_slide_regenerates_the_summary(pg_session: AsyncSession):
    # The later slides only move, but the stored summary may describe the removed one.
    catalog_id, file_db_id = await _seed(pg_session)
    h = _Harness(pg_session)
    await h.sync(catalog_id, file_db_id, [COVER, *BLICK, *YALEO], summary=None)
    calls = h.pipeline._generate_document_summary.await_count
    h.pipeline._generate_document_summary.return_value = "A sales deck without Blick Display."

    await h.sync(catalog_id, file_db_id, [COVER, BLICK[0], *YALEO], summary="A sales deck.")

    assert h.fetched[1:] == []  # nothing new to fetch: the Yaleo slides moved
    assert h.pipeline._generate_document_summary.await_count == calls + 1
    assert await h.summary(file_db_id) == "A sales deck without Blick Display."


@pytest.mark.asyncio
async def test_a_pure_reorder_keeps_the_summary(pg_session: AsyncSession):
    catalog_id, file_db_id = await _seed(pg_session)
    h = _Harness(pg_session)
    await h.sync(catalog_id, file_db_id, [COVER, *BLICK, *YALEO], summary=None)
    calls = h.pipeline._generate_document_summary.await_count

    await h.sync(catalog_id, file_db_id, [COVER, *YALEO, *BLICK], summary="A sales deck.")

    assert h.fetched[1:] == [] and h.pipeline._generate_document_summary.await_count == calls


@pytest.mark.asyncio
async def test_a_moved_slide_whose_vector_is_missing_is_embedded_with_its_stored_image(pg_session: AsyncSession):
    catalog_id, file_db_id = await _seed(pg_session)
    h = _Harness(pg_session)
    await h.sync(catalog_id, file_db_id, [COVER, *YALEO], summary=None)
    h.stored_vectors.discard(f"{DECK_ID}#page_yaleo-1")

    await h.sync(catalog_id, file_db_id, [COVER, *BLICK, *YALEO], summary="A sales deck.")

    assert h.fetched[1] == ["blick-div", "blick-1"]  # still not fetched from the source
    assert f"{DECK_ID}#page_yaleo-1" in h.added[1]
    assert h.loaded_thumbnails == [f"{catalog_id}/{file_db_id}/page_yaleo-1.png"]


@pytest.mark.asyncio
async def test_a_number_named_image_replaced_under_the_slide_id_is_deleted(pg_session: AsyncSession):
    catalog_id, file_db_id = await _seed(pg_session)
    h = _Harness(pg_session)
    await h.sync(catalog_id, file_db_id, [COVER, *YALEO], summary=None)
    old_image = f"{catalog_id}/{file_db_id}/page_3.png"
    await pg_session.execute(
        text("UPDATE catalog_pages SET thumbnail_s3_key = :k WHERE file_id = :f AND page_key = 'yaleo-1'"),
        {"k": old_image, "f": file_db_id},
    )
    await pg_session.commit()

    await h.sync(catalog_id, file_db_id, [COVER, YALEO[0], _content("yaleo-1", "Yaleo", "CPC, new price")], "x")

    assert h.deleted_thumbnails == [old_image]


@pytest.mark.asyncio
async def test_a_failed_delete_of_the_old_vector_keeps_its_id_on_the_row(pg_session: AsyncSession):
    # Otherwise no row names the number-keyed vector any more, and it stays in search for good.
    catalog_id, file_db_id = await _seed(pg_session)
    h = _Harness(pg_session)
    await h.sync(catalog_id, file_db_id, [COVER, *YALEO], summary=None)
    await pg_session.execute(
        text("UPDATE catalog_pages SET vector_id = :v, page_number = 9 WHERE file_id = :f AND page_key = 'yaleo-1'"),
        {"v": f"{DECK_ID}#page_3", "f": file_db_id},
    )
    await pg_session.commit()
    h.stored_vectors.add(f"{DECK_ID}#page_3")  # the vector written under its number
    h.fail_deletes = True

    await h.sync(catalog_id, file_db_id, [COVER, *YALEO], summary="A sales deck.")

    [row] = [r for r in await h.rows(file_db_id) if r["page_key"] == "yaleo-1"]
    assert row["vector_id"] == f"{DECK_ID}#page_3" and row["page_number"] == 3
    assert row["indexed_at"] is None  # so the re-index retries it, and the old vector's delete with it


@pytest.mark.asyncio
async def test_a_replaced_image_stays_while_the_vector_linking_it_could_not_be_deleted(pg_session: AsyncSession):
    # Search builds the image link from the vector's metadata: deleting the image would break it.
    catalog_id, file_db_id = await _seed(pg_session)
    h = _Harness(pg_session)
    await h.sync(catalog_id, file_db_id, [COVER, *YALEO], summary=None)
    old_image = f"{catalog_id}/{file_db_id}/page_3.png"
    await pg_session.execute(
        text(
            "UPDATE catalog_pages SET thumbnail_s3_key = :k, vector_id = :v WHERE file_id = :f AND page_key = 'yaleo-1'"
        ),
        {"k": old_image, "v": f"{DECK_ID}#page_3", "f": file_db_id},
    )
    await pg_session.commit()
    h.stored_vectors.add(f"{DECK_ID}#page_3")
    h.fail_deletes = True

    await h.sync(catalog_id, file_db_id, [COVER, YALEO[0], _content("yaleo-1", "Yaleo", "CPC, new price")], "x")

    assert old_image not in h.deleted_thumbnails


@pytest.mark.asyncio
async def test_a_failing_summary_does_not_keep_a_removed_slide(pg_session: AsyncSession, monkeypatch):
    catalog_id, file_db_id = await _seed(pg_session)
    h = _Harness(pg_session)
    await h.sync(catalog_id, file_db_id, [COVER, *YALEO], summary=None)
    monkeypatch.setattr(sync, "_retry_async", lambda factory, **_: factory())
    h.pipeline._generate_document_summary.side_effect = RuntimeError("Bedrock unavailable")

    with pytest.raises(RuntimeError):
        await h.sync(catalog_id, file_db_id, [COVER, YALEO[0]], summary="A sales deck.")

    assert [r["page_key"] for r in await h.rows(file_db_id)] == ["cover", "yaleo-div"]
    assert f"{DECK_ID}#page_yaleo-1" in h.deleted


@pytest.mark.asyncio
async def test_a_moved_slide_never_indexed_completely_is_embedded_not_rewritten(pg_session: AsyncSession):
    # indexed_at NULL: its stored vector may hold older content.
    catalog_id, file_db_id = await _seed(pg_session)
    h = _Harness(pg_session)
    await h.sync(catalog_id, file_db_id, [COVER, *YALEO], summary=None)
    await pg_session.execute(
        text("UPDATE catalog_pages SET indexed_at = NULL WHERE file_id = :f AND page_key = 'yaleo-1'"),
        {"f": file_db_id},
    )
    await pg_session.commit()

    await h.sync(catalog_id, file_db_id, [COVER, *BLICK, *YALEO], summary="A sales deck.")

    assert f"{DECK_ID}#page_yaleo-1" in h.added[1]
    assert (f"{DECK_ID}#page_yaleo-1", f"{DECK_ID}#page_yaleo-1") not in h.rewritten[-1]


@pytest.mark.asyncio
async def test_a_failed_rewrite_embeds_the_moved_slides_and_the_new_ones_still(pg_session: AsyncSession):
    catalog_id, file_db_id = await _seed(pg_session)
    h = _Harness(pg_session)
    await h.sync(catalog_id, file_db_id, [COVER, *YALEO], summary=None)
    store = h.pipeline._get_vector_store.return_value
    store.rewrite_metadata = MagicMock(side_effect=RuntimeError("AccessDenied: s3vectors:GetVectors"))

    await h.sync(catalog_id, file_db_id, [COVER, *BLICK, *YALEO], summary="A sales deck.")

    assert sorted(h.added[1]) == sorted(
        [f"{DECK_ID}#page_{k}" for k in ("blick-div", "blick-1", "yaleo-div", "yaleo-1")]
    )
    assert all(r["indexed_at"] is not None for r in await h.rows(file_db_id))


@pytest.mark.asyncio
async def test_a_slide_retitled_and_moved_is_embedded_not_rewritten(pg_session: AsyncSession):
    # Its title is in its embedded text, not in the content hash.
    catalog_id, file_db_id = await _seed(pg_session)
    h = _Harness(pg_session)
    await h.sync(catalog_id, file_db_id, [COVER, *YALEO], summary=None)

    retitled = _content("yaleo-1", "Yaleo Performance", "CPC")  # same body, new title
    await h.sync(catalog_id, file_db_id, [COVER, *BLICK, YALEO[0], retitled], summary="A sales deck.")

    assert f"{DECK_ID}#page_yaleo-1" in h.added[1]
    assert (f"{DECK_ID}#page_yaleo-div", f"{DECK_ID}#page_yaleo-div") in h.rewritten[-1]  # the divider only moved


def _pptx(*slides: tuple[int, str, str]) -> list[ExtractedPage]:
    """Visible .pptx slides as the extractor yields them: (slide id, title, text)."""
    return [
        ExtractedPage(
            n,
            title,
            text,
            source_ref={"type": "pptx", "file_id": DECK_ID, "slide_index": n - 1, "slide_id": slide_id},
        )
        for n, (slide_id, title, text) in enumerate(slides, start=1)
    ]


@pytest.mark.asyncio
async def test_a_pptx_slide_added_at_the_top_embeds_only_the_new_slide(pg_session: AsyncSession):
    catalog_id, file_db_id = await _seed(pg_session)
    h = _Harness(pg_session)
    first = _pptx((256, "Intro", "Who we are"), (257, "Pricing", "CPM"))
    await h.sync(catalog_id, file_db_id, [], None, pages=first, mime=PPTX_MIME)
    assert h.added == [[f"{DECK_ID}#page_s256", f"{DECK_ID}#page_s257"]]

    second = _pptx((300, "Agenda", "Today"), (256, "Intro", "Who we are"), (257, "Pricing", "CPM"))
    await h.sync(catalog_id, file_db_id, [], "A deck.", pages=second, mime=PPTX_MIME)

    assert h.fetched[1] == ["s300"]
    assert h.added[1] == [f"{DECK_ID}#page_s300"]
    assert sorted(h.rewritten[-1]) == [
        (f"{DECK_ID}#page_s256", f"{DECK_ID}#page_s256"),
        (f"{DECK_ID}#page_s257", f"{DECK_ID}#page_s257"),
    ]
    assert [(r["page_key"], r["page_number"]) for r in await h.rows(file_db_id)] == [
        ("s300", 1),
        ("s256", 2),
        ("s257", 3),
    ]


@pytest.mark.asyncio
async def test_an_untitled_slide_that_moves_is_rewritten_not_embedded(pg_session: AsyncSession):
    # Its fallback title "Slide <n>" changes with the move; its embedded heading ("Slide") does not.
    catalog_id, file_db_id = await _seed(pg_session)
    h = _Harness(pg_session)
    picture = _content("picture", "", "")  # an image-only slide: no title, no text
    await h.sync(catalog_id, file_db_id, [COVER, picture], summary=None)

    await h.sync(catalog_id, file_db_id, [COVER, *BLICK, picture], summary="A sales deck.")

    assert f"{DECK_ID}#page_picture" not in h.added[1]
    assert (f"{DECK_ID}#page_picture", f"{DECK_ID}#page_picture") in h.rewritten[-1]
