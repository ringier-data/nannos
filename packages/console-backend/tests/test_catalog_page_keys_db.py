"""Catalog pages keyed by slide id, against the database: what a sync redoes when a deck is edited,
what search reads back, and the one-time vector rebuild.

The scenario that motivated the key: a front page added at the top of a deck. Keyed by page number,
every later page got a new number and was fetched, thumbnailed and embedded again. Keyed by slide
id, only the new slide is fetched and embedded; the others only get their rows updated. Search
reads a hit's position, section and text from those rows, so the vectors are not touched.
"""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

import catalog_worker
from console_backend.catalog import search, sync
from console_backend.catalog.adapters.base import ExtractedPage, SourceFile
from console_backend.catalog.adapters.google_drive import GOOGLE_SLIDES_MIME, PPTX_MIME
from console_backend.models.catalog import Catalog
from console_backend.routers import catalog_mcp_tools as endpoint
from tests.test_catalog_slides_sections import _content, _divider, _extract

DECK_ID = "deck-1"


class _Harness:
    """A pipeline whose source, vector store and S3 are recorded; its database is the test's."""

    def __init__(self, db: AsyncSession):
        self.db = db
        self.pipeline = object.__new__(sync.CatalogSyncPipeline)
        self.fetched: list[list[str]] = []  # page keys whose thumbnails came from the source, per sync
        self.embedded: list[list[str]] = []  # vector ids embedded and written, per sync
        self.deleted: list[str] = []  # vector ids deleted
        self.deleted_thumbnails: list[str] = []
        self.loaded_thumbnails: list[str] = []  # stored images read back from S3
        self.fail_deletes = False

        async def get_all_thumbnails(file, pages, credentials):
            self.fetched.append([sync._page_key(p) for p in pages])
            if file.mime_type == PPTX_MIME:
                return {}  # .pptx thumbnails are off by default
            return {p.page_number: b"png-" + sync._page_key(p).encode() for p in pages}

        async def aadd_documents(docs):
            self.embedded.append([d.id for d in docs])

        async def adelete(ids):
            if self.fail_deletes:
                raise RuntimeError("S3 Vectors unavailable")
            self.deleted.extend(ids)

        async def load_stored(keys):
            wanted = [k for k in keys if k]
            self.loaded_thumbnails.extend(wanted)
            return {k: b"stored" for k in wanted}

        async def delete_thumbnails(keys):
            self.deleted_thumbnails.extend(keys)

        async def upload(catalog_id, file_id, page_key, image_bytes):
            return f"{catalog_id}/{file_id}/page_{page_key}.png"

        @asynccontextmanager
        async def session_factory():
            yield db

        p = self.pipeline
        p._adapter = MagicMock(get_all_thumbnails=get_all_thumbnails)
        p._get_vector_store = MagicMock(return_value=MagicMock(aadd_documents=aadd_documents, adelete=adelete))
        p._generate_document_summary = AsyncMock(return_value="A sales deck.")
        p._load_stored_thumbnails = load_stored
        p._delete_thumbnails = delete_thumbnails
        p._upload_thumbnail = upload
        p._db_session_factory = session_factory

    async def sync(self, catalog_id, file_db_id, slides, summary, *, pages=None, mime=None) -> None:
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
                "SELECT page_key, page_number, title, thumbnail_s3_key, source_ref, section_key, embed_hash, "
                "indexed_at FROM catalog_pages WHERE file_id = :f ORDER BY page_number"
            ),
            {"f": file_db_id},
        )
        return [dict(r) for r in result.mappings()]

    async def sections(self, file_db_id: str) -> list[tuple[str, str, int]]:
        result = await self.db.execute(
            text("SELECT section_key, title, position FROM catalog_sections WHERE file_id = :f ORDER BY position"),
            {"f": file_db_id},
        )
        return [tuple(r) for r in result.fetchall()]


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


# --- what a sync redoes --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_front_page_added_at_the_top_fetches_and_embeds_only_the_new_slides(pg_session: AsyncSession):
    catalog_id, file_db_id = await _seed(pg_session)
    h = _Harness(pg_session)

    await h.sync(catalog_id, file_db_id, [COVER, *YALEO], summary=None)
    assert h.fetched == [["cover", "yaleo-div", "yaleo-1"]]
    assert h.embedded == [[f"{DECK_ID}#page_cover", f"{DECK_ID}#page_yaleo-div", f"{DECK_ID}#page_yaleo-1"]]
    before = {r["page_key"]: r for r in await h.rows(file_db_id)}

    # A new section goes in front of Yaleo.
    await h.sync(catalog_id, file_db_id, [COVER, *BLICK, *YALEO], summary="A sales deck.")

    assert h.fetched[1] == ["blick-div", "blick-1"]  # only the new slides come from the source
    assert h.embedded[1] == [f"{DECK_ID}#page_blick-div", f"{DECK_ID}#page_blick-1"]  # and only they are embedded
    assert h.loaded_thumbnails == [] and h.deleted == []
    rows = await h.rows(file_db_id)
    assert [(r["page_key"], r["page_number"], r["section_key"]) for r in rows] == [
        ("cover", 1, None),
        ("blick-div", 2, "blick-div"),
        ("blick-1", 3, "blick-div"),
        ("yaleo-div", 4, "yaleo-div"),
        ("yaleo-1", 5, "yaleo-div"),
    ]
    yaleo_1 = rows[4]
    assert yaleo_1["source_ref"]["slide_index"] == 4 and "section" not in yaleo_1["source_ref"]
    # Moved, not re-embedded: still indexed, with the embed hash of its first embed.
    assert yaleo_1["indexed_at"] is not None and yaleo_1["embed_hash"] == before["yaleo-1"]["embed_hash"]
    assert await h.sections(file_db_id) == [("blick-div", "Blick.", 0), ("yaleo-div", "Yaleo.", 1)]


@pytest.mark.asyncio
async def test_an_unchanged_deck_redoes_nothing(pg_session: AsyncSession):
    catalog_id, file_db_id = await _seed(pg_session)
    h = _Harness(pg_session)
    await h.sync(catalog_id, file_db_id, [COVER, *YALEO], summary=None)
    await h.sync(catalog_id, file_db_id, [COVER, *YALEO], summary="A sales deck.")
    assert len(h.fetched) == 1 and len(h.embedded) == 1


@pytest.mark.asyncio
async def test_a_pure_reorder_keeps_the_summary_and_every_vector(pg_session: AsyncSession):
    catalog_id, file_db_id = await _seed(pg_session)
    h = _Harness(pg_session)
    await h.sync(catalog_id, file_db_id, [COVER, *BLICK, *YALEO], summary=None)
    calls = h.pipeline._generate_document_summary.await_count

    await h.sync(catalog_id, file_db_id, [COVER, *YALEO, *BLICK], summary="A sales deck.")

    assert h.fetched[1:] == [] and h.embedded[1:] == []
    assert h.pipeline._generate_document_summary.await_count == calls


@pytest.mark.asyncio
async def test_a_removed_slide_loses_its_row_vector_and_thumbnail_and_the_summary_is_redone(pg_session: AsyncSession):
    catalog_id, file_db_id = await _seed(pg_session)
    h = _Harness(pg_session)
    await h.sync(catalog_id, file_db_id, [COVER, *BLICK, *YALEO], summary=None)
    h.pipeline._generate_document_summary.return_value = "A sales deck without Blick Display."

    await h.sync(catalog_id, file_db_id, [COVER, BLICK[0], *YALEO], summary="A sales deck.")

    assert [r["page_key"] for r in await h.rows(file_db_id)] == ["cover", "blick-div", "yaleo-div", "yaleo-1"]
    assert h.deleted == [f"{DECK_ID}#page_blick-1"]
    assert h.deleted_thumbnails == [f"{catalog_id}/{file_db_id}/page_blick-1.png"]
    assert h.embedded[1:] == []  # the others only moved
    assert await h.summary(file_db_id) == "A sales deck without Blick Display."


@pytest.mark.asyncio
async def test_a_retitled_slide_is_embedded_again_from_its_stored_image(pg_session: AsyncSession):
    # Its title is in its embedded text but not in the content hash: it used to be skipped.
    catalog_id, file_db_id = await _seed(pg_session)
    h = _Harness(pg_session)
    await h.sync(catalog_id, file_db_id, [COVER, *YALEO], summary=None)

    await h.sync(catalog_id, file_db_id, [COVER, YALEO[0], _content("yaleo-1", "Yaleo Performance", "CPC")], "x")

    assert h.fetched[1:] == []  # not fetched from the source
    assert h.embedded[1] == [f"{DECK_ID}#page_yaleo-1"]
    assert h.loaded_thumbnails == [f"{catalog_id}/{file_db_id}/page_yaleo-1.png"]


@pytest.mark.asyncio
async def test_an_untitled_slide_that_moves_keeps_its_vector(pg_session: AsyncSession):
    # Its fallback title "Slide <n>" changes with the move; its embedded heading ("Slide") does not.
    catalog_id, file_db_id = await _seed(pg_session)
    h = _Harness(pg_session)
    picture = _content("picture", "", "")
    await h.sync(catalog_id, file_db_id, [COVER, picture], summary=None)

    await h.sync(catalog_id, file_db_id, [COVER, *BLICK, picture], summary="A sales deck.")

    assert f"{DECK_ID}#page_picture" not in h.embedded[1]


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
    assert h.embedded == [[f"{DECK_ID}#page_s256", f"{DECK_ID}#page_s257"]]

    second = _pptx((300, "Agenda", "Today"), (256, "Intro", "Who we are"), (257, "Pricing", "CPM"))
    await h.sync(catalog_id, file_db_id, [], "A deck.", pages=second, mime=PPTX_MIME)

    assert h.fetched[1] == ["s300"]
    assert h.embedded[1] == [f"{DECK_ID}#page_s300"]
    assert [(r["page_key"], r["page_number"]) for r in await h.rows(file_db_id)] == [
        ("s300", 1),
        ("s256", 2),
        ("s257", 3),
    ]


@pytest.mark.asyncio
async def test_a_removed_divider_moves_its_slides_to_the_section_before(pg_session: AsyncSession):
    # The Yaleo divider goes: its slide now belongs to Blick, and the Yaleo section is deleted after
    # the pages are written (the foreign key never sees a page naming a missing section).
    catalog_id, file_db_id = await _seed(pg_session)
    h = _Harness(pg_session)
    await h.sync(catalog_id, file_db_id, [COVER, *BLICK, *YALEO], summary=None)

    await h.sync(catalog_id, file_db_id, [COVER, *BLICK, YALEO[1]], summary="A sales deck.")

    assert await h.sections(file_db_id) == [("blick-div", "Blick.", 0)]
    assert {r["page_key"]: r["section_key"] for r in await h.rows(file_db_id)}["yaleo-1"] == "blick-div"


@pytest.mark.asyncio
async def test_a_page_cannot_name_a_section_its_file_does_not_have(pg_session: AsyncSession):
    from sqlalchemy.exc import IntegrityError

    catalog_id, file_db_id = await _seed(pg_session)
    h = _Harness(pg_session)
    await h.sync(catalog_id, file_db_id, [COVER, *YALEO], summary=None)

    with pytest.raises(IntegrityError):
        await pg_session.execute(
            text("UPDATE catalog_pages SET section_key = 'no-such-divider' WHERE file_id = :f AND page_key = 'cover'"),
            {"f": file_db_id},
        )
    await pg_session.rollback()

    # A section deleted while a page still names it: the page loses its section, nothing else.
    await pg_session.execute(
        text("DELETE FROM catalog_sections WHERE file_id = :f AND section_key = 'yaleo-div'"), {"f": file_db_id}
    )
    await pg_session.commit()
    rows = {r["page_key"]: r for r in await h.rows(file_db_id)}
    assert rows["yaleo-1"]["section_key"] is None and rows["yaleo-1"]["page_number"] == 3


# --- what search reads back ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_search_shows_a_page_as_postgres_holds_it_now(pg_session: AsyncSession):
    # The vector was written before the deck changed; the hit shows the slide's current position
    # and section, read from the rows.
    catalog_id, file_db_id = await _seed(pg_session)
    h = _Harness(pg_session)
    await h.sync(catalog_id, file_db_id, [COVER, *YALEO], summary=None)
    await h.sync(catalog_id, file_db_id, [COVER, *BLICK, *YALEO], summary="A sales deck.")

    load = search.postgres_pages(pg_session)
    yaleo_1 = search.PageRef(catalog_id, file_db_id, "yaleo-1")
    gone = search.PageRef(catalog_id, file_db_id, "no-such-slide")
    rows = await load([yaleo_1, gone])

    assert gone not in rows  # a page no longer there is left out
    row = rows[yaleo_1]
    assert (row.page_number, row.title, row.file_name) == (5, "Yaleo", "Deck")
    assert row.source_ref["slide_index"] == 4
    assert row.source_ref["section"] == {
        "title": "Yaleo.",
        "start_page_object_id": "yaleo-div",
        "slide_indices": [3, 4],
    }
    assert row.thumbnail_key == f"{catalog_id}/{file_db_id}/page_yaleo-1.png"


@pytest.mark.asyncio
async def test_search_reads_no_page_of_another_catalog(pg_session: AsyncSession):
    catalog_id, file_db_id = await _seed(pg_session)
    h = _Harness(pg_session)
    await h.sync(catalog_id, file_db_id, [COVER, *YALEO], summary=None)
    other = "00000000-0000-0000-0000-000000000001"

    assert await search.postgres_pages(pg_session)([search.PageRef(other, file_db_id, "yaleo-1")]) == {}


@pytest.mark.asyncio
async def test_the_sections_tool_lists_a_decks_sections_in_order(pg_session: AsyncSession):
    catalog_id, file_db_id = await _seed(pg_session)
    h = _Harness(pg_session)
    await h.sync(catalog_id, file_db_id, [COVER, *BLICK, *YALEO], summary=None)
    catalog = Catalog(
        id=catalog_id, name="Deck", owner_user_id="pk-owner", source_type="google_drive", total_pages=5, indexed_pages=5
    )

    async def accessible(db, user, is_admin=False, **_):
        return [catalog], 1

    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(catalog_service=SimpleNamespace(get_accessible_catalogs=accessible)))
    )
    user = SimpleNamespace(id="pk-owner", sub="sub-pk-owner")

    out = await endpoint.catalog_sections_mcp(request, db=pg_session, catalog_id=catalog_id, file_name=None, user=user)

    [deck] = out.decks
    assert deck.presentation_id == DECK_ID
    assert [(s.title, s.start_page_object_id, s.slide_indices, s.slide_titles) for s in deck.sections] == [
        ("Blick.", "blick-div", [1, 2], ["Blick.", "Blick Display"]),
        ("Yaleo.", "yaleo-div", [3, 4], ["Yaleo.", "Yaleo"]),
    ]
    foreign = await endpoint.catalog_sections_mcp(
        request, db=pg_session, catalog_id="00000000-0000-0000-0000-000000000001", file_name=None, user=user
    )
    assert foreign.decks == [] and "No such catalog" in foreign.note


@pytest.mark.asyncio
async def test_a_sections_positions_and_titles_stay_paired_when_page_numbers_tie(pg_session: AsyncSession):
    # page_number is not unique (pages trade numbers within a sync): each position must still come
    # with its own title.
    catalog_id, file_db_id = await _seed(pg_session)
    h = _Harness(pg_session)
    await h.sync(catalog_id, file_db_id, [COVER, *YALEO, _content("yaleo-2", "Yaleo Hunt", "Recruiting")], None)
    await pg_session.execute(
        text("UPDATE catalog_pages SET page_number = 3 WHERE file_id = :f AND page_key = 'yaleo-2'"), {"f": file_db_id}
    )
    await pg_session.commit()

    rows = await search.postgres_pages(pg_session)([search.PageRef(catalog_id, file_db_id, "yaleo-1")])
    section = rows[search.PageRef(catalog_id, file_db_id, "yaleo-1")].source_ref["section"]
    titles = dict(
        (
            await pg_session.execute(
                text("SELECT page_key, title FROM catalog_pages WHERE file_id = :f"), {"f": file_db_id}
            )
        )
        .tuples()
        .all()
    )
    pairs = (
        await pg_session.execute(
            text(f"""
                SELECT slides.slides FROM catalog_sections s {search.SECTION_SLIDES_JOIN}
                WHERE s.file_id = :f AND s.section_key = 'yaleo-div'
            """),
            {"f": file_db_id},
        )
    ).scalar_one()

    # Ties broken by page key, the same way every time; each position keeps its own title.
    assert section["slide_indices"] == [1, 2, 3]
    assert [(p["slide_index"], p["title"]) for p in search.section_slides(pairs)] == [
        (1, titles["yaleo-div"]),
        (2, titles["yaleo-1"]),
        (3, titles["yaleo-2"]),
    ]


# --- the one-time vector rebuild -----------------------------------------------------------------


def _session_factory(db: AsyncSession):
    @asynccontextmanager
    async def session():
        yield db

    return lambda: session


@pytest.mark.asyncio
async def test_a_flagged_catalog_is_rebuilt_from_its_stored_pages(pg_session: AsyncSession):
    catalog_id, file_db_id = await _seed(pg_session)
    h = _Harness(pg_session)
    await h.sync(catalog_id, file_db_id, [COVER, *YALEO], summary=None)
    await pg_session.execute(
        text("""
            UPDATE catalogs SET vectors_rebuild_pending = TRUE,
                source_config = CAST(:cfg AS jsonb)
            WHERE id = :c
        """),
        {
            "c": catalog_id,
            "cfg": '{"sources": [{"id": "s1", "type": "shared_drive", "drive_id": "d", "change_token": "t9"}]}',
        },
    )
    await pg_session.execute(
        text("UPDATE catalog_files SET source_modified_at = NOW() WHERE id = :f"), {"f": file_db_id}
    )
    await pg_session.commit()
    deleted_indexes: list[str] = []

    with (
        patch("console_backend.db.connection.get_async_session_factory", _session_factory(pg_session)),
        patch.object(catalog_worker, "_delete_vector_index", deleted_indexes.append),
    ):
        await catalog_worker._rebuild_flagged_catalogs()
        await catalog_worker._rebuild_flagged_catalogs()  # once only: the flag is cleared

    assert deleted_indexes == [catalog_id]
    catalog = (
        (
            await pg_session.execute(
                text("SELECT vectors_rebuild_pending, source_config FROM catalogs WHERE id = :c"), {"c": catalog_id}
            )
        )
        .mappings()
        .one()
    )
    assert catalog["vectors_rebuild_pending"] is False
    assert "change_token" not in catalog["source_config"]["sources"][0]  # the next sync is a full one
    assert all(r["indexed_at"] is None and r["embed_hash"] is None for r in await h.rows(file_db_id))
    modified = (
        await pg_session.execute(text("SELECT source_modified_at FROM catalog_files WHERE id = :f"), {"f": file_db_id})
    ).scalar_one()
    assert modified is None  # the deck is extracted again (keys, positions, sections)
    jobs = (
        (
            await pg_session.execute(
                text("SELECT status FROM catalog_sync_jobs WHERE catalog_id = :c"), {"c": catalog_id}
            )
        )
        .scalars()
        .all()
    )
    assert jobs == ["pending"]


@pytest.mark.asyncio
async def test_a_rebuild_that_fails_on_the_way_is_finished_by_the_next_attempt(pg_session: AsyncSession):
    catalog_id, file_db_id = await _seed(pg_session)
    h = _Harness(pg_session)
    await h.sync(catalog_id, file_db_id, [COVER, *YALEO], summary=None)
    await pg_session.execute(
        text("UPDATE catalogs SET vectors_rebuild_pending = TRUE WHERE id = :c"), {"c": catalog_id}
    )
    await pg_session.commit()

    def refused(catalog_id):
        raise RuntimeError("AccessDenied: s3vectors:DeleteIndex")

    with (
        patch("console_backend.db.connection.get_async_session_factory", _session_factory(pg_session)),
        patch.object(catalog_worker, "_delete_vector_index", refused),
    ):
        await catalog_worker._rebuild_flagged_catalogs()

    async def flag() -> bool:
        return (
            await pg_session.execute(
                text("SELECT vectors_rebuild_pending FROM catalogs WHERE id = :c"), {"c": catalog_id}
            )
        ).scalar_one()

    async def jobs() -> int:
        return (
            await pg_session.execute(
                text("SELECT COUNT(*) FROM catalog_sync_jobs WHERE catalog_id = :c"), {"c": catalog_id}
            )
        ).scalar_one()

    # The index is still there, so nothing else was touched: flagged, no sync queued, retried later.
    assert await flag() is True and await jobs() == 0
    assert all(r["indexed_at"] is not None for r in await h.rows(file_db_id))

    deleted: list[str] = []
    with (
        patch("console_backend.db.connection.get_async_session_factory", _session_factory(pg_session)),
        patch.object(catalog_worker, "_delete_vector_index", deleted.append),
    ):
        await catalog_worker._rebuild_flagged_catalogs()

    assert deleted == [catalog_id] and await flag() is False and await jobs() == 1


@pytest.mark.asyncio
async def test_a_rebuild_waits_while_a_job_of_the_catalog_runs(pg_session: AsyncSession):
    catalog_id, file_db_id = await _seed(pg_session)
    await pg_session.execute(
        text("UPDATE catalogs SET vectors_rebuild_pending = TRUE WHERE id = :c"), {"c": catalog_id}
    )
    await pg_session.execute(
        text(
            "INSERT INTO catalog_sync_jobs (catalog_id, status, started_at, created_at) VALUES (:c, 'running', NOW(), NOW())"
        ),
        {"c": catalog_id},
    )
    await pg_session.commit()
    deleted: list[str] = []

    with (
        patch("console_backend.db.connection.get_async_session_factory", _session_factory(pg_session)),
        patch.object(catalog_worker, "_delete_vector_index", deleted.append),
    ):
        await catalog_worker._rebuild_flagged_catalogs()

    assert deleted == []
    flag = (
        await pg_session.execute(text("SELECT vectors_rebuild_pending FROM catalogs WHERE id = :c"), {"c": catalog_id})
    ).scalar_one()
    assert flag is True


@pytest.mark.asyncio
async def test_the_worker_waits_for_the_migration(pg_session: AsyncSession, monkeypatch):
    monkeypatch.setattr("console_backend.db.connection.get_async_session_factory", _session_factory(pg_session))
    assert await catalog_worker._wait_for_catalog_schema(asyncio.Event()) is True

    # Missing: it keeps waiting (and syncs nothing) until shutdown.
    monkeypatch.setattr(catalog_worker, "_REQUIRED_COLUMN", ("catalogs", "a_column_from_a_later_migration"))
    monkeypatch.setattr(catalog_worker, "_SCHEMA_WAIT_SECONDS", 0.01)
    shutdown = asyncio.Event()
    asyncio.get_running_loop().call_later(0.05, shutdown.set)
    assert await catalog_worker._wait_for_catalog_schema(shutdown) is False
