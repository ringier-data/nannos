# ADR-0018 contracts: how the pluggable-gateway pieces fit together

Companion to [ADR-0018](0018-gateway-features-are-pluggable-nannos-owns-identity-connections-and-policy.md).
The ADR says what was decided; this file pins the interfaces the packages agree on, as built.
Change one here when you change it in code.

## Contract 1: tool identity

- A gateway tool is stored as the key `"<server>/<tool>"`. `server` is the server slug,
  unique across every gateway a deployment lists. `tool` is the tool's name as the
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
- Stored data was migrated once (console-backend migration 116). Names it could not split
  stay as they were, still match by model-facing name, and are listed in
  `tool_ref_migration_unresolved`. Migration 120 rewrites the seeded agent-creator and
  task-scheduler prompts to write keys.
- LiteLLM refuses server names containing `-`. `ringier_a2a_sdk.tools.LiteLLMServerNames`
  maps a slug to its LiteLLM name (`-` → `_`, or an explicit name per slug) and back through
  the configured slugs, refuses two slugs that land on one name, and names the per-server
  credential header `x-mcp-<name>-authorization`. The LiteLLM gateway (rollout phase 4)
  derives its names through it.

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
| `GET /{server}/callback` | authorization server | OAuth redirect target |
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
  is evaluated per tool call, next to the per-call identity bearer
  (`ToolGateway.call_headers`, agent-common's `gateway_interceptor`). `user_ctx` is the
  caller's `UserTokenProvider`. Upstream headers never replace a header the gateway set.
  The process default is `agent_common.core.tool_gateways.set_default_upstream_headers`,
  and without one nothing is added (Gatana mode).
- **Who holds a login.** This is a property of the gateway entry in `TOOL_GATEWAYS`:

  ```
  TOOL_GATEWAYS='[{"name": "direct", "connections_holder": "nannos",
                   "servers": {"web": "gateway"}}, "gatana"]'
  ```

  The comma-separated form (`gatana,direct`), or leaving the variable unset, gives each
  gateway its default holder: `gateway` for `gatana` and `direct`, `nannos` for `litellm`.
  A gateway that cannot forward a caller-supplied credential (`gatana`, unconfirmed) is
  refused the `nannos` holder at build. `litellm` may be listed, for its holder, but not
  built until its gateway exists.
- **The `nannos` provider.** `agent_common.core.nannos_connections` calls the access-token
  route with `user_ctx.get(<console-backend audience>)`. It returns
  `ToolGateway.upstream_credential_headers(server, token)` (direct:
  `Authorization: Bearer <token>`; LiteLLM: `x-mcp-<name>-authorization`). On a 409 it
  raises `NeedCredentialsError`. It caches per (user `sub`, server) until 60 s before
  `expires_in`, and does not cache a token of unknown lifetime. The orchestrator and
  agent-runner install it at startup only when some gateway or server is Nannos-held.

## Function runtime (ADR point 6)

`packages/mcp-function-runtime` serves a tool module (`schema` plus
`async function <tool>(args, credentials)`) over streamable HTTP. `credentials.headers.authorization`
is the forwarded upstream token. The inbound header is `FUNCTION_CREDENTIALS_HEADER`,
default `authorization`. A credential failure is a tool error whose only content is
`{"errorCode": "credentials-rejected" | "credentials-missing", "message": ...}`, which the
`litellm` adapter reads.

## Not built yet

- The LiteLLM gateway implementation and per-user policy projection (rollout phase 4).
  The proxy's `custom_auth` hook for identity-provider tokens on its MCP routes is in
  `packages/litellm-proxy`; see `docs/litellm-mcp-gateway-findings.md`.
- The single refresh-and-retry on a rejected token (ADR point 4, "Retry"). The provider
  can be invalidated per (user, server), and the route takes `force_refresh`, but nothing
  re-runs a rejected call yet.
- Nannos-held credentials on console-backend's own tool calls (watch checks, invoke). A
  watch on a Nannos-held server parks as `not_connected` until this exists.
