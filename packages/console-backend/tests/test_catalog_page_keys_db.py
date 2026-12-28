"""Catalog pages keyed by slide id, against the database: what a sync redoes when a deck is edited,
what search reads back, and the catalog worker's wait for the schema.

The scenario that motivated the key: a front page added at the top of a deck. Keyed by page number,
every later page got a new number and was fetched, thumbnailed and embedded again. Keyed by slide
id, only the new slide is fetched and embedded; the others only get their rows updated. Search
reads a hit's position, section and text from those rows, so the vectors are not touched.
"""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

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


COVER = _divider("cover", "Product catalog.", "Example Media")
ALPHA = [_divider("alpha-div", "Alpha.", "Pay per click"), _content("alpha-1", "Alpha", "CPC")]
BETA = [_divider("beta-div", "Beta.", "Display formats"), _content("beta-1", "Beta Display", "Formats")]


# --- what a sync redoes --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_front_page_added_at_the_top_fetches_and_embeds_only_the_new_slides(pg_session: AsyncSession):
    catalog_id, file_db_id = await _seed(pg_session)
    h = _Harness(pg_session)

    await h.sync(catalog_id, file_db_id, [COVER, *ALPHA], summary=None)
    assert h.fetched == [["cover", "alpha-div", "alpha-1"]]
    assert h.embedded == [[f"{DECK_ID}#page_cover", f"{DECK_ID}#page_alpha-div", f"{DECK_ID}#page_alpha-1"]]
    before = {r["page_key"]: r for r in await h.rows(file_db_id)}

    # A new section goes in front of Alpha.
    await h.sync(catalog_id, file_db_id, [COVER, *BETA, *ALPHA], summary="A sales deck.")

    assert h.fetched[1] == ["beta-div", "beta-1"]  # only the new slides come from the source
    assert h.embedded[1] == [f"{DECK_ID}#page_beta-div", f"{DECK_ID}#page_beta-1"]  # and only they are embedded
    assert h.loaded_thumbnails == [] and h.deleted == []
    rows = await h.rows(file_db_id)
    assert [(r["page_key"], r["page_number"], r["section_key"]) for r in rows] == [
        ("cover", 1, None),
        ("beta-div", 2, "beta-div"),
        ("beta-1", 3, "beta-div"),
        ("alpha-div", 4, "alpha-div"),
        ("alpha-1", 5, "alpha-div"),
    ]
    alpha_1 = rows[4]
    assert alpha_1["source_ref"]["slide_index"] == 4 and "section" not in alpha_1["source_ref"]
    # Moved, not re-embedded: still indexed, with the embed hash of its first embed.
    assert alpha_1["indexed_at"] is not None and alpha_1["embed_hash"] == before["alpha-1"]["embed_hash"]
    assert await h.sections(file_db_id) == [("beta-div", "Beta.", 0), ("alpha-div", "Alpha.", 1)]


@pytest.mark.asyncio
async def test_a_slide_from_before_page_keys_is_embedded_again_and_its_old_vector_deleted(pg_session: AsyncSession):
    # The one-time copy did not reach these rows (no embed_hash): their vectors still sit under
    # their page numbers. Embedding them under their keys must not leave the old ones as dropped
    # hits taking top-k slots. A row the copy marked keeps its vector.
    catalog_id, file_db_id = await _seed(pg_session)
    h = _Harness(pg_session)
    await h.sync(catalog_id, file_db_id, [COVER, *ALPHA], summary=None)
    await pg_session.execute(
        text("UPDATE catalog_pages SET embed_hash = NULL WHERE file_id = :f AND page_key <> 'alpha-1'"),
        {"f": file_db_id},
    )
    await pg_session.execute(
        text("UPDATE catalog_pages SET embed_hash = :m WHERE file_id = :f AND page_key = 'alpha-1'"),
        {"m": sync.copied_vector_mark("Alpha"), "f": file_db_id},
    )
    await pg_session.commit()

    await h.sync(catalog_id, file_db_id, [COVER, *BETA, *ALPHA], summary="A sales deck.")

    assert sorted(h.embedded[1]) == sorted(f"{DECK_ID}#page_{k}" for k in ("beta-div", "beta-1", "cover", "alpha-div"))
    assert sorted(h.deleted) == [f"{DECK_ID}#page_1", f"{DECK_ID}#page_2"]  # cover and divider, not alpha-1 (#3)
    assert all(r["embed_hash"] for r in await h.rows(file_db_id))


@pytest.mark.asyncio
async def test_an_unchanged_deck_redoes_nothing(pg_session: AsyncSession):
    catalog_id, file_db_id = await _seed(pg_session)
    h = _Harness(pg_session)
    await h.sync(catalog_id, file_db_id, [COVER, *ALPHA], summary=None)
    await h.sync(catalog_id, file_db_id, [COVER, *ALPHA], summary="A sales deck.")
    assert len(h.fetched) == 1 and len(h.embedded) == 1


@pytest.mark.asyncio
async def test_a_pure_reorder_keeps_the_summary_and_every_vector(pg_session: AsyncSession):
    catalog_id, file_db_id = await _seed(pg_session)
    h = _Harness(pg_session)
    await h.sync(catalog_id, file_db_id, [COVER, *BETA, *ALPHA], summary=None)
    calls = h.pipeline._generate_document_summary.await_count

    await h.sync(catalog_id, file_db_id, [COVER, *ALPHA, *BETA], summary="A sales deck.")

    assert h.fetched[1:] == [] and h.embedded[1:] == []
    assert h.pipeline._generate_document_summary.await_count == calls


@pytest.mark.asyncio
async def test_a_removed_slide_loses_its_row_vector_and_thumbnail_and_the_summary_is_redone(pg_session: AsyncSession):
    catalog_id, file_db_id = await _seed(pg_session)
    h = _Harness(pg_session)
    await h.sync(catalog_id, file_db_id, [COVER, *BETA, *ALPHA], summary=None)
    h.pipeline._generate_document_summary.return_value = "A sales deck without Beta Display."

    await h.sync(catalog_id, file_db_id, [COVER, BETA[0], *ALPHA], summary="A sales deck.")

    assert [r["page_key"] for r in await h.rows(file_db_id)] == ["cover", "beta-div", "alpha-div", "alpha-1"]
    assert h.deleted == [f"{DECK_ID}#page_beta-1"]
    assert h.deleted_thumbnails == [f"{catalog_id}/{file_db_id}/page_beta-1.png"]
    assert h.embedded[1:] == []  # the others only moved
    assert await h.summary(file_db_id) == "A sales deck without Beta Display."


@pytest.mark.asyncio
async def test_a_retitled_slide_is_embedded_again_from_its_stored_image(pg_session: AsyncSession):
    # Its title is in its embedded text but not in the content hash: it used to be skipped.
    catalog_id, file_db_id = await _seed(pg_session)
    h = _Harness(pg_session)
    await h.sync(catalog_id, file_db_id, [COVER, *ALPHA], summary=None)

    await h.sync(catalog_id, file_db_id, [COVER, ALPHA[0], _content("alpha-1", "Alpha Plus", "CPC")], "x")

    assert h.fetched[1:] == []  # not fetched from the source
    assert h.embedded[1] == [f"{DECK_ID}#page_alpha-1"]
    assert h.loaded_thumbnails == [f"{catalog_id}/{file_db_id}/page_alpha-1.png"]


@pytest.mark.asyncio
async def test_an_untitled_slide_that_moves_keeps_its_vector(pg_session: AsyncSession):
    # Its fallback title "Slide <n>" changes with the move; its embedded heading ("Slide") does not.
    catalog_id, file_db_id = await _seed(pg_session)
    h = _Harness(pg_session)
    picture = _content("picture", "", "")
    await h.sync(catalog_id, file_db_id, [COVER, picture], summary=None)

    await h.sync(catalog_id, file_db_id, [COVER, *BETA, picture], summary="A sales deck.")

    assert f"{DECK_ID}#page_picture" not in h.embedded[1]


@pytest.mark.asyncio
async def test_a_failing_summary_does_not_keep_a_removed_slide(pg_session: AsyncSession, monkeypatch):
    catalog_id, file_db_id = await _seed(pg_session)
    h = _Harness(pg_session)
    await h.sync(catalog_id, file_db_id, [COVER, *ALPHA], summary=None)
    monkeypatch.setattr(sync, "_retry_async", lambda factory, **_: factory())
    h.pipeline._generate_document_summary.side_effect = RuntimeError("Bedrock unavailable")

    with pytest.raises(RuntimeError):
        await h.sync(catalog_id, file_db_id, [COVER, ALPHA[0]], summary="A sales deck.")

    assert [r["page_key"] for r in await h.rows(file_db_id)] == ["cover", "alpha-div"]
    assert f"{DECK_ID}#page_alpha-1" in h.deleted


@pytest.mark.asyncio
async def test_a_number_named_image_replaced_under_the_slide_id_is_deleted(pg_session: AsyncSession):
    catalog_id, file_db_id = await _seed(pg_session)
    h = _Harness(pg_session)
    await h.sync(catalog_id, file_db_id, [COVER, *ALPHA], summary=None)
    old_image = f"{catalog_id}/{file_db_id}/page_3.png"
    await pg_session.execute(
        text("UPDATE catalog_pages SET thumbnail_s3_key = :k WHERE file_id = :f AND page_key = 'alpha-1'"),
        {"k": old_image, "f": file_db_id},
    )
    await pg_session.commit()

    await h.sync(catalog_id, file_db_id, [COVER, ALPHA[0], _content("alpha-1", "Alpha", "CPC, new price")], "x")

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
    # The Alpha divider goes: its slide now belongs to Beta, and the Alpha section is deleted after
    # the pages are written (the foreign key never sees a page naming a missing section).
    catalog_id, file_db_id = await _seed(pg_session)
    h = _Harness(pg_session)
    await h.sync(catalog_id, file_db_id, [COVER, *BETA, *ALPHA], summary=None)

    await h.sync(catalog_id, file_db_id, [COVER, *BETA, ALPHA[1]], summary="A sales deck.")

    assert await h.sections(file_db_id) == [("beta-div", "Beta.", 0)]
    assert {r["page_key"]: r["section_key"] for r in await h.rows(file_db_id)}["alpha-1"] == "beta-div"


@pytest.mark.asyncio
async def test_a_page_cannot_name_a_section_its_file_does_not_have(pg_session: AsyncSession):
    from sqlalchemy.exc import IntegrityError

    catalog_id, file_db_id = await _seed(pg_session)
    h = _Harness(pg_session)
    await h.sync(catalog_id, file_db_id, [COVER, *ALPHA], summary=None)

    with pytest.raises(IntegrityError):
        await pg_session.execute(
            text("UPDATE catalog_pages SET section_key = 'no-such-divider' WHERE file_id = :f AND page_key = 'cover'"),
            {"f": file_db_id},
        )
    await pg_session.rollback()

    # A section deleted while a page still names it: the page loses its section, nothing else.
    await pg_session.execute(
        text("DELETE FROM catalog_sections WHERE file_id = :f AND section_key = 'alpha-div'"), {"f": file_db_id}
    )
    await pg_session.commit()
    rows = {r["page_key"]: r for r in await h.rows(file_db_id)}
    assert rows["alpha-1"]["section_key"] is None and rows["alpha-1"]["page_number"] == 3


@pytest.mark.asyncio
async def test_a_full_sync_sees_a_changed_file_after_registering_it(pg_session: AsyncSession):
    # A full sync registers every listed file first; that must not overwrite the version last
    # processed, or the file looks unchanged when it is processed and is skipped.
    from datetime import datetime, timezone

    catalog_id, _ = await _seed(pg_session)
    pipeline = object.__new__(sync.CatalogSyncPipeline)
    t1 = datetime(2026, 12, 26, 10, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 12, 26, 11, 0, tzinfo=timezone.utc)

    def edited_deck(modified):
        return SourceFile(id="deck-2", name="Edited deck", mime_type=GOOGLE_SLIDES_MIME, modified_at=modified)

    async def sync_once(modified) -> bool:
        deck = edited_deck(modified)
        await pipeline._bulk_register_files(pg_session, catalog_id, [deck])
        _, changed, _, _ = await pipeline._upsert_catalog_file(pg_session, catalog_id, deck, 0)
        await pg_session.commit()
        await pipeline._set_file_sync_status(pg_session, catalog_id, deck.id, "synced", processed_version=modified)
        return changed

    assert await sync_once(t1) is True  # new: changed until processed once
    assert await sync_once(t1) is False  # processed, not edited since
    assert await sync_once(t2) is True  # edited in the source


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["failed", "cancelled"])
async def test_a_version_is_recorded_only_when_its_run_succeeds(pg_session: AsyncSession, outcome):
    # Processing commits along the way (before extraction, after removing pages). A run that fails,
    # is skipped, or is cancelled or killed before it ends must leave the version last processed,
    # so the next sync takes the file up again.
    from datetime import datetime, timezone

    catalog_id, _ = await _seed(pg_session)
    pipeline = object.__new__(sync.CatalogSyncPipeline)
    v1 = datetime(2026, 12, 26, 10, 0, tzinfo=timezone.utc)
    v2 = datetime(2026, 12, 26, 11, 0, tzinfo=timezone.utc)

    def deck(version):
        return SourceFile(id="deck-3", name="Deck", mime_type=GOOGLE_SLIDES_MIME, modified_at=version)

    await pipeline._upsert_catalog_file(pg_session, catalog_id, deck(v1), 0)
    await pg_session.commit()
    await pipeline._set_file_sync_status(pg_session, catalog_id, "deck-3", "synced", processed_version=v1)

    _, changed, _, _ = await pipeline._upsert_catalog_file(pg_session, catalog_id, deck(v2), 0)
    await pg_session.commit()  # what processing commits before a later step fails
    assert changed is True
    if outcome != "cancelled":  # a cancelled run or a killed pod sets no status at all
        await pipeline._set_file_sync_status(pg_session, catalog_id, "deck-3", outcome)

    _, changed, _, _ = await pipeline._upsert_catalog_file(pg_session, catalog_id, deck(v2), 0)
    assert changed is True
    stored = (
        await pg_session.execute(text("SELECT source_modified_at FROM catalog_files WHERE source_file_id = 'deck-3'"))
    ).scalar_one()
    assert stored == v1  # the version last processed stays shown


@pytest.mark.asyncio
async def test_a_skipped_file_is_not_retried_until_it_changes(pg_session: AsyncSession):
    # A skip is decided by the file itself (too large, no pages, unreadable): extracting it again
    # on every full sync would only hold the render budget for the same outcome.
    from datetime import datetime, timezone

    catalog_id, _ = await _seed(pg_session)
    pipeline = object.__new__(sync.CatalogSyncPipeline)
    v1 = datetime(2026, 12, 26, 10, 0, tzinfo=timezone.utc)
    deck = SourceFile(id="deck-5", name="Huge deck", mime_type=GOOGLE_SLIDES_MIME, modified_at=v1)
    await pipeline._upsert_catalog_file(pg_session, catalog_id, deck, 0)
    await pg_session.commit()
    await pipeline._set_file_sync_status(
        pg_session, catalog_id, deck.id, "skipped", skip_reason="too large", processed_version=v1
    )

    _, changed, _, _ = await pipeline._upsert_catalog_file(pg_session, catalog_id, deck, 0)
    assert changed is False


# --- what search reads back ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_search_shows_a_page_as_postgres_holds_it_now(pg_session: AsyncSession):
    # The vector was written before the deck changed; the hit shows the slide's current position
    # and section, read from the rows.
    catalog_id, file_db_id = await _seed(pg_session)
    h = _Harness(pg_session)
    await h.sync(catalog_id, file_db_id, [COVER, *ALPHA], summary=None)
    await h.sync(catalog_id, file_db_id, [COVER, *BETA, *ALPHA], summary="A sales deck.")

    load = search.postgres_pages(pg_session)
    alpha_1 = search.PageRef(catalog_id, file_db_id, "alpha-1")
    gone = search.PageRef(catalog_id, file_db_id, "no-such-slide")
    rows = await load([alpha_1, gone])

    assert gone not in rows  # a page no longer there is left out
    row = rows[alpha_1]
    assert (row.page_number, row.title, row.file_name) == (5, "Alpha", "Deck")
    assert row.source_ref["slide_index"] == 4
    assert row.source_ref["section"] == {
        "title": "Alpha.",
        "start_page_object_id": "alpha-div",
        "slide_indices": [3, 4],
        "slide_ids": ["alpha-div", "alpha-1"],
    }
    assert row.thumbnail_key == f"{catalog_id}/{file_db_id}/page_alpha-1.png"


@pytest.mark.asyncio
async def test_search_reads_no_page_of_another_catalog(pg_session: AsyncSession):
    catalog_id, file_db_id = await _seed(pg_session)
    h = _Harness(pg_session)
    await h.sync(catalog_id, file_db_id, [COVER, *ALPHA], summary=None)
    other = "00000000-0000-0000-0000-000000000001"

    assert await search.postgres_pages(pg_session)([search.PageRef(other, file_db_id, "alpha-1")]) == {}


@pytest.mark.asyncio
async def test_the_section_slides_tool_lists_the_slides_of_named_sections(pg_session: AsyncSession):
    catalog_id, file_db_id = await _seed(pg_session)
    h = _Harness(pg_session)
    await h.sync(catalog_id, file_db_id, [COVER, *BETA, *ALPHA], summary=None)
    catalog = Catalog(
        id=catalog_id, name="Deck", owner_user_id="pk-owner", source_type="google_drive", total_pages=5, indexed_pages=5
    )

    async def accessible(db, user, is_admin=False, **_):
        return [catalog], 1

    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(catalog_service=SimpleNamespace(get_accessible_catalogs=accessible)))
    )
    user = SimpleNamespace(id="pk-owner", sub="sub-pk-owner")

    async def slides(*picks: tuple[str, list[str]], catalog: str = catalog_id):
        body = endpoint.CatalogSectionSlidesRequest(
            catalog_id=catalog, picks=[{"presentation_id": pid, "sections": secs} for pid, secs in picks]
        )
        return await endpoint.catalog_section_slides_mcp(request, body, db=pg_session, user=user)

    def one(out):
        [deck] = out.decks
        return deck

    # The slides of the sections named, each with its id, position and title, in deck order.
    picked = one(await slides((DECK_ID, ["alpha", "beta", "  "])))
    assert (picked.presentation_id, picked.file_name, picked.note) == (DECK_ID, "Deck", None)
    assert [(s.title, [(x.page_object_id, x.slide_index, x.title) for x in s.slides]) for s in picked.sections] == [
        ("Beta.", [("beta-div", 1, "Beta."), ("beta-1", 2, "Beta Display")]),
        ("Alpha.", [("alpha-div", 3, "Alpha."), ("alpha-1", 4, "Alpha")]),
    ]
    # A section can also be named by its divider's id (one of several with the same title).
    assert [s.start_page_object_id for s in one(await slides((DECK_ID, ["beta-div"]))).sections] == ["beta-div"]
    # An id is matched as an id only: a one-letter id ("l") does not also pick every title with an l.
    await pg_session.execute(
        text("INSERT INTO catalog_sections (file_id, section_key, title, position) VALUES (:f, 'l', 'Extra.', 9)"),
        {"f": file_db_id},
    )
    await pg_session.commit()
    assert all(s.start_page_object_id == "l" for s in one(await slides((DECK_ID, ["l"]))).sections)
    # A wildcard in a title is matched as text, and a miss says what was looked for.
    none = one(await slides((DECK_ID, ["Y%o"])))
    assert none.sections == [] and "Y%o" in none.note
    assert "at least one section" in one(await slides((DECK_ID, ["  "]))).note
    # Some entries matched and some did not: the matched sections come back, the others are named.
    one_missing = one(await slides((DECK_ID, ["Alpha", "Nothing like it", "beta-div"])))
    assert [s.title for s in one_missing.sections] == ["Beta.", "Alpha."]
    assert one_missing.note.endswith(": Nothing like it.")

    # Several decks in one call, answered in the order asked; a bad pick is noted on its own entry.
    other = (
        await pg_session.execute(
            text(
                "INSERT INTO catalog_files (catalog_id, source_file_id, source_file_name, mime_type) "
                "VALUES (:c, 'deck-2', 'Deck 2', :m) RETURNING id"
            ),
            {"c": catalog_id, "m": GOOGLE_SLIDES_MIME},
        )
    ).scalar_one()
    await pg_session.execute(
        text("INSERT INTO catalog_sections (file_id, section_key, title, position) VALUES (:f, 'g-div', 'Gamma.', 0)"),
        {"f": other},
    )
    await pg_session.commit()
    out = await slides(("deck-2", ["Gamma"]), ("Deck", ["alpha"]), (DECK_ID, ["alpha"]))
    assert [(d.presentation_id, d.file_name, [s.title for s in d.sections]) for d in out.decks] == [
        ("deck-2", "Deck 2", ["Gamma."]),
        ("Deck", None, []),  # a name is not a presentation id
        (DECK_ID, "Deck", ["Alpha."]),
    ]
    assert "No deck" in out.decks[1].note and out.decks[0].note is None and out.decks[2].note is None
    foreign = await slides((DECK_ID, ["alpha"]), catalog="00000000-0000-0000-0000-000000000001")
    assert foreign.decks == [] and "No such catalog" in foreign.note
    # The request is bounded: at least one pick and one section, at most 10 picks and 20 sections each.
    from pydantic import ValidationError

    for bad in (
        {"catalog_id": catalog_id, "picks": []},
        {"catalog_id": catalog_id, "picks": [{"presentation_id": DECK_ID, "sections": []}]},
        {"catalog_id": catalog_id, "picks": [{"presentation_id": DECK_ID, "sections": ["a"]}] * 11},
        {"catalog_id": catalog_id, "picks": [{"presentation_id": DECK_ID, "sections": ["a"] * 21}]},
    ):
        with pytest.raises(ValidationError):
            endpoint.CatalogSectionSlidesRequest.model_validate(bad)


@pytest.mark.asyncio
async def test_an_untitled_slide_is_listed_by_its_texts_first_line(pg_session: AsyncSession):
    # Its title is the fallback "Slide <n>", a counter that tells an agent nothing.
    catalog_id, file_db_id = await _seed(pg_session)
    h = _Harness(pg_session)
    await h.sync(catalog_id, file_db_id, [COVER, ALPHA[0], _content("chart", "", "Reach by month\nmore text")], None)

    pairs = (
        await pg_session.execute(
            text(f"""
                SELECT {search.SECTION_SLIDES_SQL} FROM catalog_sections s
                WHERE s.file_id = :f AND s.section_key = 'alpha-div'
            """),
            {"f": file_db_id},
        )
    ).scalar_one()
    assert [p["title"] for p in search.section_slides(pairs)] == ["Alpha.", "Reach by month"]


@pytest.mark.asyncio
async def test_a_sections_positions_and_titles_stay_paired_when_page_numbers_tie(pg_session: AsyncSession):
    # page_number is not unique (pages trade numbers within a sync): each position must still come
    # with its own title.
    catalog_id, file_db_id = await _seed(pg_session)
    h = _Harness(pg_session)
    await h.sync(catalog_id, file_db_id, [COVER, *ALPHA, _content("alpha-2", "Alpha Plus", "Recruiting")], None)
    await pg_session.execute(
        text("UPDATE catalog_pages SET page_number = 3 WHERE file_id = :f AND page_key = 'alpha-2'"), {"f": file_db_id}
    )
    await pg_session.commit()

    rows = await search.postgres_pages(pg_session)([search.PageRef(catalog_id, file_db_id, "alpha-1")])
    section = rows[search.PageRef(catalog_id, file_db_id, "alpha-1")].source_ref["section"]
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
                SELECT {search.SECTION_SLIDES_SQL} FROM catalog_sections s
                WHERE s.file_id = :f AND s.section_key = 'alpha-div'
            """),
            {"f": file_db_id},
        )
    ).scalar_one()

    # Ties broken by page key, the same way every time; each position keeps its own title.
    assert section["slide_indices"] == [1, 2, 3]
    assert [(p["slide_index"], p["title"]) for p in search.section_slides(pairs)] == [
        (1, titles["alpha-div"]),
        (2, titles["alpha-1"]),
        (3, titles["alpha-2"]),
    ]


# --- the catalog worker --------------------------------------------------------------------------


def _session_factory(db: AsyncSession):
    @asynccontextmanager
    async def session():
        yield db

    return lambda: session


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
