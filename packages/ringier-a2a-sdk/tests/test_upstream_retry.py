"""Refresh and re-run once on a rejected Nannos-held token (ADR-0018 point 4, "Retry")."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest

from ringier_a2a_sdk.auth.need_credentials import (
    NeedCredentials,
    NeedCredentialsError,
    NeedCredentialsReason,
)
from ringier_a2a_sdk.tools import (
    Rejection,
    call_with_upstream_retry,
    no_upstream_headers,
    rejection_in_error,
    rejection_in_result,
)

MARKER = '{"errorCode": "credentials-rejected", "message": "the upstream said no"}'
PROXY_401 = "Error: upstream authentication required (HTTP 401)"


@dataclass
class Result:
    """Stands in for an MCP ``CallToolResult``."""

    content: Any
    isError: bool = False


@dataclass
class Provider:
    """A refreshable Contract-4 provider: one token per call to ``refresh``."""

    tokens: list[str] = field(default_factory=lambda: ["t-1", "t-2", "t-3"])
    refused: NeedCredentials | None = None
    refreshes: int = 0
    invalidated: int = 0

    async def __call__(self, server: str, user_ctx: Any) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.tokens[self.refreshes]}"}

    async def refresh(self, server: str, user_ctx: Any) -> dict[str, str]:
        if self.refused is not None:
            raise NeedCredentialsError(self.refused)
        self.refreshes += 1
        return await self(server, user_ctx)

    def invalidate(self, server: str, user_ctx: Any = None) -> None:
        self.invalidated += 1


def _attempts(*outcomes: Any):
    """An ``attempt`` that answers each call with the next outcome (raised if an exception)."""
    seen: list[dict[str, str]] = []
    pending = list(outcomes)

    async def attempt(headers: dict[str, str]) -> Any:
        seen.append(headers)
        outcome = pending.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    return attempt, seen


def _http_401() -> ExceptionGroup:
    request = httpx.Request("POST", "http://fn/mcp")
    error = httpx.HTTPStatusError("401", request=request, response=httpx.Response(401, request=request))
    return ExceptionGroup("unhandled errors in a TaskGroup", [error])


async def _call(attempt, provider, **kwargs):
    return await call_with_upstream_retry(
        attempt, server="fn", upstream_headers=provider, user_ctx=object(), tool="search", **kwargs
    )


@pytest.mark.asyncio
async def test_an_accepted_token_is_one_call():
    attempt, seen = _attempts(Result("ok"))
    provider = Provider()
    assert (await _call(attempt, provider)).content == "ok"
    assert seen == [{"Authorization": "Bearer t-1"}] and provider.refreshes == 0


@pytest.mark.asyncio
async def test_credentials_rejected_is_refreshed_and_re_run_once_whatever_the_tool():
    attempt, seen = _attempts(Result(MARKER, isError=True), Result("ok"))
    provider = Provider()
    assert (await _call(attempt, provider)).content == "ok"
    assert seen == [{"Authorization": "Bearer t-1"}, {"Authorization": "Bearer t-2"}]
    assert provider.refreshes == 1


@pytest.mark.asyncio
async def test_a_proxy_401_on_a_tool_that_may_have_acted_is_not_re_run():
    attempt, seen = _attempts(Result(PROXY_401, isError=True))
    provider = Provider()
    with pytest.raises(NeedCredentialsError) as exc:
        await _call(attempt, provider, annotations={"destructiveHint": True})
    need = exc.value.need_credentials
    assert (need.server, need.tool, need.reason, need.holder) == (
        "fn",
        "search",
        NeedCredentialsReason.REJECTED,
        "nannos",
    )
    assert len(seen) == 1 and provider.refreshes == 0
    # The token it was given is not offered again.
    assert provider.invalidated == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("annotations", [{"readOnlyHint": True}, {"idempotentHint": True}])
async def test_a_proxy_401_on_a_read_only_or_idempotent_tool_is_re_run(annotations):
    attempt, seen = _attempts(Result(PROXY_401, isError=True), Result("ok"))
    provider = Provider()
    assert (await _call(attempt, provider, annotations=annotations)).content == "ok"
    assert len(seen) == 2 and provider.refreshes == 1


@pytest.mark.asyncio
async def test_an_http_401_from_the_server_is_re_run_for_a_read_only_tool():
    attempt, seen = _attempts(_http_401(), Result("ok"))
    provider = Provider()
    assert (await _call(attempt, provider, annotations={"readOnlyHint": True})).content == "ok"
    assert len(seen) == 2


@pytest.mark.asyncio
async def test_an_http_401_on_an_unannotated_tool_is_rejected():
    attempt, seen = _attempts(_http_401())
    with pytest.raises(NeedCredentialsError) as exc:
        await _call(attempt, Provider())
    assert exc.value.need_credentials.reason is NeedCredentialsReason.REJECTED
    assert len(seen) == 1


@pytest.mark.asyncio
async def test_annotations_are_looked_up_only_when_a_rejection_needs_them():
    looked_up = []

    async def lookup():
        looked_up.append(True)
        return {"readOnlyHint": True}

    attempt, _ = _attempts(Result("ok"))
    await _call(attempt, Provider(), annotations=lookup)
    attempt, _ = _attempts(Result(MARKER, isError=True), Result("ok"))
    await _call(attempt, Provider(), annotations=lookup)
    assert looked_up == []

    attempt, _ = _attempts(Result(PROXY_401, isError=True), Result("ok"))
    assert (await _call(attempt, Provider(), annotations=lookup)).content == "ok"
    assert looked_up == [True]


@pytest.mark.asyncio
async def test_a_failed_annotation_lookup_means_not_safe():
    async def lookup():
        raise RuntimeError("gateway down")

    attempt, seen = _attempts(Result(PROXY_401, isError=True))
    with pytest.raises(NeedCredentialsError):
        await _call(attempt, Provider(), annotations=lookup)
    assert len(seen) == 1


@pytest.mark.asyncio
async def test_a_second_rejection_is_rejected_without_a_third_call():
    attempt, seen = _attempts(Result(MARKER, isError=True), Result(MARKER, isError=True))
    provider = Provider()
    with pytest.raises(NeedCredentialsError) as exc:
        await _call(attempt, provider)
    assert exc.value.need_credentials.reason is NeedCredentialsReason.REJECTED
    assert len(seen) == 2 and provider.refreshes == 1


@pytest.mark.asyncio
async def test_a_refresh_console_backend_refuses_is_its_need_credentials():
    expired = NeedCredentials(server="fn", reason=NeedCredentialsReason.EXPIRED, holder="nannos")
    attempt, seen = _attempts(Result(MARKER, isError=True))
    with pytest.raises(NeedCredentialsError) as exc:
        await _call(attempt, Provider(refused=expired))
    assert exc.value.need_credentials.reason is NeedCredentialsReason.EXPIRED
    assert len(seen) == 1


@pytest.mark.asyncio
async def test_a_server_whose_logins_nannos_does_not_hold_is_answered_as_before():
    """Gatana mode: no upstream headers, so a gateway's own refusal is passed through."""
    attempt, seen = _attempts(Result(MARKER, isError=True))
    result = await _call(attempt, no_upstream_headers)
    assert result.isError and seen == [{}]

    attempt, _ = _attempts(_http_401())
    with pytest.raises(ExceptionGroup):
        await _call(attempt, no_upstream_headers)


@pytest.mark.asyncio
async def test_an_unrelated_error_is_raised_as_is():
    attempt, seen = _attempts(RuntimeError("boom"))
    with pytest.raises(RuntimeError, match="boom"):
        await _call(attempt, Provider())
    assert len(seen) == 1


@pytest.mark.asyncio
async def test_not_connected_before_the_call_never_calls():
    class NotConnected(Provider):
        async def __call__(self, server, user_ctx):
            raise NeedCredentialsError(
                NeedCredentials(server=server, reason=NeedCredentialsReason.NOT_CONNECTED, holder="nannos")
            )

    attempt, seen = _attempts()
    with pytest.raises(NeedCredentialsError):
        await _call(attempt, NotConnected())
    assert seen == []


def test_only_error_results_are_read():
    assert rejection_in_result(MARKER, is_error=True) is Rejection.MARKER
    assert rejection_in_result([{"type": "text", "text": PROXY_401}], is_error=True) is Rejection.PROXY_401
    assert rejection_in_result({"output": PROXY_401}, is_error=True) is Rejection.PROXY_401
    assert rejection_in_result({"errorCode": "credentials-rejected"}, is_error=True) is Rejection.MARKER
    # Business data quoting the phrases, and a 403 (a permission a refresh will not add).
    assert rejection_in_result(MARKER, is_error=False) is None
    assert rejection_in_result("upstream authentication required (HTTP 403)", is_error=True) is None
    assert rejection_in_result("the word credentials-rejected in prose", is_error=True) is None


def test_errors_are_searched_through_exception_groups():
    assert rejection_in_error(_http_401()) is Rejection.HTTP_401
    assert rejection_in_error(RuntimeError(PROXY_401)) is Rejection.PROXY_401
    need = NeedCredentials(server="fn", reason=NeedCredentialsReason.REJECTED, holder="nannos")
    assert rejection_in_error(NeedCredentialsError(need)) is None
    request = httpx.Request("POST", "http://fn/mcp")
    forbidden = httpx.HTTPStatusError("403", request=request, response=httpx.Response(403, request=request))
    assert rejection_in_error(forbidden) is None
