# LiteLLM as the MCP gateway: auth findings (ADR-0018)

Answers two of ADR-0018's open questions and records how LiteLLM v1.103.0 behaves when a user
has no working upstream credential, so the LiteLLM side of the `need-credentials` adapter matches
reality.

The `custom_auth` hook measured in sections A and B (`nannos_mcp_auth.py`) has since been removed:
its key fall-through runs through LiteLLM's commercially licensed enterprise wrapper (see
"Constraints found on the way"). What ships is the per-user-key design measured in
[Without `custom_auth`](#without-custom_auth-one-virtual-key-per-nannos-user) (ADR-0018,
Amendment 1). The hook's measurements are kept as the record of why.

## How this was measured

A throwaway stack on one Docker network: the proxy image built from `packages/litellm-proxy`
(LiteLLM v1.103.0 + `nannos_mcp_auth.py`), its own Postgres database, and a fixtures process
serving a fake identity provider (OIDC discovery + JWKS), a grants endpoint, three MCP echo
servers (one answering 401 unless it gets `Bearer good-token`) and two OpenAPI echo services (one
of them guarded the same way). Every upstream echoes the `Authorization` header it received.

Tokens were **signed locally** with a generated RSA key whose JWKS the fake provider served; no
real identity-provider token was used. Source references are to the LiteLLM v1.103.0 tree.

## A. Can the hook return per-user MCP permissions directly? **Yes.**

The hook returns the user's grant as `object_permission` on the `UserAPIKeyAuth` it builds, and
LiteLLM enforces it with no sync into its database.

Source: the MCP permission resolver reads that object as it is
(`MCPRequestHandler._get_key_object_permission`, `auth/user_api_key_auth_mcp.py`); server names in
`mcp_servers` are expanded to ids and servers named in `mcp_tool_permissions` are granted too
(`_get_allowed_mcp_servers_for_key`); tool filtering reads `mcp_tool_permissions`
(`get_allowed_tools_for_server`). Nothing reloads by `object_permission_id` while the object is
present.

Observed (grants: `user-a` = alpha, beta_tools, …; `user-b` = beta_tools plus only `whoami` on
alpha; `user-c` = nothing):

| caller | `tools/list` on the aggregated `/mcp` |
|---|---|
| user-a | `alpha-alpha_secret`, `alpha-whoami`, `beta_tools-beta_echo`, `beta_tools-whoami`, `openapi_echo-whoami`, … |
| user-b | `alpha-whoami`, `beta_tools-beta_echo`, `beta_tools-whoami` |
| user-c | `initialize` → **403** `The key has no MCP servers granted, or none of its granted servers is loaded and allowed for this client IP. …` |

Calls outside the grant are refused, as `isError` results:

- tool not granted: `Error: Tool 'alpha_secret' is not allowed for your key/team on server 'alpha'. Contact proxy admin for access.`
- server not granted: `Error: User not allowed to call this tool.`

What to know before relying on it:

- **An empty list means "unrestricted"** at several levels, so an empty grant must be LiteLLM's
  `no-mcp-servers` sentinel (the hook does this).
- **A LiteLLM user row cannot replace this.** For a caller with no key and no team, a user row's
  own `object_permission` is only a ceiling (`_apply_user_server_ceiling`): it narrows, it never
  grants. Projecting Nannos policy into LiteLLM users (ADR-0018 point 5) would therefore have to
  go through LiteLLM teams. A pull from Nannos at auth time (the hook's grants source, cached per
  user) needs no projection at all. The console-backend route it calls does not exist yet; the
  hook's contract is `GET <url with {sub}>` → `{"servers": [...], "tools": {server: [tools]}}`.
- **`allow_all_keys` servers** are added on top of every non-empty grant (and are all a token
  caller sees when no grants source is configured). Mark none when Nannos owns policy.
- The returned role must not be an admin-view role, which sees the whole registry. The hook
  returns `internal_user`.

## B. Is a caller-supplied upstream token forwarded to OpenAPI servers as it is to MCP servers? **Yes, identically.**

`x-mcp-<server>-authorization: Bearer <token>` reaches the upstream as `Authorization: Bearer
<token>`, for MCP servers and for `spec_path` servers alike, whether it is sent on the call only or
on every request of the session:

| upstream | header sent | upstream received |
|---|---|---|
| MCP `alpha` | none | `Authorization` absent |
| MCP `alpha` | `x-mcp-alpha-authorization: Bearer upstream-alpha` (on the call) | `Bearer upstream-alpha` |
| OpenAPI `openapi_echo` | none | `Authorization` absent |
| OpenAPI `openapi_echo` | `x-mcp-openapi_echo-authorization: Bearer upstream-openapi` (on the call) | `Bearer upstream-openapi` |
| either | the header on every request of the session | the header's value |

Source: `_resolve_openapi_tool_auth` (`mcp_server_manager.py`) forwards a per-server header
verbatim, with the same precedence as the MCP client path.

The caller's own token (in `Authorization`) never reached an upstream: across every upstream
request of the run none carried it, and no `x-` header was forwarded either. The hook sets the
auth object's `api_key`, which marks `Authorization` as the admission credential LiteLLM strips.

## What an unauthorized upstream looks like to the caller

Two server configurations were measured: plain (no `auth_type`) and `auth_type: oauth_delegate`.

| situation | plain | `oauth_delegate` |
|---|---|---|
| aggregated `tools/list`, missing or rejected token | the server's tools are **silently omitted** | same |
| aggregated `initialize` | 200 | 200 |
| MCP tool call, missing or rejected token | `HTTPStatusError: Client error '401 Unauthorized' for url '<upstream url>'`<br>`For more information check: https://developer.mozilla.org/en-US/docs/Web/HTTP/Status/401` | `Error: upstream authentication required (HTTP 401)` |
| OpenAPI tool call, missing or rejected token | `Error: upstream returned HTTP 401` | `Error: upstream authentication required (HTTP 401)` |
| per-server `/mcp/<server>`, no token | `initialize` 200, `tools/list` empty | `initialize` **401** `{"detail":"Unauthorized"}`, `www-authenticate: Bearer resource_metadata="<proxy>/.well-known/oauth-protected-resource/mcp/<server>"` |
| call to a tool LiteLLM has never listed since it started | `Error: Tool '<tool>' not found` | same |

Every tool-call failure is a JSON-RPC **result** with `isError: true` and HTTP 200, never a
JSON-RPC error. The plain mode's text embeds the upstream URL. The last row matters: until some
caller has listed a server's tools successfully, a call to them fails with "not found", not with
a 401 — so the adapter cannot rely on the 401 string alone, and Nannos's pre-flight (it knows
whether it sent a token) is the primary signal.

A bad token on the aggregated `/mcp` is answered with LiteLLM's own challenge, not the hook's
reason (the reason is in the proxy log): 401, `www-authenticate: Bearer error="invalid_token",
resource_metadata="<proxy>/.well-known/oauth-protected-resource/mcp"`, body
`{"detail":{"error":"authentication_required","message":"Authenticate with the gateway to use the MCP endpoint."}}`.

**Recommendation:** register Nannos-connected servers with `auth_type: oauth_delegate`. The
failure string is stable and the same for MCP and OpenAPI, and it carries no upstream URL.

## Configuration

```yaml
general_settings:
  custom_auth: nannos_mcp_auth.user_api_key_auth
  user_url_allowed_hosts: ["tools.internal"]   # OpenAPI specs on private addresses (see below)

mcp_servers:
  gmail:                                   # an MCP server whose user token Nannos holds
    url: https://mcp.example.com/gmail/mcp
    transport: http
    auth_type: oauth_delegate
  crm_api:                                 # an OpenAPI spec served as tools, same forwarding
    spec_path: http://tools.internal/crm/openapi.json
    url: http://tools.internal/crm
    auth_type: oauth_delegate
```

A Nannos tool call then carries:

```http
POST /mcp/ HTTP/1.1
Authorization: Bearer <identity-provider token exchanged for aud=<proxy client id>>
x-mcp-gmail-authorization: Bearer <the user's upstream access token>
```

`x-litellm-api-key: Bearer <token>` works in place of `Authorization` (verified).

## Constraints found on the way

- **No `-` in server names.** The proxy refuses to start: `Server name cannot contain '-'. Use an
  alternative character instead Found: beta-tools`. Tools are exposed as `<server>-<tool>` and the
  per-server header is `x-mcp-<server>-<header>`, so Nannos server slugs need a mapping at the
  LiteLLM boundary (for example `-` → `_`).
- **No OpenAPI server name may be a prefix of another server's name.** OpenAPI tools are looked up
  in a process-wide registry by `startswith(<server name>)` with no separator
  (`global_mcp_tool_registry.list_tools(tool_prefix=get_server_prefix(server))`). With servers
  `openapi_locked` and `openapi_locked_delegate`, a user granted only the first saw
  `openapi_locked_delegate-whoami` in `tools/list` (the call went to the first server), and a user
  granted only the second was refused (`Error: User not allowed to call this tool.`). Renaming the
  second server removed both effects.
- **OpenAPI specs on private addresses** are blocked by LiteLLM's SSRF guard (`URL targets a
  blocked address … add the host to user_url_allowed_hosts`), which fails proxy startup for a
  config-defined server.
- **The hook depends on the wrapper bundled in the upstream image.** LiteLLM calls `custom_auth`
  through `litellm_enterprise`'s `enterprise_custom_auth`, which is what lets a `None` return fall
  through to LiteLLM's own key auth. The package ships in the image and the call happens whether
  or not anyone opts in; no Enterprise feature is enabled. Whether running that code path in
  production is acceptable under the package's licence is a question for the integrator.
- **Model traffic is unchanged.** The same probe (master key, virtual key in `Authorization` and
  `x-litellm-api-key`, a wrong key, no key, a user token on `/chat/completions`, `/v1/models` and
  `/key/info`, a public route) gave byte-identical responses with and without the hook.

## Without `custom_auth`: one virtual key per Nannos user

The hook above returns `None` to hand LiteLLM keys back to LiteLLM, and that only works through
the `litellm_enterprise` wrapper, which is commercially licensed. This design uses no
`custom_auth` at all: console-backend (holding the master key) mints one LiteLLM virtual key per
Nannos user, carrying that user's MCP grant, and Nannos calls the MCP routes with it. Measured on a
throwaway proxy (stock image, its own Postgres database, same fixtures as above, config with no
`custom_auth`), on v1.103.0; v1.111.1 is covered in the next section.

### 1. The key's grant filters `tools/list` and refuses ungranted calls — yes

```http
POST /key/generate                      (Authorization: Bearer <master key>)
{"user_id": "user-a", "models": ["no-default-models"],
 "object_permission": {"mcp_servers": ["alpha", "beta_tools"],
                       "mcp_tool_permissions": {"alpha": ["whoami"]}}}

POST /key/generate
{"user_id": "user-b", "models": ["no-default-models"],
 "object_permission": {"mcp_servers": ["beta_tools", "locked_delegate", "deleg_openapi"]}}
```

`object_permission` is not echoed in the `/key/generate` response (it comes back `null`), but it
is stored and enforced. Calls send the key as `x-litellm-api-key: Bearer <key>` (`Authorization`
works too).

| key, route | `tools/list` |
|---|---|
| A, `/mcp/` | `alpha-whoami`, `beta_tools-beta_echo`, `beta_tools-whoami` |
| B, `/mcp/` | `beta_tools-beta_echo`, `beta_tools-whoami`, `deleg_openapi-whoami` (`locked_delegate` omitted: no upstream token) |
| A, `/mcp/alpha` and `/alpha/mcp` | `alpha-whoami` |
| A, `/mcp/beta_tools` | `beta_tools-beta_echo`, `beta_tools-whoami` |
| A, `/mcp/locked_delegate` (not granted) | `initialize` 401 `{"detail":"Unauthorized"}` |

Calls by key A: `alpha-whoami` succeeds; `alpha-alpha_secret` →
`Error: Tool 'alpha_secret' is not allowed for your key/team on server 'alpha'. Contact proxy admin for access.`;
`locked_delegate-whoami` → `Error: User not allowed to call this tool.`

### 2. Stopping the key from calling models — `models: ["no-default-models"]`, plus `allowed_routes`

| key body (besides `user_id` and `object_permission`) | `/chat/completions` | `/v1/models` | MCP |
|---|---|---|---|
| `"models": []` | **200** — an empty list means *all models* | all models | works |
| `"models": ["no-default-models"]` | 403 `The requested model 'mock-chat' is not available for this API key, …` (`key_model_access_denied`) | 200, empty list | works |
| `"allowed_routes": ["mcp_inference_routes"]` | 403 `Virtual key is not allowed to call this route. Only allowed to call routes: ['mcp_inference_routes']. Tried to call route: /chat/completions` | 403 (same message) | works |
| both | 403 (model check) | 403 (route check) | works |

Use both: `no-default-models` denies every model, and `allowed_routes` confines the key to the MCP
data plane (`mcp_inference_routes` = `/mcp`, `/mcp/...`, `/mcp-rest/tools/{list,call}`,
`/v1/mcp/tools`, …), so a leaked key cannot reach management or info routes either. Setting
`allowed_routes` on a key needs a proxy-admin caller, not a licence.

### 3. Updates, user rows, several keys per user

- **`/key/update` takes effect after the key cache expires**, not immediately:
  `{"key": "<key>", "object_permission": {"mcp_servers": ["beta_tools", "alpha"]}}` became visible
  after **60.5 s** with the default cache (a narrowing update after 60.7 s), and after **5.1 s /
  5.4 s** (widen / narrow) with `general_settings.user_api_key_cache_ttl: 5`. Per replica: every
  proxy replica holds its own in-memory copy. To revoke at once, delete the key instead (below).
- **A user row without `object_permission` leaves the key's grant alone**, as does no user row at
  all: `/key/generate` with a `user_id` does **not** create a user row (`/user/info` → 404), and a
  row made by `/user/new {"user_id": "…"}` (which, note, also mints a key of its own) changed
  nothing.
- **A user row *with* `object_permission` narrows every key of that user, immediately.**
  `/user/update {"user_id": "…", "object_permission": {"mcp_servers": ["alpha"]}}` (which creates
  the row if missing) cut key A to `alpha-whoami` on the next request; setting
  `{"mcp_servers": []}` lifted the ceiling again on the next request. It is an intersection: a
  user ceiling never grants a server the key lacks.
- **Several keys can share one `user_id`**, each with its own grant. A second key for user A with
  `{"mcp_servers": ["locked_delegate"]}` listed only `locked_delegate-whoami`, while the first key
  kept its own list.

### 4. `oauth_delegate` forwarding with the key in `x-litellm-api-key` — works

With key B in `x-litellm-api-key` and `x-mcp-<server>-authorization` per call:

| server | per-server header | result |
|---|---|---|
| `locked_delegate` (MCP) | none / `Bearer nope` | `Error: upstream authentication required (HTTP 401)` |
| `locked_delegate` (MCP) | `Bearer good-token` | upstream received `Authorization: Bearer good-token` |
| `deleg_openapi` (OpenAPI) | none / `Bearer nope` | `Error: upstream authentication required (HTTP 401)` |
| `deleg_openapi` (OpenAPI) | `Bearer good-token` | upstream received `Authorization: Bearer good-token` |

The key in `Authorization` (no `x-litellm-api-key`) plus the per-server header also works. A
plain `Authorization: Bearer <upstream token>` next to `x-litellm-api-key` is forwarded on a
per-server route (`/mcp/locked_delegate`), but on the aggregated `/mcp` LiteLLM withholds it from
the listing whenever two delegate servers are in scope, and one call in our runs did not get it
either. Use the per-server header.

### 5. Rotation — generate a new key, delete the old one

`/key/regenerate` is refused without a licence (HTTP 500, `Regenerating Virtual Keys is an
Enterprise feature, …`). Generate-then-delete works: the new key listed the same tools; after
`POST /key/delete {"keys": ["<old key>"]}` the old key got 401 at once (`Authentication Error,
Invalid proxy server token passed. … Unable to find token in cache or
LiteLLM_VerificationTokenTable`) while the new one kept working. Deleting is immediate, unlike an
update.

### 6. Licence checks on this path — none hit

Grepped `premium_user`, `_premium_user_check`, `not_premium_user` and `_license_check` in the
modules this path runs through (`auth/user_api_key_auth.py`, `auth/auth_checks.py`,
`auth/route_checks.py`, `management_endpoints/key_management_endpoints.py`,
`management_endpoints/internal_user_endpoints.py`, and the MCP `server.py`,
`mcp_server_manager.py`, `auth/user_api_key_auth_mcp.py`, `openapi_to_mcp_generator.py`). The
gated features are ones this design does not use: external JWT / OAuth2 auth, key `tags` and the
premium metadata fields (guardrails, policies, logging, …), `model_max_budget`, a model access
group on a wildcard model, `/key/regenerate`, and the proxy-wide `allowed_routes` /
`admin_only_routes` in `general_settings` (the per-key `allowed_routes` is not gated). `/user/new`
checks a user count only against an installed licence's `max_users`; with no licence it never
refuses. The MCP modules contain no licence checks apart from the JWT bridge and IdP token
exchange, which are not used here. Every request above succeeded or failed for the reason shown,
with no licence error.

One thing to know for the licence question: the stock image calls
`litellm_enterprise`'s `enterprise_custom_auth` on **every** request whenever that package is
installed (`user_api_key_auth.py`, the `if enterprise_custom_auth is not None` branch), with or
without `custom_auth` configured; without a hook it returns at once. The per-user-key design does
not depend on it.

## v1.111.1

Items 1–6 above repeated on `ghcr.io/berriai/litellm:v1.111.1` (stable, 2026-11-29) with the same
request bodies, on a fresh database of its own. Unless listed here, every response, `tools/list`
and error string was identical to v1.103.0, including the `oauth_delegate` forwarding table, the
`upstream authentication required (HTTP 401)` strings, the plain-mode strings
(`HTTPStatusError: Client error '401 Unauthorized' for url '…'`, `Error: upstream returned HTTP 401`),
`Error: Tool '<tool>' not found` before a first successful listing, and the 403 for
`no-default-models`.

What changed:

- **`/key/update` is immediate.** A changed `object_permission` was in force on the next request
  (0.1 s, widening and narrowing), where v1.103.0 needed the key-cache TTL (60 s). The update
  invalidates the cached key and its object permission, and broadcasts the invalidation to the
  other workers over Redis pub/sub (`publish_auth_cache_invalidation`), so with several replicas it
  is immediate only where they share a Redis. The `/key/update` response now echoes
  `object_permission`; `/key/generate` still returns it as `null`.
- **The route check runs before the model check.** A key with both `models: ["no-default-models"]`
  and `allowed_routes: ["mcp_inference_routes"]` now gets
  `403 Virtual key is not allowed to call this route. Only allowed to call routes: ['mcp_inference_routes']. Tried to call route: /chat/completions`
  on `/chat/completions` (v1.103.0 answered with the model 403). Either way the call is refused.
- **A deleted or unknown key** now gets `Authentication Error, Invalid API key provided.` with no
  key hash (v1.103.0: `Authentication Error, Invalid proxy server token passed. … Key Hash (Token)
  =… Unable to find token in cache or LiteLLM_VerificationTokenTable`).
- **The OpenAPI name-prefix bug is fixed.** OpenAPI tools are now looked up by
  `<server name>` plus the separator. With `openapi_locked` and `openapi_locked_delegate` both
  registered, a key granted only `openapi_locked` lists only `openapi_locked-whoami` and is refused
  (`Error: User not allowed to call this tool.`) on `openapi_locked_delegate-whoami`; a key granted
  only the second lists and calls it normally.
- **`-` in server names is still refused** at startup, with the same message
  (`Server name cannot contain '-'. …`).
- **Package layout:** the MCP server moved from `litellm/proxy/_experimental/mcp_server/` to
  `litellm/proxy/mcp_server/`. The image's entrypoint is now `/app/docker-entrypoint.sh
  [component] [args]`; arguments starting with `-` (the proxy image's
  `--config … --port 4000`) still run the monolithic proxy. The config keys used here
  (`mcp_servers`, `auth_type: oauth_delegate`, `spec_path`, `user_url_allowed_hosts`, key
  `object_permission`, `models`, `allowed_routes`) are unchanged.

**Database migration from v1.103.0.** A database that v1.103.0 had migrated and used (keys,
users, object permissions, a deleted key) was copied (`CREATE DATABASE … TEMPLATE …`) and v1.111.1
started on the copy: 184 applied migrations became 252, none failed or rolled back, and the proxy
was serving after 11 s. A key minted by v1.103.0 kept its grant (`alpha-whoami` only on alpha,
`alpha_secret` refused) and its model block, and the key deleted under v1.103.0 stayed rejected.
As with every LiteLLM bump, rolling back needs a database snapshot.

**Licence checks (item 6).** None was hit. Authentication now runs through a Rust core
(`litellm/rust/crates/gateway-auth-core`, bound into Python as `litellm.rust_bridge`): its plan
picks one of `Public`, `OAuth2Introspection`, `OAuth2Proxy`, `JwtWithOperatorCode`, `Jwt`,
`PassThroughOpen` or `Key`, and only OAuth2 introspection and the two JWT plans require a licence
(`PremiumRequired::OAuth2` / `::Jwt`); a JWT-shaped token is treated as an opaque key when JWT auth
is off. Operator-configured `public_routes` are honoured only with a licence. `gateway-mcp`
contains no licence checks. On the Python side the gated features are the same as in v1.103.0
(key `tags` and the premium metadata fields, now also `denied_passthrough_routes`;
`model_max_budget`; a model access group on a wildcard model; `/key/regenerate`, still a 500 without
a licence; proxy-wide `allowed_routes` / `admin_only_routes`; the MCP JWT bridge and OAuth2
introspection), and `/user/new` still checks a user count only against an installed licence. The
stock image still calls `litellm_enterprise`'s `enterprise_custom_auth` on every request when the
package is installed (it is, `litellm_enterprise 0.1.86.post1`), returning at once when no
`custom_auth` is configured.
