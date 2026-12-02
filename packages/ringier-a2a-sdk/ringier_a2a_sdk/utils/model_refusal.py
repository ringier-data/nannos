"""Model refusals (``langchain_core.exceptions.ModelRefusalError``), shared by every agent stack.

deepagents >= 0.7.33 appends ``ModelRefusalMiddleware``, which ends the graph with
``ModelRefusalError`` when the model answers with a refusal block. ``str()`` of that
error carries the provider's refusal text, so callers must never log it or send it
back: they log ``refusal_category`` and reply with ``MODEL_REFUSAL_REPLY``.
"""

#: What the user is told when the model refuses. Fixed on purpose: never the refusal text.
MODEL_REFUSAL_REPLY = (
    "The model declined to answer this request, so I have no reply for it. "
    "Rephrasing it, or asking for a narrower part of the task, may help."
)


def refusal_category(error: BaseException) -> str | None:
    """The provider's refusal category (e.g. a safety category), never the refusal text.

    Read from the refusal block's ``extras.category`` on the error's ``raw_message``;
    ``None`` when the provider gave none.
    """
    raw = getattr(error, "raw_message", None)
    try:
        blocks = raw.content_blocks if raw is not None else []
    except Exception:  # noqa: BLE001 — best effort, for the log line only
        return None
    for block in blocks:
        if block.get("type") == "refusal":
            category = (block.get("extras") or {}).get("category")
            return str(category) if category else None
    return None
