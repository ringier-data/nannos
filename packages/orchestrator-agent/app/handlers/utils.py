import json
import logging
from typing import Any, Dict

import httpx
from agent_common.core.graph_utils import should_retry_tool_error
from langchain_core.tools import ToolException

from ..models import A2AClientError

logger = logging.getLogger(__name__)


def parse_tool_exception(exception: ToolException) -> Dict[str, Any]:
    """Parse a ToolException into a structured error dictionary."""
    logger.debug(f"Parsing ToolException: {exception}")
    try:
        structured_error = json.loads(str(exception))
    except json.JSONDecodeError:
        structured_error = {"errorCode": "unknown-error", "message": str(exception)}
    return structured_error


def handle_tool_failure(exception: Exception) -> str:
    """Handle tool failures and return error details for the LLM to reason about.

    For auth errors (need-credentials), returns structured JSON for AuthErrorDetectionMiddleware.
    For all other errors, returns the actual error message so the LLM can understand
    what went wrong and adapt its approach (e.g., fix parameters, skip the tool).
    """
    logger.error(f"Handling tool failure: {exception.__class__.__name__}: {exception}")
    if isinstance(exception, ToolException):
        structured_error = parse_tool_exception(exception)
        if structured_error.get("errorCode") == "need-credentials":
            # Return the original JSON structure for AuthErrorDetectionMiddleware to detect
            # This preserves errorCode, authorizeUrl, and message for proper auth handling
            return json.dumps(structured_error)
        # Return actual error message so the LLM can understand and adapt
        return str(exception)
    if isinstance(exception, httpx.HTTPStatusError) and exception.response.status_code == 401:
        return exception.response.text
    return f"Tool call failed: {exception}"


def should_retry(exception: Exception) -> bool:
    """Determine if an exception should trigger a retry.

    The tool retry rule every agent shares (``agent_common``'s ``should_retry_tool_error``:
    transient HTTP and network errors and a refused MCP connection are retried; a
    ``ToolException`` and HTTP 4xx are not; ``GraphBubbleUp`` is re-raised so an interrupt
    escapes ToolRetryMiddleware's ``except Exception``), plus A2A client errors (agent
    communication issues).
    """
    retry = should_retry_tool_error(exception) or isinstance(exception, A2AClientError)
    logger.warning(f"Evaluated retry for exception: {exception.__class__.__name__}: {exception} -> {retry}")
    return retry
