"""A front-door client's display name, read from its client ID metadata document."""

from __future__ import annotations

import httpx
import pytest
import respx

from console_backend.services import front_door_client_names as names

DOC = "https://chatgpt.com/oauth/client.json"


@pytest.fixture(autouse=True)
def _fresh_cache():
    names.clear_cache()
    yield
    names.clear_cache()


@pytest.mark.asyncio
@respx.mock
async def test_the_name_comes_from_the_document_and_is_cached():
    route = respx.get(DOC).mock(return_value=httpx.Response(200, json={"client_name": "  Chat\nGPT  "}))

    assert await names.front_door_client_name(DOC) == "Chat GPT"
    assert await names.front_door_client_name(DOC) == "Chat GPT"
    assert route.call_count == 1


@pytest.mark.asyncio
@respx.mock
async def test_a_plain_client_id_has_no_document():
    assert await names.front_door_client_name("front-door-cursor") is None
    assert await names.front_door_client_name("http://insecure.example.test/client.json") is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(404),
        httpx.Response(302, headers={"location": "https://elsewhere.example.test/"}),
        httpx.Response(200, text="not json"),
        httpx.Response(200, json=["a list"]),
        httpx.Response(200, json={"client_name": 7}),
        httpx.Response(200, json={"client_name": "   "}),
        httpx.Response(200, json={"client_name": "x", "pad": "y" * (65 * 1024)}),
    ],
)
async def test_an_unusable_document_gives_no_name(response):
    with respx.mock:
        respx.get(DOC).mock(return_value=response)
        assert await names.front_door_client_name(DOC) is None


@pytest.mark.asyncio
@respx.mock
async def test_an_unreachable_document_gives_no_name_and_is_not_retried_at_once():
    route = respx.get(DOC).mock(side_effect=httpx.ConnectTimeout("slow"))

    assert await names.front_door_client_name(DOC) is None
    assert await names.front_door_client_name(DOC) is None
    assert route.call_count == 1


@pytest.mark.asyncio
@respx.mock
async def test_a_long_name_is_cut():
    respx.get(DOC).mock(return_value=httpx.Response(200, json={"client_name": "n" * 500}))
    assert await names.front_door_client_name(DOC) == "n" * 100
