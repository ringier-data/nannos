"""Slide text read from a .pptx's XML, in the shape soffice-worker's /extract-text returned."""

from __future__ import annotations

import zipfile
from pathlib import Path

import httpx
import pytest

from console_backend.catalog.adapters import pptx_text, soffice_client
from console_backend.catalog.adapters.base import ExtractionResourceError

NS = (
    'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
    'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"'
)
REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
SLIDE_T = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide"
NOTES_T = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/notesSlide"


def _sp(text: str, ph: str | None = None) -> str:
    nv = f'<p:nvPr><p:ph type="{ph}"/></p:nvPr>' if ph else "<p:nvPr/>"
    paras = "".join(f"<a:p><a:r><a:t>{line}</a:t></a:r></a:p>" for line in text.split("\n"))
    return f"<p:sp><p:nvSpPr><p:cNvPr id='1' name='s'/><p:cNvSpPr/>{nv}</p:nvSpPr><p:txBody>{paras}</p:txBody></p:sp>"


def _slide(shapes: str, hidden: bool = False) -> str:
    show = ' show="0"' if hidden else ""
    return f"<p:sld {NS}{show}><p:cSld><p:spTree>{shapes}</p:spTree></p:cSld></p:sld>"


def _table(*cells: str) -> str:
    tcs = "".join(f"<a:tc><a:txBody><a:p><a:r><a:t>{c}</a:t></a:r></a:p></a:txBody></a:tc>" for c in cells)
    return (
        "<p:graphicFrame><a:graphic><a:graphicData><a:tbl><a:tr>"
        f"{tcs}</a:tr></a:tbl></a:graphicData></a:graphic></p:graphicFrame>"
    )


def _rels(*rels: tuple[str, str, str]) -> str:
    items = "".join(f'<Relationship Id="{i}" Type="{t}" Target="{target}"/>' for i, t, target in rels)
    return f'<Relationships xmlns="{REL_NS}">{items}</Relationships>'


def _deck(path: Path, slides: list[str], notes: dict[int, str] | None = None, image_bytes: int = 0) -> str:
    """A minimal .pptx: presentation.xml listing *slides* in order (part names deliberately out of
    order, as real decks are after reordering), optional notes, optional big image part."""
    notes = notes or {}
    count = len(slides)
    order = list(range(count, 0, -1))  # slide 1 in the deck is part slide{count}.xml
    with zipfile.ZipFile(path, "w") as zf:
        ids = "".join(f'<p:sldId id="{256 + i}" r:id="rId{i}"/>' for i in range(1, count + 1))
        zf.writestr("ppt/presentation.xml", f"<p:presentation {NS}><p:sldIdLst>{ids}</p:sldIdLst></p:presentation>")
        zf.writestr(
            "ppt/_rels/presentation.xml.rels",
            _rels(*[(f"rId{i}", SLIDE_T, f"slides/slide{order[i - 1]}.xml") for i in range(1, count + 1)]),
        )
        for i, xml in enumerate(slides, start=1):
            part = order[i - 1]
            zf.writestr(f"ppt/slides/slide{part}.xml", xml)
            if i in notes:
                zf.writestr(
                    f"ppt/slides/_rels/slide{part}.xml.rels",
                    _rels(("rId9", NOTES_T, f"../notesSlides/notesSlide{part}.xml")),
                )
                zf.writestr(
                    f"ppt/notesSlides/notesSlide{part}.xml",
                    f"<p:notes {NS}><p:cSld><p:spTree>"
                    f"{_sp('Slide image', 'sldImg')}{_sp(notes[i], 'body')}{_sp('3', 'sldNum')}"
                    "</p:spTree></p:cSld></p:notes>",
                )
        if image_bytes:
            zf.writestr("ppt/media/image1.png", b"\0" * image_bytes)
    return str(path)


def test_titles_body_tables_and_notes_in_deck_order(tmp_path):
    deck = _deck(
        tmp_path / "d.pptx",
        [
            _slide(_sp("Quarterly review", "ctrTitle") + _sp("Sales up\nCosts down", "subTitle")),
            _slide(_sp("Numbers", "title") + _table("Q1", "42") + _sp("Footer text", "ftr") + _sp("7", "sldNum")),
            _slide(_sp("Plain text box")),
        ],
        notes={1: "Say hello first\nThen the numbers"},
    )
    pages = pptx_text.extract_slides(deck, "file-1")
    assert [(p.page_number, p.title) for p in pages] == [(1, "Quarterly review"), (2, "Numbers"), (3, "Slide 3")]
    assert pages[0].text_content == "Sales up\nCosts down"
    assert pages[0].speaker_notes == "Say hello first\nThen the numbers"
    assert pages[1].text_content == "Q1\n42"  # the table; footer and slide number skipped
    assert pages[2].text_content == "Plain text box" and pages[2].speaker_notes == ""
    assert pages[1].source_ref == {"type": "pptx", "file_id": "file-1", "slide_index": 1}


def test_hidden_slides_are_skipped_and_numbering_follows_the_visible_ones(tmp_path):
    deck = _deck(
        tmp_path / "d.pptx",
        [_slide(_sp("One", "title")), _slide(_sp("Hidden", "title"), hidden=True), _slide(_sp("Three", "title"))],
    )
    pages = pptx_text.extract_slides(deck, "f")
    assert [(p.page_number, p.title, p.source_ref["slide_index"]) for p in pages] == [(1, "One", 0), (2, "Three", 1)]


def test_images_are_never_read(tmp_path, monkeypatch):
    deck = _deck(tmp_path / "d.pptx", [_slide(_sp("Pictures", "title"))], image_bytes=5_000_000)
    opened: list[str] = []
    real_open = zipfile.ZipFile.open

    def tracking_open(self, name, *args, **kwargs):
        opened.append(name if isinstance(name, str) else name.filename)
        return real_open(self, name, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "open", tracking_open)
    assert pptx_text.extract_slides(deck, "f")[0].title == "Pictures"
    assert not [n for n in opened if n.startswith("ppt/media/")]


def test_an_oversized_xml_part_is_refused(tmp_path, monkeypatch):
    deck = _deck(tmp_path / "d.pptx", [_slide(_sp("x", "title"))])
    monkeypatch.setattr(pptx_text, "MAX_PART_BYTES", 10)
    with pytest.raises(ExtractionResourceError, match="over the limit"):
        pptx_text.extract_slides(deck, "f")


@pytest.mark.parametrize("content", [b"not a zip", None])
def test_not_a_pptx_is_a_resource_error(tmp_path, content):
    path = tmp_path / "x.pptx"
    if content is None:
        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr("word/document.xml", "<w/>")
    else:
        path.write_bytes(content)
    with pytest.raises(ExtractionResourceError):
        pptx_text.extract_slides(str(path), "f")


@pytest.mark.asyncio
async def test_a_conversion_the_worker_died_on_is_not_retried(tmp_path, monkeypatch):
    src = tmp_path / "in.pptx"
    src.write_bytes(b"x")
    calls = 0

    class DyingClient:
        is_closed = False

        async def post(self, *args, **kwargs):
            nonlocal calls
            calls += 1
            raise httpx.RemoteProtocolError("Server disconnected without sending a response.")

    monkeypatch.setattr(soffice_client, "_SOFFICE_WORKER_URL", "http://soffice-worker:8080")
    monkeypatch.setattr(soffice_client, "_get_client", lambda: DyingClient())
    monkeypatch.setattr(soffice_client, "_reset_client", lambda: None)
    with pytest.raises(ExtractionResourceError, match="dropped the connection"):
        await soffice_client.convert_pdf(str(src), str(tmp_path / "out.pdf"))
    assert calls == 1


def test_package_absolute_targets_are_resolved(tmp_path):
    path = tmp_path / "abs.pptx"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(
            "ppt/presentation.xml",
            f'<p:presentation {NS}><p:sldIdLst><p:sldId id="256" r:id="rId1"/></p:sldIdLst></p:presentation>',
        )
        zf.writestr("ppt/_rels/presentation.xml.rels", _rels(("rId1", SLIDE_T, "/ppt/slides/slide1.xml")))
        zf.writestr("ppt/slides/slide1.xml", _slide(_sp("Absolute", "title")))
        zf.writestr("ppt/slides/_rels/slide1.xml.rels", _rels(("rId2", NOTES_T, "/ppt/notesSlides/notesSlide1.xml")))
        zf.writestr(
            "ppt/notesSlides/notesSlide1.xml",
            f"<p:notes {NS}><p:cSld><p:spTree>{_sp('Absolute notes', 'body')}</p:spTree></p:cSld></p:notes>",
        )
    [page] = pptx_text.extract_slides(str(path), "f")
    assert page.title == "Absolute" and page.speaker_notes == "Absolute notes"


def test_markup_compatibility_fallback_is_not_read_twice(tmp_path):
    mc = 'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"'
    shapes = (
        f"<mc:AlternateContent {mc}><mc:Choice Requires='x'>{_sp('Formula', 'title')}</mc:Choice>"
        f"<mc:Fallback>{_sp('Formula', 'title')}</mc:Fallback></mc:AlternateContent>"
    )
    deck = _deck(tmp_path / "d.pptx", [_slide(shapes)])
    [page] = pptx_text.extract_slides(deck, "f")
    assert page.title == "Formula" and page.text_content == ""


def test_a_free_text_box_on_the_notes_page_is_part_of_the_notes(tmp_path):
    path = tmp_path / "n.pptx"
    _deck(path, [_slide(_sp("T", "title"))], notes={1: "Body notes"})
    with zipfile.ZipFile(path) as zf:
        parts = {n: zf.read(n) for n in zf.namelist()}
    notes_part = next(n for n in parts if n.startswith("ppt/notesSlides/"))
    parts[notes_part] = parts[notes_part].replace(
        b"</p:spTree>", _sp("Box on the notes page").encode() + b"</p:spTree>"
    )
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in parts.items():
            zf.writestr(name, data)
    [page] = pptx_text.extract_slides(str(path), "f")
    assert page.speaker_notes == "Body notes\nBox on the notes page"


def test_a_damaged_part_is_a_resource_error(tmp_path):
    path = Path(_deck(tmp_path / "d.pptx", [_slide(_sp("x", "title"))]))
    data = bytearray(path.read_bytes())
    marker = data.find(b"ppt/presentation.xml")  # first local header's name; corrupt the data after it
    data[marker + 40 : marker + 60] = b"\xff" * 20
    path.write_bytes(bytes(data))
    with pytest.raises(ExtractionResourceError):
        pptx_text.extract_slides(str(path), "f")
