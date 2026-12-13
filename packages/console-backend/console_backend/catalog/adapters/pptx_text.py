"""Per-slide text of a .pptx, read straight from its XML.

A .pptx is a zip of XML parts. The text (titles, body, tables, speaker notes) lives in the slide
and notes parts; images are separate media parts that are never opened here. So reading text
costs a few MB, whatever the deck's images weigh. Converting the deck with LibreOffice decoded
every embedded image and pushed image-heavy decks past the soffice-worker pod's memory limit.

The result has the shape soffice-worker's ``/extract-text`` returned: one entry per visible slide,
numbered by visible position, ``title`` from the title placeholder (else ``Slide N``),
``text_content`` the other text frames joined by blank lines, ``speaker_notes`` the notes body,
and ``source_ref`` ``{"type": "pptx", "file_id", "slide_index"}``.
"""

from __future__ import annotations

import posixpath
import xml.etree.ElementTree as ET
import zipfile

from .base import ExtractedPage, ExtractionResourceError

_P = "http://schemas.openxmlformats.org/presentationml/2006/main"
_A = "http://schemas.openxmlformats.org/drawingml/2006/main"
_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_REL = "http://schemas.openxmlformats.org/package/2006/relationships"
_NOTES_TYPE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/notesSlide"

#: An XML part bigger than this uncompressed is refused (a zip bomb, not a slide).
MAX_PART_BYTES = 64 * 1024 * 1024
_TITLE_TYPES = {"title", "ctrTitle"}
#: Placeholders with no content of their own (slide number, date, footer, the slide image on a
#: notes page).
_SKIPPED_TYPES = {"sldNum", "dt", "ftr", "hdr", "sldImg"}


def _read_xml(zf: zipfile.ZipFile, name: str) -> ET.Element | None:
    try:
        info = zf.getinfo(name)
    except KeyError:
        return None
    if info.file_size > MAX_PART_BYTES:
        raise ExtractionResourceError(f"{name}: {info.file_size} bytes uncompressed, over the limit")
    with zf.open(info) as f:
        return ET.parse(f).getroot()


def _rels(zf: zipfile.ZipFile, part: str) -> dict[str, tuple[str, str]]:
    """rId -> (type, target part name) for *part*."""
    folder, base = posixpath.split(part)
    root = _read_xml(zf, posixpath.join(folder, "_rels", base + ".rels"))
    if root is None:
        return {}
    out: dict[str, tuple[str, str]] = {}
    for rel in root.findall(f"{{{_REL}}}Relationship"):
        if rel.get("TargetMode") == "External":
            continue
        target = posixpath.normpath(posixpath.join(folder, rel.get("Target", "")))
        out[rel.get("Id", "")] = (rel.get("Type", ""), target)
    return out


def _placeholder_type(shape: ET.Element) -> str | None:
    """The shape's placeholder type (``body`` when a placeholder names none), else None."""
    ph = shape.find(f"./{{{_P}}}nvSpPr/{{{_P}}}nvPr/{{{_P}}}ph")
    if ph is None:
        return None
    return ph.get("type", "body")


def _paragraphs(element: ET.Element) -> str:
    lines: list[str] = []
    for p in element.iter(f"{{{_A}}}p"):
        text = "".join(t.text or "" for t in p.iter(f"{{{_A}}}t")).strip()
        if text:
            lines.append(text)
    return "\n".join(lines)


def _frames(tree: ET.Element) -> list[tuple[str | None, str]]:
    """(placeholder type, text) of every text frame and table on a slide, in document order."""
    out: list[tuple[str | None, str]] = []
    tree_el = tree.find(f"./{{{_P}}}cSld/{{{_P}}}spTree")
    if tree_el is None:
        return out
    for el in tree_el.iter():
        if el.tag == f"{{{_P}}}sp":
            kind = _placeholder_type(el)
            body = el.find(f"./{{{_P}}}txBody")
            if body is not None and kind not in _SKIPPED_TYPES:
                text = _paragraphs(body)
                if text:
                    out.append((kind, text))
        elif el.tag == f"{{{_P}}}graphicFrame":
            for table in el.iter(f"{{{_A}}}tbl"):
                text = _paragraphs(table)
                if text:
                    out.append((None, text))
    return out


def extract_slides(pptx_path: str, file_id: str) -> list[ExtractedPage]:
    """Per visible slide, its title, text and speaker notes. Raises ExtractionResourceError when the
    file is not a readable .pptx."""
    try:
        zf = zipfile.ZipFile(pptx_path)
    except (zipfile.BadZipFile, OSError) as e:
        raise ExtractionResourceError(f"not a readable .pptx: {e}") from None
    with zf:
        try:
            return _extract(zf, file_id)
        except ET.ParseError as e:
            raise ExtractionResourceError(f"malformed .pptx XML: {e}") from None


def _extract(zf: zipfile.ZipFile, file_id: str) -> list[ExtractedPage]:
    presentation = _read_xml(zf, "ppt/presentation.xml")
    if presentation is None:
        raise ExtractionResourceError("not a .pptx: no ppt/presentation.xml")
    rels = _rels(zf, "ppt/presentation.xml")
    pages: list[ExtractedPage] = []
    visible = 0
    for sld in presentation.iterfind(f"./{{{_P}}}sldIdLst/{{{_P}}}sldId"):
        target = rels.get(sld.get(f"{{{_R}}}id", ""))
        if target is None:
            continue
        slide_part = target[1]
        slide = _read_xml(zf, slide_part)
        if slide is None or slide.get("show") in ("0", "false"):
            continue
        visible += 1
        title = ""
        body: list[str] = []
        for kind, text in _frames(slide):
            if kind in _TITLE_TYPES and not title:
                title = text
            else:
                body.append(text)
        notes = ""
        for rel_type, notes_part in _rels(zf, slide_part).values():
            if rel_type == _NOTES_TYPE:
                notes_tree = _read_xml(zf, notes_part)
                if notes_tree is not None:
                    notes = "\n".join(text for kind, text in _frames(notes_tree) if kind == "body")
                break
        pages.append(
            ExtractedPage(
                page_number=visible,
                title=title or f"Slide {visible}",
                text_content="\n\n".join(body),
                speaker_notes=notes,
                source_ref={"type": "pptx", "file_id": file_id, "slide_index": visible - 1},
            )
        )
    return pages
