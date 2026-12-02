"""Model refusals (``langchain_core.exceptions.ModelRefusalError``), shared by the SDK agent and the orchestrator.

deepagents >= 0.7.33 appends ``ModelRefusalMiddleware``, which ends the graph with
``ModelRefusalError`` when the model answers with a refusal block. ``str()`` of that
error carries the provider's refusal text, so callers must never log it or send it
back: they log ``refusal_category`` and reply with ``MODEL_REFUSAL_REPLY``.

Only chat clients that turn a refusal into a refusal block get here (ChatAnthropic,
ChatGoogleGenerativeAI). ChatBedrockConverse and the streaming gateway ChatOpenAI never
produce one, so a refusal through them still ends as an ordinary answer.
"""

#: What the caller is told when the model refuses. Fixed on purpose: never the refusal text.
#: Final, with no retry advice: a delegating orchestrator reads this as a tool result, and
#: advice to rephrase would invite it to re-delegate a refused request on its own.
MODEL_REFUSAL_REPLY = "The model declined to answer this request."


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
