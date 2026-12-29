"""Tests for GoogleDriveAdapter — file listing and page extraction with mocked Google APIs.

Tests cover:
- File listing with mocked Drive API responses
- Folder path resolution
- Page extraction for Google Slides (mocked Slides API)
- Text extraction helpers
- The Slides request's partial-response mask
- Shared drive listing
"""

from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from console_backend.catalog.adapters.base import SourceFile
from console_backend.catalog.adapters.google_drive import (
    _SLIDES_EXTRACT_FIELDS,
    GoogleDriveAdapter,
    _build_folder_path,
    _parse_drive_time,
)


class TestParseHelpers:
    """Test utility functions."""

    def test_parse_drive_time_utc(self):
        result = _parse_drive_time("2026-01-15T10:30:00.000Z")
        assert result.year == 2026
        assert result.month == 1
        assert result.day == 15
        assert result.tzinfo is not None

    def test_build_folder_path_simple(self):
        parents_map = {
            "folder-a": {"name": "Sales", "parent_id": "folder-root"},
            "folder-root": {"name": "Root", "parent_id": None},
        }
        path = _build_folder_path("folder-a", parents_map)
        assert path == "Sales"

    def test_build_folder_path_nested(self):
        parents_map = {
            "folder-c": {"name": "Q1", "parent_id": "folder-b"},
            "folder-b": {"name": "Sales", "parent_id": "folder-a"},
            "folder-a": {"name": "Presentations", "parent_id": None},
        }
        path = _build_folder_path("folder-c", parents_map)
        # _build_folder_path stops before the root (parent_id=None)
        assert path == "Sales/Q1"

    def test_build_folder_path_empty(self):
        path = _build_folder_path("unknown-id", {})
        assert path == ""


class TestGoogleDriveAdapterListFiles:
    """Test file listing with mocked Drive API."""

    @pytest.mark.asyncio
    async def test_list_files_returns_supported_files(self):
        adapter = GoogleDriveAdapter()

        mock_service = MagicMock()
        mock_files = MagicMock()
        mock_service.files.return_value = mock_files

        # Mock Drive API response
        mock_list_request = MagicMock()
        mock_list_request.execute.return_value = {
            "files": [
                {
                    "id": "file-1",
                    "name": "Quarterly Report.pptx",
                    "mimeType": "application/vnd.google-apps.presentation",
                    "modifiedTime": "2026-03-15T14:30:00.000Z",
                    "parents": ["folder-1"],
                    "owners": [{"displayName": "John Doe"}],
                    "webViewLink": "https://docs.google.com/presentation/d/file-1",
                },
            ],
            "nextPageToken": None,
        }
        mock_files.list.return_value = mock_list_request

        # Mock folder map building
        mock_folder_list = MagicMock()
        mock_folder_list.execute.return_value = {
            "files": [
                {"id": "folder-1", "name": "Marketing", "parents": ["drive-123"]},
            ],
            "nextPageToken": None,
        }
        # files().list() is called twice: once for folders, once for files
        mock_files.list.side_effect = [mock_folder_list, mock_list_request]

        mock_credentials = MagicMock()

        with (
            patch(
                "console_backend.catalog.adapters.google_drive._build_drive_service",
                return_value=mock_service,
            ),
            patch(
                "console_backend.catalog.adapters.google_drive._run_in_executor",
                side_effect=lambda func, *args: func(*args) if not args else func(),
            ),
        ):
            files = await adapter.list_files(
                {
                    "credentials": mock_credentials,
                    "shared_drive_id": "drive-123",
                }
            )

        assert len(files) == 1
        assert files[0].id == "file-1"
        assert files[0].name == "Quarterly Report.pptx"
        assert files[0].mime_type == "application/vnd.google-apps.presentation"


class TestGoogleDriveAdapterExtractPages:
    """Test page extraction with mocked Slides API."""

    @pytest.mark.asyncio
    async def test_extract_google_slides_pages(self):
        adapter = GoogleDriveAdapter()

        mock_slides_service = MagicMock()
        mock_presentations = MagicMock()
        mock_slides_service.presentations.return_value = mock_presentations

        # Mock Slides API response with two slides
        mock_get_request = MagicMock()
        mock_get_request.execute.return_value = {
            "slides": [
                {
                    "objectId": "slide-1",
                    "pageElements": [
                        {
                            "shape": {
                                "placeholder": {"type": "TITLE"},
                                "text": {
                                    "textElements": [
                                        {"textRun": {"content": "Revenue Overview\n"}},
                                    ]
                                },
                            }
                        },
                        {
                            "shape": {
                                "text": {
                                    "textElements": [
                                        {
                                            "textRun": {
                                                "content": "Q1 revenue was $10M\n"
                                            }
                                        },
                                    ]
                                },
                            }
                        },
                    ],
                    "slideProperties": {
                        "notesPage": {
                            "pageElements": [
                                {
                                    "shape": {
                                        "text": {
                                            "textElements": [
                                                {
                                                    "textRun": {
                                                        "content": "Discuss growth trends\n"
                                                    }
                                                },
                                            ]
                                        },
                                        "placeholder": {"type": "BODY"},
                                    }
                                }
                            ]
                        }
                    },
                },
                {
                    "objectId": "slide-2",
                    "pageElements": [
                        {
                            "shape": {
                                "placeholder": {"type": "TITLE"},
                                "text": {
                                    "textElements": [
                                        {
                                            "textRun": {
                                                "content": "Regional Breakdown\n"
                                            }
                                        },
                                    ]
                                },
                            }
                        },
                    ],
                },
            ]
        }
        mock_presentations.get.return_value = mock_get_request

        source_file = SourceFile(
            id="file-1",
            name="Quarterly Review.pptx",
            mime_type="application/vnd.google-apps.presentation",
            modified_at=datetime.now(timezone.utc),
        )

        mock_credentials = MagicMock()

        with (
            patch(
                "console_backend.catalog.adapters.google_drive._build_slides_service",
                return_value=mock_slides_service,
            ),
            patch(
                "console_backend.catalog.adapters.google_drive._run_in_executor",
                side_effect=lambda func, *args: func(*args) if not args else func(),
            ),
        ):
            pages = await adapter.extract_pages(source_file, mock_credentials)

        assert len(pages) == 2
        assert pages[0].page_number == 1
        assert "Revenue Overview" in pages[0].title
        assert "Q1 revenue" in pages[0].text_content
        assert "growth trends" in pages[0].speaker_notes
        assert pages[0].source_ref["type"] == "google_slides"
        assert pages[0].source_ref["page_object_id"] == "slide-1"

        assert pages[1].page_number == 2
        assert "Regional Breakdown" in pages[1].title


def _parse_fields_mask(mask: str) -> dict:
    """Parse a Google partial-response mask (``a,b(c,d(e))``) into a nested dict of kept fields."""

    def parse(pos: int) -> tuple[dict, int]:
        tree: dict = {}
        name = ""
        while pos < len(mask):
            ch = mask[pos]
            if ch == "(":
                tree[name], pos = parse(pos + 1)
                name = ""
            elif ch == ")":
                break
            elif ch == ",":
                if name:
                    tree[name] = {}
                name = ""
            else:
                name += ch
            pos += 1
        if name:
            tree[name] = {}
        return tree, pos

    tree, _ = parse(0)
    return tree


def _apply_fields_mask(value: object, tree: dict) -> object:
    """What the API returns for ``value`` under a mask: only the masked fields, lists element-wise."""
    if not tree:
        return value
    if isinstance(value, list):
        return [_apply_fields_mask(v, tree) for v in value]
    if isinstance(value, dict):
        return {
            k: _apply_fields_mask(v, tree[k]) for k, v in value.items() if k in tree
        }
    return value


def _text(content: str) -> dict:
    return {
        "textElements": [
            {"startIndex": 0, "paragraphMarker": {"style": {"alignment": "START"}}},
            {
                "textRun": {
                    "content": content,
                    "style": {"fontFamily": "Arial", "bold": True},
                }
            },
        ]
    }


#: A full Slides API response, with the fields the extraction never reads that make a real one large.
_FULL_PRESENTATION = {
    "presentationId": "file-1",
    "pageSize": {"width": {"magnitude": 9144000, "unit": "EMU"}},
    "masters": [
        {
            "objectId": "m1",
            "pageElements": [
                {"objectId": "m1-e", "shape": {"text": _text("Master\n")}}
            ],
        }
    ],
    "layouts": [
        {"objectId": "l1", "layoutProperties": {"name": "TITLE"}, "pageElements": []}
    ],
    "slides": [
        {
            "objectId": "cover",
            "revisionId": "r1",
            "slideProperties": {"layoutObjectId": "l1", "masterObjectId": "m1"},
            "pageElements": [
                {
                    "objectId": "e1",
                    "size": {"width": {"magnitude": 100}},
                    "transform": {"scaleX": 1, "translateX": 10, "unit": "EMU"},
                    "shape": {
                        "shapeType": "TEXT_BOX",
                        "placeholder": {
                            "type": "CENTERED_TITLE",
                            "index": 0,
                            "parentObjectId": "l1-t",
                        },
                        "shapeProperties": {"outline": {"weight": {"magnitude": 1}}},
                        "text": _text("Product\vcatalog\n"),
                    },
                },
            ],
        },
        {
            "objectId": "divider",
            "slideProperties": {"isSkipped": False, "layoutObjectId": "l1"},
            "pageElements": [
                {
                    "objectId": "e2",
                    "shape": {
                        "placeholder": {"type": "CENTERED_TITLE"},
                        "text": _text("Section A\n"),
                    },
                },
                {
                    "objectId": "img",
                    "image": {
                        "contentUrl": "https://example.invalid/i.png",
                        "sourceUrl": "x",
                    },
                },
            ],
        },
        {
            "objectId": "content",
            "pageElements": [
                {
                    "objectId": "e3",
                    "shape": {
                        "placeholder": {"type": "TITLE"},
                        "text": _text("Offer\n"),
                    },
                },
                {
                    "objectId": "e4",
                    "shape": {"shapeType": "TEXT_BOX", "text": _text("Body text\n")},
                },
                # Text the extraction does not read today (table cells, grouped shapes). The mask leaves it
                # out, so a future read of it that is not added to the mask changes the masked pages below.
                {
                    "objectId": "tbl",
                    "table": {
                        "rows": 1,
                        "columns": 1,
                        "tableRows": [{"tableCells": [{"text": _text("Cell text\n")}]}],
                    },
                },
                {
                    "objectId": "grp",
                    "elementGroup": {
                        "children": [
                            {
                                "objectId": "g1",
                                "shape": {
                                    "shapeType": "TEXT_BOX",
                                    "text": _text("Grouped\n"),
                                },
                            }
                        ]
                    },
                },
            ],
            "slideProperties": {
                "notesPage": {
                    "objectId": "notes",
                    "notesProperties": {"speakerNotesObjectId": "n2"},
                    "pageElements": [
                        {
                            "objectId": "n1",
                            "shape": {"placeholder": {"type": "SLIDE_IMAGE"}},
                        },
                        {
                            "objectId": "n2",
                            "shape": {
                                "placeholder": {"type": "BODY"},
                                "text": _text("Say this\n"),
                            },
                        },
                    ],
                },
            },
        },
        {
            "objectId": "hidden",
            "slideProperties": {"isSkipped": True},
            "pageElements": [
                {"shape": {"placeholder": {"type": "TITLE"}, "text": _text("Gone\n")}}
            ],
        },
    ],
}


class TestGoogleSlidesFieldsMask:
    """The Slides request asks only for the fields the extraction reads, and loses nothing by it."""

    @staticmethod
    async def _extract(presentation: dict) -> tuple[list, MagicMock]:
        service = MagicMock()
        service.presentations.return_value.get.return_value.execute.return_value = (
            presentation
        )
        source_file = SourceFile(
            id="file-1",
            name="Deck",
            mime_type="application/vnd.google-apps.presentation",
            modified_at=datetime.now(timezone.utc),
        )
        with (
            patch(
                "console_backend.catalog.adapters.google_drive._build_slides_service",
                return_value=service,
            ),
            patch(
                "console_backend.catalog.adapters.google_drive._run_in_executor",
                side_effect=lambda func, *args: func(*args) if not args else func(),
            ),
        ):
            pages = await GoogleDriveAdapter().extract_pages(source_file, MagicMock())
        return pages, service

    @pytest.mark.asyncio
    async def test_the_presentation_is_requested_with_the_fields_mask(self):
        _, service = await self._extract(_FULL_PRESENTATION)
        service.presentations.return_value.get.assert_called_once_with(
            presentationId="file-1", fields=_SLIDES_EXTRACT_FIELDS
        )

    def test_the_mask_keeps_only_slide_ids_visibility_placeholders_and_text_runs(self):
        shape = {
            "shape": {
                "placeholder": {"type": {}},
                "text": {"textElements": {"textRun": {"content": {}}}},
            }
        }
        assert _parse_fields_mask(_SLIDES_EXTRACT_FIELDS) == {
            "slides": {
                "objectId": {},
                "slideProperties": {
                    "isSkipped": {},
                    "notesPage": {"pageElements": shape},
                },
                "pageElements": shape,
            }
        }

    @pytest.mark.asyncio
    async def test_a_masked_response_extracts_the_same_pages_as_the_full_one(self):
        masked = _apply_fields_mask(
            _FULL_PRESENTATION, _parse_fields_mask(_SLIDES_EXTRACT_FIELDS)
        )
        assert "masters" not in masked
        assert "transform" not in masked["slides"][0]["pageElements"][0]

        full_pages, _ = await self._extract(_FULL_PRESENTATION)
        masked_pages, _ = await self._extract(masked)

        assert masked_pages == full_pages
        assert [p.title for p in masked_pages] == [
            "Product catalog",
            "Section A",
            "Offer",
        ]
        assert masked_pages[2].text_content == "Body text"
        # Not read today, in either response: if extraction starts reading it, extend the mask too, or
        # the masked pages above lose it and this test fails.
        assert not any(
            "Cell text" in p.text_content or "Grouped" in p.text_content
            for p in full_pages
        )
        assert masked_pages[2].speaker_notes == "Say this"
        assert masked_pages[2].metadata["section"]["key"] == "divider"
        assert masked_pages[2].metadata["deck_has_hidden_slides"] is True


class TestGoogleDriveAdapterSharedDrives:
    """Test shared drive listing."""

    @pytest.mark.asyncio
    async def test_list_shared_drives(self):
        adapter = GoogleDriveAdapter()

        mock_service = MagicMock()
        mock_drives = MagicMock()
        mock_service.drives.return_value = mock_drives

        mock_list_request = MagicMock()
        mock_list_request.execute.return_value = {
            "drives": [
                {"id": "drive-1", "name": "Marketing"},
                {"id": "drive-2", "name": "Sales"},
            ],
            "nextPageToken": None,
        }
        mock_drives.list.return_value = mock_list_request

        mock_credentials = MagicMock()

        with (
            patch(
                "console_backend.catalog.adapters.google_drive._build_drive_service",
                return_value=mock_service,
            ),
            patch(
                "console_backend.catalog.adapters.google_drive._run_in_executor",
                side_effect=lambda func, *args: func(*args) if not args else func(),
            ),
        ):
            drives = await adapter.list_shared_drives(mock_credentials)

        assert len(drives) == 2
        assert drives[0] == {"id": "drive-1", "name": "Marketing"}
        assert drives[1] == {"id": "drive-2", "name": "Sales"}
