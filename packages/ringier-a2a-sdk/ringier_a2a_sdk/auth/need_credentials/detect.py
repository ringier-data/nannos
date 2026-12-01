"""The one entry point: a raw tool error, from whichever provider, → ``NeedCredentials | None``."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any, Literal

import httpx

from . import gatana, litellm, nannos
from .model import NeedCredentials, NeedCredentialsError

Provider = Literal["nannos", "gatana", "litellm"]

#: Every adapter, in the order tried. Each matches only its own distinctive shape (a
#: validated envelope, a JSON field, an error-only phrase), so trying all of them on every
#: result is safe and the caller does not need to know which gateway served the tool.
ALL_PROVIDERS: tuple[Provider, ...] = ("nannos", "gatana", "litellm")


def content_to_text(content: Any) -> str:
    """Normalise tool-result content to one string.

    Content can be a plain string, a list of content blocks (``[{"type": "text", "text":
    "..."}]``, common with Gemini/Anthropic), or other shapes; everything is flattened to
    text so detection has something to scan.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, dict):
                parts.append(part.get("text") or part.get("content") or "")
            elif hasattr(part, "text") and isinstance(part.text, str):
                parts.append(part.text)
            else:
                parts.append(str(part))
        return " ".join(p for p in parts if p)
    if content is None:
        return ""
    return str(content)


def _fill(found: NeedCredentials | None, server: str | None, tool: str | None) -> NeedCredentials | None:
    """Complete what the producer left out with what the caller knows."""
    if found is None:
        return None
    update: dict[str, Any] = {}
    if not found.server and server:
        update["server"] = server
    if not found.tool and tool:
        update["tool"] = tool
    return found.model_copy(update=update) if update else found


def detect_need_credentials(
    error: Any,
    *,
    server: str | None = None,
    tool: str | None = None,
    is_error: bool | None = None,
    providers: Iterable[Provider] = ALL_PROVIDERS,
    litellm_config: litellm.LiteLLMNeedCredentialsConfig | None = None,
) -> NeedCredentials | None:
    """What ``error`` amounts to as a ``NeedCredentials``, or None when it is not one.

    Args:
        error: A tool result or error in any of the shapes consumers hold: an exception
            (``ToolException``, ``NeedCredentialsError``, ``httpx.HTTPStatusError``), an
            ``httpx.Response`` (the ``access-token`` route's 409), a parsed JSON dict, a
            string, or a list of content blocks. A ``NeedCredentials`` is returned as is.
        server: The server slug the call went to, when the caller knows it. A producer's
            own value wins; this fills a gap.
        tool: The upstream tool name, same rule.
        is_error: Whether the result is already known to be an error (MCP ``isError``, an
            error ``ToolMessage``). Exceptions count as errors. Adapters that match prose
            rather than a structured field (LiteLLM) only believe an error.
        providers: Restrict the adapters tried.
        litellm_config: Override the LiteLLM adapter's environment configuration.
    """
    enabled = set(providers)

    if isinstance(error, NeedCredentials):
        return error
    if isinstance(error, NeedCredentialsError):
        return _fill(error.need_credentials, server, tool) if "nannos" in enabled else None
    if isinstance(error, httpx.HTTPStatusError):
        error = error.response
    if isinstance(error, httpx.Response):
        if "nannos" not in enabled:
            return None
        return _fill(nannos.from_access_token_conflict(error), server, tool)

    if isinstance(error, BaseException):
        if is_error is None:
            is_error = True
        payload: Any = str(error)
    else:
        payload = error

    if isinstance(payload, dict):
        if "nannos" in enabled and (found := nannos.from_envelope(payload)):
            return _fill(found, server, tool)
        if "gatana" in enabled and (found := gatana.from_payload(payload, server=server, tool=tool)):
            return found
        if "litellm" in enabled and (
            found := litellm.from_payload(payload, server=server, tool=tool, config=litellm_config)
        ):
            return found
        # A parsed object is judged by its top level only: a refusal nested somewhere in
        # a tool's business data is that data's content, not this call's answer.
        return None

    text = content_to_text(payload)
    if not text:
        return None
    if "nannos" in enabled and (found := nannos.from_text(text)):
        return _fill(found, server, tool)
    if "gatana" in enabled and (found := gatana.from_text(text, server=server, tool=tool)):
        return found
    if "litellm" in enabled and (
        found := litellm.from_text(text, is_error=bool(is_error), server=server, tool=tool, config=litellm_config)
    ):
        return found
    return None
