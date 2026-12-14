"""Per-slide text of a .pptx, read with python-pptx.

python-pptx reads the slide and notes XML and keeps embedded images as their compressed bytes,
never decoding them, so memory follows the file size (the catalog skips files over
``CATALOG_MAX_FILE_SIZE_MB``). Converting the deck with LibreOffice decoded every embedded image
and pushed image-heavy decks past the soffice-worker pod's memory limit.

The result has the shape soffice-worker's ``/extract-text`` returned: one entry per visible slide,
numbered by visible position, ``title`` from the title placeholder (else ``Slide N``),
``text_content`` the other text frames and tables joined by blank lines, ``speaker_notes`` the
notes text, and ``source_ref`` ``{"type": "pptx", "file_id", "slide_index"}``.
"""

from __future__ import annotations

import zipfile
from collections.abc import Iterator

from pptx import Presentation
from pptx.enum.shapes import MSO_SHAPE_TYPE, PP_PLACEHOLDER

from .base import ExtractedPage, ExtractionResourceError

#: python-pptx inflates every part on open; an XML part bigger than this uncompressed is refused
#: before it does (a zip bomb, not a slide: real slide and notes parts are well under 1 MB).
MAX_XML_PART_BYTES = 16 * 1024 * 1024
_TITLES = {PP_PLACEHOLDER.TITLE, PP_PLACEHOLDER.CENTER_TITLE}
#: Placeholders with no content of their own.
_SKIPPED = {PP_PLACEHOLDER.SLIDE_NUMBER, PP_PLACEHOLDER.DATE, PP_PLACEHOLDER.FOOTER, PP_PLACEHOLDER.HEADER}


def _check_parts(pptx_path: str) -> None:
    try:
        with zipfile.ZipFile(pptx_path) as zf:
            for info in zf.infolist():
                if info.filename.endswith((".xml", ".rels")) and info.file_size > MAX_XML_PART_BYTES:
                    raise ExtractionResourceError(
                        f"{info.filename}: {info.file_size} bytes uncompressed, over the limit"
                    )
    except zipfile.BadZipFile as e:
        raise ExtractionResourceError(f"not a readable .pptx: {e}") from None


def _shapes(shapes) -> Iterator:
    """Every shape, groups opened, in document order."""
    for shape in shapes:
        if shape.shape_type == MSO_SHAPE_TYPE.GROUP:
            yield from _shapes(shape.shapes)
        else:
            yield shape


def _placeholder_type(shape):
    return shape.placeholder_format.type if shape.is_placeholder else None


def _text(shape) -> str:
    if shape.has_text_frame:
        return "\n".join(p.text.strip() for p in shape.text_frame.paragraphs if p.text.strip())
    if getattr(shape, "has_table", False) and shape.has_table:
        return "\n".join(cell.text.strip() for row in shape.table.rows for cell in row.cells if cell.text.strip())
    return ""


def _notes(slide) -> str:
    if not slide.has_notes_slide:
        return ""
    parts: list[str] = []
    for shape in _shapes(slide.notes_slide.shapes):
        kind = _placeholder_type(shape)
        # The notes body placeholder plus any free text box; not the slide image or slide number.
        if kind in (PP_PLACEHOLDER.BODY, None):
            text = _text(shape)
            if text:
                parts.append(text)
    return "\n".join(parts)


def extract_slides(pptx_path: str, file_id: str) -> list[ExtractedPage]:
    """Per visible slide, its title, text and speaker notes. Raises ExtractionResourceError when the
    file is not a readable .pptx."""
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
                    title = text
                else:
                    body.append(text)
            pages.append(
                ExtractedPage(
                    page_number=visible,
                    title=title or f"Slide {visible}",
                    text_content="\n\n".join(body),
                    speaker_notes=_notes(slide),
                    source_ref={"type": "pptx", "file_id": file_id, "slide_index": visible - 1},
                )
            )
        return pages
    except ExtractionResourceError:
        raise
    except Exception as e:  # noqa: BLE001 - any unreadable deck: skip the file, never retry it
        raise ExtractionResourceError(f"not a readable .pptx: {type(e).__name__}: {e}") from None
