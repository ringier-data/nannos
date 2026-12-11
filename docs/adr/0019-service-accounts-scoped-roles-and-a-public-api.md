---
status: proposed (2026-12-04)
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
   decided by its platform role alone (below); elsewhere by its grants. The `X-Admin-Mode`
   header is ignored for every Bearer token, a service account's included.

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
