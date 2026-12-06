# The MCP front door for outside chat clients

ADR-0018 point 9, as built. ChatGPT, claude.ai and other remote-MCP clients connect to
console-backend at `https://mcp.<env domain>/mcp`, a host of its own. The identity provider (Keycloak) is
the authorization server. Nannos decides what each client may see and call. The interface
is pinned in [Contract 6](adr/0018-contracts.md#contract-6-the-mcp-front-door).

This file has three parts:

1. What the outside clients and Keycloak support, as researched on 2026-12-01, with sources.
2. How the front door works, and the decisions behind it.
3. The realm configuration an administrator applies (this repository changes no realm).

## 1. What the clients and Keycloak support

### Compatibility matrix

Tags: **R** = read in a primary source, **I** = inferred. Sources are listed below the table.

| | ChatGPT | claude.ai (web, desktop, mobile) | Keycloak 26.8 |
|---|---|---|---|
| Protected-resource metadata (RFC 9728) | Reads the `resource_metadata` pointer of a 401's `WWW-Authenticate`, or `/.well-known/oauth-protected-resource`. Needs `resource` and `authorization_servers` (R) [O1] | Needs a 401 carrying `resource_metadata`; probing the well-known URL is only a fallback. Uses the first `authorization_servers` entry. `resource` must equal the URL exactly as the user entered it (R) [C1] | Not its job: the MCP server serves it (R) [K3] |
| Authorization-server metadata | RFC 8414 or OpenID discovery. `issuer` must match the metadata exactly, and every authorization response must return `iss` (RFC 9207) (R) [O1] | RFC 8414 or OpenID discovery (R) [C1][C2] | Both. RFC 8414 path insertion (`/.well-known/oauth-authorization-server/realms/<realm>`) since 26.4 (R) [K4]. Always advertises `authorization_response_iss_parameter_supported: true` (R) [K5] |
| Dynamic client registration (RFC 7591) | Supported. Registers once per connection and reuses the client (R) [O1] | Supported. Registers a new public client on every fresh connection (R) [C1] | Supported. Anonymous registration is governed by client registration policies; the Trusted Hosts policy starts empty, so it is closed by default (R) [K6] |
| Client ID metadata documents (CIMD) | Preferred. Client id `https://chatgpt.com/oauth/client.json` (R) [O1][O3] | The default choice when the authorization server advertises `client_id_metadata_document_supported: true` and `none` among its token endpoint auth methods. Client id `https://claude.ai/oauth/mcp-oauth-client-metadata` (R) [C1][K3] | Experimental (`--features=cimd`). Keycloak's own guide documents claude.ai and says ChatGPT's document is **not** supported (R) [K3] |
| Pre-registered client | "User-defined OAuth client": client id, optional secret, token endpoint auth method (R, vendor guides) [V1][V2] | "Use your own OAuth client": client id, optional secret (R) [C3] | An ordinary OIDC client (R) |
| PKCE | S256; refuses an authorization server whose metadata lacks it (R) [O1] | S256 on every request (R) [C1] | Advertises `plain` and `S256`; enforceable per client, or for every dynamically registered client with the `pkce-enforcer` client-policy executor (R) [K5][K7] |
| Resource indicators (RFC 8707) | Sends `resource` on the authorization and token requests; expects it in `aud` (R) [O1] | Sends `resource` = the MCP URL on both requests (R) [C2] | Ignored unless `--features=resource-indicators` (experimental); with it, `aud` holds only the resource and an unknown value is `invalid_target`. Without it, an Audience mapper puts the audience in (R) [K3] |
| Redirect URI | `https://chatgpt.com/connector_platform_oauth_redirect` when the authorization server meets issuer identification, else `https://chatgpt.com/connector/oauth/{callback_id}`; copy it from the app's settings (R) [O1] | `https://claude.ai/api/mcp/auth_callback` (R) [C1] | Exact match against the client's registered URIs (R) |
| Token endpoint auth | CIMD: `none` or `private_key_jwt`. What its DCR registers is not documented; a forum report says a confidential client (I) [O1][X1] | Public client (`none`) for DCR and CIMD (R) [C1] | Advertises `none` only when CIMD is on (R) [K5] |
| Scopes | Requests the advertised OIDC scopes (`openid`, `email`, `profile`) (R) [O1] | Requests the metadata's `scopes_supported` and appends `offline_access` when the authorization server lists it (R) [C1] | Unknown scope values in a request are dropped (I) |
| Transport | Streamable HTTP and SSE (R) [O2] | Streamable HTTP; SSE selectable (R) [C3] | — |

The MCP authorization specification (2025-11-25) [S1]: the server serves protected-resource
metadata and answers 401 with `WWW-Authenticate`; clients try a pre-registered client, then
CIMD, then DCR; PKCE S256 is required; the server MUST validate that a token was issued for
it (audience) and MUST NOT pass the client's token through to upstream APIs. The 2026-07-28
revision deprecates DCR (kept for at least twelve months).

**Consequences for Nannos:**

- **Clients that publish a metadata document use a client named by that URL** (ADR-0018
  Amendments 6 and 7): claude.ai, ChatGPT, Claude Code, Codex, OpenCode, VS Code. The realm
  provisioning creates them; Keycloak runs with `--features=cimd` only so its discovery advertises
  CIMD and the clients send their URL as client id; with no CIMD client policy, Keycloak finds our
  client and never fetches the document. Public clients, except ChatGPT, which authenticates with
  `private_key_jwt` against the JWKS URL its document names. No administrator setup in the product.
- **Clients without a metadata document** (for example Cursor) use a confidential client per
  deployment whose id and secret an administrator enters once (Amendment 5, now the fallback).
  Dynamic registration stays closed.
- **DCR is the one self-service route both clients take with a stock Keycloak.** CIMD does not
  cover ChatGPT in Keycloak and is experimental; leaving it off also keeps claude.ai on DCR.
  It remains possible for a deployment that wants it (§3.2, §3.3).
- **A dynamically registered client has a random id**, and claude.ai registers a new one per
  connection. For such deployments the front door also recognises a client by its registered
  redirect URIs.
- **The audience comes from a client scope with an Audience mapper**, not from resource
  indicators, until that feature leaves experimental status.

### Sources

- [O1] https://developers.openai.com/apps-sdk/build/auth
- [O2] https://developers.openai.com/api/docs/guides/developer-mode.md
- [O3] https://chatgpt.com/oauth/client.json
- [V1] https://developer.salesforce.com/docs/platform/hosted-mcp-servers/guide/chatgpt.html
- [V2] https://airtable.com/developers/agents/mcp/chatgpt
- [C1] https://claude.com/docs/connectors/building/authentication.md
- [C2] https://claude.com/docs/connectors/building/troubleshooting.md
- [C3] https://claude.com/docs/connectors/custom/add-unlisted.md
- [S1] https://modelcontextprotocol.io/specification/2025-11-25/basic/authorization
- [K3] https://www.keycloak.org/securing-apps/mcp-authz-server
- [K4] https://www.keycloak.org/2025/09/keycloak-2640-released
- [K5] Keycloak source, `services/src/main/java/org/keycloak/protocol/oidc/OIDCWellKnownProvider.java`
- [K6] https://www.keycloak.org/securing-apps/client-registration
- [K7] Keycloak source, `services/.../clientpolicy/executor/PKCEEnforcerExecutor.java`
- [K8] Keycloak source, `services/.../clientregistration/policy/impl/TrustedHostClientRegistrationPolicy.java`
- [K9] Keycloak source, `services/.../clientpolicy/condition/ClientUpdaterContextConditionFactory.java`
- [X1] https://community.openai.com/t/dynamic-client-registration-should-be-optional-for-custom-connectors/1356365

## 2. How the front door works

### Where it lives

On a host of its own, `https://mcp.<env domain>/mcp` (for example
`https://mcp.d.nannos.ringier.ch/mcp` on dev, `https://mcp.nannos.ringier.ch/mcp` on prod), not
on the console's host. The console's `/mcp` serves console tools to Nannos's own services, which
call it with their own tokens and expect a handshake without one; the front door must challenge
every unauthenticated request with a 401 pointing at its metadata and accept only tokens minted
for it. Separate hosts keep the two apart completely and give the front door the URL the RFC 9728
metadata locations are derived from.

`FRONT_DOOR_RESOURCE_URL` is that URL. console-backend serves the front door **only** for requests
whose `Host` is the host of that URL (a Starlette `Host` route ahead of every other route), and
on that host only these exact paths:

| Path (on the front door's host) | Purpose |
|---|---|
| `POST /mcp` | MCP over streamable HTTP, stateless. No redirect to `/mcp/`; `GET` is 405 (`Allow` names `POST`) |
| `GET /.well-known/oauth-protected-resource/mcp` | RFC 9728 metadata; the 401 challenge points here |
| `GET /.well-known/oauth-protected-resource` | The same, for clients that probe the host's root |

Every other path on that host is 404, so the console's API and its `/mcp` are unreachable there;
the console's host serves no front door and no metadata. The old `/mcp/front-door` path and its
metadata next to the endpoint are gone. With the front door off, its host answers 404 throughout.

**Routing the deployment must provide.** A DNS name `mcp.<env domain>` and a TLS certificate for
it on the load balancer, which forwards to console-backend's API port, keeping the `Host` header,
exactly these three paths of that host:

| Match | Path |
|---|---|
| Exact | `/mcp` |
| Exact | `/.well-known/oauth-protected-resource/mcp` |
| Exact | `/.well-known/oauth-protected-resource` |

console-backend gets `FRONT_DOOR_ENABLED=true`, `FRONT_DOOR_RESOURCE_URL=https://mcp.<env
domain>/mcp` and `FRONT_DOOR_SCOPES=nannos-front-door-<env>` (the client scope of §3.1);
`FRONT_DOOR_AUDIENCE` defaults to the resource URL. `example-k8s-deployment/base/gateway.yaml`
(`front-door-route`) shows the route.

**Locally**, a slot's front door is `http://mcp.localhost:<backend port>/mcp` (`mcp.localhost`
resolves to loopback): the backend directly, because the console's dev server proxies with
`changeOrigin` and so rewrites `Host`. Tests reach it with that `Host` header. A tunnel for an
outside client must forward its own host name as `Host` and goes in `FRONT_DOOR_RESOURCE_URL`.

### The wire, and which spec rule it follows

The server is FastMCP 4 (`routers/front_door_mcp.py`) on the MCP Python SDK 2.3: FastMCP's
`RemoteAuthProvider` serves the metadata and the challenge, `FrontDoorTokenVerifier` (a FastMCP
`TokenVerifier`) checks the bearer, FastMCP's host/origin guard checks `Origin`, and a FastMCP
middleware answers `tools/list` and `tools/call` for the request's caller.

| Situation | Answer |
|---|---|
| No bearer token | 401, empty body, `WWW-Authenticate: Bearer scope="…", resource_metadata="…"` (RFC 6750 §3.1: no `error`) |
| A token that is not a front-door access token (signature, issuer, audience, expiry, an ID token, no `sub`/`azp`) | 401, `error="invalid_token"` plus `resource_metadata` |
| A client's service-account token | 403, `error="insufficient_scope"` plus `resource_metadata`: valid, but not a person's |
| An `Origin` header other than the front door's own origin | 403 (MCP transport rule against DNS rebinding); no `Origin` (a product's servers) passes |
| A person Nannos cannot serve: never signed in, not active, no vaulted sign-in, or a client without a profile | `tools/list` is empty; a call is a tool error (`isError`) saying why and what to do. Not an HTTP status: a 403 reads as "step up your scopes" to an MCP client, and no new sign-in at the client fixes these |
| `tools/call` of a name the caller is not listed | JSON-RPC error `-32602` (audited as `refused_unknown`) |
| A listed tool refused by policy (risk raised since listing) or failing upstream | a tool error (`isError`) |

- **Issuer.** The metadata's `authorization_servers` is `OIDC_ISSUER`, exactly, and tokens are
  validated against that same value; there is no separate override.
- **Scopes.** `scopes_supported` and the challenge's `scope` are `FRONT_DOOR_SCOPES`, never
  `offline_access` (the identity provider's business; claude.ai adds it itself when offered).
  They are requested, not required in the token: the audience is the gate.
- **Listing.** Ordered by name. On protocol 2026-07-28 it carries `ttlMs` =
  `FRONT_DOOR_LISTING_TTL_SECONDS` and `cacheScope: "private"` (a per-user list). Names are
  1–128 characters; a longer gateway, console or `connect_*` name is not served.
- **No re-listing per call.** mcp 2.3 checks a 2026-07-28 call's `Mcp-Param-*` headers against
  the tool's input schema; FastMCP serves it from the schema cache its last listing filled, so a
  call never triggers a per-user listing (a miss skips the check).

### A request

1. **Token.** As in the table above. `aud` must contain `FRONT_DOOR_AUDIENCE` (default: the
   resource URL).
2. **User.** `sub` must be a known, active Nannos user (one who has signed in to the console at
   least once); otherwise nothing is listed and calls say why.
3. **Client.** `azp` is matched to a profile:
   - an exact `client_id` rule (a pre-registered client, or a CIMD URL); otherwise
   - a `redirect_uri_prefix` rule: the client's redirect URIs are read from the identity
     provider's admin API (cached for 10 minutes), and every one of them must start with
     the prefix; the longest matching prefix wins.

   No match means no tools.
4. **`tools/list`.** The user's own tools (and, when the profile selects them, the console's
   own tools, below), listed through the tool-gateway seam as the console lists them (so the gateway's per-user view, and with it the user's access
   policy, applies), narrowed to the profile's selectors and to the tools whose risk is
   below the profile's ceiling. A server name both Gatana and the Nannos-administered gateway
   serve is listed once, from the copy the takeover rule picks for the user (ADR-0018
   Amendment 4), and its calls go to that gateway. A tool is named `<server>_<tool>` in exposed
   form; its schema passes through, its annotations do not (below). Listings are cached per
   user and profile for `FRONT_DOOR_LISTING_TTL_SECONDS` (60).
5. **`tools/call`.** Only a currently listed name. The call goes to the gateway
   that serves the tool, as the user:
   - **Identity.** The gateway sees the user through a token minted from their vaulted
     offline token, the path scheduled runs and the voice agent use (ADR-0011). The outside
     client's own token never leaves the front door: the MCP specification forbids passing
     it through, and it is minted for the front door alone.
   - **Upstream credential.** When Nannos holds the server's connections, the user's
     upstream access token travels in the gateway's credential header (Contract 4).
   - **Missing connection.** A missing connection is a tool error whose text carries the
     connect link and the Connections page, with the `need_credentials` model in the
     result's `_meta` under `nannos/need_credentials` (not `structuredContent`, which a
     tool's output schema governs). A gateway's own `need-credentials` answer is translated
     the same way.

### Annotations are Nannos's

Upstream tool annotations are not trusted: a client may skip asking the user before a tool
marked read-only. The exposed tool's annotations come from Nannos's own knowledge:

| Tool | `readOnlyHint` | `destructiveHint` |
|---|---|---|
| Risk below 0.4 (the read-only cut, the default ceiling) | `true` | `false` |
| Any other listed tool | `false` | `true` |
| A console tool | `true` when its route only reads (GET, or the read-only searches below), else `false` | the opposite |
| A `connect_<server>` stand-in | `true` | `false` |

The upstream's `readOnlyHint` no longer lowers an unscored tool's risk estimate; the upstream's
`destructiveHint` can still raise it (a hint may make the gate stricter, never laxer). The
single refresh-and-retry after a rejected Nannos-held token (Contract 4) still reads the
upstream's `readOnlyHint`/`idempotentHint`, as the agents do.

### The console's own tools

A profile can also offer the console's own MCP tools (`console_*`, `scheduler_*`: the
routes the console serves on `/mcp` to Nannos's agents), under the server name `console`.
They are off unless a profile selects them.

- **`console/*` gives the read-only ones:** GET routes, plus web search, web query, web fetch
  and skill search, which read through a POST. They are listed with `readOnlyHint` and
  estimated as reads.
- **Writes only when named.** A console tool that creates, changes or deletes something
  (sub-agents, skills, playbooks, scheduled jobs, group default jobs, bug reports) is listed
  only when the profile names it, for example `console/scheduler_create_job`. It is still
  subject to the risk ceiling: unscored writes estimate at 0.6 or more, so they need a
  ceiling above that and a reason.
- **Never under `console/*`:** `console_grep_mcp_tools` and `console_list_mcp_servers`. They
  list the user's gateway tools, which the client already has through the front door, and
  they need the user's own gateway identity.
- **Names.** Server-prefixed like gateway tools, without doubling a prefix:
  `console_list_models`, `console_scheduler_list_jobs`.
- **How a call runs.** In process, as the user the front door resolved. The client's token
  never reaches the console's bearer validation. The route runs through the same executor as
  `/mcp`, so its own permission checks apply to exactly that user. Calls are audited and
  logged as `front_door` usage like gateway calls, with argument names only.

### Safe default for risk

An outside client has no Nannos approval card, so the risk gate cannot ask. The rule is
therefore to refuse what it would have asked about:

- **What is refused.** A tool at or above its profile's `risk_ceiling` is neither listed nor
  callable. The ceiling defaults to 0.4, the read-only cut the console's one-off invoke uses.
- **The hard cap.** The ceiling is at most 0.8, the agents' default approval threshold. A
  call an agent would have asked the user to approve is never run from an outside client.
- **The score used.** A tool's recorded score (`tool_risk_scores`) counts at its worst case
  for any arguments: its base score or any argument pattern's score.
- **An unscored tool.** Its score is estimated the way agent-common's scorer falls back:
  - 0.3 for a read: a console route that only reads, a GET/HEAD/OPTIONS description, or a read
    verb in the name (never the upstream's `readOnlyHint`);
  - 0.6 for a write verb;
  - 0.7 for anything else;
  - 0.95 for a name like `exec`, `run` or `delete`.

  A destructive name or `destructiveHint` floors the score at 0.9.
- **Fresh scores.** The score is checked again at call time, so a score recorded after the
  listing was cached still refuses the call.
- **Standing approvals do not apply.** The user's bypass rules are for agent turns, which
  have a card to fall back on.

### Records

- **Audit.** Every call, refused or not, is an audit record: entity `front_door_client`,
  action `tool_call`. It carries the OAuth client, profile, server, tool, outcome, risk,
  argument **names** and elapsed time, never argument values.
- **Usage.** Every forwarded call is also a usage row: service `front_door`, one
  `tool_calls` unit, cost 0.

### Configuration (console-backend)

| Variable | Default | Meaning |
|---|---|---|
| `FRONT_DOOR_ENABLED` | `false` | Serve the front door and its metadata (its host answers 404 otherwise) |
| `FRONT_DOOR_RESOURCE_URL` | `FRONTEND_URL`'s scheme and port, `mcp.` + its host, path `/mcp` | The canonical URL users enter; its host is the only one the front door answers (it must differ from the console's) and its path the endpoint's. Deployed: `https://mcp.<env domain>/mcp` |
| `FRONT_DOOR_AUDIENCE` | the resource URL | The `aud` a token must carry |
| `FRONT_DOOR_SCOPES` | `nannos-front-door` | `scopes_supported`, and the 401's `scope` (`offline_access` dropped). Deployed: `nannos-front-door-<env>` |
| `FRONT_DOOR_LISTING_TTL_SECONDS` | `60` | Listing cache per user and profile, and the listing's `ttlMs` |
| `FRONT_DOOR_CALL_TIMEOUT_SECONDS` | `120` | One forwarded call |
| `FRONT_DOOR_CLIENT_LOOKUP_TTL_SECONDS` | `600` | Cache of a client's redirect URIs |

Recognising dynamically registered clients needs the identity provider's admin API
(`KEYCLOAK_ADMIN_CLIENT_ID` / `_SECRET`, which group sync already uses; reading clients
needs `view-clients`, included in `manage-clients`).

**The front-door audience must never be console-backend's own client id.** The backend's
REST and socket bearer paths accept only access tokens whose `aud` names this backend's
client (`OIDC_BEARER_AUDIENCE_MODE=report` accepts other audiences and logs them), and a
token that carries the front-door audience without also naming this backend's client is
refused in either mode. A token given to an outside client therefore cannot call the console
API. The front door, in turn, accepts only access tokens carrying its own audience (an ID
token is refused, as on every console Bearer path).

### Admin API

Admin only; every write is audited.

- `GET|POST /api/v1/admin/front-door/profiles`, `GET|PATCH|DELETE …/profiles/{id}`. A
  profile has `name`, `tools` (selectors `<server>/<tool>` or `<server>/*`) and
  `risk_ceiling` (above 0, at most 0.8). A profile still assigned to a client cannot be
  deleted (409).
- `GET|POST /api/v1/admin/front-door/clients`, `PATCH|DELETE …/clients/{id}`. A client has
  `display_name`, `match_kind` (`client_id` | `redirect_uri_prefix`), `match_value`,
  `profile_id` and `enabled`. The listing also returns the resource URL and the
  authorization server to give users.

Typical rules once the realm is configured as below:

| Client | `match_kind` | `match_value` |
|---|---|---|
| claude.ai (DCR) | `redirect_uri_prefix` | `https://claude.ai/api/mcp/auth_callback` |
| ChatGPT (DCR) | `redirect_uri_prefix` | `https://chatgpt.com/connector_platform_oauth_redirect` (or `https://chatgpt.com/connector/oauth/` if ChatGPT uses per-app callbacks) |
| A client with a metadata document (Amendments 6, 7) | `client_id` | its metadata-document URL, e.g. `https://claude.ai/oauth/mcp-oauth-client-metadata`, `https://chatgpt.com/oauth/client.json`, `https://claude.ai/oauth/claude-code-client-metadata` |
| A client without one (Amendment 5 fallback) | `client_id` | its client id, e.g. `front-door-cursor-dev` |

## 3. Realm configuration (for an administrator to apply)

Nannos does not change the realm. Apply the following in the Keycloak admin console (26.4 or
later; 26.8 was current when this was written). `<resource>` below is the front door's URL,
for example `https://mcp.example.com/mcp`.

Apply §3.1, §3.5 and §3.6, and §3.4 only for clients without a metadata document. §3.2 and §3.3 are only for a deployment that opens dynamic client
registration instead of pre-registered clients (ADR-0018 Amendment 5).

### 3.1 The front-door audience: a client scope

1. **Create the scope.** Client scopes → Create client scope:
   - Name: `nannos-front-door` (it must match `FRONT_DOOR_SCOPES`)
   - Type: **Optional**
   - Protocol: OpenID Connect
   - Include in token scope: ON
2. **Add the audience mapper.** In that scope: Mappers → Configure a new mapper → **Audience**:
   - Name: `front-door-audience`
   - Included Custom Audience: `<resource>` (or your `FRONT_DOOR_AUDIENCE`)
   - Add to access token: ON
   - Add to lightweight access token: ON
   - Add to ID token: OFF
3. **Make it available to new clients.** Client scopes → `nannos-front-door` stays in the
   realm's default **optional** scopes, so every client created afterwards, including a
   dynamically registered one, can request it. Clients request it because the
   protected-resource metadata and the 401 challenge name it.

   *If a client does not request it* (its tokens then fail with `invalid_token`), make the
   scope a realm **default** scope instead. Every client registered afterwards then carries
   the audience. The front door still serves nothing to a client without a profile, and the
   console API still refuses such tokens.
4. **Alternative, not recommended while experimental:** start Keycloak with
   `--features=resource-indicators` and leave `FRONT_DOOR_AUDIENCE` at the resource URL.
   Both clients send `resource`, and `aud` then holds only the resource.

### 3.2 Dynamic client registration (only if chosen): only the allowed clients' redirect URIs

Realm settings → Client registration → **Anonymous access policies**:

1. **Trusted Hosts:**
   - Trusted Hosts: `claude.ai`, `chatgpt.com`
   - Client URIs Must Match: **ON**. Redirect URIs, and the other URIs a registration
     carries, must be on those hosts.
   - Host Sending Client Registration Request Must Match: **OFF**. Keycloak checks the
     sender by reverse DNS of its IP address, which the vendors' egress addresses do not
     resolve to.
2. **Allowed Client Scopes:** allow `nannos-front-door` (and keep "Allow Default Scopes"
   ON), so a registration that asks for it is not refused.
3. **Max Clients:** raise it above the default 200. claude.ai registers a new client per
   connection. Plan a periodic clean-up of unused dynamically registered clients.
4. **Consent Required:** keep **ON**. The user sees which client asks for access.
5. **Full Scope Disabled:** keep **ON**.
6. **Allowed Protocol Mapper Types:** keep the defaults.

Authenticated registration (with an initial access token) is not used by these clients.

### 3.3 PKCE on every dynamically registered client (only if 3.2 is used)

Realm settings → **Client policies**:

1. **Profiles** → Create `front-door-dcr`:
   - Add executor **pkce-enforcer**, with Auto-configure ON (it sets S256 on registration).
2. **Policies** → Create `front-door-dcr`:
   - Condition **client-updater-context**: Update Client Source = `ByAnonymous`.
   - Profile: `front-door-dcr`.

### 3.4 Clients without a metadata document (fallback)

For each product and deployment, create an OpenID Connect client (in a provisioned realm, through
the provisioning, not by hand):

- Client authentication: **ON** (confidential). Fall back to OFF (public) only for a product
  that cannot refresh with a secret; test that first.
- Standard flow: ON; every other flow OFF (no direct grant, implicit, device or service
  account)
- PKCE method: S256
- Valid redirect URIs: exactly the product's callback
  (`https://claude.ai/api/mcp/auth_callback`; ChatGPT's
  `https://chatgpt.com/connector_platform_oauth_redirect`, used because Keycloak returns `iss`
  in the authorization response per RFC 9207 — check it in the app's OAuth settings)
- Client scopes: the front-door scope (§3.1) as a **default** scope, `offline_access` as an
  **optional** scope, no other optional scopes
- Full scope allowed: OFF; Consent required: ON
- Advanced → Client Offline Session Idle: shorter than the realm's (for example 7 days), so an
  unused connection ends without changing the console's own sessions

Enter its client id and secret in the product ("Use your own OAuth client" / "User-defined
OAuth client"), and add a `client_id` rule for it in Nannos.

### 3.5 Clients with a metadata document: CIMD discovery on, no CIMD policy (ADR-0018 Amendments 6, 7)

1. **Start Keycloak with `--features=cimd`.** On 26.8.2 this changes only discovery:
   `client_id_metadata_document_supported: true`, and `none` among the token, introspection and
   revocation endpoint auth methods. Existing clients are unaffected; anonymous registration stays
   closed. The flag is experimental and server-wide.
2. **Create no CIMD client policy**: no `client-id-uri` condition and no
   `client-id-metadata-document` executor anywhere in the realm. Keycloak then never fetches a
   metadata document or creates a client from one (Amendment 6, "Why not let Keycloak create the clients": the document's
   `scope` could claim any realm scope, lifetimes cannot be set, strict parsing refuses some tools).
   A policy covering a tool's domain also breaks that tool's sign-in ("Client Identifier in use").
3. **For each supported client, create a client whose client id is its metadata URL:**
   - Client authentication as its document says: OFF (public) for `none` (claude.ai, Claude Code,
     Codex, OpenCode, VS Code); ON with the **Signed JWT** authenticator, **Use JWKS URL** = the
     document's `jwks_uri` and signing algorithm RS256 for `private_key_jwt` (ChatGPT)
   - Standard flow only; PKCE method S256
   - Valid redirect URIs: exactly those in the tool's document (loopback redirects without a port
     match any port on `localhost` and `127.0.0.1`)
   - Consent required: ON; Full scope allowed: OFF
   - Client scopes: `basic`, `profile`, `email` as default; every deployment's front-door scope
     and `offline_access` as optional (the front door names its own scope, so the token carries
     only that audience)
   - Advanced → Client Offline Session Idle shorter than the realm's (for example 7 days)
4. **Add a `client_id` rule** for each tool's URL in Nannos (Admin API above), with its profile.

How a connection is made: the tool reads discovery, sees CIMD advertised, and sends its URL as
`client_id`; Keycloak finds the client created in step 3 and signs the user in with it. A tool
without such a client gets "Client not found".

With the flag on, a client that publishes a metadata document but has no client created in step 3
sends its URL and gets "Client not found". Because Keycloak never reads the documents, a vendor
changing its redirect URIs or JWKS URL breaks sign-in until the client is updated; compare the live
documents now and then (the reference provisioning does it on every run).

### 3.6 Routing

The front door has a host of its own (§2, "Where it lives"): the load balancer forwards
`mcp.<env domain>`'s three exact paths, and nothing else of that host, to console-backend's API
port with the `Host` header kept (`example-k8s-deployment/base/gateway.yaml`,
`front-door-route`). The console's host needs no front-door route.

## Open points

- **ChatGPT's DCR request.** What ChatGPT puts in it (`token_endpoint_auth_method`,
  `scope`) is not documented. Check the first registration in Keycloak's admin events.
- **Public-client registration.** A realm that does not advertise `none` among its token
  endpoint auth methods (CIMD off) still accepts the registration of a public client, but
  test this with claude.ai.
- **Keycloak 26.8.0's scope fix.** It fixed a registration whose `scope` member dropped the
  realm's default scopes (keycloak#50807). Older 26.x may produce DCR clients without them.
- **Accounts without a console sign-in.** A user who never signed in to the console has no
  vaulted offline token, so the front door can list and call nothing for them. They are
  told to sign in once.
