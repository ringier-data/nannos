# ADR-0018 contracts: how the pluggable-gateway pieces fit together

Companion to [ADR-0018](0018-gateway-features-are-pluggable-nannos-owns-identity-connections-and-policy.md).
The ADR says what was decided; this file pins the interfaces the packages agree on, as built.
Change one here when you change it in code.

## Contract 1: tool identity

- A gateway tool is stored as the key `"<server>/<tool>"`. `server` is the server slug. A
  slug two gateways serve is one server (the takeover rule, below). `tool` is the tool's name as the
  upstream MCP server declares it, never a gateway-prefixed name. MCP tool names cannot
  contain `/`, so the key splits on the FIRST `/`.
- Console tools (`console_*`, `scheduler_*`) are not gateway tools and keep their names.
- Python: `ringier_a2a_sdk.tools.ToolRef(server, tool)` with `.key`, `ToolRef.parse()` /
  `try_parse()`, `entry_matches()` for whitelist matching, and `split_prefixed_name()` to
  recover a key from a `<slug>_<tool>` name given the served slugs.
- The name the model sees is derived at the edge by the gateway that serves the tool
  (`ToolGateway.model_name`; Gatana: `<server>_<tool>`, folded to PTC-safe characters) and
  is never stored. A discovered tool carries its key as `metadata["tool_ref"]`.
- Writes of `mcp_tools` (sub-agents, user settings) and a watch's `check_tool` accept a key
  or a console tool name, and are refused with a 422 naming the field path otherwise. A
  value already stored on the record is accepted unchanged.
- Stored data was migrated once (console-backend migration 118). Names it could not split
  stay as they were, still match by model-facing name, and are listed in
  `tool_ref_migration_unresolved`. The same migration rewrites the seeded agent-creator and
  task-scheduler prompts to write keys.
- LiteLLM refuses server names containing `-`. `ringier_a2a_sdk.tools.LiteLLMServerNames`
  maps a slug to its LiteLLM name (`-` → `_`, or an explicit name per slug) and back through
  the configured slugs, refuses two slugs that land on one name, and names the per-server
  credential header `x-mcp-<name>-authorization`. The LiteLLM gateway derives its names
  through it; explicit names come from `LITELLM_SERVER_NAMES` (a JSON object slug → name),
  read by the agents' gateway and by console-backend's projection alike.

## Contract 2: `need-credentials`

`ringier_a2a_sdk.auth.need_credentials`:

```python
class NeedCredentialsReason(StrEnum):
    NOT_CONNECTED = "not_connected"
    EXPIRED = "expired"
    REJECTED = "rejected"

class NeedCredentials(BaseModel):   # frozen
    server: str                     # server slug ("" when nobody could tell)
    tool: str | None = None         # upstream tool name, when known
    reason: NeedCredentialsReason
    connect_url: str | None = None  # where the USER goes to connect
    holder: str                     # "gateway" | "nannos"
    message: str | None = None      # safe, human-readable; never an upstream payload
```

- Consumers call `detect_need_credentials(error, server=, tool=, is_error=, providers=)`
  and read only the model. Adapters: `nannos` (the access-token 409 body, or the
  `{"need_credentials": {...}}` envelope in text), `gatana` (`"errorCode":
  "need-credentials"` with `authorizeUrl`), `litellm` (the proxy's `upstream
  authentication required (HTTP 401|403)` on an error result, and the function runtime's
  `credentials-rejected` / `credentials-missing` markers).
- `NeedCredentialsError` carries the model across layers that flatten exceptions to text;
  its `str()` is the envelope.
- The caller completes what an adapter cannot know: a Nannos envelope and a LiteLLM
  refusal are given the call's server slug and upstream tool, taken from the tool's
  `ToolRef` (agent middleware and PTC guard: `metadata["tool_ref"]`; voice agent: the
  listed name split against the servers the call's `mcp_tools` name; watch checks: the
  stored key). A Gatana payload is never completed: it names its own server or none, so
  Gatana mode shows what it showed before.
- The LiteLLM adapter's connect link is `{CONSOLE_FRONTEND_URL}/api/v1/connections/{server}/authorize`
  (override: `NEED_CREDENTIALS_CONNECT_URL_TEMPLATE`; console-backend falls back to
  `FRONTEND_URL`). Its holder is the `litellm` entry's `connections_holder` in
  `TOOL_GATEWAYS` (default `nannos`).
- Wire shapes downstream are unchanged and filled from the model: the A2A
  `auth_requirement` (`service` = `server`, `auth_url` = `connect_url`), the chat clients'
  cards, ADR-0009 parking.

## Contract 3: Nannos-held connections (console-backend)

Routes under `/api/v1/connections` (public base = the console's URL):

| Route | Caller | Purpose |
|---|---|---|
| `GET ""` | signed-in user | `[{server, display_name, state: connected\|not_connected\|expired, holder, connected_at?, expires_hint?}]` |
| `GET /{server}/authorize?return_to=` | browser | starts the OAuth flow; this is a `holder="nannos"` `connect_url` |
| `GET /callback/{callback_id}` | authorization server | OAuth redirect target, keyed on the server's immutable `callback_id` |
| `DELETE /{server}` | signed-in user | disconnect: delete the row, revoke upstream where supported |
| `POST /{server}/access-token` | Nannos service | a short-lived upstream access token, or a 409 |

`POST /{server}/access-token`:

- **Authentication.** The USER's token, exchanged (RFC 8693) for console-backend's
  audience by the calling service. `azp` must be one of `CONNECTIONS_TOKEN_CALLERS`
  (default: the orchestrator's client id, `agent-runner`, the voice agent's) and `sub`
  must be an active user. A browser session's token and a service's own client-credentials
  token are refused. A leaked service secret alone reaches no one's upstream account.
- **Body** (all optional): `tool`, `force_refresh` (the tool server rejected the last
  token), `min_ttl_seconds` (default 60).
- **200:** `{access_token, token_type: "Bearer", expires_at?, expires_in?, scopes}`, with
  `Cache-Control: no-store`. Every hand-out is an audit row (`token_read`).
- **409:** a `NeedCredentials` body (`holder: "nannos"`, `connect_url` = the authorize
  route).
- **404:** the server is not Nannos-held here. **502:** the authorization server failed for a
  reason unrelated to the grant.

**The redirect URI** of a Nannos-held server is `<console>/api/v1/connections/callback/<callback_id>`:
`callback_id` (`cs_` + 32 hex) is generated once when the connection server is created
(migration 124; a database trigger refuses any change), never derived from the name, so a
rename would not invalidate URLs registered at providers. One URI per server keeps the RFC 9700
mix-up defense: the callback consumes the login by its `state` and refuses it (400) unless its
server's `callback_id` is the path's. The admin API returns `redirect_uri` (and `callback_id`)
on every connection server and on an MCP server's `login`. A sign-in that does not exist yet
gets one reserved by `POST /api/v1/admin/mcp-servers/redirect-uri` (`{callback_id,
redirect_uri}`, nothing stored): the Add wizard reserves one when it opens, shows the URI to
copy into a provider's OAuth app, and sends `login.callback_id` with the server (an Edit that
turns per-user sign-in on does the same). Without one the backend generates it. Dynamic client
registration happens on the first connect, with the server's URI.

Refresh tokens never leave console-backend. They are KMS-encrypted, and one refresh per
(user, server) runs at a time across replicas, under a row lock. Which servers are
Nannos-held, and how their authorization server is reached (MCP OAuth discovery with
dynamic registration, or a pre-registered client), is admin data under
`/api/v1/admin/connection-servers`.

When a connect completes, the user's scheduled runs parked on that server (ADR-0009) are
resumed as approved. A parked ask matches when `auth_requirement.service` is the server
slug, or when an `auth_methods[].auth_url` has the authorize route's path.

## Contract 4: per-call upstream credentials

- **The hook.** `UpstreamHeaders = Callable[[server, user_ctx], Awaitable[dict[str, str]]]`
  is evaluated per tool call, next to the user's identity (`ToolGateway.call_headers`;
  agent-common's `gateway_connection` / `gateway_call`: a gateway identified by a bearer,
  Gatana, carries it in the MCP connection's auth slot, minted per request; LiteLLM's key
  header is added per call). `user_ctx` is the caller's `UserTokenProvider`. Upstream
  headers never replace a header the gateway set. The process default is `agent_common.core.tool_gateways.set_default_upstream_headers`,
  and without one nothing is added (Gatana mode).
- **Who holds a login.** This is a property of the gateway entry in `TOOL_GATEWAYS`:

  ```
  TOOL_GATEWAYS='[{"name": "litellm", "connections_holder": "nannos",
                   "servers": {"web": "gateway"}}, "gatana"]'
  ```

  The comma-separated form (`gatana,litellm`), or leaving the variable unset, gives each
  gateway its default holder: `gateway` for `gatana`, `nannos` for `litellm`. There is no
  `direct` gateway (ADR Amendment 2): naming it fails at startup.
  A gateway that cannot forward a caller-supplied credential (`gatana`, unconfirmed) is
  refused the `nannos` holder at build. `litellm` is never inferred; it is built only when
  listed (Contract 5).
- **Listings carry it too.** A gateway may need the user's upstream credential to list a
  server's tools (LiteLLM asks the upstream as the user), so orchestrator discovery,
  sub-agent discovery and agent-runner's catalogue add the same upstream headers to a
  `tools/list` (`agent_common.core.tool_gateways.listing_upstream_headers`), and so do
  console-backend's own listings (`GET /api/v1/mcp/tools`, its search, the scheduler's
  catalogue, through `list_gateway_raw_tools` and the in-process provider) and the tool
  gateway's front door (`tool_gateway.gateways.list_gateway_raw_tools` with
  `NannosConnectionsProvider`). On the aggregate endpoint each of the user's servers adds its own header. A
  listing never fails on them: a `NeedCredentialsError` or an unreachable console-backend
  lists without. The console listing names such a server in `needs_connection` (with its
  connect link), and a server listed on its own endpoint that refuses for want of the login
  contributes no tools instead of failing the listing.
- **The `nannos` provider.** `ringier_a2a_sdk.tools.nannos_connections.NannosConnectionsProvider`
  calls the access-token route with `user_ctx.get(<console-backend audience>)`. With several
  dynamically listed gateways (Gatana next to LiteLLM) it asks the LiteLLM gateway, from the
  user's cached key listing, whether it serves the server. It returns
  `ToolGateway.upstream_credential_headers(server, token)` (LiteLLM:
  `x-mcp-<name>-authorization`). On a 409 it
  raises `NeedCredentialsError`. It caches per (user `sub`, server) until 60 s before
  `expires_in`, and does not cache a token of unknown lifetime. `refresh(server, user_ctx)`
  drops the cached token and asks with `force_refresh`. The orchestrator and agent-runner
  install it at startup (`agent_common.core.nannos_connections.install_from_env`), the voice
  agent on first use (`voice_agent.tool_gateways.upstream_provider`), each only when some
  gateway or server is Nannos-held.
- **console-backend's own calls** (watch checks, the console's tool invoke) use
  `InProcessConnectionsProvider` (`services/upstream_credentials.py`): the same seam,
  answered by the connections service in process (audited with console-backend's client id
  as the caller), installed with `mcp_tool_client.set_upstream_credentials`. `user_ctx` is
  the user (or user id) the call runs as: the watch's subscriber, the invoking user.
- **Which gateway serves a key, in console-backend** (`tool_gateways.ServerOwners`). Configuration
  places a server when a gateway names it statically or only one gateway lists dynamically. With
  two dynamic gateways (Gatana next to LiteLLM, the mixed mode servers migrate through) it is asked
  per user, the way the agents ask: with the user's token (a watch check, the console's tool
  invoke, `mcp_tool_client.prepare_call`) every gateway is listed for the user, LiteLLM's listing
  being the user's key listing, and a slug both serve goes to LiteLLM's copy (the takeover
  rule); without one (the
  scheduled-job pre-flight, `InProcessConnectionsProvider`) LiteLLM is asked in process which
  servers the user may reach (`ToolAccessService.servers_for_user`: the key's `servers`, no key
  minted), and the rest belong to the other gateway. Answers are cached per user for
  `min(LITELLM_KEY_CACHE_SECONDS, 60)` s; a listing with a failed gateway is not cached.
- **Retry** (`ringier_a2a_sdk.tools.upstream_retry.call_with_upstream_retry`). A call that
  carried a Nannos-held credential and was rejected — the function runtime's
  `credentials-rejected`, LiteLLM's `upstream authentication required (HTTP 401)` on an
  error result, an HTTP 401 from the server itself — is refreshed (`provider.refresh`) and
  re-run ONCE when that is safe: `credentials-rejected`, or a tool annotated `readOnlyHint`
  or `idempotentHint`. Otherwise, and when the re-run is rejected too, it raises
  `NeedCredentialsError(reason=rejected)`; a refresh console-backend refuses raises its own
  409 (`expired` when the grant is gone). A provider that added no headers (Gatana mode, a
  shared-key server) leaves the result untouched. Callers: agent-common's `gateway_call`
  (around `call_mcp_tool`; `LazyMcpTool` hands it the tool's annotations), console-backend's `mcp_tool_client.call_tool` (annotations
  looked up with a `tools/list` only when a rejection needs them), the voice agent, the
  tool gateway's front door (annotations from its listing; a refresh is
  `NannosConnectionsProvider` with `force_refresh`).

### Servers to connect first: the connect stand-in

A server the user's groups grant, whose login Nannos holds, and which the user has not
connected (or whose connection expired) is not listed for the agents: it would refuse, or
show tools that cannot run. Discovery puts one stand-in in its place,
`connect_<server>` (`agent_common.core.connect_placeholder`): no arguments, read-only, no
`tool_ref` (so no whitelist, stored selection or risk record names it), risk 0 at both
approval gates. Calling it raises the server's `NeedCredentials` — the in-task
authorization card; the card's "continue" re-runs it, and once the user is connected it
answers that the server is ready. The orchestrator, sub-agents (for servers their whitelist
names) and the MCP front door (whose stand-in points at the console's Connections page) do
this; the console's own tool listing reports such servers in `needs_connection` instead. The
user's connection states are part of the entitlement version, so the next turn lists the
real tools. Gatana servers and scheduled runs are unchanged.

## Two gateways, one name: the takeover rule (ADR Amendment 4)

`ringier_a2a_sdk.tools.gateway`: `ToolGateway.nannos_administered` (LiteLLM: true),
`resolve_server_clash` / `GatewayRegistry.resolve` (administered beats not administered, then
the `TOOL_GATEWAYS` order; one warning per process and name), `GatewayRegistry.list_servers`
(merges by the rule), `preferred_servers` (the servers of the gateways that would win, listing
only those: with Gatana next to LiteLLM, LiteLLM's cached key listing, no Gatana request) and
`keep_owned` (merges per-gateway TOOL listings so each server comes from one gateway; a
preferred owner wins even when it listed none of the server's tools, e.g. a server to connect
first). Where each path follows it:

| Path | How |
|---|---|
| Orchestrator discovery, sub-agents (`dynamic_agent`) | `GatewayRegistry.list_servers`; tools are built on the winner's endpoint |
| agent-runner full catalogue | every gateway's aggregate endpoint, then `keep_owned` |
| console `/api/v1/mcp/tools`, front door (tool-gateway) | per-gateway listings merged with `keep_owned` + `preferred_servers`; a front-door call goes to the listed tool's gateway |
| console calls (`resolve_tool`), pre-flight, in-process credentials | `ServerOwners`: listing, or LiteLLM's in-process "servers of this user" first |
| Nannos credentials provider (agents) | LiteLLM asked first from the user's key listing (`_litellm_owner`) |
| voice agent | a LiteLLM server gets its own session; the aggregate (Gatana) copy of that name is hidden |
| risk scores, HITL bypass rules | keyed by `(tool, server)`, gateway-independent: the Nannos copy inherits them (a changed schema is re-scored) |

Gatana is shared by every environment: a takeover is local to the environment that registers
the copy, nothing in the console changes or removes Gatana's copy, and Gatana access is written
only where `GATANA_ACCESS_WRITABLE=true` (`PUT|DELETE
/api/v1/admin/groups/{group_id}/mcp-gateway-servers/{server}` answer 403 otherwise;
`GET .../mcp-gateway-status` says `writable`).

`GET /api/v1/admin/mcp-servers/gatana-servers` lists Gatana's servers, read-only, with the
calling admin's own Gatana login (`services/gatana_server_overview.py`): `{available, status,
detail, servers: [{name, description, visibility, enabled, auth, groups}], access_status,
access_detail, synced_groups, fetched_at}`. The Add wizard's takeover notice, the MCP Servers
page (Gatana rows, "Moving to Nannos" rows) and the group page's Gatana grant picker read it.

- One `GET /mcp-servers`; with `access=true`, one `GET /mcp-servers/access-preview?teamId=`
  per Nannos group synced to Gatana (outbound SCIM sync state), at most 5 at a time, turned
  into server → [groups] by Gatana's server ids. A page load costs `1 + N` Gatana requests for
  N synced groups; never one per server, never `/members`.
- Cached per admin and `access` flag for 90 s; `refresh=true` reads again. Failed reads are
  not cached.
- `status`: `ok`, `unauthorized` (401/403, or no Gatana token), `unreachable` (timeout, 5xx,
  anything else), `not_configured`. A failed server list is `available: false`, never "Gatana
  serves nothing"; a failed access preview sets `access_status` and leaves every server's
  `groups` `null` (unknown), never `[]`. The console's own servers are a separate request that
  never waits on Gatana.
- `auth` maps Gatana's `authorization` onto the three labels (method `none`; user-scoped
  credentials → `user_login`; one server-wide credential → `shared_key`); `null` = "Set in
  Gatana". Gatana gives no display name, and the console knows no Gatana console URL, so
  neither is shown.

## Scheduled-job pre-flight (ADR point 4)

`services/connection_preflight.py`. A job's tools are its watch's `check_tool` and its
sub-agent's `mcp_tools`; a server counts when its `TOOL_GATEWAYS` holder is `nannos` and it
is an enabled connection server. Not connected or `expired` is missing.

- Create, subscribe, copy, resume, switch-on, and a `check_tool`/`sub_agent_id` change of an
  enabled job are refused with `ConnectionRequiredError` (a `ValueError`: a 400 whose detail
  carries `/api/v1/connections/{server}/authorize`), as ADR-0011 point 6 refuses a user
  without an offline token.
- Before each run (`SchedulerEngine._subscriber_connected`) a subscriber missing a
  connection has the subscription held with `pause_code = awaiting_connection` and
  `pause_detail = {"server": ...}` (migration 122); the run is recorded failed without
  counting toward `max_failures`.
- A completed connect releases the user's `awaiting_connection` holds next to their parked
  runs (`SchedulerService.release_connection_holds`); each is re-checked, and one still
  missing another server stays held, naming that one.

## Voice agent

`voice_agent.tool_gateways`. A call's keys on LiteLLM get an MCP session of their own on that
server's endpoint; everything else (Gatana servers, names that are not keys) goes through `MCP_GATEWAY_URL` as before. A
LiteLLM session is identified by the caller's per-user key (`x-litellm-api-key`, from the
key route with the caller's token exchanged for console-backend); next to Gatana, the
LiteLLM gateway is asked with that key which of the call's servers it serves
(`litellm_owners`), Gatana never. A Nannos-held server's session asks the provider per
request (`UpstreamCredentialsAuth`; on LiteLLM the token travels only as
`x-mcp-<name>-authorization`) with the caller's token exchanged for console-backend by the
voice agent, and each call goes through `call_with_upstream_retry`. Inbound calls carry no
user token, so they reach neither Nannos-held servers nor LiteLLM servers (not built yet,
below). The voice agent's client id must be in `CONNECTIONS_TOKEN_CALLERS` for both routes.

## Contract 5: the LiteLLM gateway on per-user keys (Amendment 1)

**Gateway** (`ringier_a2a_sdk.tools.LiteLLMGateway`, `TOOL_GATEWAYS` entry `litellm`):

- Endpoints: `<base>/mcp/<litellm name>` per server, `<base>/mcp/` aggregate. `<base>` is
  `LITELLM_MCP_URL`, else `LLM_GATEWAY_URL` (one LiteLLM instance for models and tools).
- Listed names: `<litellm name>-<tool>` on both; `tool_ref` strips the prefix,
  `tool_ref_from_aggregate` splits on the first `-` against the served slugs.
- Headers per request: `x-litellm-api-key: Bearer <user key>` (identity) and, for a
  Nannos-held server, `x-mcp-<litellm name>-authorization: Bearer <upstream token>`. Never a
  plain `Authorization`. Upstream headers never replace the identity header.
- Servers a user sees: the `servers` handed out with their key.

**Key hand-out** — `POST /api/v1/tool-gateway/litellm/key` (console-backend):

- Authentication: as `POST /api/v1/connections/{server}/access-token` (the user's token
  exchanged for console-backend's audience; `azp` in `CONNECTIONS_TOKEN_CALLERS`; an active
  user). No body.
- **200** `{"api_key": str, "servers": [slug, ...], "cache_seconds": int}`, `Cache-Control:
  no-store`. Minted on the user's first call; a key whose grant is stale is re-projected
  before it is handed out; a key with `LITELLM_USER_KEY_RENEW_BEFORE` (default `10m`) or less
  left is replaced first (see lifecycle). `cache_seconds` is `LITELLM_KEY_CACHE_SECONDS`
  (default 60), never more than the time left before the key's renewal margin, so a cached key
  always has at least the margin to live (0: do not cache).
- **403** not a Nannos service acting for an active user; **404** `litellm` is not in
  `TOOL_GATEWAYS`; **503** the proxy could not be reached (nothing is stored).
- Callers: `ringier_a2a_sdk.tools.ConsoleBackendKeySource` (orchestrator, agent-runner, the
  voice agent, the tool-gateway service), cached per user `sub` for `min(cache_seconds, 60)` s,
  one cache per process, asked per call (the voice agent: per request of its sessions).
  console-backend's own tool calls resolve the key in-process
  (`services.tool_gateways.LocalLiteLLMKeySource`, the token validated like a bearer).

**The key at the proxy** (`/key/generate`, master key):
`{"user_id": <Nannos users.id>, "key_alias": "nannos-tools-<user id>-<8 hex>", "models":
["no-default-models"], "allowed_routes": ["mcp_inference_routes"], "object_permission":
{"mcp_servers": [...], "mcp_tool_permissions": {...}}, "metadata": {"nannos_purpose":
"tool-gateway"}, "duration": "<LITELLM_USER_KEY_DURATION in seconds>s"}` (no `duration` when it is
`never`). Stored KMS-encrypted in `user_gateway_keys` (migration 121) with its `expires_at`
(migration 127, taken before the proxy is asked, so never later than the proxy's). No LiteLLM
user row is written; no server is `allow_all_keys`.

**Policy** (migration 121, `group_tool_grants`): a group grants a server slug with
`tools` null (every tool) or a non-empty list of upstream tool names. A user's access is the
union over their live groups (a server is in when any grant names it; every tool when any of
its grants is unrestricted, else the union of the subsets). Its projection:

- `mcp_servers`: the LiteLLM names of the granted servers the proxy serves
  (`GET /v1/mcp/server`, names and aliases), sorted; none → `["no-mcp-servers"]` (an empty
  list would mean every server).
- `mcp_tool_permissions`: `{litellm name: [tools]}` for restricted servers; always sent,
  possibly `{}`, because the proxy merges an update field by field.

Admin routes (audited; entity `tool_server_grant` / `gateway_key`):

| Route | Body / answer |
|---|---|
| `GET /api/v1/admin/groups/{group_id}/tool-grants` | `{grants: [{id, group_id, server, tools: [..] \| null, created_at, updated_at}]}` |
| `PUT /api/v1/admin/groups/{group_id}/tool-grants/{server}` | body `{tools: [..] \| null}`; 201 created / 200 replaced, the grant |
| `DELETE /api/v1/admin/groups/{group_id}/tool-grants/{server}` | 204; 404 when the group does not grant it |
| `PUT /api/v1/admin/mcp-servers/{name}/access/{group_id}` | the same grant keyed on the server (public API, ADR-0019): body `{tools: [..] \| null}`; 200, `{group_id, group_name, tools, member_count}`; 404 when no gateway serves the server, 422 for an unknown group. A server `owner` may call it |
| `DELETE /api/v1/admin/mcp-servers/{name}/access/{group_id}` | 204; 404 when the group does not use it |
| `GET /api/v1/admin/users/{user_id}/tool-access` | `{user_id, servers: {slug: [..] \| null}}` |
| `GET /api/v1/admin/users/{user_id}/gateway-key` | `{keys: [{user_id, gateway, state, key_alias, projected, projected_at, created_at}]}` (never the key) |
| `POST /api/v1/admin/users/{user_id}/gateway-key/rotate` | 204; 404 when the user has no key |
| `DELETE /api/v1/admin/users/{user_id}/gateway-key` | 204, revoked at once; 404 when none |

**Projection and lifecycle:**

- The proxy is written only from committed rows. A grant write, a membership change
  (`UserGroupService`, SCIM included) or a group deletion sets `grant_digest = NULL` on the
  affected keys in its own transaction; the projector (`LITELLM_PROJECTION_INTERVAL_SECONDS`,
  default 10, and right after an admin write) calls `/key/update` and stores the digest. A full
  reconcile every `LITELLM_RECONCILE_INTERVAL_SECONDS` (default 900) recomputes every key, so a
  path that forgot to mark still converges. Grant writes also bump the members' entitlement
  version.
- Revocation = `/key/delete`. A user's deletion (single, bulk, SCIM) or suspension marks the
  key `revoking` in that transaction; the projector deletes it at the proxy once committed and
  retries until the proxy confirms. The reconcile revokes the key of any user who is no longer
  active (SCIM `active=false` writes the status directly). The next use after reactivation
  mints a new key.
- Rotation = mint a new key, mark the old one `revoking` (`/key/regenerate` is Enterprise).
- Renewal (expiring keys): on a hand-out, a key with the margin or less left, or one without
  expiry while keys have one, is marked `revoking` with `revoke_not_before` = its `expires_at`
  (no expiry: now + the margin) and a new key is minted (logged, not audited). The projector
  deletes a `revoking` key only once `revoke_not_before` has passed; a user's revocation clears
  it on every key of the user (deleted at once). The reconcile marks active keys that expired
  unused `revoking`; the next use mints a new one. A key past its expiry is never re-projected.
- A key minted but not stored is deleted at the proxy at once.

### Tool-call content in the proxy's logs (Amendment 3)

- **Default: metadata only.** `packages/litellm-proxy/custom_logger.py`, in
  `async_pre_call_hook` with call type `call_mcp_tool` (which LiteLLM runs inside its pre-call
  tool check, after the call's metadata is set), replaces
  `model_call_details["mcp_tool_call_metadata"]` with a NEW dict whose `arguments` are `{}` and
  `content_logging` is `"off"` (the original shares its arguments dict with the call). In
  `async_post_call_failure_hook` it sets an `MCPToolResultError`'s `.message` (which LiteLLM's
  error information prefers) to the JSON-RPC code alone; this callback is registered before
  LiteLLM's own DB logger, which writes the failure row.
- **Debug sessions.** `PUT|DELETE /api/v1/admin/mcp-servers/{name}/content-logging`
  (`{"hours": 1|4|24}`), table `mcp_content_logging`, audit entity `mcp_content_logging`
  (`activate`/`deactivate`). The proxy reads `GET /api/v1/tool-gateway/litellm/content-logging`
  (`GATEWAY_INGEST_TOKEN`) → `{"servers": [{"server": <LiteLLM name>, "until": <ISO>}]}`, every
  30 s; a failed read keeps the last answer, and each entry ends at its `until` regardless. For
  such a server the logged copy carries `arguments` and (from `async_post_mcp_tool_call_hook`,
  before LiteLLM logs the call) `result`, both masked, with `content_logging: "debug_redacted"`
  and `content_logging_until`.

## Contract 6: the MCP front door

The `tool-gateway` service (`packages/tool-gateway`, ADR Amendment 10) serves outside chat
clients (ChatGPT, claude.ai) at `FRONT_DOOR_RESOURCE_URL` = `https://mcp.<env domain>/mcp`, a host
of its own (ADR point 9). Research, design, configuration and the realm setup are in
[../mcp-front-door.md](../mcp-front-door.md).

- **Host and routing.** The deployment routes exactly `/mcp`, `/mcp/code`,
  `/.well-known/oauth-protected-resource/mcp`, `/.well-known/oauth-protected-resource/mcp/code` and
  `/.well-known/oauth-protected-resource` of the mcp host (Exact matches, `Host` kept), and the
  prefixes `/mcp/sets/` and `/.well-known/oauth-protected-resource/mcp/sets/` (tool sets), to the
  `tool-gateway` Service (port 8080). On that host the service serves those paths and `/health`;
  on any other host only `/health` and its internal API. `POST /mcp` exactly (no redirect), `GET`
  405. console-backend serves no front door.
- **Discovery.** RFC 9728 metadata at `/.well-known/oauth-protected-resource/mcp` (the 401
  challenge's `resource_metadata`) and `/.well-known/oauth-protected-resource`: `resource` =
  `FRONT_DOOR_RESOURCE_URL` exactly, `authorization_servers` = `[OIDC_ISSUER]` (the same issuer
  tokens are validated against), `scopes_supported` = `FRONT_DOOR_SCOPES` without
  `offline_access`.
- **Token.** Issued by the identity provider with `aud` exactly `FRONT_DOOR_AUDIENCE` (no other
  audience), a person's `sub` and the client's `azp`. No token: 401 with an empty body; a refused
  token: 401 `invalid_token`; a service account's token: 403 `insufficient_scope` (each with
  `resource_metadata`). A present `Origin` other than the mcp host's own: 403. Never forwarded.
  console-backend's own bearer paths refuse a token that carries the front-door audience without
  also naming console-backend's client (`FRONT_DOOR_AUDIENCE` is set identically on both).
- **Identity: the trade.** `POST {CONSOLE_BACKEND_URL}/api/v1/tool-gateway/front-door/token`,
  `Authorization: Bearer <tool-gateway's own client-credentials token>` (aud `agent-console`, azp in
  console-backend's `FRONT_DOOR_TOKEN_CALLERS`, default `tool-gateway`), body `{"token": <the
  front-door token, unchanged>}` → `200 {"access_token", "expires_in", "user_id"}` (`no-store`):
  a token minted from the person's vaulted offline token whose `aud` names `tool-gateway` (scope
  `nannos-tool-gateway`), one audit record per mint (entity `front_door_client`, entity id the
  app's `azp`). Refusals `{code, message}`: 401 `invalid_front_door_token`, 404 `user_unknown`,
  409 `sign_in_required`, 403 `user_inactive`, 502 `identity_provider_unavailable`; 401
  `caller_unauthenticated` / 403 `caller_forbidden` refuse the gateway itself. The gateway caches
  a trade per front-door token hash until 30 s before `expires_in`, and exchanges the user's token
  (RFC 8693, as `tool-gateway`) per audience: `agent-console` (console tools, the LiteLLM key
  route, the connections route; `tool-gateway` is in `CONNECTIONS_TOKEN_CALLERS`) and Gatana's,
  cached per (user, audience). A refused exchange leaves that gateway's tools out (logged once).
- **Person not servable** (the trade refused): an empty `tools/list` and tool errors carrying
  console-backend's message, never an HTTP status.
- **Client.** Any client holding such a token is served (Amendment 8): which clients can get
  one is the identity provider's configuration. `azp` is recorded, never matched.
- **`tools/list`.** The user's gateway tools (each `TOOL_GATEWAYS` gateway listed for the user
  through `ringier_a2a_sdk.tools`, merged with `keep_owned` + `preferred_servers`) and the
  console's own tools (console-backend's `/mcp` over HTTP as gateway `console`, with the user's
  `agent-console` token; every tool it lists for that user except `console_grep_mcp_tools` and
  `console_list_mcp_servers`), ordered by name, 1–128-character names only, with `ttlMs` =
  `FRONT_DOOR_LISTING_TTL_SECONDS` and `cacheScope: "private"` on 2026-07-28. Names are
  `<server>_<tool>` in exposed form (`console_<tool>` without doubling); input and output schemas
  pass through. Annotations pass through as the server declares them (console tools: as
  console-backend's `/mcp` declares them per route; none declared, none sent). A server the user
  must connect first is one `connect_<server>` stand-in. A name two gateways serve is listed once,
  from the takeover rule's copy, and `tools/call` goes to the gateway it was listed from.
- **Code mode (Amendment 9).** `POST /mcp/code` (exactly), with its own metadata at
  `/.well-known/oauth-protected-resource/mcp/code` (`resource` = `<FRONT_DOOR_RESOURCE_URL>/code`);
  same token, audience and scope as `/mcp`. `tools/list` is two tools:
  - `search {query?, limit? (1–25, default 5)}`: `structuredContent` =
    `{tools: [{name, service, description (≤400 chars), readOnly, destructive?, inputSchema,
    outputSchema?}], total}`, or `{services: [{service, tools}], total}` for an empty query.
    Annotated read-only. Its description names the user's services, alphabetically.
  - `execute {code}`: JavaScript, top-level `await`; `tools.call(name, args)` resolves to the
    tool's MCP result `{content, structuredContent?, isError}` (an unknown name is a result
    with `isError`, not a throw); `return` / `text(value)` collect `output`; `console.log` is
    kept in `logs`. `structuredContent` = `{output: [...], error: string|null, calls_started,
    logs?}`, `isError` when `error` is set. Limits: 60 s, 64 MiB, 128 KiB of code, 2 MiB per
    tool result, 256 KiB of output, 100 calls (8 in flight), 4 scripts per process. Annotated
    not read-only, destructive, open world.
  Text content is a one-line summary; the data is in `structuredContent` only. Each call a
  script makes is recorded like a direct call plus `script_id`; the script is recorded as
  `tool: execute, server: code` with `script_id`, `code_chars` and `calls_started`, never the code.
- **`tools/call`.** Only a listed name; any other is JSON-RPC `-32602`. The gateway identifies the
  user with the exchanged token (Gatana: a bearer for its audience; LiteLLM: the user's key from
  the key route); a Nannos-held server gets the user's access token through the gateway's
  credential header (Contract 4, `NannosConnectionsProvider`), with the single refresh-and-retry
  (`call_with_upstream_retry`). Contract 2's `NeedCredentials` becomes a tool error whose text
  carries `connect_url` and the Connections page, with the model in the result's
  `_meta["nannos/need_credentials"]`.
- **Records: the tool-call log.** Table `tool_calls` in the gateway's schema
  (`TOOL_GATEWAY_DB_SCHEMA`, default `tool_gateway`) of the shared PostgreSQL (package migrations),
  one row per call or script: `id, at, user_id, channel ("front_door" or "agent"), client (azp),
  conversation, client_request` (`_meta["openai/session"]` / `_meta["openai/request_id"]`),
  `script_id, gateway, server, tool, outcome, elapsed_ms, arg_keys` (names only)`, calls_started,
  code_chars`. Writes never fail a call; rows older than `TOOL_CALL_RETENTION_DAYS` (90) are
  deleted. No `audit_logs` record and no usage row per call.
- **Tool sets (Amendment 12).** `POST /mcp/sets/<slug>` (exactly; a slug is lowercase letters,
  digits and single hyphens, at most 48 characters, anything else 404), with its own metadata at
  `/.well-known/oauth-protected-resource/mcp/sets/<slug>` (`resource` =
  `<FRONT_DOOR_RESOURCE_URL>/sets/<slug>`, the rest as `/mcp`'s; the 401 challenge names it);
  same token, audience and scope as `/mcp`. Metadata and challenge are served for every slug.
  The gateway reads the set's entries at console-backend as the user: `GET
  {CONSOLE_BACKEND_URL}/api/v1/tool-sets/<slug>/entries`, `Authorization: Bearer <the user's
  agent-console token>` → `200 {"slug", "tools": [entry]}` when the set is assigned to one of
  the user's groups, `404 {"detail": "Tool set not found"}` otherwise (no such set and not
  assigned alike; any other 404 is a console-backend without the route, which cannot say), and
  `403` before any lookup when the token's `azp` is not in `FRONT_DOOR_TOKEN_CALLERS`: the
  entries are the gateway's alone. The route is not in the public API; a member reads what a
  set is at `GET /api/v1/tool-sets/<slug>` (`{"slug", "name", "description", "tool_count",
  "url"}`, no entries). Cached per (user, slug) for `FRONT_DOOR_TOOL_SET_TTL_SECONDS`. An entry is
  `<server>/<tool>` (matched with the tool in its exposed form), `<server>/*` (every tool of
  that server; never `console/*`), or a console tool's name; console-backend refuses any other
  name without a `/`, and the gateway reads one as a console tool's only. A kept answer,
  a miss included, is one of at most 4096; concurrent reads of one (user, slug) are one request.
  `tools/list` is the user's `/mcp` listing filtered by the entries, plus the `connect_<server>`
  stand-in of a server the set names a tool of; `tools/call` accepts only those (any other name
  is `-32602`, also when a gateway did not answer the listing: only a name the set selects can
  be "could not be checked"). A set that is not the user's: an empty `tools/list` and a tool error, recorded
  with outcome `refused_tool_set`; console-backend not answering, or answering a 404 that is
  not this route's (an older console-backend): `tools/list` is the error `-32603` and a call a
  retryable tool error (`failed`), never cached. Administrators manage sets at
  `/api/v1/admin/tool-sets` (audited, entity `tool_set`); a set's slug never changes.
  `POST /mcp/sets/<slug>/code` is the set in code mode (the Code mode item below), with its own
  metadata at `/.well-known/oauth-protected-resource/mcp/sets/<slug>/code`: `search` and
  `execute` work on the tools the set selects, a script's call to any other name is the
  "unknown tool" result, and a set that is not the user's lists nothing and answers both tools
  with the same tool error. `code` is not a slug.
  A set is a narrower listing, not a boundary for the client: the token is the front door's
  (one audience for `/mcp`, `/mcp/code` and every set), so an app that holds it can call those
  too. What confines an app is what its user may use.
- **The agents' endpoint (Amendment 11)** (internal host): `POST /internal/mcp` (streamable HTTP,
  stateless; `?server=<slug>` narrows listing and calls to one server) and `GET
  /internal/v1/servers` → `{"servers": [{"slug"}]}` (`no-store`). Bearer: a person's access
  token from `OIDC_ISSUER` whose `aud` names `tool-gateway` (`TOOL_GATEWAY_CLIENT_ID`) and whose
  `azp` is in `TOOL_GATEWAY_AGENT_CALLERS` (default `orchestrator agent-runner voice-agent`);
  anything else 401, any request with an `Origin` 403. The user's Nannos id is
  console-backend's `GET /api/v1/auth/me` (`id`) with the user's `agent-console` token, reused per
  subject for `TOOL_GATEWAY_AGENT_IDENTITY_TTL_SECONDS` (300); a refused user lists nothing and
  gets tool errors. `tools/list` is the same per-user listing as `/mcp` without console tools,
  named `<server>_<tool>` (never sanitized; a connect stand-in is `<server>_connect`), schemas,
  annotations and `_meta` passed through. `tools/call` as on `/mcp`, except that Contract 2's
  `NeedCredentials` is the tool error's text as its envelope (`{"need_credentials": {...}}`,
  `connect_url` unchanged), plus `_meta["nannos/need_credentials"]`. Rows: channel `agent`,
  `client` = the agent's `azp`, `conversation` = header `X-Nannos-Conversation-Id` (≤200 chars).
  Agent side: `ringier_a2a_sdk.tools.NannosToolGateway` (name `tool-gateway`), the only gateway
  when `AGENT_TOOLS_VIA_TOOL_GATEWAY` is on (`agent_gateways_from_env`: `TOOL_GATEWAY_URL`,
  `TOOL_GATEWAY_AUDIENCE`); the agents exchange for that audience with the extra scope
  `TOOL_GATEWAY_SCOPE` (default `nannos-tool-gateway`, `exchange_scopes_for`), forward no upstream
  credential, and send the run's `conversation_id` (else its checkpoint thread) per call.
- **Query API** (internal host): `GET /api/v1/tool-calls` and `GET /api/v1/tool-calls/facets`,
  Bearer client-credentials token of a client in `TOOL_CALLS_READERS` (default `agent-console`)
  whose `aud` names `tool-gateway`. `?user_id, channel, client, server, tool, outcome,
  conversation, client_request, script_id` (repeatable, each with a `__not` twin; the three ids
  also `__contains` and `__not_contains`), `since, until, q, limit (1–200, 50), cursor` (unknown parameters 400) →
  `{"items": [ToolCall], "next_cursor"}`, newest first, `id` a string; facets → `{"servers",
  "tools": [{server, tool}], "clients", "channels", "outcomes"}` in `since`/`until` (default the
  retention window). console-backend's `GET /api/v1/admin/tool-calls` passes its query through.

## Function runtime (ADR point 6)

`packages/mcp-function-runtime` serves a tool module (`schema` plus
`async function <tool>(args, credentials)`) over streamable HTTP. `credentials.headers.authorization`
is the forwarded upstream token. The inbound header is `FUNCTION_CREDENTIALS_HEADER`,
default `authorization`. A credential failure is a tool error whose only content is
`{"errorCode": "credentials-rejected" | "credentials-missing", "message": ...}`, which the
`litellm` adapter reads. The forwarded header is trusted because only the proxy can reach the
runtime: a Kubernetes NetworkPolicy admits ingress from the proxy's pods alone (Amendment 1),
not a shared secret.

## Not built yet

- An admin UI for tool grants (the API is Contract 5).
- Tools of a server whose upstream wants the user's token to list are not shown to a user
  who has not connected it (LiteLLM lists as the user).
- Nannos-held credentials and LiteLLM tools on the voice agent's INBOUND calls: there is no
  user token to exchange (console-backend mints the Gatana bearer from the offline token),
  and the access-token and key routes deliberately accept only a user's own exchanged
  token. An inbound call's LiteLLM keys get no session (logged); its Gatana tools work.
