"""The ``nannos`` upstream-credentials provider (ADR-0018 Contract 4)."""

from __future__ import annotations

import base64
import json

import httpx
import pytest
from ringier_a2a_sdk.auth.need_credentials import NeedCredentialsError, detect_need_credentials
from ringier_a2a_sdk.tools import build_gateways, no_upstream_headers

from agent_common.core import tool_gateways
from agent_common.core.nannos_connections import (
    NannosConnectionsProvider,
    UpstreamCredentialsError,
    install_from_env,
)

DIRECT = '[{"slug":"fn","url":"http://fn/mcp"},{"slug":"web","url":"http://web/mcp"}]'
NANNOS_FN = '[{"name": "direct", "servers": {"fn": "nannos"}}]'


def _jwt(sub: str) -> str:
    payload = base64.urlsafe_b64encode(json.dumps({"sub": sub}).encode()).decode().rstrip("=")
    return f"h.{payload}.s"


class _User:
    """What the tool interceptors pass as ``user_ctx``: a ``UserTokenProvider``."""

    def __init__(self, sub: str):
        self.subject_token = _jwt(sub)
        self.audiences: list[str] = []

    async def get(self, audience: str) -> str:
        self.audiences.append(audience)
        return f"exchanged-{audience}"


def _provider(handler, *, holders: str = NANNOS_FN) -> tuple[NannosConnectionsProvider, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(record))
    provider = NannosConnectionsProvider(
        console_backend_url="http://console-backend/",
        console_audience="agent-console",
        gateways=build_gateways(names=holders, direct_servers=DIRECT),
        http_client=client,
    )
    return provider, seen


def _ok(token: str = "up-1", expires_in: int = 3600):
    return lambda request: httpx.Response(200, json={"access_token": token, "expires_in": expires_in})


@pytest.mark.asyncio
async def test_a_nannos_held_server_gets_the_token_the_way_its_gateway_forwards_it():
    provider, seen = _provider(_ok())
    user = _User("u-1")
    assert await provider("fn", user) == {"Authorization": "Bearer up-1"}
    [request] = seen
    assert request.url == "http://console-backend/api/v1/connections/fn/access-token"
    # The user's own token, exchanged for console-backend's audience by this service.
    assert request.headers["authorization"] == "Bearer exchanged-agent-console"
    assert user.audiences == ["agent-console"]


@pytest.mark.asyncio
async def test_other_servers_get_nothing_and_cost_no_call():
    provider, seen = _provider(_ok())
    assert await provider("web", _User("u-1")) == {}
    assert await provider("github", _User("u-1")) == {}
    assert seen == []


@pytest.mark.asyncio
async def test_the_token_is_cached_per_user_and_server_until_near_expiry():
    provider, seen = _provider(_ok(expires_in=3600))
    alice, bob = _User("alice"), _User("bob")
    await provider("fn", alice)
    await provider("fn", alice)
    await provider("fn", bob)
    assert len(seen) == 2  # one hand-out (one audit row) per user, not per call

    provider.invalidate("fn", alice)
    await provider("fn", alice)
    assert len(seen) == 3


@pytest.mark.asyncio
async def test_a_token_about_to_expire_is_not_reused():
    provider, seen = _provider(_ok(expires_in=30))  # inside the 60 s margin
    user = _User("u")
    await provider("fn", user)
    await provider("fn", user)
    assert len(seen) == 2


@pytest.mark.asyncio
async def test_a_token_of_unknown_lifetime_is_not_cached():
    provider, seen = _provider(lambda r: httpx.Response(200, json={"access_token": "t"}))
    user = _User("u")
    await provider("fn", user)
    await provider("fn", user)
    assert len(seen) == 2


@pytest.mark.asyncio
async def test_a_409_is_need_credentials():
    body = {
        "server": "fn",
        "reason": "expired",
        "holder": "nannos",
        "connect_url": "https://console/api/v1/connections/fn/authorize",
        "message": "Your fn connection has expired.",
    }
    provider, _ = _provider(lambda r: httpx.Response(409, json=body))
    with pytest.raises(NeedCredentialsError) as exc:
        await provider("fn", _User("u"))
    assert exc.value.need_credentials.connect_url == body["connect_url"]
    # Readable back from the text a tool node flattens the error into.
    found = detect_need_credentials(str(exc.value))
    assert (found.server, found.reason.value) == ("fn", "expired")


@pytest.mark.asyncio
async def test_an_unreadable_409_still_asks_the_user_to_connect():
    provider, _ = _provider(lambda r: httpx.Response(409, text="nope"))
    with pytest.raises(NeedCredentialsError) as exc:
        await provider("fn", _User("u"))
    assert (exc.value.need_credentials.server, exc.value.need_credentials.holder) == ("fn", "nannos")


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [404, 502, 401])
async def test_other_answers_are_errors_without_the_body(status):
    provider, _ = _provider(lambda r: httpx.Response(status, json={"detail": "secret-ish"}))
    with pytest.raises(UpstreamCredentialsError) as exc:
        await provider("fn", _User("u"))
    assert str(status) in str(exc.value) and "secret-ish" not in str(exc.value)


@pytest.mark.asyncio
async def test_without_a_user_there_is_nothing_to_fetch_with():
    provider, seen = _provider(_ok())
    with pytest.raises(UpstreamCredentialsError):
        await provider("fn", None)
    assert seen == []


def test_install_only_when_a_server_is_nannos_held(monkeypatch):
    monkeypatch.setattr(tool_gateways, "_default_upstream_headers", None)
    monkeypatch.setenv("CONSOLE_BACKEND_URL", "http://console-backend")
    monkeypatch.delenv("TOOL_GATEWAYS", raising=False)
    assert install_from_env() is None
    assert tool_gateways.default_upstream_headers() is no_upstream_headers

    monkeypatch.setenv("TOOL_GATEWAYS", "gatana,direct")
    assert install_from_env() is None

    monkeypatch.setenv("TOOL_GATEWAYS", "[not json")
    assert install_from_env() is None

    monkeypatch.setenv("TOOL_GATEWAYS", NANNOS_FN)
    provider = install_from_env()
    assert isinstance(provider, NannosConnectionsProvider)
    assert tool_gateways.default_upstream_headers() is provider
