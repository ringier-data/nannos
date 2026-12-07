"""Reading the tool-gateway's tool-call log (ADR-0018 Amendment 10) for the console.

The log is the gateway's own data, served by ``GET {TOOL_GATEWAY_URL}/api/v1/tool-calls`` to a
client-credentials token of an allowed reader whose audience names the gateway. console-backend
reads it as itself: its own client-credentials grant, naming the optional client scope
(``TOOL_GATEWAY_SCOPE``) that adds the gateway's audience, so none of its other tokens change.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any

import httpx

logger = logging.getLogger(__name__)

_TOKEN_ENDPOINT_SUFFIX = "/protocol/openid-connect/token"
#: A token is renewed this long before it expires.
_LEEWAY_SECONDS = 30.0


class ToolCallLogUnavailable(Exception):
    """The gateway (or the identity provider, for the token to reach it) cannot be reached."""


@dataclass(frozen=True)
class ToolCallLogAnswer:
    """The gateway's answer, passed on as is."""

    status_code: int
    body: Any


class ToolCallLogClient:
    def __init__(
        self,
        *,
        base_url: str,
        issuer: str,
        client_id: str,
        client_secret: str,
        scope: str,
        timeout_seconds: float = 15.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._token_endpoint = issuer.rstrip("/") + _TOKEN_ENDPOINT_SUFFIX
        self._client_id = client_id
        self._client_secret = client_secret
        self._scope = scope
        self._timeout = timeout_seconds
        self._transport = transport
        self._token: str | None = None
        self._token_expires_at = 0.0
        self._lock = asyncio.Lock()

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=self._timeout, transport=self._transport)

    async def _access_token(self) -> str:
        """console-backend's own client-credentials token with the gateway's scope, reused until
        shortly before it expires."""
        async with self._lock:
            if self._token is not None and time.monotonic() < self._token_expires_at:
                return self._token
            try:
                async with self._client() as client:
                    response = await client.post(
                        self._token_endpoint,
                        data={
                            "grant_type": "client_credentials",
                            "client_id": self._client_id,
                            "client_secret": self._client_secret,
                            "scope": self._scope,
                        },
                    )
                response.raise_for_status()
                data = response.json()
                token = str(data["access_token"])
            except (httpx.HTTPError, ValueError, KeyError) as e:
                logger.warning("Tool-call log: no client-credentials token for the gateway (%s)", type(e).__name__)
                raise ToolCallLogUnavailable("The identity provider did not issue a token for the gateway") from None
            self._token = token
            self._token_expires_at = time.monotonic() + float(data.get("expires_in") or 60) - _LEEWAY_SECONDS
            return token

    def _forget_token(self) -> None:
        self._token = None
        self._token_expires_at = 0.0

    async def list_tool_calls(self, query: list[tuple[str, str]]) -> ToolCallLogAnswer:
        """``GET /api/v1/tool-calls`` with *query* as given. A 401 renews the token once."""
        return await self._get("/api/v1/tool-calls", query)

    async def facets(self, query: list[tuple[str, str]]) -> ToolCallLogAnswer:
        """``GET /api/v1/tool-calls/facets``: the values the filters can take."""
        return await self._get("/api/v1/tool-calls/facets", query)

    async def _get(self, path: str, query: list[tuple[str, str]]) -> ToolCallLogAnswer:
        for attempt in (1, 2):
            token = await self._access_token()
            try:
                async with self._client() as client:
                    response = await client.get(
                        f"{self.base_url}{path}",
                        params=query,
                        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                    )
            except httpx.HTTPError as e:
                logger.warning("Tool-call log: the gateway is unreachable (%s)", type(e).__name__)
                raise ToolCallLogUnavailable("The tool-gateway is unreachable") from None
            if response.status_code == 401 and attempt == 1:
                self._forget_token()
                continue
            if response.status_code >= 500 or response.status_code in (401, 403):
                logger.warning("Tool-call log: the gateway answered %s", response.status_code)
                raise ToolCallLogUnavailable(f"The tool-gateway answered {response.status_code}")
            try:
                body = response.json()
            except ValueError:
                logger.warning("Tool-call log: the gateway's answer is not JSON (%s)", response.status_code)
                raise ToolCallLogUnavailable("The tool-gateway's answer is not JSON") from None
            return ToolCallLogAnswer(status_code=response.status_code, body=body)
        raise ToolCallLogUnavailable("The tool-gateway refused console-backend's token")  # pragma: no cover
