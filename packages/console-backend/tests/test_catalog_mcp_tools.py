"""Catalog MCP tools (console_list_catalogs / console_catalog_search) and the search behind them.

No network: S3 Vectors and S3 are a fake client, the embeddings a stub.
"""

from __future__ import annotations

import dataclasses
import itertools
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from botocore.exceptions import ClientError
from fastapi import HTTPException
from ringier_a2a_sdk.cost_tracking.attribution import current_attribution

import console_backend.catalog.search as search
import console_backend.routers.catalog_mcp_tools as endpoint
from console_backend.models.catalog import Catalog

_USER = SimpleNamespace(sub="real-user", id="u-1")


#: The page rows the fake Postgres holds, by (file id, page key): what a hit shows comes from
#: here, a vector only names its page (``search.postgres_pages`` in production).
_ROWS: dict[tuple[str, str], dict] = {}
_KEYS = itertools.count()


def _vector(distance: float, file: str | None = None, **row) -> dict:
    """A vector naming a page, and that page's row (kept in ``_ROWS``); ``file`` puts several in one file."""
    n = next(_KEYS)
    file_id = file or f"file-{n}"
    row.setdefault("source_file_name", "deck.pptx")
    _ROWS[(file_id, str(n))] = row
    return {"key": f"src#page_{n}", "distance": distance, "metadata": {"file_id": file_id}}


async def _fake_pages(refs: list[search.PageRef]) -> dict[search.PageRef, search.PageRow]:
    out = {}
    for ref in refs:
        row = _ROWS.get((ref.file_id, ref.page_key))
        if row is None:
            continue
        source_ref = row.get("source_ref") or {}
        out[ref] = search.PageRow(
            catalog_id=row.get("catalog_id") or ref.catalog_id,
            file_name=row["source_file_name"],
            folder_path=row.get("folder_path", ""),
            document_summary=row.get("document_summary", ""),
            mime_type=row.get("mime_type", ""),
            page_number=int(row["page_number"]) if row.get("page_number") is not None else None,
            page_count=row.get("page_count"),
            title=row.get("title", ""),
            content=row.get("content", ""),
            source_ref=json.loads(source_ref) if isinstance(source_ref, str) else source_ref,
            thumbnail_key=row.get("thumbnail_s3_key", ""),
        )
    return out


class _FakeAws:
    """Stands in for both boto3 clients: per-index answers, and a recorded call list."""

    def __init__(self, indexes: dict[str, list[dict] | Exception]):
        self.indexes = indexes
        self.queries: list[dict] = []

    def query_vectors(self, **request):
        self.queries.append(request)
        answer = self.indexes[request["indexName"]]
        if isinstance(answer, Exception):
            raise answer
        return {"vectors": answer[: request["topK"]]}

    def generate_presigned_url(self, operation, Params, ExpiresIn):
        return f"https://signed/{Params['Bucket']}/{Params['Key']}?for={ExpiresIn}"


class _Embeddings:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []

    def embed_query(self, text: str) -> list[float]:
        self.calls.append((text, current_attribution()))
        return [0.1, 0.2]


class _Patches:
    """Both stand-ins at once: the AWS clients and the page rows (Postgres)."""

    def __init__(self, fake):
        self._patches = [
            patch.object(search, "_client", lambda service: fake),
            patch.object(endpoint, "postgres_pages", lambda db: _fake_pages),
        ]

    def __enter__(self):
        for p in self._patches:
            p.__enter__()
        return self

    def __exit__(self, *exc):
        for p in reversed(self._patches):
            p.__exit__(*exc)


def _aws(indexes):
    fake = _FakeAws(indexes)
    return fake, _Patches(fake)


def _missing_index() -> ClientError:
    return ClientError({"Error": {"Code": "NotFoundException", "Message": "no index"}}, "QueryVectors")


# --- the search ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_search_embeds_once_and_merges_by_distance():
    fake, patched = _aws(
        {
            "catalog-a": [
                _vector(0.30, title="A far", content="x" * 2000, thumbnail_s3_key="t/a.png", page_number=3.0),
                _vector(0.10, title="A near", source_ref=json.dumps({"slide": 4}), page_count=12),
            ],
            "catalog-b": [_vector(0.20, title="B mid", content="the page's own text")],
        }
    )
    embeddings = _Embeddings()
    with patched:
        run = await search.search_catalogs("revenue", ["a", "b"], embeddings=embeddings, pages=_fake_pages, top_k=2)

    assert len(embeddings.calls) == 1, "one embedding call, however many catalogs"
    assert [h.title for h in run.hits] == ["A near", "B mid"]
    assert [h.catalog_id for h in run.hits] == ["a", "b"]
    assert run.hits[0].source_ref == {"slide": 4} and run.hits[0].page_count == 12
    assert run.hits[1].content == "the page's own text"
    assert run.failed_catalog_ids == []
    assert all("filter" not in q for q in fake.queries)
    assert {q["indexName"] for q in fake.queries} == {"catalog-a", "catalog-b"}
    assert fake.queries[0]["queryVector"] == {"float32": [0.1, 0.2]}


@pytest.mark.asyncio
async def test_search_caps_text_signs_thumbnails_and_filters_slides():
    fake, patched = _aws(
        {"catalog-a": [_vector(0.3, content="x" * 2000, thumbnail_s3_key="t/a.png", page_number=3.0), _vector(0.4)]}
    )
    with patched:
        run = await search.search_catalogs(
            "q", ["a"], embeddings=_Embeddings(), pages=_fake_pages, slides_only=True, thumbnails=True
        )

    first, second = run.hits
    assert len(first.content) == search.CONTENT_CHARS and first.content.endswith("…")
    assert first.page_number == 3
    assert first.thumbnail_url.endswith(f"/t/a.png?for={search.THUMBNAIL_URL_SECONDS}")
    assert second.thumbnail_url is None and second.source_ref == {}
    assert fake.queries[0]["filter"] == {"mime_type": search.GOOGLE_SLIDES_MIME}


def _slide_in(section: str | None, index: int) -> str:
    ref = {"type": "google_slides", "presentation_id": "deck", "slide_index": index, "page_object_id": f"s{index}"}
    if section:
        ref["section"] = {"title": section.title() + ".", "start_page_object_id": section, "slide_indices": [0]}
    return json.dumps(ref)


@pytest.mark.asyncio
async def test_a_section_is_one_result_listing_its_matched_slides():
    # Three hits of one section count once, so the next sections still fit in top_k.
    fake, patched = _aws(
        {
            "catalog-a": [
                _vector(0.10, file="deck", title="Alpha 2", source_ref=_slide_in("alpha", 7)),
                _vector(0.11, file="deck", title="Alpha 1", source_ref=_slide_in("alpha", 5)),
                _vector(0.12, file="deck", title="Alpha 3", source_ref=_slide_in("alpha", 9)),
                _vector(0.20, file="deck", title="Beta 1", source_ref=_slide_in("beta", 12)),
                _vector(0.30, file="deck", title="Intro", source_ref=_slide_in(None, 1)),
            ]
        }
    )
    with patched:
        run = await search.search_catalogs("q", ["a"], embeddings=_Embeddings(), pages=_fake_pages, top_k=3)

    assert [h.title for h in run.hits] == ["Alpha 2", "Beta 1", "Intro"]
    assert run.hits[0].source_ref["section"]["matched_slide_indices"] == [5, 7, 9]
    assert run.hits[0].source_ref["section"]["matched_slide_ids"] == ["s5", "s7", "s9"]
    assert run.hits[1].source_ref["section"]["matched_slide_indices"] == [12]
    assert run.hits[1].source_ref["section"]["matched_slide_ids"] == ["s12"]
    assert not run.short_after_folding  # the window was not full: there is nothing further out
    assert "section" not in run.hits[2].source_ref
    assert fake.queries[0]["topK"] == 9  # three candidates per result asked for


@pytest.mark.asyncio
async def test_a_full_window_folded_short_is_flagged():
    """One wide section took the whole candidate window: fewer results than asked, and more
    sections may lie past it, so the search says so."""
    wide = [_vector(0.1 + i / 100, file="deck", title=f"A{i}", source_ref=_slide_in("alpha", i)) for i in range(9)]
    _, patched = _aws({"catalog-a": wide})
    with patched:
        run = await search.search_catalogs("q", ["a"], embeddings=_Embeddings(), pages=_fake_pages, top_k=3)
    assert len(run.hits) == 1 and run.short_after_folding
    assert run.hits[0].source_ref["section"]["matched_slide_indices"] == list(range(9))


@pytest.mark.asyncio
async def test_a_search_can_be_limited_to_given_files():
    fake, patched = _aws({"catalog-a": [_vector(0.2)], "catalog-b": [_vector(0.1)]})
    with patched:
        run = await search.search_catalogs(
            "q", ["a", "b"], embeddings=_Embeddings(), pages=_fake_pages, slides_only=True, file_ids={"a": ["f1"]}
        )

    assert [q["indexName"] for q in fake.queries] == ["catalog-a"]  # a catalog with none of the files is not asked
    assert fake.queries[0]["filter"] == {
        "$and": [{"mime_type": search.GOOGLE_SLIDES_MIME}, {"file_id": {"$in": ["f1"]}}]
    }
    assert len(run.hits) == 1
    with patched:
        nothing = await search.search_catalogs("q", ["a"], embeddings=_Embeddings(), pages=_fake_pages, file_ids={})
    assert nothing.hits == []


@pytest.mark.asyncio
async def test_a_missing_index_and_a_refused_one_are_reported_apart():
    refused = ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "QueryVectors")
    _, patched = _aws({"catalog-new": _missing_index(), "catalog-bad": refused, "catalog-ok": [_vector(0.2)]})
    with patched:
        run = await search.search_catalogs("q", ["new", "bad", "ok"], embeddings=_Embeddings(), pages=_fake_pages)

    assert len(run.hits) == 1
    assert run.failed_catalog_ids == ["bad"]
    assert run.missing_catalog_ids == ["new"]


@pytest.mark.asyncio
async def test_a_hit_whose_page_is_gone_is_dropped_and_logged(caplog):
    orphan = {"key": "src#page_gone", "distance": 0.1, "metadata": {"file_id": "file-gone"}}
    _, patched = _aws({"catalog-a": [orphan, _vector(0.2, title="kept")]})
    with patched, caplog.at_level("WARNING"):
        run = await search.search_catalogs("q", ["a"], embeddings=_Embeddings(), pages=_fake_pages)

    assert [h.title for h in run.hits] == ["kept"]
    assert "dropped 1 hits of catalog a" in caplog.text


@pytest.mark.asyncio
async def test_no_catalogs_means_no_embedding_call():
    embeddings = _Embeddings()
    run = await search.search_catalogs("q", [], embeddings=embeddings, pages=_fake_pages)
    assert run.hits == [] and embeddings.calls == []


# --- the tools -------------------------------------------------------------------------------


def _catalog(cid: str, *, owner: str = "u-1", indexed: int = 5) -> Catalog:
    return Catalog(
        id=cid,
        name=f"Catalog {cid}",
        owner_user_id=owner,
        source_type="google_drive",
        total_pages=indexed + 1,
        indexed_pages=indexed,
    )


class _Service:
    def __init__(self, catalogs: list[Catalog]):
        self.catalogs = catalogs
        self.is_admin: list[bool] = []

    async def get_accessible_catalogs(self, db, user, is_admin=False, **_):
        self.is_admin.append(is_admin)
        return self.catalogs, len(self.catalogs)


def _req(service: _Service, headers: dict | None = None):
    return SimpleNamespace(headers=headers or {}, app=SimpleNamespace(state=SimpleNamespace(catalog_service=service)))


def _ready(status: str = "ready", alias: str | None = "embed-1", reason: str | None = None):
    async def readiness(request, db):
        return status, alias, reason

    async def provider(alias):
        return None

    return (
        patch.object(endpoint, "get_embedding_readiness", readiness),
        patch.object(endpoint, "gateway_model_provider", provider),
    )


@pytest.mark.asyncio
async def test_list_is_the_callers_own_view():
    service = _Service([_catalog("a"), _catalog("b", owner="someone-else", indexed=0)])
    out = await endpoint.list_catalogs_mcp(_req(service), db=None, user=_USER)

    assert [(c.id, c.owned, c.indexed_pages) for c in out.catalogs] == [("a", True, 5), ("b", False, 0)]
    assert out.catalogs[0].source_type == "google_drive" and out.catalogs[0].status == "active"
    assert service.is_admin == [False]


@pytest.mark.asyncio
async def test_search_without_catalogs_says_so():
    out = await endpoint.catalog_search_mcp(
        _req(_Service([])), endpoint.CatalogSearchRequest(query="q"), db=None, user=_USER
    )
    assert out.results == [] and "no catalogs" in out.note


@pytest.mark.asyncio
async def test_search_covers_only_the_callers_indexed_catalogs_and_bills_the_caller():
    service = _Service([_catalog("a"), _catalog("b"), _catalog("empty", indexed=0)])
    fake, patched = _aws({"catalog-a": [_vector(0.12345678, title="hit", catalog_id="a")], "catalog-b": []})
    embeddings = _Embeddings()
    header = json.dumps({"conversation_id": "conv-1", "user_sub": "spoofed"})
    readiness, provider = _ready()
    with patched, readiness, provider, patch.object(endpoint, "GatewayEmbeddings", lambda **kw: embeddings):
        out = await endpoint.catalog_search_mcp(
            _req(service, {"x-nannos-context": header}),
            endpoint.CatalogSearchRequest(query="revenue", catalog_ids=["a", "b", "not-mine"]),
            db=None,
            user=_USER,
        )

    assert {q["indexName"] for q in fake.queries} == {"catalog-a", "catalog-b"}
    assert out.searched_catalogs == 2
    assert [(r.title, r.catalog_name, r.distance) for r in out.results] == [("hit", "Catalog a", 0.1235)]
    assert "1 of the given catalog ids" in out.note and "indexed pages" not in out.note
    _, attribution = embeddings.calls[0]
    assert attribution["user_sub"] == "real-user" and attribution["conversation_id"] == "conv-1"
    assert current_attribution().get("conversation_id") is None, "the scope ends with the call"


@pytest.mark.asyncio
async def test_search_with_nothing_indexed_never_embeds():
    readiness, provider = _ready(status="disabled", alias=None, reason="No default embedding model is set.")
    with readiness, provider:
        out = await endpoint.catalog_search_mcp(
            _req(_Service([_catalog("a", indexed=0)])), endpoint.CatalogSearchRequest(query="q"), db=None, user=_USER
        )
    assert out.results == [] and "indexed pages" in out.note


@pytest.mark.asyncio
async def test_search_refuses_without_a_usable_embedding_model():
    readiness, provider = _ready(status="degraded", alias="gone", reason="The default embedding model is retired.")
    with readiness, provider, pytest.raises(HTTPException) as refused:
        await endpoint.catalog_search_mcp(
            _req(_Service([_catalog("a")])), endpoint.CatalogSearchRequest(query="q"), db=None, user=_USER
        )
    assert refused.value.status_code == 422 and "retired" in refused.value.detail


@pytest.mark.asyncio
async def test_an_outage_is_an_error_and_a_partial_one_a_note():
    refused = ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "QueryVectors")
    readiness, provider = _ready()
    request = endpoint.CatalogSearchRequest(query="q")

    _, patched = _aws({"catalog-a": refused, "catalog-b": refused})
    with patched, readiness, provider, patch.object(endpoint, "GatewayEmbeddings", lambda **kw: _Embeddings()):
        with pytest.raises(HTTPException) as failed:
            await endpoint.catalog_search_mcp(
                _req(_Service([_catalog("a"), _catalog("b")])), request, db=None, user=_USER
            )
    assert failed.value.status_code == 502

    _, patched = _aws({"catalog-a": refused, "catalog-b": [_vector(0.2)]})
    with patched, readiness, provider, patch.object(endpoint, "GatewayEmbeddings", lambda **kw: _Embeddings()):
        out = await endpoint.catalog_search_mcp(
            _req(_Service([_catalog("a"), _catalog("b")])), request, db=None, user=_USER
        )
    assert len(out.results) == 1 and "1 of 2 catalogs could not be searched" in out.note


@pytest.mark.asyncio
async def test_indexed_catalogs_without_an_index_are_a_fault_not_an_empty_result():
    """A wrong vector bucket answers "index not found" for every catalog: the catalogs searched
    have indexed pages, so that is an outage (502), and one such catalog among others a note."""
    readiness, provider = _ready()
    request = endpoint.CatalogSearchRequest(query="q")

    _, patched = _aws({"catalog-a": _missing_index(), "catalog-b": _missing_index()})
    with patched, readiness, provider, patch.object(endpoint, "GatewayEmbeddings", lambda **kw: _Embeddings()):
        with pytest.raises(HTTPException) as failed:
            await endpoint.catalog_search_mcp(
                _req(_Service([_catalog("a"), _catalog("b")])), request, db=None, user=_USER
            )
    assert failed.value.status_code == 502

    _, patched = _aws({"catalog-a": _missing_index(), "catalog-b": [_vector(0.2)]})
    with patched, readiness, provider, patch.object(endpoint, "GatewayEmbeddings", lambda **kw: _Embeddings()):
        out = await endpoint.catalog_search_mcp(
            _req(_Service([_catalog("a"), _catalog("b")])), request, db=None, user=_USER
        )
    assert len(out.results) == 1 and "1 of 2 catalogs could not be searched" in out.note


@pytest.mark.asyncio
async def test_an_empty_id_list_searches_everything_and_only_foreign_ids_select_nothing():
    service = _Service([_catalog("a")])
    fake, patched = _aws({"catalog-a": [_vector(0.2)]})
    readiness, provider = _ready()
    with patched, readiness, provider, patch.object(endpoint, "GatewayEmbeddings", lambda **kw: _Embeddings()):
        everything = await endpoint.catalog_search_mcp(
            _req(service), endpoint.CatalogSearchRequest(query="q", catalog_ids=[]), db=None, user=_USER
        )
        nothing = await endpoint.catalog_search_mcp(
            _req(service), endpoint.CatalogSearchRequest(query="q", catalog_ids=["not-mine"]), db=None, user=_USER
        )
    assert len(everything.results) == 1 and everything.note is None
    # Nothing was selected: said as such, not as an indexing problem, and nothing is queried.
    assert nothing.results == [] and "not catalogs of yours" in nothing.note and "indexed" not in nothing.note
    assert len(fake.queries) == 1


@pytest.mark.asyncio
async def test_the_embedding_provider_is_read_once_and_an_unreadable_answer_is_not_kept(monkeypatch):
    asked: list[str] = []
    answers = iter([None, "vertex_ai", "never asked again"])

    async def provider(alias):
        asked.append(alias)
        return next(answers)

    monkeypatch.setattr(endpoint, "gateway_model_provider", provider)
    monkeypatch.setattr(endpoint, "_providers", {})
    assert [await endpoint._provider_of("embed-1") for _ in range(4)] == [None, "vertex_ai", "vertex_ai", "vertex_ai"]
    assert asked == ["embed-1", "embed-1"]


@pytest.mark.asyncio
async def test_a_result_carries_every_field_of_a_hit_but_the_storage_key():
    fake, patched = _aws({"catalog-a": [_vector(0.2, thumbnail_s3_key="t/a.png", title="T", mime_type="m")]})
    readiness, provider = _ready()
    with patched, readiness, provider, patch.object(endpoint, "GatewayEmbeddings", lambda **kw: _Embeddings()):
        out = await endpoint.catalog_search_mcp(
            _req(_Service([_catalog("a")])),
            endpoint.CatalogSearchRequest(query="q", include_thumbnails=True),
            db=None,
            user=_USER,
        )
    [result] = out.results
    assert result.thumbnail_url.endswith("/t/a.png?for=3600") and result.title == "T" and result.mime_type == "m"
    assert "thumbnail_key" not in result.model_dump()
    # The file's summary is in `documents`, once per file, not repeated in each of its results.
    hit_fields = {f.name for f in dataclasses.fields(search.CatalogHit)} - {"thumbnail_key", "document_summary"}
    assert hit_fields <= set(endpoint.CatalogSearchResult.model_fields), "a new hit field must reach the result"


@pytest.mark.asyncio
async def test_a_files_summary_is_listed_once_however_many_of_its_pages_match():
    fake, patched = _aws(
        {
            "catalog-a": [
                _vector(0.2, page_number=1, document_summary="A deck."),
                _vector(0.3, page_number=2, document_summary="A deck."),
            ]
        }
    )
    readiness, provider = _ready()
    with patched, readiness, provider, patch.object(endpoint, "GatewayEmbeddings", lambda **kw: _Embeddings()):
        out = await endpoint.catalog_search_mcp(
            _req(_Service([_catalog("a")])), endpoint.CatalogSearchRequest(query="q"), db=None, user=_USER
        )
    assert len(out.results) == 2
    assert [(d.file_name, d.summary) for d in out.documents] == [(out.results[0].file_name, "A deck.")]
    assert "document_summary" not in out.results[0].model_dump()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("asked", "azp", "linked", "noted"),
    [
        (False, None, False, False),  # not asked for: nothing is signed
        (True, None, True, False),  # a browser session
        (True, "orchestrator", True, False),  # one of Nannos's own agents
        (True, "tool-gateway", False, True),  # an outside app, through the front door
        (False, "tool-gateway", False, False),
    ],
)
async def test_thumbnail_links_are_on_request_and_never_for_an_outside_app(asked, azp, linked, noted, monkeypatch):
    signed: list[str] = []

    class Aws(_FakeAws):
        def generate_presigned_url(self, operation, Params, ExpiresIn):
            signed.append(Params["Key"])
            return super().generate_presigned_url(operation, Params, ExpiresIn)

    fake = Aws({"catalog-a": [_vector(0.2, thumbnail_s3_key="t/a.png")]})

    async def claims(request):
        return {"sub": "real-user", "azp": azp} if azp else None

    monkeypatch.setattr(endpoint, "get_token_claims_from_request", claims)
    readiness, provider = _ready()
    with (
        _Patches(fake),
        readiness,
        provider,
        patch.object(endpoint, "GatewayEmbeddings", lambda **kw: _Embeddings()),
    ):
        out = await endpoint.catalog_search_mcp(
            _req(_Service([_catalog("a")])),
            endpoint.CatalogSearchRequest(query="q", include_thumbnails=asked),
            db=None,
            user=_USER,
        )
    [result] = out.results
    assert (result.thumbnail_url is not None) is linked
    assert bool(signed) is linked
    assert ("not available to outside apps" in (out.note or "")) is noted
    # An absent link is left out of the answer, not sent as null.
    assert ("thumbnail_url" in result.model_dump(exclude_none=True)) is linked


_SLIDES_REF = {
    "type": "google_slides",
    "file_id": "deck-1",
    "presentation_id": "deck-1",
    "page_object_id": "alpha-1",
    "slide_index": 5,
    "section": {"title": "Alpha.", "start_page_object_id": "alpha-div", "slide_indices": [4, 5, 7]},
}


async def _search_with_refs(*refs: str):
    vectors = [_vector(0.1 + i / 10, title=f"T{i}", source_ref=ref) for i, ref in enumerate(refs)]
    fake, patched = _aws({"catalog-a": vectors})
    readiness, provider = _ready()
    with patched, readiness, provider, patch.object(endpoint, "GatewayEmbeddings", lambda **kw: _Embeddings()):
        return await endpoint.catalog_search_mcp(
            _req(_Service([_catalog("a")])), endpoint.CatalogSearchRequest(query="q"), db=None, user=_USER
        )


@pytest.mark.asyncio
async def test_a_slides_result_carries_its_slide_position_and_section_typed():
    out = await _search_with_refs(json.dumps(_SLIDES_REF))
    ref = out.results[0].source_ref
    assert ref.slide_index == 5 and ref.presentation_id == "deck-1"
    assert ref.section.title == "Alpha." and ref.section.slide_indices == [4, 5, 7]


@pytest.mark.asyncio
async def test_a_source_ref_that_does_not_fit_is_left_out_not_a_failed_search():
    # Nothing stored, no type (an older shape), a field of the wrong type: each result still comes back.
    bad_section = dict(_SLIDES_REF, section={"title": "x", "start_page_object_id": "y", "slide_indices": "all"})
    unknown_type = {"type": "sharepoint", "file_id": "f"}  # a source type the tool does not list yet
    out = await _search_with_refs("{}", json.dumps({"slide": 4}), json.dumps(bad_section), json.dumps(unknown_type))
    assert [r.source_ref for r in out.results] == [None, None, None, None]


def test_every_source_type_the_adapters_write_is_listed():
    # A new adapter type missing from CatalogSourceRefType would silently lose its source_ref in every result.
    import re
    from pathlib import Path

    adapters = Path(endpoint.__file__).parents[1] / "catalog" / "adapters"
    written = {m for f in adapters.glob("*.py") for m in re.findall(r'"type": "([a-z_]+)"', f.read_text())}
    assert written and written <= {t.value for t in endpoint.CatalogSourceRefType}


def test_the_tool_schema_names_the_source_ref_fields():
    # What an agent reads: not a bare object, but the fields a copy needs.
    schema = json.dumps(endpoint.CatalogSearchResponse.model_json_schema())
    for name in ("slide_index", "presentation_id", "page_object_id", "slide_indices", "start_page_object_id"):
        assert f'"{name}"' in schema


class _FileRows:
    """A db whose only query is the presentation_ids lookup: rows of catalog_files."""

    def __init__(self, rows):
        self.rows = rows

    async def execute(self, *_args, **_kwargs):
        rows = self.rows
        return SimpleNamespace(mappings=lambda: SimpleNamespace(all=lambda: rows))


@pytest.mark.asyncio
async def test_an_outage_of_the_only_catalog_queried_is_an_error_not_an_empty_result():
    """With presentation_ids only the catalogs holding those files are queried: when that one
    fails, the caller gets the outage, not "no results; they come from the others"."""
    refused = ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "QueryVectors")
    readiness, provider = _ready()
    db = _FileRows([{"catalog_id": "b", "file_id": "f-b", "source_file_id": "deck-b"}])
    request = endpoint.CatalogSearchRequest(query="q", presentation_ids=["deck-b"])
    fake, patched = _aws({"catalog-a": [_vector(0.2)], "catalog-b": refused})
    with patched, readiness, provider, patch.object(endpoint, "GatewayEmbeddings", lambda **kw: _Embeddings()):
        with pytest.raises(HTTPException) as failed:
            await endpoint.catalog_search_mcp(
                _req(_Service([_catalog("a"), _catalog("b")])), request, db=db, user=_USER
            )
    assert failed.value.status_code == 502
    assert [q["indexName"] for q in fake.queries] == ["catalog-b"]


@pytest.mark.asyncio
async def test_blank_presentation_ids_are_no_limit():
    readiness, provider = _ready()
    request = endpoint.CatalogSearchRequest(query="q", presentation_ids=["  ", ""])
    _, patched = _aws({"catalog-a": [_vector(0.2)], "catalog-b": [_vector(0.3)]})
    with patched, readiness, provider, patch.object(endpoint, "GatewayEmbeddings", lambda **kw: _Embeddings()):
        out = await endpoint.catalog_search_mcp(
            _req(_Service([_catalog("a"), _catalog("b")])), request, db=None, user=_USER
        )
    assert len(out.results) == 2 and out.searched_catalogs == 2 and out.note is None
