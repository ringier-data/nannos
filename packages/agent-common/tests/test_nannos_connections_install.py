"""Installing the ``nannos`` upstream-credentials provider as the process default, and the
best-effort upstream headers a listing carries."""

from __future__ import annotations

import pytest
from ringier_a2a_sdk.auth.need_credentials import NeedCredentialsError
from ringier_a2a_sdk.tools import no_upstream_headers

from agent_common.core import tool_gateways
from agent_common.core.nannos_connections import NannosConnectionsProvider, UpstreamCredentialsError, install_from_env

NANNOS_FN = '[{"name": "direct", "servers": {"fn": "nannos"}}]'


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


class _User:
    subject_token = "h.e30.s"

    async def get(self, audience: str) -> str:
        return f"exchanged-{audience}"


@pytest.mark.asyncio
async def test_listing_carries_upstream_headers_but_never_fails_on_them():
    async def upstream(server, user_ctx):
        if server == "unconnected":
            from ringier_a2a_sdk.auth.need_credentials import NeedCredentials, NeedCredentialsReason

            raise NeedCredentialsError(
                NeedCredentials(server=server, reason=NeedCredentialsReason.NOT_CONNECTED, holder="nannos")
            )
        if server == "down":
            raise UpstreamCredentialsError("console-backend down")
        return {f"x-mcp-{server}-authorization": f"Bearer up-{server}", "x-litellm-api-key": "Bearer hijack"}

    headers = await tool_gateways.listing_upstream_headers(
        ["a", "unconnected", "down", "a"], upstream, _User(), taken={"X-LiteLLM-API-Key": "Bearer sk"}
    )
    assert headers == {"x-mcp-a-authorization": "Bearer up-a"}
    assert await tool_gateways.listing_upstream_headers(["a"], None, _User()) == {}
    # Gatana mode: the default provider adds nothing.
    assert await tool_gateways.listing_upstream_headers(["a"], no_upstream_headers, _User()) == {}
