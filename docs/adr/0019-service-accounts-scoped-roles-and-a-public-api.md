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
   decided by its administrator flag alone; elsewhere by its grants. The `X-Admin-Mode` header
   is ignored for every Bearer token, a service account's included.
5. **A person's Bearer token does not reach admin routes.** It may be one the token broker
   minted for a client (`azp` is then the console's own, ADR-0011), held by that client, and a
   client id cannot tell that apart from a first-party caller. Admin routes take a person only
   through a browser session with admin mode, as before. A CLI used by an administrator needs a
   token that can be told apart (open below).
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
- A service account's client gets an audience mapper for the console's client id, so its
  tokens pass the Bearer rule; it is never a host token (no `nannos-embed-host` scope, which
  only the console's own client can request).
- Only a token whose unverified `azp` names a service account is validated a second time (by
  the principal middleware); other traffic is untouched.
- A service account marked administrator is a platform administrator through the API: it may
  manage users, broker clients, SCIM tokens and other service accounts. Prefer grants.
- On non-admin routes a service account is a plain user: list endpoints that widen in admin
  mode do not widen for it.
- Rejected: Nannos-minted personal access tokens. They would add a token store, rotation and
  leak handling that the identity provider already provides.
- Rejected: an allowlist of Bearer clients that may use admin mode (as nannos#386 also
  dropped).
- Open: whether a platform administrator's CLI token (`azp=nannos-cli`, PKCE) should reach admin
  routes, and by what marker, since `azp` alone was judged insufficient in nannos#386.
- Open: federating CI identities (for example a CI job's OIDC token exchanged for a service
  account's token) so no secret is stored in CI; uploading function code to a runtime.
