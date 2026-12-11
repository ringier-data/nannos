"""``need-credentials`` as a Nannos-owned contract (ADR-0018, Contract 2).

Consumers call :func:`detect_need_credentials` on a raw tool result or error and read the
returned :class:`NeedCredentials`; they never parse a gateway's wire format themselves.
Provider adapters (``gatana``, ``litellm``, ``nannos``) live in their own modules.
"""

from .detect import ALL_PROVIDERS, content_to_text, detect_need_credentials
from .gatana import ERROR_CODE as GATANA_ERROR_CODE
from .litellm import LiteLLMNeedCredentialsConfig, connect_url_for
from .model import (
    ENVELOPE_KEY,
    HOLDER_GATEWAY,
    HOLDER_NANNOS,
    NeedCredentials,
    NeedCredentialsError,
    NeedCredentialsReason,
)
from .nannos import from_access_token_conflict

__all__ = [
    "ALL_PROVIDERS",
    "ENVELOPE_KEY",
    "GATANA_ERROR_CODE",
    "HOLDER_GATEWAY",
    "HOLDER_NANNOS",
    "LiteLLMNeedCredentialsConfig",
    "NeedCredentials",
    "NeedCredentialsError",
    "NeedCredentialsReason",
    "connect_url_for",
    "content_to_text",
    "detect_need_credentials",
    "from_access_token_conflict",
]
