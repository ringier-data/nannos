"""``catalog_search``: semantic search over the user's document catalogs.

The search itself is console-backend's ``console_catalog_search`` MCP tool (the one
implementation: it decides which catalogs the user may search, embeds the query and
queries the indexes). ``catalog_search`` is that tool under the name agents, prompts and
ADR-0005 have always used, bound as an essential tool wherever the user has catalogs.
"""

from __future__ import annotations

import logging
from typing import Any

from langchain_core.tools import BaseTool, StructuredTool
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

#: The console tool ``catalog_search`` calls.
CONSOLE_CATALOG_SEARCH_TOOL = "console_catalog_search"
CATALOG_SEARCH_TOOL = "catalog_search"


class CatalogSearchArgs(BaseModel):
    query: str = Field(
        min_length=1,
        description=(
            "Natural language search query. Be specific about the content you are looking for, e.g. "
            "'Q1 revenue breakdown by region', 'product roadmap timeline', 'customer testimonials slide'."
        ),
    )
    top_k: int = Field(default=10, ge=1, le=50, description="Maximum number of results to return.")
    slides_only: bool = Field(
        default=False,
        description=(
            "Restrict results to native Google Slides decks. Use it when you need to construct a new deck "
            "programmatically via the Google Slides API, since binary .pptx and PDF pages cannot be "
            "reconstructed as editable slides."
        ),
    )
    include_thumbnails: bool = Field(
        default=False,
        description=(
            "Add a preview image link (thumbnail_url) to each result. Ask for it only when you need the "
            "images, e.g. to show slide previews to the user: each link is long and works for one hour."
        ),
    )


def create_catalog_search_tool(console_search_tool: Any) -> BaseTool | None:
    """``catalog_search`` over the run's ``console_catalog_search`` tool.

    Args:
        console_search_tool: The discovered console MCP tool; it carries the user's
            connection, so the search runs as the user.

    Returns:
        The tool, or None when the console tool is missing or no default embedding model
        is configured (the catalog feature is disabled fleet-wide in that case, matching
        indexing being blocked and the console UI).
    """
    call = getattr(console_search_tool, "coroutine", None)
    if call is None:
        return None

    from agent_common.core.model_factory import is_embeddings_configured

    if not is_embeddings_configured(multimodal=True):
        logger.info("catalog_search tool disabled: no default embedding model configured")
        return None

    async def catalog_search(
        query: str, top_k: int = 10, slides_only: bool = False, include_thumbnails: bool = False
    ) -> Any:
        return await call(query=query, top_k=top_k, slides_only=slides_only, include_thumbnails=include_thumbnails)

    return StructuredTool(
        name=CATALOG_SEARCH_TOOL,
        description=(
            "Search across your document catalogs for relevant slides, pages, and content. "
            "Use for finding specific presentations, slides, or document pages. "
            "Returns JSON results with file and folder, page number and title, the start of the page's "
            "text, a distance (lower is closer) and a source reference (source_ref) for extracting the "
            "original page; a preview image link only with include_thumbnails=true. Pass slides_only=true to restrict results to native Google "
            "Slides decks (required when reconstructing slides programmatically via the Google Slides API)."
        ),
        args_schema=CatalogSearchArgs,
        coroutine=catalog_search,
        # The console tool's own result shape (an MCP tool answers content + artifact).
        response_format=getattr(console_search_tool, "response_format", "content"),
    )
