"""Utility functions for middleware."""

from typing import Any

from langchain_core.messages import AIMessage, AnyMessage, ContentBlock, HumanMessage, SystemMessage, ToolMessage

from agent_common.core.client_action_tool import CLIENT_ACTION_TOOL_NAME


def append_to_system_message(
    system_message: SystemMessage | None,
    text: str,
) -> SystemMessage:
    """Append text to a system message.

    Args:
        system_message: Existing system message or None.
        text: Text to add to the system message.

    Returns:
        New SystemMessage with the text appended.
    """
    new_content: list[ContentBlock] = list(system_message.content_blocks) if system_message else []
    if new_content:
        text = f"\n\n{text}"
    new_content.append({"type": "text", "text": text})
    return SystemMessage(content_blocks=new_content)


EMBEDDED_CONTEXT_KEY = "embedded_context"
"""``additional_kwargs`` flag on a saved page-context message (see
:func:`embedded_context_message`). Code that looks for the user's own words (the
question a turn answers, where one turn ends) skips it: :func:`is_user_message`."""


def is_embedded_context(message: Any) -> bool:
    """A page-context message saved by :func:`embedded_context_message`."""
    return isinstance(message, HumanMessage) and bool(message.additional_kwargs.get(EMBEDDED_CONTEXT_KEY))


def is_user_message(message: Any) -> bool:
    """A message the user wrote: a human message that is not saved page context."""
    return isinstance(message, HumanMessage) and not is_embedded_context(message)


NO_PAGE_CONTEXT = (
    "<current_page>\n"
    "The user is no longer on a page beside the assistant: the earlier <current_page> and "
    "<client_objects> no longer describe their screen, and the objects listed there cannot be acted on.\n"
    "</current_page>"
)
"""Saved once when the page context goes empty after a page was saved (the console's
dock opened on its main chat page), so the last page does not read as current."""


def at_turn_start(messages: list[AnyMessage]) -> bool:
    """A user's message starts this run: no model call has followed it yet. False on a
    resume (an approval, a client action's result), which continues the run."""
    for message in reversed(messages):
        if isinstance(message, AIMessage):
            return False
        if is_user_message(message):
            return True
    return False


def summarization_cutoff(messages: list[AnyMessage], event: Any) -> int:
    """Where the model's view starts: deepagents' summarization keeps the messages in
    state but sends ``[summary, *messages[cutoff:]]``. Resolved as deepagents resolves
    it (by ``cutoff_message_id`` while that message exists, else ``cutoff_index``)."""
    if not isinstance(event, dict):
        return 0
    cutoff_id = event.get("cutoff_message_id")
    if cutoff_id:
        for index, message in enumerate(messages):
            if getattr(message, "id", None) == cutoff_id:
                return index
    cutoff = event.get("cutoff_index")
    return cutoff if isinstance(cutoff, int) and cutoff > 0 else 0


def _landed_on_a_page(message: Any) -> bool:
    """A client action's result that reports the page it landed on."""
    artifact = getattr(message, "artifact", None)
    return (
        isinstance(message, ToolMessage)
        and message.name == CLIENT_ACTION_TOOL_NAME
        and isinstance(artifact, dict)
        and isinstance(artifact.get("objects"), list)
    )


def embedded_context_message(messages: list[AnyMessage], text: str, *, cutoff: int = 0) -> HumanMessage | None:
    """The page context to save into the conversation for this turn, or None.

    The on-screen ``<current_page>`` / ``<client_objects>`` block goes into the
    conversation once, right after the user's message that starts a turn, and only
    when it differs from the newest page the model can see. Once saved it never moves
    or changes.

    Sent per model call instead (it used to be placed just before the current step,
    never saved), it sat somewhere else on every step. Two things depend on the
    request never changing behind its newest message:

    - Prompt caching reads a prefix only as it was written, so a block that moves
      re-sends what follows it.
    - Models that bind a thinking block's signature to everything before it (Claude
      Opus 5.6 on Bedrock) refuse the next request once anything in front of a signed
      block changed: "Invalid `signature` in `thinking` block … Content before this
      block was rewritten". An orchestrator turn that thought on step 2 and took a
      step 3 failed outright.

    Saved after the user's message it reads as context for their ask, not as a new ask
    (as a user message after tool results did: models re-sent a save the user had just
    refused). Nothing is saved on a resume (an approval, a client action's result):
    what changed on screen during a turn reaches the model in that action's result.

    "The newest page the model can see" is the last saved block after ``cutoff``
    (:func:`summarization_cutoff`: a block summarized away is no longer in the request),
    unless a client action reported a landed page after it — the model was told to act
    on that page, so the block is saved again even if unchanged (when the action landed
    back on the same screen, that is one identical block, placed safely). An empty
    ``text`` after a saved page, visible or summarized away, saves
    :data:`NO_PAGE_CONTEXT` once.

    Known gap: summarization that fires on a later step of a turn can cut the turn's
    block; the remaining steps of that turn see only the summary, and the next turn
    saves the block again. Saving it mid-turn would put a user message after tool
    results, which models read as a new ask.

    Returns None mid-turn, with no user message, or when nothing changed for the model.
    """
    if not at_turn_start(messages):
        return None
    visible = messages[cutoff:]
    last = next((i for i in range(len(visible) - 1, -1, -1) if is_embedded_context(visible[i])), None)
    if not text:
        if last is None:
            if not any(is_embedded_context(m) and m.content != NO_PAGE_CONTEXT for m in messages[:cutoff]):
                return None
        elif visible[last].content == NO_PAGE_CONTEXT and not any(_landed_on_a_page(m) for m in visible[last + 1 :]):
            return None
        text = NO_PAGE_CONTEXT
    elif last is not None and visible[last].content == text:
        if not any(_landed_on_a_page(m) for m in visible[last + 1 :]):
            return None
    return HumanMessage(content=text, additional_kwargs={EMBEDDED_CONTEXT_KEY: True})
