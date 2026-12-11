"""The trade of a front-door token at console-backend, and the per-audience exchanges."""

from __future__ import annotations

import asyncio
import contextlib
import socket
import time

import httpx
import jwt
import pytest
import respx
import uvicorn
from ringier_a2a_sdk.oauth import OidcOAuth2Client
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from tests.conftest import ISSUER
from tests.harness import CONSOLE, TRADE_URL, FakeOAuth, Users, front_door_token
from tool_gateway import identity
from tool_gateway.identity import Exchanger, FrontDoorTrade, GatewayIdentityRefused, IdentityRefusal


def _trade(oauth=None, **kwargs) -> FrontDoorTrade:
    oauth = oauth or FakeOAuth()
    return FrontDoorTrade(
        console_backend_url=CONSOLE,
        console_audience="agent-console",
        oauth=oauth,
        exchanger=Exchanger(oauth=oauth),
        sign_in_url=f"{CONSOLE}/api/v1/auth/login",
        **kwargs,
    )


async def test_a_trade_is_reused_per_user_and_app_for_at_most_five_minutes(monkeypatch):
    """ChatGPT sends a new front-door token with every request: the trade is reused for the
    verified token's user and app, never longer than TRADE_REUSE_MAX_S."""
    users = Users()
    trade = _trade()
    token_a, token_b = front_door_token(), front_door_token(jti="other")
    other_app = front_door_token(azp="https://claude.ai/oauth/claude-code-client-metadata")
    with respx.mock() as router:
        route = router.post(TRADE_URL).mock(side_effect=users.answer)
        first = await trade.identity(token_a)
        again = await trade.identity(token_b)  # a new token of the same user and app
        assert route.call_count == 1
        await trade.identity(other_app)  # another app of the same user trades on its own
        assert route.call_count == 2
        assert first.user_id == again.user_id == "user-a"
        # After TRADE_REUSE_MAX_S (the minted token lives longer), the trade is made again.
        now = time.time()
        monkeypatch.setattr(identity.time, "time", lambda: now + identity.TRADE_REUSE_MAX_S + 1)
        await trade.identity(token_a)
        assert route.call_count == 3
    # The body is the front-door token, unchanged; the caller the gateway itself.
    sent = route.calls[0].request
    assert sent.headers["authorization"] == "Bearer cc-token"
    assert '"token"' in sent.content.decode()


async def test_parallel_requests_of_one_token_trade_once():
    import asyncio

    users = Users()
    trade = _trade()
    token = front_door_token()
    with respx.mock() as router:
        route = router.post(TRADE_URL).mock(side_effect=users.answer)
        results = await asyncio.gather(*(trade.identity(token) for _ in range(5)))
    assert route.call_count == 1 and {r.user_id for r in results} == {"user-a"}


@pytest.mark.parametrize(
    "status, body, expected",
    [
        (
            409,
            {"code": "sign_in_required", "message": "Sign in once: https://c/login"},
            "Sign in once: https://c/login",
        ),
        (404, {"code": "user_unknown", "message": "Sign in to Nannos once."}, "Sign in to Nannos once."),
        (403, {"code": "user_inactive", "message": "Your Nannos account is suspended."}, "suspended"),
        (401, {"code": "invalid_front_door_token", "message": "Sign in again."}, "Sign in again."),
        (502, {"code": "identity_provider_unavailable", "message": "Try again shortly."}, "Try again shortly."),
        (409, {"code": "sign_in_required"}, f"{CONSOLE}/api/v1/auth/login"),
        (403, {"code": "caller_forbidden", "message": "client tool-gateway may not"}, "could not reach its console"),
        (500, {"detail": "boom"}, "could not reach its console"),
    ],
)
async def test_refusals_carry_console_backends_message_and_are_not_cached(status, body, expected):
    trade = _trade()
    with respx.mock() as router:
        route = router.post(TRADE_URL).mock(return_value=httpx.Response(status, json=body))
        for _ in range(2):
            with pytest.raises(IdentityRefusal) as refused:
                await trade.identity(front_door_token())
            assert expected in refused.value.message
    assert route.call_count == 2


async def test_exchanges_are_cached_per_user_and_audience():
    oauth = FakeOAuth()
    exchanger = Exchanger(oauth=oauth)
    subject = jwt.encode({"sub": "s", "exp": int(time.time()) + 300}, "k" * 32, algorithm="HS256")
    a1 = await exchanger.exchange("u", subject, "agent-console")
    a2 = await exchanger.exchange("u", subject, "agent-console")
    g = await exchanger.exchange("u", subject, "gatana")
    assert a1 == a2 and a1 != g
    assert oauth.exchanges == [("s", "agent-console"), ("s", "gatana")]


async def test_a_refused_exchange_is_remembered_and_logged_once(caplog):
    oauth = FakeOAuth(refused={"gatana"})
    exchanger = Exchanger(oauth=oauth)
    subject = jwt.encode({"sub": "s", "exp": int(time.time()) + 300}, "k" * 32, algorithm="HS256")
    for user in ("u1", "u1", "u2"):
        with pytest.raises(GatewayIdentityRefused):
            await exchanger.exchange(user, subject, "gatana")
    assert oauth.exchanges == [("s", "gatana"), ("s", "gatana")]  # u1 once (remembered), u2 once
    assert len([r for r in caplog.records if "refused to exchange" in r.getMessage()]) == 1
    assert subject not in caplog.text


@contextlib.asynccontextmanager
async def _token_endpoint(seen: list[dict]):
    """A real HTTP token endpoint on loopback: the SDK's OAuth client (Authlib) speaks httpx2,
    which respx does not intercept."""

    async def token(request: Request) -> JSONResponse:
        form = dict(await request.form())
        seen.append(form)
        if form["grant_type"] == "client_credentials":
            return JSONResponse({"access_token": "cc-token", "expires_in": 300, "token_type": "Bearer"})
        exchanged = jwt.encode({"sub": "sub-a", "aud": form["audience"], "exp": int(time.time()) + 300}, "k" * 32)
        return JSONResponse({"access_token": exchanged, "expires_in": 300, "token_type": "Bearer"})

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(Starlette(routes=[Route("/token", token, methods=["POST"])]), log_level="warning")
    )
    task = asyncio.create_task(server.serve(sockets=[sock]))
    while not server.started:
        await asyncio.sleep(0.01)
    try:
        yield f"http://127.0.0.1:{port}/token"
    finally:
        server.should_exit = True
        await task


async def test_the_sdk_oauth_client_trades_and_exchanges_as_tool_gateway():
    """The real OAuth client against a token endpoint: client credentials for the trade,
    RFC 8693 for the exchange, both as client ``tool-gateway`` with its secret."""
    oauth = OidcOAuth2Client(client_id="tool-gateway", client_secret="tg-secret", issuer=ISSUER)
    seen: list[dict] = []
    users = Users()
    trade = _trade(oauth=oauth)
    async with _token_endpoint(seen) as token_url:
        with respx.mock(assert_all_called=False) as router:
            router.route(host="127.0.0.1").pass_through()
            router.get(f"{ISSUER}/.well-known/openid-configuration").mock(
                return_value=httpx.Response(200, json={"issuer": ISSUER, "token_endpoint": token_url})
            )
            router.post(TRADE_URL).mock(side_effect=users.answer)
            user = await trade.identity(front_door_token())
            console_token = await user.get("agent-console")
        await oauth.close()
    assert jwt.decode(console_token, options={"verify_signature": False})["aud"] == "agent-console"
    assert [s["grant_type"] for s in seen] == ["client_credentials", "urn:ietf:params:oauth:grant-type:token-exchange"]
    assert all(s["client_id"] == "tool-gateway" and s["client_secret"] == "tg-secret" for s in seen)
    assert seen[1]["audience"] == "agent-console"
    assert seen[1]["subject_token"] == user.subject_token
