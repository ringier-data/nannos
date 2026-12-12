"""Gatana's servers for the MCP Servers page, read-only, with which Nannos groups may use them.

Everything is read with the calling admin's OWN Gatana login (the group page does the same);
there is no service identity. Per page load:

* ``GET /api/v1/mcp-servers`` once: the servers (slug, visibility, authorization);
* with group access, ``GET /api/v1/mcp-servers/access-preview?teamId=<team>`` once per Nannos
  group synced to Gatana (outbound SCIM sync state, as ``resolve_gateway_team_id``), at most
  ``concurrency`` at a time. Gatana answers with the ids of the servers that team may use;
  turned around, that is server -> [Nannos groups]. Never one call per server, and never
  ``/mcp-servers/{slug}/members`` (per-person detail is not part of the list).

So a page load costs ``1 + N`` Gatana requests for N synced groups, and nothing for the next
``ttl`` seconds: answers are cached per admin (a manual refresh bypasses the cache). A failed
read is not cached and never reads as "nothing": the server list says ``unauthorized`` (401/403)
or ``unreachable`` (anything else), and a failed access preview leaves every server's groups
unknown. Logs carry ids and statuses only, never a token or a body.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import Any

import httpx
from ringier_a2a_sdk.tools import GatanaGateway, GatewayServer

from ..models.mcp_server_admin import (
    GatanaReadStatus,
    GatanaServer,
    GatanaServerGroup,
    GatanaServerList,
    McpServerAuth,
)

logger = logging.getLogger(__name__)

#: ``() -> [(group id, group name, Gatana team id)]`` for every group synced to Gatana.
SyncedTeams = Callable[[], Awaitable[list[tuple[int, str, str]]]]


def map_authorization(raw: Any) -> McpServerAuth | None:
    """Gatana's ``authorization`` on the console's three labels, or ``None`` when unknown."""
    if not isinstance(raw, dict):
        return None
    method = raw.get("method")
    scope = raw.get("credentialsScope") or raw.get("credentials_scope")
    if method == "none":
        return "none"
    if scope == "user":
        return "user_login"
    if method in ("apikey", "oauth") and scope == "server":
        return "shared_key"
    return None


#: Said when an access preview is refused: a restrictive Gatana profile assigned to the admin, or to a
#: team they are in, narrows every token of theirs (the console's included) to the profile's servers.
RESTRICTED_HINT = (
    "A restrictive Gatana profile assigned to your account or one of your teams can narrow what your "
    "login may read: check the Assignments of each profile in Gatana."
)


def _failure(error: BaseException) -> str:
    """What went wrong, for the log: the HTTP status or the error's type, never a body."""
    if isinstance(error, httpx.HTTPStatusError):
        return f"HTTP {error.response.status_code}"
    return type(error).__name__


def _status_of(error: BaseException) -> tuple[GatanaReadStatus, str]:
    """``unauthorized`` for 401/403, else ``unreachable``, with a reason safe to show."""
    if isinstance(error, httpx.HTTPStatusError):
        code = error.response.status_code
        if code in (401, 403):
            return "unauthorized", f"Gatana refused the read (HTTP {code})."
        return "unreachable", f"Gatana answered HTTP {code}."
    if isinstance(error, httpx.TimeoutException):
        return "unreachable", "Gatana didn't answer in time."
    if isinstance(error, httpx.HTTPError):
        return "unreachable", "Gatana could not be reached."
    return "unreachable", f"Gatana could not be read ({type(error).__name__})."


class GatanaServerOverview:
    def __init__(
        self,
        *,
        synced_teams: SyncedTeams,
        ttl_seconds: float = 90.0,
        concurrency: int = 5,
        timeout_seconds: float = 15.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._synced_teams = synced_teams
        self._ttl = ttl_seconds
        self._concurrency = max(1, concurrency)
        self._timeout = timeout_seconds
        self._client = http_client
        self._cache: dict[tuple[str, bool], tuple[float, GatanaServerList]] = {}

    def forget(self, admin_id: str | None = None) -> None:
        if admin_id is None:
            self._cache.clear()
        else:
            for key in [k for k in self._cache if k[0] == admin_id]:
                del self._cache[key]

    async def read(
        self,
        *,
        admin_id: str,
        token_for: Callable[[], Awaitable[str]],
        gateway: GatanaGateway,
        access: bool,
        refresh: bool = False,
    ) -> GatanaServerList:
        """The overview for ``admin_id``; ``token_for`` mints their Gatana token (only on a miss)."""
        key = (admin_id, access)
        hit = self._cache.get(key)
        if hit is not None and not refresh and hit[0] > time.monotonic():
            return hit[1]
        try:
            token = await token_for()
        except Exception as e:  # noqa: BLE001 - no Gatana login for this admin: say so, fail nothing
            logger.info("No Gatana token for admin %s (%s)", admin_id, type(e).__name__)
            return GatanaServerList(
                available=False, status="unauthorized", detail="Your Gatana login couldn't be used. Sign in again."
            )
        result = await self._read(admin_id, token, gateway, access)
        if result.available and (not access or result.access_status == "ok"):
            self._cache[key] = (time.monotonic() + self._ttl, result)
        return result

    async def _get(self, url: str, token: str, params: dict[str, str] | None = None) -> Any:
        headers = {"Authorization": f"Bearer {token}"}
        if self._client is not None:
            response = await self._client.get(url, headers=headers, params=params, timeout=self._timeout)
        else:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                response = await client.get(url, headers=headers, params=params)
        response.raise_for_status()
        return response.json()

    async def _read(self, admin_id: str, token: str, gateway: GatanaGateway, access: bool) -> GatanaServerList:
        now = datetime.now(timezone.utc)
        try:
            listed: list[GatewayServer] = await gateway.list_servers_with_token(token)
        except Exception as e:  # noqa: BLE001 - reported as the read's status
            status, detail = _status_of(e)
            logger.warning("Gatana server list for admin %s failed: %s (%s)", admin_id, _failure(e), status)
            return GatanaServerList(available=False, status=status, detail=detail, fetched_at=now)

        groups_by_server: dict[str, list[GatanaServerGroup]] | None = None
        access_status: GatanaReadStatus | None = None
        access_detail: str | None = None
        synced = 0
        if access:
            groups_by_server, access_status, access_detail, synced = await self._access(admin_id, token, gateway)

        servers: list[GatanaServer] = []
        for server in sorted(listed, key=lambda s: s.slug):
            raw = dict(server.extra or {})
            server_id = str(raw.get("id") or "")
            servers.append(
                GatanaServer(
                    name=server.slug,
                    description=server.description,
                    visibility=server.visibility,
                    enabled=server.enabled,
                    auth=map_authorization(raw.get("authorization")),
                    groups=(
                        sorted(groups_by_server.get(server_id, []), key=lambda g: g.name.lower())
                        if groups_by_server is not None
                        else None
                    ),
                )
            )
        return GatanaServerList(
            available=True,
            status="ok",
            servers=servers,
            access_status=access_status,
            access_detail=access_detail,
            synced_groups=synced,
            fetched_at=now,
        )

    async def _access(
        self, admin_id: str, token: str, gateway: GatanaGateway
    ) -> tuple[dict[str, list[GatanaServerGroup]] | None, GatanaReadStatus, str | None, int]:
        """server id -> the synced Nannos groups whose team may use it, one preview per team."""
        try:
            teams = await self._synced_teams()
        except Exception as e:  # noqa: BLE001 - the server list still stands
            logger.warning("Groups synced to Gatana could not be read: %s", type(e).__name__)
            return None, "unreachable", "The groups synced to Gatana could not be read.", 0
        url = f"{gateway.servers_url}/access-preview"
        limit = asyncio.Semaphore(self._concurrency)

        async def preview(team_id: str) -> Any:
            async with limit:
                return await self._get(url, token, {"teamId": team_id})

        answers = await asyncio.gather(*(preview(team) for _gid, _name, team in teams), return_exceptions=True)
        failures = [a for a in answers if isinstance(a, BaseException)]
        if failures:
            # One team unread means any server's list could be short: all of them are unknown.
            status, detail = max((_status_of(f) for f in failures), key=lambda sd: sd[0] == "unauthorized")
            kinds = ", ".join(sorted({_failure(f) for f in failures}))
            if status == "unauthorized":
                refused = sum(1 for f in failures if _status_of(f)[0] == "unauthorized")
                detail = (
                    f"Gatana refused the access preview for {refused} of {len(teams)} synced groups "
                    f"({kinds}). {RESTRICTED_HINT}"
                )
            logger.warning(
                "Gatana access preview failed for %d of %d synced groups (admin %s): %s (%s)",
                len(failures),
                len(teams),
                admin_id,
                kinds,
                status,
            )
            for (group_id, _name, team_id), answer in zip(teams, answers, strict=True):
                if isinstance(answer, BaseException):
                    logger.warning(
                        "Gatana access preview failed for group %s (team %s): %s", group_id, team_id, _failure(answer)
                    )
            return None, status, detail, len(teams)
        by_server: dict[str, list[GatanaServerGroup]] = {}
        for (group_id, group_name, _team), answer in zip(teams, answers, strict=True):
            ids = answer.get("accessibleServerIds") if isinstance(answer, dict) else None
            for server_id in ids or []:
                by_server.setdefault(str(server_id), []).append(GatanaServerGroup(group_id=group_id, name=group_name))
        return by_server, "ok", None, len(teams)
