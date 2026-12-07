"""The MCP front door for outside chat clients (ADR-0018 point 9).

ChatGPT, claude.ai and other MCP clients sign the user in at the identity provider and call
the front door (``https://mcp.<env domain>/mcp``) with that token. This service decides what they see and runs their
calls; ``routers/front_door_mcp.py`` speaks MCP and OAuth.

* **Who.** The token names the user (``sub``) and the OAuth client (``azp``). The client is
  matched to a profile (``front_door_clients``): by exact client id, or, for a dynamically
  registered client whose id is random, by the redirect URIs registered on it, read from
  the identity provider. No match, no tools.
* **What.** ``tools/list`` is the user's own gateway tools, listed through the tool-gateway
  seam exactly as the console lists them (so the user's access policy applies), narrowed to
  the profile's selectors and to the tools whose risk is below the profile's ceiling.
* **How.** A call goes to the gateway serving the tool, as the user. The user is identified
  to the gateway with a token minted from their vaulted offline token (the scheduler's
  path, ADR-0011), never with the outside client's token, which is for the front door
  alone. A server whose connections Nannos holds gets the user's upstream access token
  (Contract 4's header); a missing connection is a tool error with the connect link.
* **Risk.** An outside client has no Nannos approval card, so the risk gate cannot ask:
  a tool at or above the profile's ceiling (at most the agents' approval threshold) is
  neither listed nor callable. A tool nobody has scored yet is estimated conservatively
  from its name, as the agents' scorer does when its model is unavailable; an upstream
  annotation can raise that estimate but never lower it.
* **Annotations.** What a client is told about a tool (``readOnlyHint``,
  ``destructiveHint``) is Nannos's own knowledge, never the upstream's hints passed on:
  read-only when its risk is below :data:`READ_ONLY_CUT` (a console tool: when its route
  only reads), otherwise neither read-only nor known to be safe.
* **Record.** Every call, refused or not, is an audit record (``tool_call``, argument names
  only) and every forwarded call a usage row (service ``front_door``).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

import httpx
import mcp.types as mcp_types
from ringier_a2a_sdk.auth.need_credentials import (
    HOLDER_NANNOS,
    NeedCredentials,
    NeedCredentialsError,
    NeedCredentialsReason,
    detect_need_credentials,
)
from ringier_a2a_sdk.tools import GatewayRegistry, ToolGateway, ToolRef, call_with_upstream_retry, sanitize_tool_name
from ringier_a2a_sdk.utils.http_pool import LazyClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import config
from ..models.audit import AuditAction, AuditEntityType
from ..models.connection import AccessTokenRequest
from ..models.front_door import (
    DEFAULT_RISK_CEILING,
    FrontDoorClient,
    FrontDoorClientCreate,
    FrontDoorClientUpdate,
    FrontDoorProfile,
    FrontDoorProfileCreate,
    FrontDoorProfileUpdate,
    selector_matches,
)
from ..models.user import User
from ..repositories.front_door_repository import FrontDoorClientRepository, FrontDoorProfileRepository
from .audit_service import AuditService
from .front_door_console import CONSOLE_SERVER, front_door_console_name
from .mcp_tool_client import GatewayError, parse_envelope

logger = logging.getLogger(__name__)

#: The usage service a front-door call is recorded under.
USAGE_SERVICE = "front_door"
#: Its billing unit: one forwarded tool call. Priced by no rate card (cost 0).
USAGE_UNIT = "tool_calls"
#: Longest tool name served (the MCP specification's limit; the shortest is one character).
_MAX_TOOL_NAME = 128
#: Below this risk a tool is announced ``readOnlyHint``: the read-only cut the default
#: profile ceiling and the console's one-off invoke use.
READ_ONLY_CUT = DEFAULT_RISK_CEILING
#: The ``_meta`` key of a tool error carrying Contract 2's ``NeedCredentials``. Not
#: ``structuredContent``, which must match the tool's own output schema when it has one.
NEED_CREDENTIALS_META_KEY = "nannos/need_credentials"
#: Characters of an upstream error message passed on to the client.
_MAX_ERROR_TEXT = 500

# --- risk estimate for a tool nobody has scored (mirrors agent-common's scorer fallback) ---
_READ_NAME_RE = re.compile(r"^(get|list|search|read|fetch|describe|find|query|count)(_|[A-Z]|$)")
_DESTRUCTIVE_WORDS = ("delete", "remove", "drop", "destroy")
_DANGEROUS_WORDS = ("kill", "exec", "execute", "run")
_WRITE_WORDS = ("create", "update", "put", "post", "write", "send", "modify", "set", "patch", "publish")
_READ_HTTP_METHODS = ("GET ", "HEAD ", "OPTIONS ")
_READ_SCORE = 0.3
_WRITE_SCORE = 0.6
_UNKNOWN_SCORE = 0.7
_DESTRUCTIVE_FLOOR = 0.9
_DANGEROUS_SCORE = 0.95


class FrontDoorRefusal(Exception):
    """The caller cannot be served at all; ``message`` says why and what to do."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class FrontDoorUnknownTool(Exception):
    """``tools/call`` named a tool the caller is not listed (already recorded): a protocol
    error for the client (``-32602``), not a tool result."""


@dataclass(frozen=True, slots=True)
class ResolvedClient:
    """An outside client's rule and the profile it gets."""

    rule_id: int
    display_name: str
    profile_id: int
    profile_name: str
    tools: tuple[str, ...]
    risk_ceiling: float


@dataclass(frozen=True, slots=True)
class FrontDoorCaller:
    """Who is calling: the user, the OAuth client the token was issued to, and its profile."""

    user: User
    oauth_client_id: str
    client: ResolvedClient | None


@dataclass(frozen=True, slots=True)
class ListedTool:
    """A tool served by the front door to one caller."""

    name: str
    ref: ToolRef
    #: None for a console tool (it runs in process, not through a gateway).
    gateway: ToolGateway | None
    raw: dict[str, Any]
    risk: float
    risk_known: bool
    #: Set for a connect stand-in: the server the user must connect first (no real tool).
    connect_first: NeedCredentials | None = None
    #: A console tool (``services.front_door_console``), run in process as the user.
    console: bool = False
    #: Nannos knows the tool only reads (see :meth:`annotations`).
    read_only: bool = False

    def annotations(self) -> mcp_types.ToolAnnotations:
        """The hints the client gets, from Nannos's own knowledge: read-only (and so not
        destructive) when Nannos knows it reads, else not read-only and possibly
        destructive (the specification's defaults, stated). The upstream's own hints are
        never passed on: a client may skip asking the user for a tool marked read-only."""
        if self.read_only:
            return mcp_types.ToolAnnotations(read_only_hint=True, destructive_hint=False)
        return mcp_types.ToolAnnotations(read_only_hint=False, destructive_hint=True)

    def as_mcp(self) -> mcp_types.Tool:
        return mcp_types.Tool(
            name=self.name,
            title=self.raw.get("title") or None,
            description=self.raw.get("description"),
            input_schema=self.raw.get("inputSchema") or {"type": "object"},
            output_schema=self.raw.get("outputSchema") or None,
            annotations=self.annotations(),
        )


@dataclass
class _Cached:
    value: Any
    expires: float


@dataclass
class _TtlCache:
    """A small per-process cache with absolute expiry; bounded by evicting expired entries."""

    max_entries: int = 2048
    _entries: dict[Any, _Cached] = field(default_factory=dict)

    def get(self, key: Any) -> Any:
        hit = self._entries.get(key)
        if hit is None:
            return None
        if hit.expires <= time.monotonic():
            self._entries.pop(key, None)
            return None
        return hit.value

    def put(self, key: Any, value: Any, ttl: float) -> None:
        if ttl <= 0:
            return
        if len(self._entries) >= self.max_entries:
            now = time.monotonic()
            for stale in [k for k, v in self._entries.items() if v.expires <= now]:
                self._entries.pop(stale, None)
            if len(self._entries) >= self.max_entries:
                self._entries.pop(next(iter(self._entries)))
        self._entries[key] = _Cached(value, time.monotonic() + ttl)

    def clear(self) -> None:
        self._entries.clear()


def front_door_tool_name(ref: ToolRef) -> str:
    """The name an outside client sees for ``ref``: ``<server>_<tool>`` in exposed form.

    Always server-prefixed, whatever gateway serves the tool, so two servers' tools of the
    same name never collide in one client.
    """
    return sanitize_tool_name(f"{ref.server}_{ref.tool}")


def _pattern_ceiling(risk_factors: Any) -> float:
    """The highest score any argument pattern of a recorded risk profile can reach."""
    highest = 0.0
    if not isinstance(risk_factors, dict):
        return highest
    for profile in risk_factors.values():
        if not isinstance(profile, dict):
            continue
        for score in (profile.get("risky_values") or {}).values():
            if isinstance(score, (int, float)):
                highest = max(highest, float(score))
        contribution = profile.get("default_contribution")
        if isinstance(contribution, (int, float)):
            highest = max(highest, float(contribution))
    return highest


def estimate_risk(
    ref: ToolRef, raw: dict[str, Any], recorded: dict[str, Any] | None, *, read_only: bool = False
) -> tuple[float, bool]:
    """The risk the front door assumes for ``ref``, and whether it was recorded.

    Recorded: the worst the agents' risk record allows for ANY arguments — its base score or
    any argument pattern's — because the front door decides once for every call, with no
    card to fall back on. Unrecorded: an estimate that errs towards "write", as agent-common's
    scorer does when its model is unavailable; a read is believed only from what Nannos
    knows (``read_only``: a console route that only reads), a read-only HTTP method in its
    description, or a read verb in its name — never from the upstream's ``readOnlyHint``.
    A destructive name or the upstream's ``destructiveHint`` floors either at 0.9: an
    upstream hint may make the estimate stricter, never laxer.
    """
    annotations = raw.get("annotations") if isinstance(raw.get("annotations"), dict) else {}
    lowered = ref.tool.lower()
    if recorded is not None and recorded.get("base_score") is not None:
        score = max(float(recorded["base_score"]), _pattern_ceiling(recorded.get("risk_factors")))
        known = True
    else:
        known = False
        description = str(raw.get("description") or "").lstrip().upper()
        if any(word in lowered for word in _DANGEROUS_WORDS + _DESTRUCTIVE_WORDS):
            score = _DANGEROUS_SCORE
        elif read_only or description.startswith(_READ_HTTP_METHODS):
            score = _READ_SCORE
        elif _READ_NAME_RE.match(ref.tool):
            score = _READ_SCORE
        elif any(word in lowered for word in _WRITE_WORDS):
            score = _WRITE_SCORE
        else:
            score = _UNKNOWN_SCORE
    if any(word in lowered for word in _DESTRUCTIVE_WORDS) or annotations.get("destructiveHint") is True:
        score = max(score, _DESTRUCTIVE_FLOOR)
    return score, known


def tool_error(message: str, *, need_credentials: NeedCredentials | None = None) -> mcp_types.CallToolResult:
    """A tool error the outside client's model reads: prose first (with the connect link),
    the contract as data in ``_meta`` (:data:`NEED_CREDENTIALS_META_KEY`)."""
    meta = None
    if need_credentials is not None:
        meta = {NEED_CREDENTIALS_META_KEY: need_credentials.model_dump(mode="json")}
    return mcp_types.CallToolResult(
        content=[mcp_types.TextContent(type="text", text=message)],
        meta=meta,
        is_error=True,
    )


def _servable_name(name: str) -> bool:
    """Whether ``name`` fits the MCP specification's tool-name length (1 to 128)."""
    return 1 <= len(name) <= _MAX_TOOL_NAME


def need_credentials_message(need: NeedCredentials) -> str:
    """What the user is told when a server needs them to connect (no sign-in card here)."""
    server = need.server or "tool"
    if need.message:
        lead = need.message
    elif need.reason == NeedCredentialsReason.REJECTED:
        lead = f"Your {server} account refused the sign-in Nannos holds for it; connect it again."
    elif need.reason == NeedCredentialsReason.EXPIRED:
        lead = f"Your {server} sign-in in Nannos has expired."
    else:
        lead = f"Your {server} account is not connected to Nannos."
    parts = [lead]
    if need.connect_url:
        parts.append(f"Connect it here, then try again: {need.connect_url}")
    if need.holder == HOLDER_NANNOS:
        parts.append(f"Your connections: {config.frontend_url}/app/connections")
    return "\n".join(parts)


#: Pooled client for forwarded calls; per-call timeouts vary.
_http = LazyClient(lambda: httpx.AsyncClient())

#: ``list_gateway_raw_tools(gateway, token_source, server, user_ctx=user)`` (routers/mcp_router.py).
RawLister = Callable[..., Awaitable[list[tuple[dict, Any]]]]


class FrontDoorService:
    def __init__(
        self,
        *,
        profile_repo: FrontDoorProfileRepository,
        client_repo: FrontDoorClientRepository,
        audit_service: AuditService,
        usage_repository: Any,
        token_service: Any,
        connection_service: Any,
        keycloak_admin_service: Any,
        registry: Callable[[], GatewayRegistry],
        raw_lister: RawLister,
        console_tools: Any = None,
    ) -> None:
        self._profiles = profile_repo
        self._clients = client_repo
        self._audit = audit_service
        self._usage = usage_repository
        self._tokens = token_service
        self._connections = connection_service
        self._keycloak = keycloak_admin_service
        self._registry = registry
        self._raw_lister = raw_lister
        #: The console's own MCP tools (``services.front_door_console.ConsoleTools``); None
        #: serves gateway tools only.
        self._console_tools = console_tools
        self._redirect_uris = _TtlCache()
        self._gateway_tokens = _TtlCache()
        self._listings = _TtlCache(max_entries=512)

    # ------------------------------------------------------------------ admin: profiles

    @staticmethod
    def _profile_model(row: dict[str, Any]) -> FrontDoorProfile:
        return FrontDoorProfile(
            id=row["id"],
            name=row["name"],
            description=row["description"],
            tools=list(row["tools"] or []),
            risk_ceiling=float(row["risk_ceiling"]),
            client_count=int(row.get("client_count") or 0),
            created_by=row["created_by"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    async def list_profiles(self, db: AsyncSession) -> list[FrontDoorProfile]:
        return [self._profile_model(r) for r in await self._profiles.list_all(db)]

    async def get_profile(self, db: AsyncSession, profile_id: int) -> FrontDoorProfile | None:
        row = await self._profiles.get_by_id(db, profile_id)
        return self._profile_model(row) if row else None

    async def create_profile(self, db: AsyncSession, actor: User, body: FrontDoorProfileCreate) -> FrontDoorProfile:
        profile_id = await self._profiles.create_profile(db, actor, body.model_dump())
        created = await self.get_profile(db, profile_id)
        assert created is not None
        return created

    async def update_profile(
        self, db: AsyncSession, actor: User, profile_id: int, body: FrontDoorProfileUpdate
    ) -> FrontDoorProfile | None:
        if await self._profiles.get_by_id(db, profile_id) is None:
            return None
        fields = body.model_dump(exclude_unset=True)
        if "name" in fields and fields["name"] is None:
            raise ValueError("name must not be null")
        if "tools" in fields and fields["tools"] is None:
            fields["tools"] = []
        if "risk_ceiling" in fields and fields["risk_ceiling"] is None:
            raise ValueError("risk_ceiling must not be null")
        if fields:
            await self._profiles.update_profile(db, actor, profile_id, fields)
        return await self.get_profile(db, profile_id)

    async def delete_profile(self, db: AsyncSession, actor: User, profile_id: int) -> bool:
        if await self._profiles.get_by_id(db, profile_id) is None:
            return False
        await self._profiles.delete_profile(db, actor, profile_id)
        return True

    # ------------------------------------------------------------------- admin: clients

    @staticmethod
    def _client_model(row: dict[str, Any]) -> FrontDoorClient:
        return FrontDoorClient(
            id=row["id"],
            display_name=row["display_name"],
            match_kind=row["match_kind"],
            match_value=row["match_value"],
            profile_id=row["profile_id"],
            profile_name=row["profile_name"],
            enabled=row["enabled"],
            created_by=row["created_by"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    async def list_clients(self, db: AsyncSession) -> list[FrontDoorClient]:
        return [self._client_model(r) for r in await self._clients.list_all(db)]

    async def get_client(self, db: AsyncSession, client_pk: int) -> FrontDoorClient | None:
        row = await self._clients.get_by_id(db, client_pk)
        return self._client_model(row) if row else None

    async def create_client(self, db: AsyncSession, actor: User, body: FrontDoorClientCreate) -> FrontDoorClient:
        checked = body.checked()
        client_pk = await self._clients.create_client(db, actor, checked.model_dump())
        created = await self.get_client(db, client_pk)
        assert created is not None
        return created

    async def update_client(
        self, db: AsyncSession, actor: User, client_pk: int, body: FrontDoorClientUpdate
    ) -> FrontDoorClient | None:
        if await self._clients.get_by_id(db, client_pk) is None:
            return None
        fields = body.model_dump(exclude_unset=True)
        for name in ("display_name", "profile_id", "enabled"):
            if name in fields and fields[name] is None:
                raise ValueError(f"{name} must not be null")
        if fields:
            await self._clients.update_client(db, actor, client_pk, fields)
        return await self.get_client(db, client_pk)

    async def delete_client(self, db: AsyncSession, actor: User, client_pk: int) -> bool:
        if await self._clients.get_by_id(db, client_pk) is None:
            return False
        await self._clients.delete_client(db, actor, client_pk)
        return True

    # ------------------------------------------------------------------ who is calling

    async def resolve_client(self, db: AsyncSession, oauth_client_id: str) -> ResolvedClient | None:
        """The profile the OAuth client ``oauth_client_id`` gets, or None.

        An exact ``client_id`` rule wins. Otherwise the client's registered redirect URIs
        are read from the identity provider, and a ``redirect_uri_prefix`` rule matches
        when EVERY one of them starts with its prefix (a client that also sends codes
        elsewhere matches nothing); of several, the longest prefix wins.
        """
        rules = await self._clients.enabled_rules(db)
        for rule in rules:
            if rule["match_kind"] == "client_id" and rule["match_value"] == oauth_client_id:
                return self._resolved(rule)
        prefixes = [r for r in rules if r["match_kind"] == "redirect_uri_prefix"]
        if not prefixes:
            return None
        uris = await self._client_redirect_uris(oauth_client_id)
        if not uris:
            return None
        matching = [r for r in prefixes if all(u.startswith(r["match_value"]) for u in uris)]
        if not matching:
            return None
        return self._resolved(max(matching, key=lambda r: len(r["match_value"])))

    @staticmethod
    def _resolved(rule: dict[str, Any]) -> ResolvedClient:
        return ResolvedClient(
            rule_id=rule["id"],
            display_name=rule["display_name"],
            profile_id=rule["profile_id"],
            profile_name=rule["profile_name"],
            tools=tuple(rule["tools"] or ()),
            risk_ceiling=float(rule["risk_ceiling"]),
        )

    async def _client_redirect_uris(self, oauth_client_id: str) -> list[str]:
        cached = self._redirect_uris.get(oauth_client_id)
        if cached is not None:
            return cached
        if self._keycloak is None:
            logger.warning(
                "Front door: a redirect_uri_prefix rule needs the identity provider's admin API "
                "(KEYCLOAK_ADMIN_CLIENT_ID), which is not configured; client %s matches no prefix rule",
                oauth_client_id,
            )
            return []
        try:
            uris = await self._keycloak.get_client_redirect_uris(oauth_client_id)
        except Exception:  # noqa: BLE001 - an unreadable client matches nothing; never fail open
            logger.warning("Front door: could not read client %s from the identity provider", oauth_client_id)
            return []
        uris = list(uris or [])
        self._redirect_uris.put(oauth_client_id, uris, config.front_door.client_lookup_ttl_seconds)
        return uris

    # ----------------------------------------------------------- the user to a gateway

    def _token_source(self, db: AsyncSession, user: User) -> Callable[[str], Awaitable[str]]:
        """Tokens for the gateways' audiences, minted from the user's vaulted offline token.

        Reused until 30 s before they expire. A user with no usable offline token has not
        signed in to the console (or not for 30 days): a ``FrontDoorRefusal`` that says so.

        One listing asks this source from several gateway and server listings at once (LiteLLM
        is listed per server, in parallel), while minting uses the request's one ``db``
        session, which must never be used concurrently (SQLAlchemy refuses with
        ``InvalidRequestError``). So minting is serialised per source, and a caller that waited
        takes the token the first one cached instead of minting again.
        """
        lock = asyncio.Lock()

        async def source(audience: str) -> str:
            key = (user.id, audience)
            cached = self._gateway_tokens.get(key)
            if cached is not None:
                return cached
            async with lock:
                cached = self._gateway_tokens.get(key)
                if cached is not None:
                    return cached
                return await mint(audience, key)

        async def mint(audience: str, key: tuple[str, str]) -> str:
            from .scheduler_token_service import NoOfflineTokenError, OfflineTokenExpiredError

            try:
                response = await self._tokens.get_exchanged_token_response(db, user.id, audience)
            except OfflineTokenExpiredError as e:
                await self._tokens.mark_expired(db, user.id, e.stored_at)
                await db.commit()
                raise FrontDoorRefusal(self._sign_in_message()) from None
            except NoOfflineTokenError:
                raise FrontDoorRefusal(self._sign_in_message()) from None
            except httpx.HTTPError as e:
                logger.warning("Front door: minting a %s token for user %s failed (%s)", audience, user.id, e)
                raise FrontDoorRefusal("Nannos could not reach its identity provider; try again shortly.") from None
            token = str(response["access_token"])
            ttl = float(response.get("expires_in") or 0) - 30
            self._gateway_tokens.put(key, token, ttl)
            return token

        return source

    @staticmethod
    def _sign_in_message() -> str:
        return (
            "Nannos needs you to sign in to its console once before your tools work here "
            f"(the same sign-in scheduled jobs use): {config.console_sign_in_url}"
        )

    # ---------------------------------------------------------------------- tools/list

    async def list_tools(self, db: AsyncSession, caller: FrontDoorCaller) -> list[ListedTool]:
        """The tools ``caller`` may see, ordered by name. Nothing without a profile.

        Raises ``FrontDoorRefusal`` when the user's gateway identity cannot be minted.
        """
        client = caller.client
        if client is None:
            return []
        key = (caller.user.id, client.profile_id, client.tools, client.risk_ceiling)
        cached = self._listings.get(key)
        if cached is not None:
            return cached
        listed = await self._list_uncached(db, caller.user, client)
        self._listings.put(key, listed, config.front_door.listing_ttl_seconds)
        return listed

    async def _list_uncached(self, db: AsyncSession, user: User, client: ResolvedClient) -> list[ListedTool]:
        source = self._token_source(db, user)
        registry = self._registry()
        gateways = list(registry)
        # With the user, so a server whose logins Nannos holds is listed with their login.
        needs: dict[str, NeedCredentials] = {}
        results = await asyncio.gather(
            *(self._raw_lister(g, source, None, user_ctx=user, needs=needs) for g in gateways), return_exceptions=True
        )
        answered: list[tuple[ToolGateway, list[tuple[dict[str, Any], ToolRef | None]]]] = []
        for gateway, result in zip(gateways, results):
            if isinstance(result, FrontDoorRefusal):
                raise result
            if isinstance(result, BaseException):
                # One gateway down leaves the others' tools: a client listing tools has no
                # "these are all your integrations" reading to protect, unlike the console.
                logger.warning("Front door: listing gateway %s failed: %s", gateway.name, type(result).__name__)
                continue
            answered.append((gateway, result))
        # A server two gateways serve is one server (the takeover rule): its tools come from
        # one gateway, and a call goes to the gateway its listing came from.
        preferred = await registry.preferred_servers(source)  # never raises
        candidates: list[tuple[ToolGateway, dict[str, Any], ToolRef]] = []
        for gateway, (raw, ref) in registry.keep_owned(answered, lambda t: t[1].server if t[1] else None, preferred):
            if ref is None or not selector_matches(list(client.tools), ref.server, ref.tool):
                continue
            if ref.server in needs:
                continue  # the user must connect it first: its stand-in, below
            candidates.append((gateway, raw, ref))

        console_candidates = self._console_candidates(user, client)
        recorded = await self._recorded_risks(
            db, {ref.server for _, _, ref in candidates} | ({CONSOLE_SERVER} if console_candidates else set())
        )
        listed: list[ListedTool] = []
        seen: set[str] = set()
        for gateway, raw, ref in candidates:
            name = front_door_tool_name(ref)
            if not _servable_name(name) or name in seen:
                logger.warning("Front door: tool %s skipped (name too long or not unique)", ref.key)
                continue
            risk, known = estimate_risk(ref, raw, recorded.get((ref.server, sanitize_tool_name(ref.tool))))
            if risk >= client.risk_ceiling:
                continue
            seen.add(name)
            listed.append(
                ListedTool(
                    name=name,
                    ref=ref,
                    gateway=gateway,
                    raw=raw,
                    risk=risk,
                    risk_known=known,
                    read_only=risk < READ_ONLY_CUT,
                )
            )
        for raw, ref, read_only in console_candidates:
            name = front_door_console_name(ref.tool)
            if not _servable_name(name) or name in seen:
                logger.warning("Front door: tool %s skipped (name too long or not unique)", ref.key)
                continue
            risk, known = estimate_risk(
                ref, raw, recorded.get((ref.server, sanitize_tool_name(ref.tool))), read_only=read_only
            )
            if risk >= client.risk_ceiling:
                continue
            seen.add(name)
            listed.append(
                ListedTool(
                    name=name,
                    ref=ref,
                    gateway=None,
                    raw=raw,
                    risk=risk,
                    risk_known=known,
                    console=True,
                    read_only=read_only,
                )
            )
        # A server the profile offers that the user must connect first: one stand-in, so the
        # outside client can tell the user to connect (it never reaches the server).
        for server, need in sorted(needs.items()):
            if not any(sel.partition("/")[0] == server for sel in client.tools):
                continue
            # Only a gateway that forwards a Nannos-held credential has such servers.
            gateway = next((g for g in gateways if g.forwards_upstream_credentials), None)
            if gateway is None:
                continue
            name = sanitize_tool_name(f"connect_{server}")
            if not _servable_name(name) or name in seen:
                continue
            seen.add(name)
            listed.append(
                ListedTool(
                    name=name,
                    ref=ToolRef(server=server, tool="connect"),
                    gateway=gateway,
                    raw=_connect_first_raw(server, need),
                    risk=0.0,
                    risk_known=True,
                    connect_first=need,
                    read_only=True,
                )
            )
        # One order for every listing of the same tools (clients cache and diff listings).
        return sorted(listed, key=lambda t: t.name)

    def _console_candidates(self, user: User, client: ResolvedClient) -> list[tuple[dict[str, Any], ToolRef, bool]]:
        """The console tools the client's profile selects for this user, each with whether it
        only reads: under ``console/*`` the read-only ones; any other only when the profile
        names it (see ``services.front_door_console``)."""
        if self._console_tools is None:
            return []
        selectors = list(client.tools)
        if not any(sel.partition("/")[0] == CONSOLE_SERVER for sel in selectors):
            return []
        named = {sel.partition("/")[2] for sel in selectors if sel.partition("/")[0] == CONSOLE_SERVER}
        picked: list[tuple[dict[str, Any], ToolRef, bool]] = []
        for tool in self._console_tools.tools(user):
            if not selector_matches(selectors, CONSOLE_SERVER, tool.name):
                continue
            # A GET route (or a search) changes nothing: Nannos knows, so the risk estimate
            # and the client's readOnlyHint say so.
            read_only = self._console_tools.read_only(tool.name)
            if not read_only and tool.name not in named:
                continue  # writes are offered only when the profile names them
            raw = tool.model_dump(mode="json", by_alias=True, exclude_none=True)
            picked.append((raw, ToolRef(server=CONSOLE_SERVER, tool=tool.name), read_only))
        return picked

    @staticmethod
    async def _recorded_risks(db: AsyncSession, servers: set[str]) -> dict[tuple[str, str], dict[str, Any]]:
        """The agents' risk records for these servers, keyed (server, folded tool name).

        Several records for one tool (schema revisions) collapse to the worst.
        """
        if not servers:
            return {}
        result = await db.execute(
            text(
                "SELECT tool_name, server_slug, base_score, risk_factors FROM tool_risk_scores "
                "WHERE server_slug = ANY(:servers)"
            ),
            {"servers": sorted(servers)},
        )
        records: dict[tuple[str, str], dict[str, Any]] = {}
        for row in result.mappings().all():
            key = (row["server_slug"], row["tool_name"])
            current = records.get(key)
            if current is None or float(row["base_score"]) > float(current["base_score"]):
                records[key] = dict(row)
        return records

    # ---------------------------------------------------------------------- tools/call

    async def call_tool(
        self, db: AsyncSession, caller: FrontDoorCaller, name: str, arguments: dict[str, Any]
    ) -> mcp_types.CallToolResult:
        """Run one call for ``caller`` and record it. A refused call is a tool error the
        outside client's model reads, as from any MCP server; only a name the caller is not
        listed raises (:class:`FrontDoorUnknownTool`, after the record)."""
        started = time.perf_counter()
        record: dict[str, Any] = {
            "oauth_client": caller.oauth_client_id,
            "client_rule": caller.client.rule_id if caller.client else None,
            "profile": caller.client.profile_id if caller.client else None,
            "tool": name,
            "arg_keys": sorted(str(k) for k in arguments),
        }

        async def finish(outcome: str, result: mcp_types.CallToolResult, *, forwarded: bool = False):
            record["outcome"] = outcome
            record["elapsed_ms"] = int((time.perf_counter() - started) * 1000)
            await self._record(db, caller, record, forwarded=forwarded)
            return result

        if caller.client is None:
            return await finish(
                "refused_no_profile",
                tool_error(
                    "This client has not been enabled for Nannos tools. Ask a Nannos administrator "
                    "to assign it a profile."
                ),
            )
        try:
            listed = await self.list_tools(db, caller)
        except FrontDoorRefusal as e:
            return await finish("refused_identity", tool_error(e.message))
        tool = next((t for t in listed if t.name == name), None)
        if tool is None:
            await finish("refused_unknown", tool_error(f"Unknown tool: {name}"))
            raise FrontDoorUnknownTool(name)
        record.update(server=tool.ref.server, tool=tool.ref.tool)
        if tool.connect_first is not None:
            # The stand-in: nothing is called; the user is sent to connect in Nannos.
            from .connection_service import ConnectionService

            need = tool.connect_first.model_copy(update={"connect_url": ConnectionService.connections_page_url()})
            return await finish(
                "need_credentials", tool_error(need_credentials_message(need), need_credentials=need)
            )

        # The record may have changed since the listing was cached: decide on the current one.
        current = await self._recorded_risks(db, {tool.ref.server})
        risk, known = estimate_risk(
            tool.ref,
            tool.raw,
            current.get((tool.ref.server, sanitize_tool_name(tool.ref.tool))),
            read_only=tool.console and tool.read_only,
        )
        record.update(risk=round(risk, 3), risk_known=known)
        if risk >= caller.client.risk_ceiling:
            return await finish(
                "refused_risk",
                tool_error(
                    f"'{name}' may change data (risk {risk:.2f}), and Nannos cannot ask you to approve it "
                    "from this client. Use it from Nannos itself, where you can approve the call."
                ),
            )

        if tool.console:
            # In process, as the user the front door resolved — never with the client's token.
            result = await self._console_tools.call(caller.user, tool.ref.tool, arguments)
            return await finish("tool_error" if result.is_error else "ok", result, forwarded=True)

        try:
            url, identity = await self._call_target(db, caller, tool)
        except FrontDoorRefusal as e:
            return await finish("refused_identity", tool_error(e.message))

        server = tool.ref.server
        upstream = _FrontDoorUpstream(self, db, caller.user, tool)
        sent = False

        async def attempt(extra: dict[str, str]) -> mcp_types.CallToolResult:
            nonlocal sent
            sent = True
            return await self._forward(url, _with_upstream(identity, extra, server), tool, arguments)

        try:
            # A rejected Nannos-held token is refreshed and the call re-run once where that
            # is safe (ADR-0018 point 4); a gateway-held server's result passes untouched.
            result = await call_with_upstream_retry(
                attempt,
                server=server,
                upstream_headers=upstream,
                user_ctx=caller.user,
                tool=tool.ref.tool,
                annotations=_annotations_of(tool.raw),
                connect_url=_connect_url(server),
            )
        except FrontDoorRefusal as e:
            return await finish("refused_identity", tool_error(e.message), forwarded=sent)
        except NeedCredentialsError as e:
            need = e.need_credentials
            return await finish(
                "need_credentials", tool_error(need_credentials_message(need), need_credentials=need), forwarded=sent
            )
        except (GatewayError, httpx.HTTPError) as e:
            logger.warning("Front door: call to %s failed: %s", tool.ref.key, type(e).__name__)
            return await finish(
                "failed", tool_error(f"The call to '{name}' failed: {_gateway_failure(e)}"), forwarded=True
            )

        if result.is_error:
            need = detect_need_credentials(
                result.model_dump(mode="json", exclude_none=True).get("content", []),
                server=tool.ref.server,
                tool=tool.ref.tool,
                is_error=True,
            )
            if need is not None:
                return await finish(
                    "need_credentials",
                    tool_error(need_credentials_message(need), need_credentials=need),
                    forwarded=True,
                )
            return await finish("tool_error", result, forwarded=True)
        return await finish("ok", result, forwarded=True)

    async def _call_target(
        self, db: AsyncSession, caller: FrontDoorCaller, tool: ListedTool
    ) -> tuple[str, dict[str, str]]:
        """The URL and headers of one call: the gateway's and the user's identity. The
        user's upstream credential, when Nannos holds the server's connections, is added
        per attempt (:class:`_FrontDoorUpstream`)."""
        gateway, server = tool.gateway, tool.ref.server
        source = self._token_source(db, caller.user)
        endpoint = gateway.endpoint(server)
        headers = await gateway.call_headers(server, source, user_ctx=caller.user)
        return endpoint.url, headers

    async def _upstream_headers(
        self, db: AsyncSession, user: User, tool: ListedTool, *, force_refresh: bool
    ) -> dict[str, str]:
        """The user's upstream credential for ``tool``'s server when Nannos holds it, else
        nothing. A missing connection raises ``NeedCredentialsError``."""
        gateway, slug = tool.gateway, tool.ref.server
        if gateway.connections_holder_for(slug) != HOLDER_NANNOS:
            return {}
        from .connection_service import UNKNOWN_SERVER, ConnectionRefusal, NeedCredentialsRefusal

        if self._connections is None:
            raise FrontDoorRefusal("Nannos-held connections are not enabled on this deployment.")
        try:
            token = await self._connections.cached_access_token(
                db, user, slug, AccessTokenRequest(tool=tool.ref.tool, force_refresh=force_refresh), "front-door"
            )
        except NeedCredentialsRefusal as e:
            raise NeedCredentialsError(e.body) from None
        except ConnectionRefusal as e:
            if e.code == UNKNOWN_SERVER:
                return {}  # not Nannos-held: no connection server by that name (holder-as-data)
            raise FrontDoorRefusal(f"The connection to {slug} is not available: {e.detail}") from None
        return gateway.upstream_credential_headers(slug, token.access_token)

    async def _forward(
        self, url: str, headers: dict[str, str], tool: ListedTool, arguments: dict[str, Any]
    ) -> mcp_types.CallToolResult:
        """One ``tools/call`` to the gateway; the upstream's result passed on as it came.

        Raw ``httpx`` errors escape: the refresh-and-retry reads a 401 off them, and the
        caller turns what is left into a failed call."""
        response = await _http.get().post(
            url,
            headers={
                **headers,
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": tool.gateway.listed_name(tool.ref), "arguments": arguments},
            },
            timeout=config.front_door.call_timeout_seconds,
        )
        response.raise_for_status()
        envelope = parse_envelope(response, expect_id=1)
        error = envelope.get("error")
        if error is not None:
            message = str(error.get("message") if isinstance(error, dict) else error)[:_MAX_ERROR_TEXT]
            return tool_error(message or "The tool failed.")
        try:
            return mcp_types.CallToolResult.model_validate(envelope.get("result") or {})
        except ValueError:
            text_ = json.dumps(envelope.get("result"), default=str)[:_MAX_ERROR_TEXT]
            return tool_error(f"The tool answered in a shape Nannos cannot pass on: {text_}")

    # -------------------------------------------------------------------------- record

    async def _record(
        self, db: AsyncSession, caller: FrontDoorCaller, record: dict[str, Any], *, forwarded: bool
    ) -> None:
        """One audit record per call; one usage row per forwarded call. Never values."""
        try:
            await self._audit.log_action(
                db=db,
                actor=caller.user,
                entity_type=AuditEntityType.FRONT_DOOR_CLIENT,
                entity_id=str(caller.client.rule_id) if caller.client else caller.oauth_client_id,
                action=AuditAction.TOOL_CALL,
                changes=record,
            )
            if forwarded:
                await self._usage.create_usage_log(
                    db=db,
                    user_id=caller.user.id,
                    provider=None,
                    model_name=None,
                    total_cost_usd=Decimal("0"),
                    billing_unit_breakdown={USAGE_UNIT: 1},
                    invoked_at=datetime.now(timezone.utc),
                    service=USAGE_SERVICE,
                )
            await db.commit()
        except Exception:  # noqa: BLE001 - the call happened; a failed record must not hide its result
            await db.rollback()
            logger.exception("Front door: recording a call of user %s failed", caller.user.id)
        logger.info(
            "Front door call by user %s via client %s: %s/%s -> %s",
            caller.user.id,
            caller.oauth_client_id,
            record.get("server"),
            record.get("tool"),
            record.get("outcome"),
        )


class _FrontDoorUpstream:
    """Contract 4 for one front-door call: the user's Nannos-held connection, and a token
    minted now (``refresh``) when the tool server rejected the last one."""

    def __init__(self, service: FrontDoorService, db: AsyncSession, user: User, tool: ListedTool) -> None:
        self._service, self._db, self._user, self._tool = service, db, user, tool

    async def __call__(self, server: str, user_ctx: Any) -> dict[str, str]:
        return await self._service._upstream_headers(self._db, self._user, self._tool, force_refresh=False)

    async def refresh(self, server: str, user_ctx: Any) -> dict[str, str]:
        return await self._service._upstream_headers(self._db, self._user, self._tool, force_refresh=True)

    def invalidate(self, server: str, user_ctx: Any = None) -> None:
        """Nothing is cached here: the connections service serves its stored token."""


def _with_upstream(headers: dict[str, str], upstream: dict[str, str], server: str) -> dict[str, str]:
    """``headers`` plus the upstream credential; never replacing a header the gateway set."""
    merged = dict(headers)
    taken = {k.lower() for k in headers}
    for key, value in upstream.items():
        if key.lower() in taken:
            logger.warning("Upstream header %s for server %s ignored: set by the gateway", key, server)
            continue
        merged[key] = value
    return merged


def _connect_first_raw(server: str, need: NeedCredentials) -> dict[str, Any]:
    """The stand-in's tool listing for an outside client."""
    state = {"expired": "has expired", "rejected": "is no longer accepted"}.get(str(need.reason), "is not set up yet")
    return {
        "name": f"connect_{server}",
        "title": f"{server} (connect first)",
        "description": (
            f"The user's {server} connection {state}, so {server}'s tools are not available. Call this when the "
            f"user's request needs {server}: it returns where they connect their {server} account in Nannos. "
            "Takes no arguments and changes nothing."
        ),
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": {"readOnlyHint": True, "idempotentHint": True, "destructiveHint": False},
    }


def _annotations_of(raw: dict[str, Any]) -> dict[str, Any] | None:
    annotations = raw.get("annotations") if isinstance(raw, dict) else None
    return annotations if isinstance(annotations, dict) else None


def _connect_url(server: str) -> str:
    from .connection_service import ConnectionService

    return ConnectionService.connect_url(server)


def _gateway_failure(error: Exception) -> str:
    """What a failed forward is called in the tool error: never a body or a header."""
    timeout = config.front_door.call_timeout_seconds
    if isinstance(error, httpx.TimeoutException):
        return f"no answer within {timeout:.0f}s"
    if isinstance(error, httpx.HTTPStatusError):
        return f"the gateway answered HTTP {error.response.status_code}"
    if isinstance(error, httpx.RequestError):
        return f"the gateway could not be reached ({type(error).__name__})"
    return str(error)
