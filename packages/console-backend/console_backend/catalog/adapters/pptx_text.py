"""Per-slide text of a .pptx, read with python-pptx.

python-pptx reads every part of the package into memory on open (images as their compressed
bytes, never decoded) and parses the slide-related XML parts, so memory follows the deck's
*uncompressed* size.
``_check_parts`` bounds that before python-pptx opens the file: the catalog's file-size limit counts
compressed bytes, and a zip inflates. Converting the deck with LibreOffice decoded every embedded
image and pushed image-heavy decks past the soffice-worker pod's memory limit.

The result has the shape soffice-worker's ``/extract-text`` returned: one entry per visible slide,
numbered by visible position, ``title`` from the title placeholder (else ``Slide N``),
``text_content`` the other text frames and tables joined by blank lines, ``speaker_notes`` the
notes text, and ``source_ref`` ``{"type": "pptx", "file_id", "slide_index", "slide_id"}``. ``slide_id`` is
the slide's id in the file (``p:sldId``), which PowerPoint keeps when slides are added, moved or
hidden around it: the catalog keys the page by it.
"""

from __future__ import annotations

import logging
import posixpath
import xml.etree.ElementTree as ET
import zipfile
import zlib
from collections.abc import Iterator

from pptx import Presentation
from pptx.enum.shapes import PP_PLACEHOLDER
from pptx.oxml.ns import qn
from pptx.shapes.autoshape import Shape
from pptx.shapes.graphfrm import GraphicFrame
from pptx.shapes.shapetree import BaseShapeFactory

from .base import ExtractedPage, ExtractionResourceError

logger = logging.getLogger(__name__)

#: Measured with python-pptx 1.0.2: a parsed XML part takes about fifteen times its size, a raw
#: part about twice. One crafted deck at these caps peaks near 16 MB x 15 x 2 + 150 MB x 2, well
#: inside catalog-worker's 2Gi; a real deck has a few MB of XML and a total near its file size.
#: One XML part, uncompressed (real slide, notes and master parts are well under 1 MB).
MAX_XML_PART_BYTES = 16 * 1024 * 1024
#: Every XML part together.
MAX_XML_TOTAL_BYTES = 32 * 1024 * 1024
#: Every part together, uncompressed (images barely compress, so a real deck's total is close to
#: its file size, which the catalog caps at 100 MB).
MAX_TOTAL_BYTES = 150 * 1024 * 1024

_GROUP = qn("p:grpSp")
# python-pptx registers the markup-compatibility namespace under its legacy prefix "ve".
_ALTERNATE = qn("ve:AlternateContent")
_CHOICE = qn("ve:Choice")
#: Shapes python-pptx wraps in a class of its own. Ink (p:contentPart) has none and carries no text.
_SHAPE_TAGS = {qn(f"p:{t}") for t in ("sp", "grpSp", "graphicFrame", "cxnSp", "pic")}

_TITLES = {PP_PLACEHOLDER.TITLE, PP_PLACEHOLDER.CENTER_TITLE}
#: Placeholders with no content of their own.
_SKIPPED = {PP_PLACEHOLDER.SLIDE_NUMBER, PP_PLACEHOLDER.DATE, PP_PLACEHOLDER.FOOTER, PP_PLACEHOLDER.HEADER}
#: What holds the notes text: the body placeholder (OBJECT when a producer writes it without a
#: type) and free text boxes; never the slide image or slide number.
_NOTES_KINDS = {PP_PLACEHOLDER.BODY, PP_PLACEHOLDER.OBJECT, None}


def _xml_members(zf: zipfile.ZipFile) -> set[str]:
    """The members python-pptx will parse as XML, by their content type (not their name)."""
    try:
        info = zf.getinfo("[Content_Types].xml")
    except KeyError:
        raise ExtractionResourceError("not a .pptx: no [Content_Types].xml") from None
    if info.file_size > MAX_XML_PART_BYTES:
        raise ExtractionResourceError("[Content_Types].xml over the limit")
    with zf.open(info) as f:
        root = ET.parse(f).getroot()
    # Matched case-insensitively, as python-pptx matches them (a part name in OPC is case-insensitive).
    defaults = {d.get("Extension", "").lower(): d.get("ContentType", "") for d in root.iter(qn("ct:Default"))}
    overrides = {
        o.get("PartName", "").lstrip("/").lower(): o.get("ContentType", "") for o in root.iter(qn("ct:Override"))
    }

    def is_xml(name: str) -> bool:
        ext = posixpath.splitext(name)[1].lstrip(".").lower()
        content_type = overrides.get(name.lower(), defaults.get(ext, ""))
        return content_type.endswith("+xml") or content_type.endswith("/xml")

    return {i.filename for i in zf.infolist() if is_xml(i.filename)}


def _check_parts(pptx_path: str) -> None:
    """Refuse a package whose parts would inflate past what python-pptx should hold in memory."""
    try:
        with zipfile.ZipFile(pptx_path) as zf:
            xml_parts = _xml_members(zf)
            total = xml_total = 0
            for info in zf.infolist():
                total += info.file_size
                if info.filename in xml_parts or info.filename.endswith(".rels"):
                    if info.file_size > MAX_XML_PART_BYTES:
                        raise ExtractionResourceError(
                            f"{info.filename}: {info.file_size} bytes uncompressed, over the limit"
                        )
                    xml_total += info.file_size
            if xml_total > MAX_XML_TOTAL_BYTES:
                raise ExtractionResourceError(f"XML parts total {xml_total} bytes uncompressed, over the limit")
            if total > MAX_TOTAL_BYTES:
                raise ExtractionResourceError(f"parts total {total} bytes uncompressed, over the limit")
    except ET.ParseError as e:
        raise ExtractionResourceError(f"malformed [Content_Types].xml: {e}") from None
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError, zlib.error, EOFError, OSError) as e:
        # Damaged, encrypted, or an unsupported compression: skip the file.
        raise ExtractionResourceError(f"not a readable .pptx: {type(e).__name__}: {e}") from None


def _shape_elements(container) -> Iterator:
    """The shape elements of a shape tree or group, in document order: groups opened, and of an
    ``mc:AlternateContent`` the first ``mc:Choice`` (what PowerPoint shows; the fallback is a copy
    for older readers, e.g. a picture of an equation)."""
    for child in container:
        if child.tag == _ALTERNATE:
            choice = child.find(_CHOICE)
            if choice is not None:
                yield from _shape_elements(choice)
        elif child.tag == _GROUP:
            yield from _shape_elements(child)
        elif child.tag in _SHAPE_TAGS:
            yield child


def _shapes(shapes) -> Iterator:
    """python-pptx shapes for every shape element, by class, never by ``shape_type`` (which raises
    for a shape without geometry)."""
    for elm in _shape_elements(shapes._spTree):
        yield BaseShapeFactory(elm, shapes)


def _placeholder_type(shape):
    return shape.placeholder_format.type if shape.is_placeholder else None


def _text(shape) -> str:
    if isinstance(shape, Shape) and shape.has_text_frame:
        return "\n".join(p.text.strip() for p in shape.text_frame.paragraphs if p.text.strip())
    if isinstance(shape, GraphicFrame) and shape.has_table:
        return "\n".join(cell.text.strip() for row in shape.table.rows for cell in row.cells if cell.text.strip())
    return ""


def _notes(slide) -> str:
    if not slide.has_notes_slide:
        return ""
    parts: list[str] = []
    for shape in _shapes(slide.notes_slide.shapes):
        if _placeholder_type(shape) in _NOTES_KINDS:
            text = _text(shape)
            if text:
                parts.append(text)
    return "\n".join(parts)


def extract_slides(pptx_path: str, file_id: str) -> list[ExtractedPage]:
    """Per visible slide, its title, text and speaker notes. Raises ExtractionResourceError when the
    file is not a readable .pptx (the file is then skipped for this sync)."""
    _check_parts(pptx_path)
    try:
        prs = Presentation(pptx_path)
        pages: list[ExtractedPage] = []
        visible = 0
        for slide in prs.slides:
            if slide.element.get("show") in ("0", "false"):  # a hidden slide
                continue
            visible += 1
            title = ""
            body: list[str] = []
            for shape in _shapes(slide.shapes):
                kind = _placeholder_type(shape)
                if kind in _SKIPPED:
                    continue
                text = _text(shape)
                if not text:
                    continue
                if kind in _TITLES and not title:
                    # One line: line breaks (incl. the vertical tab PowerPoint writes) and tabs become spaces.
                    title = " ".join(text.split())
                else:
                    body.append(text)
            pages.append(
                ExtractedPage(
                    page_number=visible,
                    title=title or f"Slide {visible}",
                    text_content="\n\n".join(body),
                    speaker_notes=_notes(slide),
                    source_ref={
                        "type": "pptx",
                        "file_id": file_id,
                        "slide_index": visible - 1,
                        "slide_id": slide.slide_id,
                    },
                )
            )
        return pages
    except Exception as e:  # noqa: BLE001 - an unreadable deck is skipped, not a failed sync
        # Logged with the traceback, so a bug of ours (or a python-pptx change) that hits every deck
        # shows as an error here, not only as skipped files.
        logger.exception("python-pptx could not read file_id=%s", file_id)
        raise ExtractionResourceError(f"not a readable .pptx: {type(e).__name__}: {e}") from None
