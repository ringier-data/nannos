---
status: proposed (2026-12-04). Amended 2026-12-08 (agents and skills in the public subset); 2026-12-18 (tool sets in the public subset); 2026-12-30 (an agent's group permissions, read only)
---

# Service accounts, resource-scoped roles and a public API subset

Everything an engineer or a pipeline does to integrate with Nannos should be possible from a
command line and from CI, with a machine identity that can do only what it needs, through the
same API the console uses. Until now the admin API answered only a browser session, and a
non-browser caller was either a person's token or one of the platform's own services.

We decided:

1. **One API, with a declared public subset.** There is no second API for integrators. Routes
   tagged `public` in the OpenAPI document are the supported surface for callers outside the
   console (CLIs, CI, other teams' and customers' tools); everything else is internal and may
   change without notice.
2. **Service accounts are identity-provider clients that Nannos manages.** An administrator
   creates one in the console or through the API; console-backend creates a confidential
   client-credentials client in the identity provider through its admin API, records the
   account in `service_accounts`, and shows the secret once. Rotating issues a new secret,
   disabling disables the client, deleting deletes it. There are **no personal access tokens**:
   people sign in with OAuth (a CLI uses the authorization-code flow with PKCE), machines use
   client credentials.
3. **Roles are granted on resources.** A grant is a (principal, role, resource) triple: the
   principal a user, group or service account; the role `viewer`, `maintainer` or `owner`; the
   resource a type and an id (an MCP server, a sub-agent, …; `*` for every resource of the type).
   A `viewer` reads the resource, a `maintainer` also changes it, and only an `owner` also
   manages it: deletes it and decides who else may use it (on a sub-agent, sharing it with
   groups). A grant never lets anyone approve: approval keeps requiring group access.
   A service account has the grants it is given and nothing else; platform administrators keep
   every capability, and the existing group roles are unchanged.
4. **A service account reaches the admin API by capability, never by admin mode.** It follows
   the console's one Bearer rule (ADR-0011 point 5, nannos#386): an access token whose `aud`
   names the console. A token whose client (`azp`) is a service account (`sa-…`) acts only as
   that account, on every route:
   - it must be the account's own client-credentials token (no `sid`, subject
     `service-account-<client id>`) with the console in `aud`, in either
     `OIDC_BEARER_AUDIENCE_MODE`: report mode never admits a service account's token for another
     audience;
   - the account must exist and be enabled, so a disabled or deleted account's tokens stop at
     once, also on the chat socket.

   Anything else naming an `sa-` client is refused (401). On admin routes the account is
   decided by its platform role (below), and on the admin routes of one resource also by its
   grants on that resource ("Grants on MCP servers"); elsewhere by its grants. The
   `X-Admin-Mode` header is ignored for every Bearer token, a service account's included.

   A service account's **platform role** is none, `editor` or `owner`, the split the major
   clouds make between running a platform and administering who may use it (AWS
   `PowerUserAccess` vs `AdministratorAccess`, Azure Contributor vs Owner, GCP Editor vs
   Owner):
   - `editor` may do everything a platform administrator may, **except manage identities and
     access**, so a leaked `editor` key stays one key: it cannot mint more keys or new
     identities, nor widen its own or anyone else's powers. It may not:
     - create, update, rotate, disable or revoke, or delete service accounts, broker clients
       and SCIM tokens (every response that carries a secret);
     - create, update, test, delete or push to outbound SCIM endpoints (their stored bearer
       token is sent to the endpoint URL, so whoever may change the URL may take the token);
     - create or delete resource grants;
     - change who is a platform administrator: a user's administrator flag, granting or
       removing the `admin` system role, or the status (suspend, activate, delete) of a user
       who holds either;
     - change a service account's group memberships (add, remove, group role): they give it
       access that would outlive a later downgrade of its platform role.

     The last two are refused per request on routes an `editor` otherwise keeps. It may still
     list and read all of these, which never returns a secret, and manage people and groups
     otherwise (no group confers platform-admin powers).
   - `owner` is a full platform administrator, identities included. It is set only
     deliberately, never by default.
   - none (the default): the account has its grants and nothing else.
5. **A person's Bearer token reaches admin routes only as a deliberate elevation.** The admin
   right travels in the token, never in the fact that its person is an administrator: a token
   the token broker minted for a client (`azp` is then the console's own, ADR-0011) is held by
   that client, and must not carry its user's admin powers to it.
   - The identity provider has a client scope `console:admin` that only the first-party CLI
     client (`nannos-cli`, authorization code with PKCE) may request, with no offline refresh.
     The identity provider issues it only to holders of a realm role it is gated on, one per
     environment (`<env>-nannos-platform-admin`; this environment's in
     `KEYCLOAK_PLATFORM_ADMIN_ROLE`, unset = no sync), because one realm serves every
     environment and each reconciles its own role. console-backend keeps that
     role's direct members equal to its platform administrators (active people with the
     administrator flag, never service accounts): it assigns or removes the role after every
     commit that changes the flag or a user's status (admin edits, bulk operations, SCIM,
     first-user seeding), and reconciles the members both ways every 10 minutes
     (`KEYCLOAK_PLATFORM_ADMIN_RECONCILE_SECONDS`, default 600). A Keycloak error never fails
     the console change; the user is marked and the next reconcile retries. The role is a
     filter; the check below is the guard.
   - An elevation lasts 15 minutes from the sign-in that obtained the scope
     (`OIDC_CLI_ADMIN_MAX_AGE_SECONDS`, default 900). console-backend enforces it on the
     token's `auth_time`, since the identity provider sets token lifetimes per client, never
     per scope, and a refresh token keeps its scopes for the whole session. Past the limit,
     or without `auth_time`, an admin call is refused (401, "run `nannos auth login --admin`
     again") even while the token is valid; plain routes ignore `auth_time`.
   - The CLI requests it only on demand (`nannos auth login --admin`, with `max_age=0` so the
     identity provider asks to sign in again); a plain `nannos auth login` never carries it. This is the CLI's admin mode, as GitHub's sudo mode,
     a separate AWS role or Azure PIM are elsewhere.
   - console-backend admits a person's Bearer token on an admin route only when it carries
     `console:admin`, its `azp` is `nannos-cli`, its `auth_time` is within the limit above, and
     the person is a platform administrator now (checked per request, not taken from the
     token). Such a person acts as `owner`. Every call
     is audited with the person as the actor and the CLI as the channel (an `api_request`
     row per call, reads included, with `channel: cli`).
   - Any other person's Bearer token, a broker-minted one included, is refused on admin routes,
     as is the `console:admin` scope from any client other than `nannos-cli`.

   In the browser, admin mode stays the session's own toggle, as before.
6. **Service accounts and the platform's own services never share powers.** The platform's
   service gates (token broker, delivery reports, the orchestrator and voice-agent principals)
   accept only a platform client's own client-credentials token, and an `sa-` client is never
   one of them, even if a platform id were configured with that prefix. A broker client may not
   be registered with an `sa-` id, and a service account may not take the id of this backend, a
   configured service, the gateway, the admin client or a registered broker client. A platform
   service's token never passes as a service account: it names no `sa-` client and has no
   `service_accounts` row.
7. **Every write by a service account is audited** with the account as the actor. Logs carry ids,
   never secrets, request bodies or e-mail addresses.

## Grants on MCP servers

The admin routes of one MCP server (`/api/v1/admin/mcp-servers/{name}…`) admit a platform
administrator as before, and anyone else by a grant on the server or on `*`: held by them, by
one of their groups, or by their (enabled) service account. The resource id is the server's
Nannos name. A platform administrator (browser admin mode, an `editor` or `owner` service
account, a CLI admin) acts as `owner` on every server.

| Role | May |
|---|---|
| `viewer` | read the server: URL, transport, how it signs in (header names and whether a client secret is stored, never a value), who may use it (groups and tools); its last listed tools |
| `maintainer` | also change its display name, description and transport; its URL **only while it sends no credential** (`auth: none`); test it (list its tools live, as the caller) |
| `owner` | also change how it signs in (`auth`, the shared key, the per-user login) and the URL of a server that sends a credential; let groups use it or withdraw that (`/access/{group_id}`); remove it |
| platform administrator only | register a server (`POST`), discovery, reserving a redirect URI, the Gatana overview, content-logging sessions; and, as before, the grants themselves (`/resource-grants`, `owner` platform role) |

Why the line runs there:
- **A maintainer never moves a credential.** Changing `auth`, the shared key or the login swaps
  the credential every user of the server calls with ("attach a key that reaches more"), and
  re-pointing the URL of a server with a shared key or per-user sign-in would hand that key, or
  each user's own token, to whoever answers at the new URL. A maintainer may still move a
  server that sends nothing (a preview deployment), which is what CI does. Refused fields are
  named in a 403; a value equal to the stored one is not a change.
- **Nobody escalates through a grant.** Grants are created and removed only with the `owner`
  platform role, never by a grant holder, server `owner` included; so a `maintainer` cannot make
  itself `owner`, and an `owner` cannot hand out roles. Who may *use* a server (group access) is
  the server owner's: it decides who calls the credential it controls.
- **Registering stays with administrators.** A grant names a server that exists; a CI job that
  creates servers under a prefix needs prefix grants, which are not part of this decision.
- **A grant is a principal's, never a client's.** A person exercises grants in the browser or
  with their own CLI login (a token whose `azp` is `nannos-cli`, for this backend, not a
  client-credentials token; elevated or not). Any other person's Bearer token (one the broker
  minted for a client) carries no grant. A CLI call admitted by a grant is audited like a CLI
  admin call (`api_request`, channel `cli`, reads included); a service account's writes are
  audited as before.
- The check runs before the server is looked up, so a caller without a role cannot tell which
  servers exist (403 for both). The listing (`GET /api/v1/admin/mcp-servers`) shows a grant
  holder only the servers it holds a role on.
- Removing a server removes the roles granted on its name (not those on `*`), once the gateway
  has removed it, so a later server of the same name does not inherit who manages it, and an
  owner whose removal the gateway refused can still retry.

Public operations: `list_mcp_servers`, `get_mcp_server`, `create_mcp_server`,
`update_mcp_server`, `delete_mcp_server`, `list_mcp_server_tools`, `test_mcp_server`,
`discover_mcp_server`, `reserve_mcp_server_redirect_uri`, `put_mcp_server_access`,
`delete_mcp_server_access`, beside the service-account and grant operations. No response
carries a secret: shared header values and OAuth client secrets are write-only.

## Versioning of the public subset

- The public subset lives under `/api/v1`. Within `v1` a public route may gain optional request
  fields, response fields and new routes; it may not remove or rename a field, change a field's
  type or meaning, or tighten validation of an existing field.
- A breaking change ships as a new version of the route (`/api/v2/...`) next to the old one, and
  the old one is marked deprecated in the OpenAPI document for at least one minor release of
  console-backend before it is removed.
- Internal routes are not covered; a client generated from the full document instead of the
  public subset gets no stability promise.

## Consequences

- The identity provider's admin client needs the right to manage clients, not only groups.
- A service account is also a user row (`is_service_account`), so audit, usage attribution and
  ownership work unchanged; it cannot sign in to the console.
- Grants are checked in console-backend. Gateways that enforce tool access themselves (for
  example per-user gateway keys) keep projecting from Nannos groups; a service account's grants
  are about managing resources, not about calling tools as a person.
- A service account's client id is `sa-<environment prefix><slug>` (`sa-dev-ci-deploy`), the
  prefix being the environment's group prefix (`KEYCLOAK_GROUP_NAME_PREFIX`): one realm serves
  every environment, and without it an account created on dev would take the id prod needs.
- A service account's client gets an audience mapper for the console's client id, so its
  tokens pass the Bearer rule; it is never a host token (no `nannos-embed-host` scope, which
  only the console's own client can request).
- Only a token whose unverified `azp` names a service account is validated a second time (by
  the principal middleware); other traffic is untouched.
- Prefer grants over a platform role. Where automation needs admin routes, give `editor`;
  `owner` is for the rare job that must manage identities itself.
- The identity provider gains the `console:admin` client scope (optional on `nannos-cli` only,
  gated on one realm role per environment, `<env>-nannos-platform-admin`, which the
  provisioner creates and each environment's console-backend fills). Its admin client looks
  the role up and lists its members with `manage-realm` (or `view-realm`) and maps it with
  `manage-users`, both already held by the deployed admin client. Permission scopes are named
  `<resource server>:<permission>` (the Keycloak repo's scope naming convention). Until the scope and role exist, admin work from a terminal
  goes through an `editor` service account.
- On non-admin routes a service account is a plain user: list endpoints that widen in admin
  mode do not widen for it.
- Rejected: Nannos-minted personal access tokens. They would add a token store, rotation and
  leak handling that the identity provider already provides.
- Rejected: an allowlist of Bearer clients that may use admin mode (as nannos#386 also
  dropped). `azp` alone cannot tell a first-party caller from a broker-minted token; the
  `console:admin` scope can, because only `nannos-cli` may request it.
- Rejected: admitting any Bearer token of an administrator on admin routes. It would hand an
  administrator's powers to every client holding one of their tokens (cockpit backend, chat
  bots), which nannos#386 closed off.
- Rejected: shortening the access-token or client-session lifespan of all of `nannos-cli` to
  bound the elevation. It would shorten every CLI session, admin or not, and still not bound
  an elevation that refreshes; the `auth_time` limit does, for admin calls only.
- Open: federating CI identities (for example a CI job's OIDC token exchanged for a service
  account's token) so no secret is stored in CI; uploading function code to a runtime.

## Amendment (2026-12-08): agents and skills in the public subset

A repository can now keep agents and their skills, and CI can make Nannos match it
(`nannos agents apply`, `nannos skills sync`) with a service account that holds `maintainer` on
those agents and nothing else. The CLI compares and plans on its side; the console keeps one
write path, the config save, with all its rules (ADR-0011 to ADR-0013).

1. **Public operations.** Tagged `public`, all Bearer-capable:

   | Operation | Route |
   |---|---|
   | `console_list_sub_agents` | `GET /api/v1/sub-agents` |
   | `get_sub_agent` | `GET /api/v1/sub-agents/{id}` |
   | `list_sub_agent_versions` | `GET /api/v1/sub-agents/{id}/versions` |
   | `list_sub_agent_permissions` | `GET /api/v1/sub-agents/{id}/permissions` (read only; amended 2026-12-30) |
   | `console_update_sub_agent` | `PATCH /api/v1/sub-agents/{id}` (the config save) |
   | `submit_sub_agent_version` | `POST /api/v1/sub-agents/{id}/versions/{version}/submit` |
   | `search_skills` | `GET /api/v1/skills/registry/search` |
   | `get_skill` | `GET /api/v1/skills/registry/detail/{skill_id}` |
   | `list_skill_activations` | `GET /api/v1/skills/activations/{sub_agent_id}` |
   | `create_skill_activation` | `POST /api/v1/skills/activations` (a reference's mode) |
   | `delete_skill_activation` | `DELETE /api/v1/skills/activations/{activation_id}` |
   | `console_list_models` | `GET /api/v1/models` (which models take thinking, checked before a save) |

   Three keep their `console_` ids: they are also the console's own MCP tools, which are named
   after the operation id, and a route has one. `get_skill` and `create_skill_activation` now
   declare their responses (`SkillRegistryDetail`, `SkillActivationCreated`), which were
   untyped.

2. **A skill has no grants of its own; its agent's grants decide.** An own skill is part of its
   agent: every edit of it is a config version of the agent (ADR-0013), so whoever may write the
   agent may write its skills, and nobody else.
   - `viewer` on an agent reads it, its versions, its activations, and its own skills in the
     registry, private ones included (`get_skill`; before, only the owner, groups and public
     rows).
   - `maintainer` and `owner` also save its config (own skills, references, prompt, tools),
     set its references' modes and drop them, and submit a draft for approval.
   - Only `owner` also decides who may use it: making it public or private, sharing it with
     groups, deleting it.
   - A grant admits its own principal only (a session, a service account, a CLI person), and
     ends with the agent: deleting an agent deletes its grants, and a deleted agent is not
     found through one. The assistant (the console's MCP tools, the playground) calls with a
     token the orchestrator holds for the user, so a grant does not count there: grants are
     for managing an agent from the console, the API and the CLI, not for using it.
   - `is_public`: through a grant, only `owner` changes it; an agent's owner and a group that
     may write it keep changing it as before.
   - An agent's own skill follows its agent alone: whoever saved it (`owner_id`) gains
     nothing from that once their access to the agent is gone.
   - A standalone registry skill keeps its rule (its owner, or public); the public subset
     offers no write of it.
   - Referencing another agent's skill still needs that skill published (ADR-0006/0011). The
     CLI publishes the owner's skill when its spec makes another agent reference it, and says
     so in its plan.

   Rejected: a `skill` resource type. A skill grant on an agent's own skill would change what
   the agent runs without any right on the agent, and bypass the agent's approval.

3. **Listing an agent's activations needs read access on the agent.** Before, any signed-in
   user could list the agent-scoped activations of any agent id. Unchanged otherwise.

4. **Grants stay out of the agent listing.** `console_list_sub_agents` is also what a user may
   call through the orchestrator, so a grant is for managing an agent, not for using it. A
   CI identity addresses its agents by id.

5. **No secrets.** An agent's responses carry a Foundry secret's reference id and SSM name,
   never its value; a skill's detail carries its files; activations carry ids and hashes.
   The owner's e-mail stays in `SubAgent.owner` as before, for readers of the agent; the CLI
   does not print it in its tables.

Consequences:

- The console's generated SDK names these operations after the new ids (`getSubAgent`,
  `listSubAgentVersions`, `searchSkills`, …); the console was updated with it.
- A declarative client compares on its side and writes one config version per agent that
  differs; a second run with the same input writes nothing. A following reference is moved by
  the owner's save, never by the client.
- Rejected: a server-side "apply" (a PUT of an agent's whole spec). It would be a second write
  path next to the config save, with the save's rules (auto-approval, inlining, ownership,
  following bumps) to keep in step.
- Open: whether a principal that maintains two agents may reference one agent's private skill
  from the other without publishing it.

## Amendment (2026-12-18): tool sets in the public subset

Tool sets (ADR-0018 Amendment 12: a selection of tools the MCP front door serves at a URL of
its own to the groups it is assigned to) are managed from the CLI too (`nannos tool-sets`).

| Operation | Route | Who |
|---|---|---|
| `list_tool_sets` | `GET /api/v1/admin/tool-sets` | platform administrator |
| `create_tool_set` | `POST /api/v1/admin/tool-sets` | platform administrator |
| `get_tool_set` | `GET /api/v1/admin/tool-sets/{id}` | platform administrator |
| `update_tool_set` | `PATCH /api/v1/admin/tool-sets/{id}` | platform administrator |
| `delete_tool_set` | `DELETE /api/v1/admin/tool-sets/{id}` | platform administrator |
| `list_my_tool_sets` | `GET /api/v1/tool-sets` | anyone: the sets assigned to one of the caller's groups (name, URL, entry count; never the entries) |
| `get_my_tool_set` | `GET /api/v1/tool-sets/{slug}` | anyone, for a set of theirs (name, URL, entry count; never the entries: the tool-gateway reads those at `/{slug}/entries`, which is not public) |

"Platform administrator" is what `require_admin` admits (above): an administrator's session, a
CLI admin token, or a service account with a platform role. Tool sets are not a resource type
of the grant model: a set gives nobody a tool, so there is nothing to scope a role to. A set's
`slug` never changes, and a set's `tools` may hold `<server>/*` (every tool of a server).

## Amendment (2026-12-30): an agent's group permissions, read only

The CLI gives an agent's own tool set the groups that have access to the agent, so it reads
them: `list_sub_agent_permissions` (`GET /api/v1/sub-agents/{id}/permissions`) joins the public
subset and is Bearer-capable. Who may read is unchanged: the agent's owner, a platform
administrator in admin mode (a browser session only; admin mode is never honoured for a Bearer
token), or anyone who may write the agent, which a `maintainer` or `owner` grant does. A `viewer`
grant does not: who has access is read like a write.

The write (`PUT /api/v1/sub-agents/{id}/permissions`) stays out of the subset and is reached
only from a session or a service account's own token: deciding who may use an agent is the
owner's (Amendment 2026-12-08, point 2), and no other client's token may reach it.
