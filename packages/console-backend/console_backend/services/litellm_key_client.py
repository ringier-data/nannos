"""The LiteLLM proxy's public key API, for per-user tool-gateway keys (ADR-0018, Amendment 1).

console-backend already holds the proxy's master key (``model_gateway_service``); this
client uses it for four calls of the proxy's public (non-Enterprise) key API and one read:

* ``POST /key/generate`` — mint a user's key: ``user_id`` (the Nannos user id),
  ``models: ["no-default-models"]`` (no model at all), ``allowed_routes:
  ["mcp_inference_routes"]`` (the MCP data plane only, no management or info route), and
  the user's grant as ``object_permission``. ``/key/generate`` with a ``user_id`` creates
  no LiteLLM user row, and none is ever created here: a user row carrying an
  ``object_permission`` would narrow every key of that user.
* ``POST /key/update`` — re-project a changed grant onto the key (immediate from v1.111.1;
  bounded by the proxy's key-cache TTL on v1.103.0).
* ``POST /key/delete`` — revoke: the proxy refuses a deleted key on the next request.
  Rotation is generate-then-delete; ``/key/regenerate`` is Enterprise.
* ``GET /v1/mcp/server`` — the servers the proxy serves, by name and alias. The proxy
  silently drops names it does not know from an ``object_permission``, and an empty
  ``mcp_servers`` means "every server", so a grant is projected only onto names the proxy
  serves and an empty grant is the ``no-mcp-servers`` opt-out.

Never logged: a key, a request or response body (``/key/generate`` answers with the key).
Errors carry the route and status only.
"""

from __future__ import annotations

import logging
import time
from typing import Any

import httpx

from ..config import config

logger = logging.getLogger(__name__)

#: LiteLLM's sentinel for "this key may reach no MCP server" (an empty list means all).
NO_MCP_SERVERS = "no-mcp-servers"
#: LiteLLM's sentinel model name denying every model to a key (an empty list means all).
NO_DEFAULT_MODELS = "no-default-models"
#: LiteLLM's route group for the MCP data plane (/mcp, /mcp/..., /mcp-rest/tools/...).
MCP_INFERENCE_ROUTES = "mcp_inference_routes"

_SERVERS_TTL_S = 60.0


class LiteLLMProxyError(RuntimeError):
    """The proxy could not be reached or refused a key-API call. Carries no body."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class LiteLLMKeyClient:
    """The proxy's key API with the master key. One pooled client per process."""

    def __init__(self, base_url: str | None = None, master_key: str | None = None, timeout: float = 10.0) -> None:
        self._base_url = (base_url or config.model_gateway.url).rstrip("/")
        self._master_key = master_key if master_key is not None else config.model_gateway.master_key.get_secret_value()
        self._timeout = timeout
        self._client: httpx.AsyncClient | None = None
        self._servers_cache: tuple[float, frozenset[str]] | None = None

    @property
    def configured(self) -> bool:
        return bool(self._base_url and self._master_key)

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self._timeout)
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def admin_request(
        self, method: str, path: str, body: dict[str, Any] | None = None, *, headers: dict[str, str] | None = None
    ) -> Any:
        """Any proxy-admin call (the MCP server API, ``services/mcp_server_admin.py``). Extra
        ``headers`` (an upstream credential) never replace the master key."""
        return await self._call(method, path, body, extra_headers=headers)

    def forget_served_servers(self) -> None:
        """Drop the cached server list: a server was registered or removed."""
        self._servers_cache = None

    async def _call(
        self, method: str, path: str, body: dict[str, Any] | None = None, *, extra_headers: dict[str, str] | None = None
    ) -> Any:
        if not self.configured:
            raise LiteLLMProxyError("the LiteLLM proxy is not configured (LLM_GATEWAY_URL, LITELLM_MASTER_KEY)")
        headers = {**(extra_headers or {}), "Authorization": f"Bearer {self._master_key}"}
        try:
            response = await self._http().request(method, f"{self._base_url}{path}", json=body, headers=headers)
        except httpx.HTTPError as e:
            logger.warning("LiteLLM %s %s unreachable (%s)", method, path, type(e).__name__)
            raise LiteLLMProxyError(f"LiteLLM proxy unreachable ({type(e).__name__})") from None
        if response.status_code >= 400:
            # The body may echo the request (a key, a grant): status only.
            logger.warning("LiteLLM %s %s answered %s", method, path, response.status_code)
            raise LiteLLMProxyError(f"LiteLLM {path} answered {response.status_code}", response.status_code)
        try:
            return response.json() if response.content else {}
        except ValueError:
            raise LiteLLMProxyError(f"LiteLLM {path} answered with no JSON") from None

    async def served_servers(self, *, fresh: bool = False) -> frozenset[str]:
        """Every name and alias of the MCP servers the proxy serves (cached briefly)."""
        now = time.monotonic()
        if not fresh and self._servers_cache is not None and self._servers_cache[0] > now:
            return self._servers_cache[1]
        data = await self._call("GET", "/v1/mcp/server")
        rows = data if isinstance(data, list) else (data.get("data") or data.get("servers") or [])
        names: set[str] = set()
        for row in rows if isinstance(rows, list) else []:
            if isinstance(row, dict):
                for field in ("server_name", "alias"):
                    value = row.get(field)
                    if isinstance(value, str) and value:
                        names.add(value)
        served = frozenset(names)
        self._servers_cache = (now + _SERVERS_TTL_S, served)
        return served

    async def generate(
        self,
        *,
        user_id: str,
        key_alias: str,
        object_permission: dict[str, Any],
        duration_seconds: int | None = None,
    ) -> str:
        """Mint a key for ``user_id`` carrying ``object_permission``; returns the key. With
        ``duration_seconds`` the proxy refuses the key once that long has passed (its
        ``duration``); without, the key lives until it is deleted."""
        body: dict[str, Any] = {
            "user_id": user_id,
            "key_alias": key_alias,
            "models": [NO_DEFAULT_MODELS],
            "allowed_routes": [MCP_INFERENCE_ROUTES],
            "object_permission": object_permission,
            "metadata": {"nannos_purpose": "tool-gateway"},
        }
        if duration_seconds is not None:
            body["duration"] = f"{int(duration_seconds)}s"
        data = await self._call("POST", "/key/generate", body)
        key = data.get("key") if isinstance(data, dict) else None
        if not isinstance(key, str) or not key:
            raise LiteLLMProxyError("LiteLLM /key/generate returned no key")
        return key

    async def update(self, *, key: str, object_permission: dict[str, Any]) -> None:
        await self._call("POST", "/key/update", {"key": key, "object_permission": object_permission})

    async def delete(self, *, key: str) -> None:
        """Delete a key. A key the proxy no longer knows counts as deleted."""
        try:
            await self._call("POST", "/key/delete", {"keys": [key]})
        except LiteLLMProxyError as e:
            if e.status_code == 404:
                # An unknown key: it is gone either way.
                logger.info("LiteLLM /key/delete: key already gone (%s)", e.status_code)
                return
            raise
