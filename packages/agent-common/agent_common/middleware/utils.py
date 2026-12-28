"""Utility functions for middleware."""

from typing import Any

from langchain_core.messages import AIMessage, AnyMessage, ContentBlock, HumanMessage, SystemMessage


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


def embedded_context_message(messages: list[AnyMessage], text: str) -> HumanMessage | None:
    """The page context to save into the conversation for this turn, or None.

    The on-screen ``<current_page>`` / ``<client_objects>`` block goes into the
    conversation once, right after the user's message that starts a turn, and only
    when it differs from the last one saved. Once saved it never moves or changes.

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
    Returns None mid-turn (a model call already followed the user's message), with no
    user message, or when the block is the one saved last.
    """
    for message in reversed(messages):
        if isinstance(message, AIMessage):
            return None
        if is_user_message(message):
            break
    else:
        return None
    previous = next((m for m in reversed(messages) if is_embedded_context(m)), None)
    if previous is not None and previous.content == text:
        return None
    return HumanMessage(content=text, additional_kwargs={EMBEDDED_CONTEXT_KEY: True})
