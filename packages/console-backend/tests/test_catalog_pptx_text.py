"""Slide text read with python-pptx, in the shape soffice-worker's /extract-text returned."""

from __future__ import annotations

import copy
import io
import zipfile

import httpx
import pytest
from pptx import Presentation
from pptx.oxml.ns import qn
from pptx.util import Inches

from console_backend.catalog.adapters import pptx_text, soffice_client
from console_backend.catalog.adapters.base import ExtractionResourceError

TITLE_SLIDE, TITLE_AND_CONTENT, TITLE_ONLY, BLANK = 0, 1, 5, 6


def _png(width: int = 1200, height: int = 900) -> io.BytesIO:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (width, height), (200, 30, 30)).save(buf, "PNG")
    buf.seek(0)
    return buf


def _save(prs, tmp_path, name: str = "d.pptx") -> str:
    path = tmp_path / name
    prs.save(path)
    return str(path)


def test_titles_body_groups_tables_and_notes(tmp_path):
    prs = Presentation()
    s1 = prs.slides.add_slide(prs.slide_layouts[TITLE_SLIDE])
    s1.shapes.title.text = "Quarterly review"
    s1.placeholders[1].text = "Sales up"
    s1.notes_slide.notes_text_frame.text = "Say hello first"

    s2 = prs.slides.add_slide(prs.slide_layouts[TITLE_AND_CONTENT])
    s2.shapes.title.text = "Numbers"
    body = s2.placeholders[1].text_frame
    body.text = "First point"
    body.add_paragraph().text = "Second point"
    group = s2.shapes.add_group_shape()
    group.shapes.add_textbox(Inches(1), Inches(5), Inches(3), Inches(1)).text_frame.text = "Grouped note"
    table = s2.shapes.add_table(1, 2, Inches(1), Inches(6), Inches(4), Inches(1)).table
    table.cell(0, 0).text = "Q1"
    table.cell(0, 1).text = "42"

    s3 = prs.slides.add_slide(prs.slide_layouts[BLANK])
    s3.shapes.add_textbox(Inches(1), Inches(1), Inches(4), Inches(1)).text_frame.text = "Plain text box"

    pages = pptx_text.extract_slides(_save(prs, tmp_path), "file-1")
    assert [(p.page_number, p.title) for p in pages] == [(1, "Quarterly review"), (2, "Numbers"), (3, "Slide 3")]
    assert pages[0].text_content == "Sales up" and pages[0].speaker_notes == "Say hello first"
    assert pages[1].text_content == "First point\nSecond point\n\nGrouped note\n\nQ1\n42"
    assert pages[2].text_content == "Plain text box" and pages[2].speaker_notes == ""
    assert pages[1].source_ref == {
        "type": "pptx",
        "file_id": "file-1",
        "slide_index": 1,
        "slide_id": pages[1].source_ref["slide_id"],
    }
    # The slide's id in the file: distinct per slide, kept when slides move.
    assert pages[0].source_ref["slide_id"] != pages[1].source_ref["slide_id"]


def test_hidden_slides_are_skipped_and_numbering_follows_the_visible_ones(tmp_path):
    prs = Presentation()
    for title in ("One", "Hidden", "Three"):
        prs.slides.add_slide(prs.slide_layouts[TITLE_ONLY]).shapes.title.text = title
    prs.slides[1].element.set("show", "0")
    pages = pptx_text.extract_slides(_save(prs, tmp_path), "f")
    assert [(p.page_number, p.title, p.source_ref["slide_index"]) for p in pages] == [(1, "One", 0), (2, "Three", 1)]


def test_a_free_text_box_on_the_notes_page_is_part_of_the_notes(tmp_path):
    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[TITLE_ONLY])
    slide.shapes.title.text = "T"
    slide.notes_slide.notes_text_frame.text = "Body notes"
    # python-pptx cannot add a text box to a notes page: copy one from a slide, as an editor would.
    box = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(3), Inches(1))
    box.text_frame.text = "Box"
    slide.notes_slide.shapes._spTree.append(copy.deepcopy(box.element))
    box.element.getparent().remove(box.element)
    [page] = pptx_text.extract_slides(_save(prs, tmp_path), "f")
    assert page.speaker_notes == "Body notes\nBox"


def test_a_picture_heavy_slide_keeps_its_caption(tmp_path):
    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[BLANK])
    slide.shapes.add_picture(_png(), Inches(0), Inches(0))
    slide.shapes.add_textbox(Inches(1), Inches(1), Inches(4), Inches(1)).text_frame.text = "Caption"
    [page] = pptx_text.extract_slides(_save(prs, tmp_path), "f")
    assert page.title == "Slide 1" and page.text_content == "Caption"


def test_an_oversized_xml_part_is_refused_before_parsing(tmp_path, monkeypatch):
    prs = Presentation()
    prs.slides.add_slide(prs.slide_layouts[TITLE_ONLY]).shapes.title.text = "x"
    monkeypatch.setattr(pptx_text, "MAX_XML_PART_BYTES", 100)
    with pytest.raises(ExtractionResourceError, match="over the limit"):
        pptx_text.extract_slides(_save(prs, tmp_path), "f")


@pytest.mark.parametrize("kind", ["not a zip", "zip without a presentation", "damaged part"])
def test_an_unreadable_file_is_a_resource_error(tmp_path, kind):
    path = tmp_path / "x.pptx"
    if kind == "not a zip":
        path.write_bytes(b"not a zip")
    elif kind == "zip without a presentation":
        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr("word/document.xml", "<w/>")
    else:
        prs = Presentation()
        prs.slides.add_slide(prs.slide_layouts[TITLE_ONLY]).shapes.title.text = "x"
        prs.save(path)
        data = bytearray(path.read_bytes())
        at = data.find(b"ppt/slides/slide1.xml")
        data[at + 40 : at + 80] = b"\xff" * 40
        path.write_bytes(bytes(data))
    with pytest.raises(ExtractionResourceError):
        pptx_text.extract_slides(str(path), "f")


def _rewrite(path: str, edit) -> None:
    """Rewrite the package with ``edit(parts) -> parts`` applied (name -> bytes)."""
    with zipfile.ZipFile(path) as zf:
        parts = {n: zf.read(n) for n in zf.namelist()}
    parts = edit(parts)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in parts.items():
            zf.writestr(name, data)


def _one_slide(tmp_path, title: str = "Deck") -> str:
    prs = Presentation()
    prs.slides.add_slide(prs.slide_layouts[TITLE_ONLY]).shapes.title.text = title
    return _save(prs, tmp_path)


def test_a_large_non_xml_member_counts_towards_the_total(tmp_path, monkeypatch):
    path = _one_slide(tmp_path)
    _rewrite(path, lambda parts: {**parts, "ppt/media/junk.bin": b"\0" * 2_000_000})
    monkeypatch.setattr(pptx_text, "MAX_TOTAL_BYTES", 1_000_000)
    with pytest.raises(ExtractionResourceError, match="parts total"):
        pptx_text.extract_slides(path, "f")


@pytest.mark.parametrize("override_name", [b"/ppt/slides/slide1.bin", b"/PPT/SLIDES/SLIDE1.BIN"])
def test_an_xml_part_is_capped_by_its_content_type_not_its_name(tmp_path, monkeypatch, override_name):
    # OPC part names are case-insensitive, and python-pptx matches the override that way too.
    path = _one_slide(tmp_path)

    def rename(parts):
        slide = parts.pop("ppt/slides/slide1.xml")
        parts["ppt/slides/slide1.bin"] = slide + b"<!--" + b"x" * 30000 + b"-->"
        parts["ppt/slides/_rels/slide1.bin.rels"] = parts.pop("ppt/slides/_rels/slide1.xml.rels")
        rels = parts["ppt/_rels/presentation.xml.rels"]
        parts["ppt/_rels/presentation.xml.rels"] = rels.replace(b"slides/slide1.xml", b"slides/slide1.bin")
        ct = parts["[Content_Types].xml"]
        parts["[Content_Types].xml"] = ct.replace(b"/ppt/slides/slide1.xml", override_name)
        return parts

    _rewrite(path, rename)
    assert pptx_text.extract_slides(path, "f")[0].title == "Deck"  # still a readable slide
    monkeypatch.setattr(pptx_text, "MAX_XML_PART_BYTES", 20000)
    with pytest.raises(ExtractionResourceError, match="slide1.bin"):
        pptx_text.extract_slides(path, "f")


def test_the_xml_parts_together_are_capped(tmp_path, monkeypatch):
    prs = Presentation()
    for i in range(4):
        prs.slides.add_slide(prs.slide_layouts[TITLE_ONLY]).shapes.title.text = f"S{i}"
    path = _save(prs, tmp_path)
    monkeypatch.setattr(pptx_text, "MAX_XML_TOTAL_BYTES", 2000)
    with pytest.raises(ExtractionResourceError, match="XML parts total"):
        pptx_text.extract_slides(path, "f")


def test_a_shape_without_geometry_does_not_lose_the_deck(tmp_path):
    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[TITLE_ONLY])
    slide.shapes.title.text = "Kept"
    box = slide.shapes.add_textbox(Inches(1), Inches(2), Inches(3), Inches(1))
    box.text_frame.text = "No geometry"
    sp = box.element
    for geom in sp.xpath("./p:spPr/a:prstGeom"):
        geom.getparent().remove(geom)
    sp.xpath("./p:nvSpPr/p:cNvSpPr")[0].attrib.pop("txBox", None)
    [page] = pptx_text.extract_slides(_save(prs, tmp_path), "f")
    assert page.title == "Kept" and page.text_content == "No geometry"


def test_alternate_content_reads_the_choice_and_never_the_fallback(tmp_path):
    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[TITLE_ONLY])
    slide.shapes.title.text = "Formula"
    box = slide.shapes.add_textbox(Inches(1), Inches(2), Inches(3), Inches(1))
    box.text_frame.text = "E equals m c squared"
    choice_sp = box.element
    fallback_sp = copy.deepcopy(choice_sp)
    fallback_sp.xpath(".//a:t")[0].text = "FALLBACK COPY"
    mc = "http://schemas.openxmlformats.org/markup-compatibility/2006"
    tree = choice_sp.getparent()
    alt = tree.makeelement(f"{{{mc}}}AlternateContent", nsmap={"mc": mc})
    choice = alt.makeelement(f"{{{mc}}}Choice", {"Requires": "a14"})
    fallback = alt.makeelement(f"{{{mc}}}Fallback", {})
    tree.replace(choice_sp, alt)
    choice.append(choice_sp)
    fallback.append(fallback_sp)
    alt.extend([choice, fallback])
    [page] = pptx_text.extract_slides(_save(prs, tmp_path), "f")
    assert page.text_content == "E equals m c squared"


def test_notes_written_without_a_placeholder_type_are_kept(tmp_path):
    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[TITLE_ONLY])
    slide.shapes.title.text = "T"
    notes = slide.notes_slide
    notes.notes_text_frame.text = "Typeless notes"
    for ph in notes.shapes._spTree.xpath(".//p:ph[@type='body']"):
        del ph.attrib["type"]
    [page] = pptx_text.extract_slides(_save(prs, tmp_path), "f")
    assert page.speaker_notes == "Typeless notes"


def test_a_python_pptx_failure_is_logged_with_its_traceback(tmp_path, monkeypatch, caplog):
    path = _one_slide(tmp_path)

    def broken(_path):
        raise RuntimeError("library changed")

    monkeypatch.setattr(pptx_text, "Presentation", broken)
    with caplog.at_level("ERROR", logger=pptx_text.__name__), pytest.raises(ExtractionResourceError):
        pptx_text.extract_slides(path, "file-9")
    assert "file_id=file-9" in caplog.text and caplog.records[-1].exc_info is not None


def test_ink_annotations_do_not_lose_the_deck(tmp_path):
    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[TITLE_ONLY])
    slide.shapes.title.text = "With ink"
    box = slide.shapes.add_textbox(Inches(1), Inches(2), Inches(3), Inches(1))
    box.text_frame.text = "Body"
    tree = box.element.getparent()
    p14 = "http://schemas.microsoft.com/office/powerpoint/2010/main"
    alt = tree.makeelement(qn("ve:AlternateContent"), {})
    choice = alt.makeelement(qn("ve:Choice"), {"Requires": "p14"})
    choice.append(choice.makeelement(qn("p:contentPart"), {qn("r:id"): "rId99", f"{{{p14}}}bwMode": "auto"}))
    alt.append(choice)
    alt.append(alt.makeelement(qn("ve:Fallback"), {}))
    tree.append(alt)
    tree.append(tree.makeelement(qn("p:contentPart"), {qn("r:id"): "rId98"}))  # the bare form too
    [page] = pptx_text.extract_slides(_save(prs, tmp_path), "f")
    assert page.title == "With ink" and page.text_content == "Body"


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
