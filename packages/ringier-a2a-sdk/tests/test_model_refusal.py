"""The refusal category is read off a ``ModelRefusalError`` without the refusal text."""

from langchain_core.exceptions import ModelRefusalError
from langchain_core.messages import AIMessage

from ringier_a2a_sdk.utils.model_refusal import refusal_category


def test_the_refusal_category_is_read_without_the_refusal_text():
    refused = AIMessage(content=[{"type": "refusal", "refusal": "secret words", "extras": {"category": "cyber"}}])

    assert refusal_category(ModelRefusalError("x", raw_message=refused)) == "cyber"


def test_no_category_without_a_refusal_block_or_raw_message():
    assert refusal_category(ModelRefusalError("x")) is None
    assert refusal_category(ModelRefusalError("x", raw_message=AIMessage(content=[{"type": "refusal"}]))) is None
