# LiteLLM as the MCP gateway: auth findings (ADR-0018)

Answers two of ADR-0018's open questions and records how LiteLLM v1.103.0 behaves when a user
has no working upstream credential, so the LiteLLM side of the `need-credentials` adapter matches
reality. The hook itself is described in the proxy's
[README](../packages/litellm-proxy/README.md#mcp-routes-user-tokens-adr-0018).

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
