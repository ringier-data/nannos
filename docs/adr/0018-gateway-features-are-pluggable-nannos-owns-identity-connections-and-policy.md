---
status: proposed (2026-12-01). Amended 2026-12-01 (Amendment 1: LiteLLM identity is a LiteLLM
  virtual key per user, not a `custom_auth` hook). Amended 2026-12-04 (Amendment 2: no direct
  gateway; tools go through LiteLLM or Gatana). Amended 2026-12-04 (Amendment 3: tool-call
  content is not logged by default; short, audited, masked debug sessions per server). Amended
  2026-12-05 (Amendment 4: a server name two gateways serve is taken over by the Nannos copy, per
  environment; redirect URIs keyed on an immutable id; renames are a known limitation). Amended
  2026-12-06 (Amendment 5: outside chat clients use pre-registered clients, one per product and
  deployment; dynamic client registration stays closed). Amended 2026-12-06 (Amendment 6: local
  MCP tools use public clients named by their metadata-document URL, found through Keycloak's CIMD
  discovery flag; Keycloak never creates clients from documents). Amended 2026-12-06 (Amendment 7: one
  registry of outside clients, one rule — a client that publishes a metadata document is named by its
  URL, one without by a plain id; Amendment 5's per-deployment confidential clients are dropped). Nothing ships until the whole package has run
  end to end on a staging deployment, in both the Gatana mode and the LiteLLM-only mode.
---

# Gateway features are pluggable; Nannos owns identity, connections and policy

> **Amendment 12 (2026-12-18) — Tool sets: the front door serves a named selection of tools at
> a URL of its own.**
> `/mcp` lists every tool a user has, and `/mcp/code` reaches all of them. Some apps should see
> only a few (catalog search in a chat product, without the rest of the user's tools).
>
> - **A tool set** is a name, a slug and a list of tool references across servers, written as a
>   sub-agent's whitelist is (`<server>/<tool>`, or a console tool's name), or `<server>/*` for
>   every tool of a server, including tools it adds later (never the console's). Administrators
>   manage sets in the console (audited); console-backend stores them.
> - **A reference to a tool that no longer exists serves nothing and stays stored**, so the tool
>   is back in the set if it returns. The console marks references it does not find among the
>   administrator's own tools; that is a hint, since a member may have a tool the administrator
>   lacks.
> - **Served at `<front door URL>/sets/<slug>`**, with its own RFC 9728 metadata (`resource` is
>   that URL) and the same token, audience and scope as `/mcp`. An app is connected to one set
>   by being given its URL.
> - **A set is a presentation, not an authorization boundary for the app.** The token is the
>   front door's, valid on `/mcp`, `/mcp/code` and every set alike; a set decides what is listed
>   at its URL. Binding a token to one set (an audience or scope per set) is not part of this.
> - **A set only narrows.** Its listing is the user's own listing filtered by the set, and a
>   call to any other tool is unknown there. A set never grants a tool, so Amendment 8 stands:
>   what a user may use is still decided per user, not per app. A server the user must connect
>   first keeps its connect stand-in in a set that names one of its tools.
> - **Assigned to groups.** Only members of a group the set is assigned to may use it; for
>   anyone else, as for a slug that does not exist, the URL lists nothing and a call answers a
>   tool error saying so. This is about the set (who is offered this selection), not about the
>   tools. console-backend decides it: the gateway reads a set there with the user's own token.
> - **Code mode per set**: `<front door URL>/sets/<slug>/code`. Which tools (all, or a set's) and
>   how they are presented (each tool, or `search` + `execute`) are independent choices, so the
>   URL is their combination.
> - **Not in this amendment:** the set's name in the tool-call log, and a token bound to one set.
>
> **Amendment 11 (2026-12-08) — Nannos's agents reach their tools through `tool-gateway`.**
> Amendment 10 made the service the place every outside app's tool call passes. Nannos's own
> agents (orchestrator, agent-runner, the voice agent) still called Gatana and LiteLLM
> themselves, each with its own copy of the plumbing (the takeover rule, Contract 4 credentials
> and their refresh-and-retry, the LiteLLM key), and none of their calls reached the tool-call
> log. They now call through the same service, on an endpoint of its own, behind a switch.
>
> - **The internal endpoint.** `POST /internal/mcp` (MCP over streamable HTTP, stateless: every
>   gateway tool of the user, named `<server>_<tool>`; `?server=<slug>` narrows it to one server,
>   as Gatana's `includeOnlyServerSlugs` does) and `GET /internal/v1/servers`. In-cluster only:
>   the app serves the mcp host the front door alone (these paths are 404 there), the public
>   route names the front door's paths exactly, and a request with an `Origin` is refused. No
>   second port: the host split already keeps the tool-call query API off the public host.
> - **Authentication: the user's token, never a service key.** An agent sends the token it holds
>   for the run, exchanged (RFC 8693, as the agent's own client) for the `tool-gateway`
>   audience: the one token shape the service works with (Amendment 10), so it is exchanged
>   onwards exactly as a traded front-door token is. The service serves a person's access token
>   whose audience names it and whose `azp` is an agent's client (`TOOL_GATEWAY_AGENT_CALLERS`,
>   default `orchestrator`, `agent-runner`, `voice-agent`). A shared key would let a caller act
>   for anyone; the user's token lets an agent act only for the user whose run it is. The agents'
>   clients reach the audience through the optional client scope `nannos-tool-gateway`, which
>   they request on that one exchange only, so no existing token changes.
> - **Run and user in the log.** A call is a row with channel `agent`, the agent's client as
>   `client`, and the conversation the agent names in `X-Nannos-Conversation-Id` (the run's A2A
>   context id; the call id for the voice agent). The token names a Keycloak subject; the row's
>   `user_id` is the Nannos id console-backend gives for it (`GET /api/v1/auth/me` with the
>   user's `agent-console` token), reused for five minutes. A user console-backend refuses gets
>   an empty listing and a tool error, as on the front door. Values are never recorded.
> - **What changes for agents.** With `AGENT_TOOLS_VIA_TOOL_GATEWAY=true` and `TOOL_GATEWAY_URL`,
>   the service is an agent's only gateway (`NannosToolGateway`, on the same SDK seam; the
>   service alone reads `TOOL_GATEWAYS`). The agent forwards no upstream credential and fetches no
>   LiteLLM key. A server the user must connect answers a tool error whose text is Contract 2's
>   envelope, so auth cards, in-task auth and the parking of scheduled runs (ADR-0009) work
>   unchanged. Tool identities (`<server>/<tool>`) do not change, so stored references,
>   whitelists, risk scores and HITL bypass rules keep matching; HITL stays in the agents.
> - **What stays.** Gatana and LiteLLM behind the service, unchanged (takeover rule, per-user
>   keys, Contract 4). Console tools stay each agent's own connection to console-backend's
>   `/mcp`; console-backend's own tool calls (watch checks, scheduled-job pre-flight, its tool
>   listing) keep calling the gateways.
> - **Rollout.** Off by default, per service: the realm adds `nannos-tool-gateway` as an
>   optional scope of the agents' clients; then the switch and `TOOL_GATEWAY_URL` on one agent at
>   a time, dev, then staging, then prod, comparing listings and Tool activity. Turning it off
>   restores the direct path at once. The service must list every gateway the agents used, and
>   Gatana's tools need `tool-gateway` to be allowed to exchange into Gatana's audience
>   (Amendment 10).
> - **Out of scope.** Code mode for agents (they keep their PTC sandbox; `/mcp/code` stays the
>   front door's); console tools through the service; per-request ids from agents; the voice
>   agent's tool names stored before keys existed (still Gatana's aggregate endpoint); inbound
>   voice calls, which carry no user token, only a gateway bearer minted from the offline
>   token: they stay on Gatana's aggregate endpoint directly, are not logged by tool-gateway,
>   and lose their LiteLLM tools (a tool-gateway token minted for them is the later fix); a
>   NetworkPolicy admitting only the agents' pods (the token check is the gate today).

> **Amendment 10 (2026-12-07) — the front door is its own service, `tool-gateway`.**
> The front door (point 9, Amendments 5–9) moves out of console-backend into a package of its
> own, `packages/tool-gateway`, deployed apart, before anything of it is released. It is the
> place every tool call of a user passes: outside apps now, Nannos's own agents next
> (Amendment 11), so it is where calls are recorded and correlated.
>
> - **Why its own service.** Tool calls last up to 120 s, scripts up to 60 s and use CPU
>   (QuickJS); console-backend serves the UI, REST, Socket.IO (sticky sessions) and the
>   scheduler on one replica. Apart, the gateway scales on its own (stateless), a console restart does not cut tool calls, and the public mcp host
>   reaches a pod that holds no admin API and no database rights beyond its own.
> - **What it is.** The MCP server (`/mcp`, `/mcp/code`, the protected-resource metadata, the
>   token verifier, code mode) and, behind it, the same gateway code the agents use
>   (`ringier_a2a_sdk.tools`: Gatana, LiteLLM with per-user keys, the takeover rule, Contract 4
>   credential headers, the refresh-and-retry). It reaches every gateway the way an agent does,
>   so it needs nothing of console-backend's internals.
> - **What stays in console-backend** (Nannos owns identity, connections and policy): users,
>   the offline-token vault, Nannos-held connections (Contract 3), the access policy and the
>   per-user LiteLLM keys (`/api/v1/tool-gateway/litellm/key`), the console's own tools (its
>   `/mcp`), and the console page that shows the tool-call log.
> - **Identity: one token shape.** The gateway always works with the user's token for its own
>   audience (`tool-gateway`, a Keycloak client of the realm, confidential, allowed to exchange
>   tokens). From it, it exchanges what each gateway needs, as agents do (`agent-console` for
>   console APIs and console tools, Gatana's audience for Gatana), and console-backend accepts
>   it as a caller (`CONNECTIONS_TOKEN_CALLERS` names `tool-gateway`).
>   - **Outside apps** present a front-door token, which is never passed on. The gateway
>     trades it at console-backend (`POST /api/v1/tool-gateway/front-door/token`, the one new
>     console API): the gateway authenticates as itself (client credentials) AND hands over the
>     app's front-door token; console-backend validates that token (issuer, audience exactly the
>     front door, an access token of a person) and mints from that person's vaulted offline
>     token a token with audience `tool-gateway`, audited per mint. The gateway cannot mint for
>     anyone it holds no valid front-door token of: the voice agent's per-user mint route is the
>     counter-example (security review of #386, H1).
>   - **Agents** (Amendment 11) exchange the user's live token for the `tool-gateway` audience,
>     as they do for console-backend today, and call its internal endpoint.
> - **Console tools** become one more server behind the gateway: it calls console-backend's
>   `/mcp` over HTTP with the user's `agent-console` token, like an agent; the in-process path
>   (`front_door_console`) goes. Annotations (read-only for GET routes and the read-through
>   searches, destructive for deletes) move into console-backend's `/mcp`, where agents profit too.
> - **The tool-call log** is the gateway's own data: a table in its own schema of the shared
>   PostgreSQL (its own migrations and database role), one row per call with typed columns
>   (time, user, channel, client, conversation, client request, script id, gateway, server,
>   tool, outcome, duration, argument names), indexed for the questions asked of it, kept for a
>   fixed time. The gateway serves it through an admin query API; console-backend's "Tool
>   activity" page reads it through that API. Front-door calls leave `audit_logs` (which stays
>   for changes) and the `front_door` usage rows go (cost 0; the log counts calls).
> - **Hosting.** Its own Deployment and Service and its own image (`nannos-tool-gateway`); the mcp
>   host's route points to it, console-backend no longer serves that host. One replica on dev and
>   staging, no autoscaling; it is stateless, so prod scales it out in its own overlay. Locally, `just up --front-door=on` starts it as a process of the slot.
> - **Rollout.** The front door is part of the unreleased gateway package, so nothing moves on
>   staging or prod: the package ships with the gateway service instead of console-backend's
>   front door. Dev runs console-backend's front door until the service is deployed there.

> **Amendment 9 (2026-12-07) — code mode: `search` and `execute` at `<resource>/code`.**
> With Amendment 8 a client gets all of the user's tools, and a real user's listing was 1190
> tools: ChatGPT refuses to load an app that large ("Couldn't update the app"), and no client
> should spend that many tokens on tool definitions. The front door therefore also serves
> **code mode** on a second endpoint, `https://mcp.<env domain>/mcp/code`:
>
> - **Two tools** (Cloudflare's code-mode shape). `search` ranks the user's tools for a task
>   (the ranking `console_grep_mcp_tools` uses; plural words also match their singular) and
>   returns name, description, input schema and whether the tool only reads; an empty query
>   lists the services. `execute` runs JavaScript in which `await tools.call(name, args)` calls
>   one tool and returns its MCP result; a single call is a one-line script.
> - **The sandbox** is QuickJS compiled to WebAssembly (`quickjs_rs`, the engine the agents'
>   PTC uses), in console-backend: no network, files, packages or state between runs. Limits
>   follow LiteLLM's MCP code mode (BerriAI/litellm#49201), except the deadline: 60 s per
>   script (one upstream, DeepWiki, takes about 25 s itself; progress notifications keep the
>   call alive), 64 MiB, 128 KiB of code, 2 MiB per tool result, 256 KiB of output, 100 calls
>   with 8 in flight, 4 scripts per process. A failed script may have made some of its calls
>   (`calls_started`); nothing is retried.
> - **Every call inside a script** goes through the same call path as a direct call: as the
>   user, audited and counted per call, a missing connection as an error with the connect link.
> - **Audit.** A script is one record (`execute`: code length, calls started, outcome, elapsed
>   time) and each call it made is its own record, linked by a `script_id`. Every front-door
>   record also carries the client's conversation and request ids when it sends them
>   (ChatGPT: `openai/session`, stable per chat; `openai/request_id`, per user message). The code is never
>   stored: it can carry personal data in literals, and the client keeps it in its chat
>   history. Tool-call content stays with the gateways' opt-in, time-boxed debug sessions
>   (Amendment 3); the front door adds no second content log.
> - **One endpoint per mode, not a query parameter.** `/mcp/code` has its own protected-resource
>   metadata naming exactly that URL; a query parameter would make the metadata name `/mcp`
>   and a client that checks the two match could refuse to sign in. Same token, audience,
>   scope and consent as `/mcp`. `/mcp` keeps listing every tool, for clients with their own
>   tool search (Claude Code).
> - **No read/write split.** A first version had `call_read`/`call` and `execute_read`/`execute`
>   so a client could confirm writes from the hints. In a developer-mode ChatGPT app, ChatGPT
>   ran a tool marked destructive without asking (2026-12-07), so the split bought nothing.
>   What a client may do is what the user consented to (Amendment 8); server-side confirmation
>   (MCP elicitation) remains the way to add one.
> - **Token and cache cost.** About 600 tokens of tool definitions; `search`'s description
>   names the services alphabetically without counts, so the definitions only change when the
>   services do and a client's prompt cache keeps them. Results carry their data once, in
>   `structuredContent`, with a one-line text summary (the client hands both to its model).
>   Intermediate results stay in the script. The cost: a new task takes a search and a script,
>   two round trips, where a listed tool takes one.
> - **Measured with ChatGPT on dev:** services and scheduled jobs as a table (28 s), a DeepWiki
>   question (31 s), resuming a scheduled job with a read-back in the same script (25 s); each
>   time `search`, then one `execute`.

> **Amendment 8 (2026-12-07) — the front door is a gateway: the user's grant is the policy.**
> Point 9 narrowed an outside client's tools by a per-client profile owned by Nannos (tool
> selectors and a risk ceiling, at most the agents' approval threshold, 0.8) and recognised each
> client by a client rule. Both are removed:
>
> - **What a client gets** is the user's own tools: their gateway tools through their access
>   policy (point 5), and the console's own tools. The user decides per client at sign-in
>   (consent); nothing narrows it further in Nannos. A user who grants ChatGPT access expects it
>   to be able to do what they can.
> - **Which clients get in** is the realm's decision alone: the clients the provisioning creates
>   (Amendment 7's registry), and anonymous registration, which is closed unless a deployment
>   opens it for the vendors' redirect URIs. A token with exactly the front door's audience is
>   served whatever its `azp`; `azp` is recorded, never matched. Taking a client away is taking it
>   out of the registry.
> - **No risk gate on the front door.** Nannos's risk scores are recorded the first time an agent
>   meets a tool, so they describe what agents have used, not what a server offers; an unscored
>   tool was estimated from its name. That is the Nannos agent's feature, not the gateway's, and
>   nothing here is built on it. Tools above the agents' approval threshold are served too.
> - **Confirmation is the client's.** It asks the user before a call as its own rules say, from
>   the tool's annotations (_found on 2026-12-07: ChatGPT does not ask in a developer-mode app,
>   even for a tool marked destructive; see Amendment 9_).
>   A gateway tool carries the annotations its server declares, passed on
>   as a gateway does (servers are registered by Nannos administrators, so the hints come from
>   servers Nannos chose); a console tool carries Nannos's, from what its route does (read-only,
>   or a write that deletes). Server-side confirmation (MCP elicitation) is left for later: of the
>   clients that matter, ChatGPT supports it only in the 2026-07-28 protocol, and a stateless
>   front door needs that protocol's input-required result rather than sessions.
> - **No read/write scope split.** One was considered (write granted at sign-in for clients
>   without step-up, on request with a 403 `insufficient_scope` for the others). Without risk
>   scores there is no reliable way to tell which gateway tools write, so the split would have no
>   basis; ChatGPT and Codex do not handle the standard step-up challenge; and Keycloak's consent
>   is all or nothing, so the user could not choose read-only at sign-in anyway.
> - **Removed:** `front_door_profiles`, `front_door_clients`, their admin API
>   (`/api/v1/admin/front-door`), the `front_door_profile` audit entity, the redirect-URI lookup
>   at the identity provider, and the front door's reads of `tool_risk_scores`. Contract 6 changes
>   accordingly. The realm's consent text says the client may use tools that change data.

> **Amendment 7 (2026-12-06) — one registry of outside clients, one rule.**
> Amendments 5 and 6 split outside clients into server products (pre-registered confidential
> clients per deployment, set up by an administrator) and local tools (clients named by their
> metadata-document URL). The split followed where a client runs; what matters is whether it
> publishes a Client ID Metadata Document. claude.ai and ChatGPT both do, so Amendment 6's
> mechanism covers them as well, without per-workspace setup and without a shared secret held by
> the vendor. The rule now:
>
> - **A client that publishes a metadata document** gets a client named by its URL (Amendment 6's
>   mechanism: the provisioning creates it, the CIMD flag only advertises discovery, no CIMD
>   policy, the document is never fetched by Keycloak). How it authenticates follows its document:
>   - **public** (`token_endpoint_auth_method: none`): claude.ai, Claude Code, Codex, OpenCode,
>     VS Code;
>   - **`private_key_jwt`**: ChatGPT. Its client is confidential with Keycloak's signed-JWT client
>     authenticator, checked against the JWKS URL its document names. No secret exists; the vendor
>     signs with its own key.
> - **A client without a metadata document** (for example Cursor, or an internal client) is an
>   entry in the same registry with a plain client id, and is treated the same way: one client for
>   every deployment, public unless it can authenticate with its own key, entered by its users as
>   the client id. None is configured yet. Amendment 5's confidential clients per product and
>   deployment, with a secret an administrator enters in the product, are dropped: no client needs
>   a shared secret any more, and a desktop client must not get one.
> - **Every entry gets the same settings:** authorization code with PKCE S256 only, its exact
>   redirect URIs, consent, full scope off, a client offline idle shorter than the realm's, default
>   scopes `basic`/`profile`/`email`, every deployment's front-door scope and `offline_access` as
>   optional scopes, the provisioning's ownership marker; a client taken out of the registry is
>   disabled, never deleted.
> - **What it changes for claude.ai:** a public client instead of a confidential one, so its
>   refresh token works without a secret and rotation is not strict (Amendment 6's deviation).
>   In exchange, no secret is shared with the vendor, and claude.ai's reported failures refreshing
>   with a client secret are avoided. ChatGPT keeps a confidential client, through its own key.
> - **Recognition** is unchanged: the front door matches `azp` against exact `client_id` rules,
>   now mostly metadata-document URLs (_removed by Amendment 8: `azp` is recorded, not matched_). Every client's token must carry exactly one audience, the
>   front door's (one client serves every deployment sharing a realm).
> - **Drift.** Because Keycloak never reads the documents, a vendor changing its redirect URIs or
>   keys URL breaks sign-in until the provisioning's copy is updated. The provisioning compares the
>   live documents on every run and reports differences in its run summary, without failing.

> **Amendment 6 (2026-12-06) — local MCP tools: URL-named clients behind the CIMD discovery flag.**
> _Generalised by Amendment 7: the same mechanism serves every client with a metadata document._
> Amendment 5 covers server-side products (ChatGPT, claude.ai) with one confidential client per
> product and deployment, entered once by an administrator. Local tools (Claude Code, OpenAI Codex,
> OpenCode, VS Code) are different: they run on each user's machine, cannot keep a secret, and
> nobody should have to type a client id into every installation. The MCP spec's mechanism for them
> is the Client ID Metadata Document (CIMD): the tool's client id is an HTTPS URL serving its
> metadata. Keycloak 26.8 implements CIMD as an experimental feature (`--features=cimd`).
>
> - **The rule.** Keycloak runs with `--features=cimd`, and the realm has **no CIMD client policy**
>   (no `client-id-uri` condition, no `client-id-metadata-document` executor). The deployment's realm
>   provisioning creates, for each supported tool, an ordinary **public** client whose client id
>   *is* the tool's metadata-document URL (for example
>   `https://claude.ai/oauth/claude-code-client-metadata`): authorization code with PKCE S256 only,
>   the redirect URIs the tool's document lists, consent required, full scope off, a client offline
>   session idle shorter than the realm's, default scopes `basic`, `profile`, `email`, and as
>   optional scopes every deployment's front-door scope plus `offline_access`.
> - **How a connection is made.**
>   1. The tool calls the front door, gets the 401, and finds the authorization server through the
>      protected-resource metadata.
>   2. It reads Keycloak's discovery document. Because of the flag, it says
>      `client_id_metadata_document_supported: true`, so the tool sends its metadata URL as
>      `client_id` (without that line, the tools try dynamic registration, which is closed).
>   3. Keycloak looks the client id up like any other. A client with exactly that id exists,
>      created by the provisioning, so Keycloak uses it: our redirect URIs, scopes, consent and
>      lifetime. **The document is never fetched**, and no client is created from it. A tool
>      without such a client gets "Client not found".
>   4. The tool asks for the scope the front door's metadata and 401 name (that deployment's
>      front-door scope) plus `offline_access`; the token's `aud` is that front door only.
>
>   The client id is just a string to Keycloak; the flag's only job is the discovery line that
>   makes the tools send that string. The CIMD machinery (fetch the document, create a client)
>   would run only for an unknown URL on a domain a CIMD policy covers, and there is no such policy.
> - **Why not let Keycloak create the clients** (its intended CIMD use), measured on 26.8.2:
>   - the document's `scope` member sets the created client's scopes and may name any realm scope
>     (a test document obtained `kc-admin-api`, another deployment's front-door scope and `phone`);
>     no client-policy executor limits scopes, and the "allowed client scopes" policy applies only
>     to dynamic registration, which these clients bypass;
>   - no executor sets session or offline lifetimes: created clients get the realm's;
>   - documents with a property Keycloak does not know are refused outright (Codex, OpenCode:
>     keycloak#51236; fixed for 27.0, the 26.8 backport keycloak#55366 still open);
>   - VS Code's document lists the device grant, which the realm refuses, so its sign-in fails;
>   - created clients keep re-reading the document (cache at least 300 s), so the tool's publisher,
>     not the deployment, controls their redirect URIs and name.
> - **Server products** were left on Amendment 5 here; Amendment 7 moves claude.ai and ChatGPT to
>   URL-named clients too. With the flag on, any client that publishes a metadata document but has
>   no URL-named client sends its URL and gets "Client not found".
> - **Known deviations, accepted:**
>   - The discovery document promises CIMD in general, though only the provisioned tools work.
>   - Refresh-token rotation is not strict for these public clients: Keycloak returns a new refresh
>     token on each refresh, but the old one stays usable, because strict rotation ("Revoke Refresh
>     Token") is a realm setting that would also apply to the console's own offline tokens. The
>     spec asks the authorization server to rotate public clients' refresh tokens. Mitigations:
>     the shorter client offline idle, consent, and an audience that only the front door accepts.
>   - One client per tool serves every deployment sharing the realm. A tool that asks for several
>     front-door scopes at once gets a token naming several audiences; every front door refuses
>     such a token (its audience must be exactly the front door's), so it is useless rather than
>     valid on each.
>   - The flag is experimental and server-wide (every realm advertises CIMD).
> - **The trap.** A CIMD policy covering a tool's domain, added later, makes that tool's sign-in fail
>   ("Client Identifier in use") and lets Keycloak create clients from documents again. The
>   provisioning refuses to run while such a policy exists.
> - **Baseline for comparison** (Keycloak 26.8.2, 2026-12-06, a realm built by the provisioning):
>
>   | Behaviour | Measured |
>   |---|---|
>   | What the flag changes | discovery only: `client_id_metadata_document_supported: true`; `none` added to the token, introspection and revocation endpoint auth methods |
>   | Existing clients with the flag on | unchanged (same token, scopes, lifetimes, refused grants) |
>   | Anonymous registration with the flag on | still closed |
>   | Metadata URL with no client and no policy | "Client not found" |
>   | URL-named client present (flag on or off) | used; document never fetched; Claude Code, Codex, OpenCode sign in |
>   | Same domain also covered by a CIMD policy | "Client Identifier in use" |
>   | Loopback redirects | any port on `localhost` and `127.0.0.1`; `[::1]` and other paths refused; VS Code pins port 33418 |
>   | Claude Code without the discovery line | does not send its URL; tries dynamic registration |
>   | Keycloak-created client: scopes | from the document's `scope`, any realm scope |
>   | Keycloak-created client: lifetime | realm offline idle (30 days); can only be changed by hand afterwards |
>   | Keycloak-created client: refresh rotation | not strict unless the realm setting is on |
>   | Documents with unknown properties | refused (keycloak#51236) |
>
> - **When CIMD leaves experimental (or on Keycloak 27):** re-run the baseline. Letting Keycloak
>   create clients for allow-listed domains becomes worth considering only if it can limit the
>   scopes a document may claim, set lifetimes per policy, parse documents leniently, and either
>   rotate strictly per client or the console's offline tokens tolerate strict rotation. Until then
>   adding a tool means adding its URL-named client to the provisioning.

> **Amendment 5 (2026-12-06) — outside chat clients use pre-registered clients.**
> _Superseded by Amendment 7: the per-deployment confidential clients are dropped; claude.ai and
> ChatGPT use clients named by their metadata-document URL. Its reasons against dynamic
> registration, CIMD client creation and a Nannos authorization server still hold._ Point 9 had
> outside chat clients register themselves at the identity provider through anonymous dynamic
> client registration (RFC 7591). They now use clients the deployment creates in advance; dynamic
> registration stays closed.
>
> - **Why not dynamic registration.**
>   - The MCP authorization spec prefers a pre-registered client, then a Client ID Metadata
>     Document (CIMD), then DCR; the 2026-07-28 revision deprecates DCR.
>   - Anonymous registration lets anyone the policies admit create clients in the realm that also
>     holds the deployment's own clients. Every safeguard (trusted hosts, allowed scopes, PKCE,
>     refusing the device grant) is configuration that a later realm change can quietly weaken.
>   - claude.ai registers a new client on every fresh connection, and Keycloak never removes
>     them, so clients pile up against the realm's client limit.
>   - Session and offline lifetimes cannot be set on a client the realm creates on the fly, so
>     outside clients would get the realm's offline idle, the same as the console's own sessions.
> - **Why not CIMD (yet).** Keycloak's support is experimental and does not accept ChatGPT's
>   metadata document; other identity providers have reported the same.
> - **Why not Nannos as the authorization server** (issuing its own tokens, Keycloak only for the
>   login). The identity provider already implements registration, PKCE, consent, refresh and
>   revocation; owning that code means owning the MCP spec's confused-deputy obligations for
>   proxy servers, and OAuth facades have shipped PKCE and redirect-URI bugs in practice. No
>   requirement needs tokens that never come from the identity provider.
> - **Why not a separate realm for outside clients.** It isolates them by issuer, but with
>   pre-registered clients the deployment controls every client's settings, which removes the
>   risk the separate realm addressed, at the cost of a second realm and a brokered login.
> - **The rule.** One client per product (ChatGPT, claude.ai) per deployment, created by the
>   deployment's realm provisioning, never by hand:
>   - **Confidential**, standard flow with PKCE S256 only; the secret is entered once in the
>     product by the workspace administrator ("user-defined OAuth client" / "use your own OAuth
>     client"). A public client is the fallback only for a product that cannot refresh with a
>     secret; it then relies on Keycloak's refresh-token rotation.
>   - **Exact redirect URIs**: claude.ai's fixed callback; ChatGPT's platform callback, which it
>     uses when the authorization server returns `iss` in the authorization response (RFC 9207,
>     which Keycloak does).
>   - **Scopes**: the deployment's front-door scope (audience mapper) as a default scope,
>     `offline_access` as an optional one, nothing else. Full scope off, consent on.
>   - **Lifetimes on the client**: a client offline session idle shorter than the realm's (for
>     example 7 days), so an unused connection expires without changing console sessions.
> - **Recognition.** The front door matches the token's `azp` against an exact `client_id` rule
>   (Contract 6, `front_door_clients`); each rule names its profile. The `redirect_uri_prefix`
>   rule stays for deployments that do choose dynamic registration.
> - **Cost.** Each product needs its client id and secret entered once per workspace, so this fits
>   connectors a deployment sets up for its own users, not a public directory listing. The
>   products hold the client secrets; rotating one means updating the product's settings.
> - **Next step: CIMD**, once Keycloak supports it as stable and accepts ChatGPT's document. It
>   removes the per-workspace setup and the secrets; the front door only gains a `client_id` rule
>   for each product's metadata-document URL, and users reconnect once. Check before switching:
>   (a) whether a client policy can give CIMD clients a shorter offline idle (they are created on
>   the fly, like registered ones), and (b) refresh-token rotation, which the spec requires for
>   public clients: Keycloak's revocation of a used refresh token is a realm setting that would
>   also affect the console, and claude.ai has a reported race between two of its components
>   refreshing the same grant.
> - **To verify on a test deployment first**: login, refresh after expiry and revocation with each
>   product; whether ChatGPT requests `offline_access` when it is optional on the client; and
>   whether claude.ai refreshes with a client secret (a refresh failing with `invalid_client` has
>   been reported).

> **Amendment 4 (2026-12-05) — a name two gateways serve is taken over, per environment.**
> Point 2 said a server slug is unique across gateways and two gateways serving one is a
> configuration error. That made the planned migration (register the server in Nannos under
> its Gatana name, let users connect, then remove it from Gatana) fail every listing and chat
> turn of the users granted the new copy. The rule now:
>
> - **The takeover rule.** When Gatana and a gateway Nannos administers (LiteLLM) both serve a
>   name to a user, the Nannos copy is the server and Gatana's copy is hidden. Registering in
>   Nannos *is* the takeover: agents, skills, scheduled jobs and watch conditions that store
>   `<server>/<tool>` keep working, routed to the Nannos copy, for the users it is granted to.
>   LiteLLM lists a user only the servers their grant names, so a user without that grant keeps
>   Gatana's copy. Listings and calls agree: a call goes to the gateway the listing chose
>   (`GatewayRegistry.resolve` / `keep_owned`; console listings, the front door, discovery,
>   sub-agents, agent-runner, the voice agent, scheduled-job pre-flight and the in-process
>   credentials provider all follow it). Between two gateways of the same standing the first in
>   `TOOL_GATEWAYS` wins.
> - **Never a failure.** No name clash fails a listing, a discovery or a turn, whatever the pair.
>   The losing copy is dropped with one warning per process and name. A gateway serving the
>   reserved name `console` is ignored the same way.
> - **Local to its environment; Gatana is never touched.** dev, staging and prod share ONE
>   Gatana organization. The Nannos copy wins only in the environment where it is registered;
>   Gatana's copy stays and keeps serving the other environments and the users not granted it
>   here. Nothing in the console removes or changes Gatana's copy, and the console shows no
>   "remove it from Gatana" step: only per-environment progress ("serves 3 groups here; the
>   others here still use Gatana's copy").
> - **Removing Gatana's copy** is done by hand in Gatana, once every environment has moved: the
>   server is taken over on dev, then staging, then prod (each granting the groups that used
>   it), and only then removed in Gatana. Removing it earlier cuts off every environment and user
>   still on it.
> - **Writing Gatana access is the sync owner's job.** Granting or revoking a group's access to a
>   Gatana server writes to the shared organization, so console-backend refuses it (403) unless
>   `GATANA_ACCESS_WRITABLE=true`. Exactly the environment that owns the outbound SCIM sync to
>   Gatana (prod) sets it; the others show Gatana access read-only. Reads are unchanged.
> - **Redirect URIs are keyed on an immutable id, not the name.** A Nannos-held server's OAuth
>   redirect URI is `<console>/api/v1/connections/callback/<callback_id>` (`cs_` + 32 hex, random,
>   migration 124), one per server as before, so the callback still refuses a login that comes
>   back on another server's URI (RFC 9700 mix-up defense). The id exists from the connection
>   server's creation (the Add wizard reserves it first, so an OAuth app can be registered at the
>   provider before saving) and never changes. The name-based route is removed.
> - **Known limitation: renames are not supported.** A server's name is stored in `<server>/<tool>`
>   references (agents, skills, scheduled jobs, watch conditions), grants, risk scores, HITL
>   bypass rules and LiteLLM's server names (no longer in callback URLs). If a rename is ever
>   needed, the plan is one admin "rename" action that rewrites every reference in one
>   transaction (as migration 118 did for tool names), re-projects LiteLLM, and keeps the old
>   name as an alias for a grace period. Storing references by id instead was considered and
>   rejected: a large refactor for a rare event.

> **Amendment 3 (2026-12-04) — tool-call content is not logged by default.** LiteLLM's spend
> log keeps every MCP call's metadata (Amendment 2) and, unless told otherwise, its arguments
> too. Nannos keeps the metadata and drops the content:
>
> - **Default.** The proxy's Nannos callback replaces the logged copy of a call's metadata with
>   one without arguments, and reduces a tool error's text to its code. Results are never stored
>   (`store_prompts_in_spend_logs` stays unset). LiteLLM's global `disable_spend_logs` is not an
>   option: it would also drop the model calls' records, and per-request `no-log` does not reach
>   the spend log (LiteLLM's own cost-tracking callback still runs).
> - **Debug sessions.** An admin can log one server's arguments and result text, with PII and
>   secrets masked, for 1, 4 or 24 hours. The session ends by itself; who switched it on, for
>   which server and until when is audited. Config-file servers too: the session is Nannos data
>   in console-backend, not a field of the server's definition, which stays in LiteLLM's database.
> - **Masking, not guardrails.** LiteLLM's `pre_mcp_call` / `post_mcp_call` guardrails do run
>   before the spend-log row is written, but they mask the call itself (what the tool receives,
>   what the agent gets back). Masking only the log is done on the logged copy, in the callback,
>   with LiteLLM's content-filter pattern library where present plus Nannos's own patterns.

> **Amendment 2 (2026-12-04) — no direct gateway.** Point 3 listed a third tool gateway,
> `direct`: servers the agents call themselves, configured by `MCP_DIRECT_SERVERS` with static
> headers. It is removed. Every tool server is registered at LiteLLM (or Gatana) and reached
> through it, so:
>
> - **One place defines a server.** LiteLLM's database is the master for server definitions
>   (URL, auth type, OAuth delegation), edited through console-backend's MCP server admin API.
>   Nannos keeps no registry of its own and no per-deployment list in the environment.
> - **One audit trail for tool calls.** LiteLLM writes every MCP call to its spend log with the
>   user's key (`call_type` `call_mcp_tool`, the Nannos user id, key alias, server, tool, status,
>   error, start and end time). A direct call would have left no record outside the agent's own
>   logs. The log keeps the tool's arguments; it never holds the user key or the upstream token.
> - **One place for guardrails.** LiteLLM's guardrail hooks around MCP calls (`pre_mcp_call`,
>   `during_mcp_call`, `post_mcp_call`) run on the open-source proxy; per-key or per-team
>   guardrail selection and secret detection are Enterprise and not relied on.
> - **One credential path.** A Nannos-held upstream token is always the per-server
>   `x-mcp-<name>-authorization` header. The special case of a token in the MCP connection's own
>   auth slot (a direct server's `Authorization`, with its own 401 refresh) is gone.
>
> `TOOL_GATEWAYS` names `gatana`, `litellm`, or both; `direct` is refused at startup with the
> instruction to register the server at LiteLLM. Per-user API keys for outside clients are not
> part of this amendment.

> **Amendment 1 (2026-12-01) — LiteLLM identity is a virtual key per user, not a hook.**
> Point 3 had Nannos call LiteLLM's MCP routes with the application key plus a `custom_auth` hook
> validating the user's Keycloak token. The hook works (it answered the first two open questions,
> [findings](../litellm-mcp-gateway-findings.md)), but it can only hand LiteLLM's own keys back to
> LiteLLM by returning `None`, and that fall-through exists only in the wrapper from LiteLLM's
> bundled `litellm_enterprise` package, which is commercially licensed. Without it, the hook would
> reject every LiteLLM key, model traffic included. So the hook is gone, and identity uses only
> LiteLLM's public key API:
>
> - **One key per user.** console-backend, which already holds the proxy's master key for the
>   model gateway, mints each user's LiteLLM virtual key on the user's first tool call through
>   LiteLLM: `/key/generate` with `user_id` (the Nannos user id), `models: ["no-default-models"]`
>   (no model at all), `allowed_routes: ["mcp_inference_routes"]` (the MCP data plane only, no
>   management or info route) and the user's grant as `object_permission`. The key is
>   KMS-envelope encrypted like `user_offline_tokens` and the connections, never logged, never
>   in the audit trail, and reaches Nannos services only through
>   `POST /api/v1/tool-gateway/litellm/key`, authenticated like the connections `access-token`
>   route (the user's token exchanged by an allow-listed service). They cache it for at most a
>   minute. No LiteLLM user row is ever given an `object_permission` (it would narrow every key
>   of the user), and no server is marked `allow_all_keys` (it would widen every key).
> - **One instance.** The same LiteLLM proxy serves models (the application key, unchanged) and
>   tools (the per-user keys). Measured on v1.103.0 and v1.111.1: model traffic is unaffected,
>   and no licence check is hit on this path.
> - **Headers.** A tool call carries `x-litellm-api-key: Bearer <user key>` and, for a server
>   whose login Nannos holds, the upstream token ONLY as `x-mcp-<litellm name>-authorization`
>   (LiteLLM forwards it to that server as its `Authorization`). Never a plain `Authorization` on
>   the aggregated `/mcp`: LiteLLM withholds it there whenever two delegated servers are in scope.
> - **Policy (point 5).** Nannos groups grant servers, or subsets of their tools
>   (`group_tool_grants`, an admin API); a user's access is the union. The LiteLLM projection is
>   the user's key's `object_permission`, written with `/key/update` from committed rows: on a
>   group, membership or policy change, before a stale key is handed out, and by a periodic
>   reconcile. LiteLLM drops server names it does not serve from a permission and reads an empty
>   list as "every server", so only served names are projected and an empty grant is LiteLLM's
>   `no-mcp-servers` opt-out. `/key/update` is immediate from v1.111.1 (v1.103.0: after the
>   key-cache TTL). Gatana keeps its own team and profile projection, untouched.
> - **Revocation and rotation.** Revoking is deleting the key: the proxy refuses it on the next
>   request. A user's deletion or suspension revokes their key (marked in the same transaction,
>   deleted at the proxy once committed, retried until the proxy confirms); reactivation mints a
>   new one. Rotation is generate-then-delete, because `/key/regenerate` is Enterprise.
> - **Lifetime** _(2026-12-08)_. A key expires at the proxy (`LITELLM_USER_KEY_DURATION`, default
>   `1h`; `never` keeps the old behaviour), so a key that leaks from a holder's memory is
>   short-lived. Holders keep keys, not self-refreshing tokens, so console-backend renews for
>   them: the key route hands a key out only while more than `LITELLM_USER_KEY_RENEW_BEFORE`
>   (default `10m`, at least the callers' cache plus a minute) is left, and says to cache it no
>   longer than until then. A key with less left is replaced on its next hand-out; the old one
>   is deleted at the proxy only once it has expired by itself, so a cached copy or a call in
>   flight never meets a deleted key (an admin rotation, a revocation or a change to the user's
>   grants still deletes it at once: it would keep working, with the grant it was minted with).
>   Every holder asks per call through its short cache. The voice agent asks per request of its
>   sessions, but a call can outlive the caller's token, after which it cannot ask: while a call
>   opens, and only then, it asks for a key that lasts its longest call (`min_ttl_seconds` on the
>   key route, its `CALL_DURATION_TIMEOUT_SECONDS`, clamped by console-backend to
>   `LITELLM_USER_KEY_MAX_MIN_TTL_SECONDS`, default 2 h), and only when the call opens a session on
>   a LiteLLM server. Every other ask takes the usual key. A 1 h key can never cover a 1 h call,
>   so a call opening renews the user's key into one of about 80 minutes, which calls opening in
>   the next ~20 minutes reuse; until it runs out, the user's other holders get that key too, and
>   the key it replaced stays valid until its own expiry. A renewal is
>   logged, not audited (a routine hand-out); the reconcile deletes keys that expired unused.
>
>   **Rolling back** console-backend to a release before key lifetimes: that release neither
>   renews nor replaces a key that expired, so every user's LiteLLM tools would stop within the
>   hour and stay stopped. Before rolling back, set `LITELLM_USER_KEY_DURATION=never` and wait one
>   key lifetime: keys in use are renewed, as they near their expiry, into ones that never
>   expire, and unused ones expire and are deleted by the reconcile. If already rolled back,
>   delete the `user_gateway_keys` rows that have `expires_at` set; each user is minted a fresh
>   key on their next tool call.
> - **Function runtime isolation.** The proxy forwards the user's upstream token to Nannos's
>   function runtime (point 6) as `Authorization`. What makes that header trustworthy is that only
>   the proxy can reach the runtime: a Kubernetes NetworkPolicy admits ingress from the proxy alone
>   (enforced, since the EKS VPC CNI runs with `enableNetworkPolicy`; the soffice-worker ingress
>   policy is the precedent). Not a shared secret between proxy and runtime: the network rule is
>   enforced by the platform and leaves nothing to rotate or leak.
>
> Known gap: LiteLLM lists a server's tools by asking the upstream as the user, so a server that
> wants the user's token even to list (a vendor's MCP server) shows no tools until the user has
> connected it. Nannos lists with the user's upstream token when it holds one; a user who has not
> connected is shown the tools of servers that list without one. The interfaces are pinned in
> [0018-contracts.md](0018-contracts.md), Contract 5.

Every tool Nannos calls today goes through one MCP gateway product, Gatana. A deployment must
be able to run without it, on the LiteLLM proxy alone, which Nannos already runs as its model
gateway. Gatana stays a supported choice.

We decided to split what the gateway does into **seven features, each with its own provider
choice**. Nannos itself owns the parts that define what a user is allowed to do: who they are,
which upstream accounts they have connected, which tools they may use, and how outside chat
clients reach those tools. Gateways, tool-server hosting and sandboxes become replaceable
plumbing.

## Context

Gatana is more than a router. Nannos depends on it for:

1. **Tool routing.** One MCP endpoint, a per-server filter (`?includeOnlyServerSlugs=`) and a
   server list (`/api/v1/mcp-servers`). It is reached with a Keycloak token exchanged for the
   gateway's audience (`discovery.py`, `dynamic_agent.py`, agent-runner `mcp_tools.py`,
   console-backend `mcp_router.py` and `gatana_auth.py`, the voice agent).
2. **Each user's upstream accounts.** Gatana runs the OAuth flow per user, stores and refreshes
   the tokens, and answers a call it cannot authorize with `need-credentials` and an
   `authorizeUrl`. In-task sign-in (`AuthErrorDetectionMiddleware`), parked scheduled runs
   (ADR-0009), the Slack and Google Chat sign-in cards and the voice agent are all built on
   that answer.
3. **Access.** Groups are pushed to Gatana teams by outbound SCIM
   (`mcp_gateway_server_access_service`). Gatana profiles narrow the tools a user sees, so a
   `tools/list` is a per-user view.
4. **Hosting.** Hosted functions (`fn(args, credentials)` in Node), stdio processes, and
   OpenAPI specs served as tools.
5. **A code sandbox** for sub-agents (`SANDBOX_PROVIDER=gatana`).
6. **Compression** of large tool results (a gateway-side server that the orchestrator
   whitelists automatically).
7. **An MCP endpoint for outside chat clients** (ChatGPT, claude.ai), with MCP OAuth,
   dynamic client registration and a profile per client.

The open-source LiteLLM proxy (checked against v1.103.0 source) covers some of this:

- **Free:** an aggregated `/mcp` endpoint and per-server endpoints; servers registered in
  config or the database; OpenAPI served as tools; per-key, per-team and per-user server and
  tool permissions, with `tools/list` filtered per caller; upstream OAuth modes
  (`authorization_code` with a per-user token store and refresh, `oauth_delegate`,
  `true_passthrough`, `oauth2_token_exchange`, `x-mcp-{alias}-authorization`); a
  `custom_auth` hook; progress notifications.
- **Enterprise:** validating an external JWT (`enable_jwt_auth`), token introspection, SCIM,
  audit logs, organizations, and SSO for more than five users. The price is quote-only.
- **Missing:** when a user has not connected an account, that server's tools silently drop
  out of the aggregated `tools/list`, and a call returns
  `upstream authentication required (HTTP 401)` with no authorize URL, so an unattended
  caller cannot drive consent. There is no hosted-function runtime, no sandbox and no
  result compression. Its skills store is distribution only.

Most of what was registered on Gatana when this ADR was written is not Gatana's own code:

- remote MCP servers with a per-user login (vendor servers such as Google's Gmail, Calendar
  and Drive, Slack, GitHub, Grafana, LangSmith);
- remote servers with one shared key (a web-fetch provider, log search);
- open-source servers that Gatana runs as stdio processes;
- OpenAPI specs;
- two hosted functions.

Only the compression, code-mode and artifacts servers are Gatana's own.

## Decision

### 1. Seven features, each with a provider

| # | Feature | Owner | Chosen per | Providers |
|---|---|---|---|---|
| 1 | Tool gateway | provider | server | `gatana`, `litellm` (`direct` removed by Amendment 2) |
| 2 | User connections | Nannos or the gateway | deployment, with a per-server override | `gateway`, `nannos` |
| 3 | Access policy | **Nannos**, projected to each gateway | always Nannos | projection to Gatana teams and profiles, or to LiteLLM user permissions |
| 4 | Sandbox | provider | deployment | off, `gatana`, later others |
| 5 | Large tool results | Nannos | always Nannos | native offload |
| 6 | Tool-server hosting | provider | server | Nannos function runtime, Gatana hosted functions, OpenAPI on the gateway, remote |
| 7 | Outside chat clients | **Nannos** | deployment | Nannos front door, or the gateway's own endpoint |

Servers can be mixed within one deployment: one server behind LiteLLM and another behind
Gatana. Two reference configurations bracket the range:

- **Gatana mode** is today's behaviour behind the new interfaces.
- **LiteLLM-only mode** means LiteLLM routes, Nannos holds the connections, our runtime hosts
  our functions, the sandbox is off, and the Nannos front door serves outside clients.

### 2. What Nannos owns, whatever the provider

- **Tool identity is a `(server, tool)` pair.** No provider-shaped name is stored: not
  Gatana's `<slug>_<tool>`, `<slug>_<method>_<path>` or LiteLLM's `<server>-<tool>`. The name
  the model sees is derived at the edge. This applies to sub-agent whitelists, scheduled jobs
  and tool risk scores, which need a one-time migration.
- **`need-credentials` is a Nannos contract.** It carries the server, the reason (not
  connected, expired, rejected) and a connect link. Each provider adapter translates into
  it. The middleware, ADR-0009 parking, the chat sign-in cards and the voice agent read only
  this shape.
- **A server name two gateways serve is one server.** The copy of the gateway Nannos
  administers takes it over, per environment, for the users granted it; nothing fails.
  _Amended by Amendment 4 (2026-12-05); it once said two gateways serving one slug is a
  configuration error, raised at discovery._

### 3. Tool gateway

The interface is: list the servers a user may see, list a server's tools for that user, and
call a tool as that user. A deployment lists its gateways, and discovery merges them, as it
already merges the console and Gatana.

How the user is identified belongs to the gateway implementation:

- **Gatana:** Keycloak token exchange to the gateway's audience.
- **LiteLLM:** the application key, plus a `custom_auth` hook that validates the Keycloak
  token and sets the user, for access policy.
  _Amended by Amendment 1 (2026-12-01): a LiteLLM virtual key per user, minted and held by
  console-backend; no hook._
- **direct:** static headers.
  _Removed by Amendment 2 (2026-12-04): every server is registered at LiteLLM or Gatana._

### 4. User connections

There are two providers:

- **`gateway`:** the gateway keeps the logins. This is Gatana today. LiteLLM's per-user
  store is not used, because it gives no consent signal (see Considered options).
- **`nannos`:** console-backend keeps them. This is required in LiteLLM-only mode.

A server's override lets connections move one server at a time.

In the `nannos` provider:

- **Storage.** Refresh tokens are encrypted with the same KMS machinery as
  `user_offline_tokens` (ADR-0011). They never leave console-backend. A call carries only an
  access token, minted when needed.
- **Refresh.** One refresh per user and server runs at a time across replicas (a row lock).
  A rotated refresh token is stored in the same transaction as the access token, so
  rotation never locks a user out.
- **Connecting.** console-backend runs the flow, and the callback lands there.
  - **Servers that speak MCP OAuth:** we use protected-resource discovery, dynamic client
    registration and PKCE.
  - **Other servers:** we use an OAuth client registered with the upstream.
  - **When a connection completes:** parked runs waiting for it resume, as in ADR-0009.
- **Retry.** When a tool server rejects the token, Nannos refreshes and re-runs the call
  once, but only if the tool did nothing before the rejection. The contract is
  `CredentialsRejectedError`, or a 401 for read-only and idempotent tools.
- **Pre-flight.** Nannos knows before calling whether a user is connected, so it raises
  `need-credentials` itself. A scheduled job is checked when it is created and before each
  run, and the job is held with the existing sign-in hold codes instead of failing.
- **Connections page.** The console lists each server's state for the user (connected, not
  connected, expired) with connect and disconnect actions.
- **Shared keys.** Server-scoped credentials (one key for all users) stay in the gateway's
  configuration. They are not connections.

### 5. Access policy

Nannos groups are the source of truth. **A user's access is the union of their groups'
grants.** Nannos computes that union per user and projects the result:

- **Gatana:** the existing team and profile sync.
- **LiteLLM:** per-user server and tool permissions, so its intersection of levels never
  applies.
  _Amended by Amendment 1 (2026-12-01): the permissions are the `object_permission` of the
  user's own LiteLLM key._

Projection is event-driven, on group, membership or policy change, with a periodic
reconcile. Enforcement happens on both sides: Nannos filters at discovery and dispatch, and
the gateway refuses what the projection does not grant.

### 6. Tool-server hosting

Our tool servers follow one contract:

- exported `async function tool(args, credentials)`;
- a zod schema per tool, with MCP annotations;
- the caller's upstream token in `credentials.headers.authorization`;
- `throw new CredentialsRejectedError()` when the upstream refuses the token.

A small Nannos runtime (Node, the MCP SDK, streamable HTTP) loads such a module, registers
its tools, builds `credentials` from the forwarded token header, and turns
`CredentialsRejectedError` into the rejection that point 4 retries. Each server ships as an
image (runtime plus source) and is deployed by engineers with the platform's usual
manifests. **There is no self-service upload.**

The same source runs unchanged on Gatana's hosted functions. Open-source stdio servers run as
containers in the same way. OpenAPI specs are served by whichever gateway the server uses.

### 7. Sandbox

The `SandboxPool` interface is unchanged. With `SANDBOX_PROVIDER` unset the sandbox is off,
and nothing imports a provider package at module load (today the orchestrator imports the
Gatana packages unconditionally). A second provider is added when LiteLLM-only deployments
need one.

### 8. Large tool results

Gateway-side compression is dropped. The orchestrator stops auto-including the compression
server's tools, and large results rely on Nannos's own offloading.

Dropping the auto-include is safe only once Gatana compresses nothing. A server with output
compression on still returns Gatana's compressed stub, which points at
`compression_get_full_content`; an agent that no longer has that tool cannot expand it, and
Nannos's offloading cannot recover what Gatana already cut. So before phase 1 ships, output
compression is turned off on every server of the Gatana organization (one change, in Gatana,
shared by every environment), and the phase-1 rollout checks that no server still reports it.

### 9. Outside chat clients

console-backend serves an MCP front door. Its `/mcp` endpoint, authenticated by Keycloak,
already exists for console tools.

- **Authorization server:** Keycloak, announced through protected-resource metadata. Dynamic
  client registration is open only for the redirect URIs of allowed clients.
  _Amended by Amendment 5 (2026-12-06): pre-registered clients, one per product and deployment;
  dynamic registration stays closed._
- **Tools:** filtered by the user's access policy, narrowed further by a per-client profile
  owned by Nannos.
  _Amended by Amendment 8 (2026-12-07): the user's own tools, no per-client profile. Code mode
  (`<resource>/code`, Amendment 9) serves them through `search` and `execute`._
- **Calls:** pass the risk gate and carry the user's Nannos-held connection.
  _Amended by Amendment 8: no risk gate; the client confirms, from the tools' annotations._
- **Not yet connected:** a missing connection is a tool error with a link to the connections
  page, because these clients cannot render Nannos's sign-in cards.

The LiteLLM proxy is never exposed to end users. Its free version has no inbound OAuth, and
it serves model traffic.

The interfaces between the packages (tool identity, `need-credentials`, the connections
routes, the per-call credentials hook) are pinned in [0018-contracts.md](0018-contracts.md).

## Considered options

- **Deprecating Gatana.** Rejected. It stays a choice per feature, and the decision to
  switch it off becomes purely commercial.
- **LiteLLM Enterprise.** Not needed. JWT validation is replaced by the `custom_auth` hook,
  SCIM by Nannos's projection (point 5), and audit by Nannos's own audit. The price is
  quote-only.
  _Amended by Amendment 1 (2026-12-01): JWT validation is replaced by per-user virtual keys;
  the hook relied on the enterprise wrapper._
- **LiteLLM's per-user OAuth store as the connections provider.** Rejected:
  - a missing connection silently removes tools and returns no authorize URL, so
    scheduled runs cannot park on it;
  - tokens are keyed by LiteLLM's user, not Nannos's;
  - each gateway would hold its own copy of a user's consent.
- **LiteLLM as the endpoint for outside chat clients.** Rejected:
  - it has no inbound OAuth in the free version;
  - users would connect each account twice (once for the client, once for Nannos);
  - calls would bypass Nannos's policy, risk gate and usage records.
- **Exposing each hosted function directly to outside clients.** Rejected beyond a single
  server. Every server would repeat the authorization server, the connections and the
  policy.
- **A self-service function platform** (upload from the console, per-tenant isolation,
  scale to zero). Rejected for now. Only engineers write tool servers, so images and
  manifests are enough.
- **Intersecting group access** (one gateway team per group). Rejected in favour of the
  union. If per-user projection proves too costly, this is the fallback.

## Consequences

- **Migration.** Stored tool names (sub-agent whitelists, scheduled jobs, risk scores) are
  migrated to `(server, tool)` once, before a second gateway is enabled.
- **OAuth registrations.** Nannos registers its own OAuth clients with every upstream that
  does not support dynamic registration (for example Google, and Salesforce connected apps).
  Callbacks that point at the gateway today move to console-backend.
- **Security surface.** console-backend becomes the custodian of users' third-party refresh
  tokens. Encryption at rest, no token in any log (errors carry field paths only), an audit
  record per read, and revocation on disconnect and user deletion are requirements, not
  follow-ups.
- **Gatana mode and Nannos-held connections.** Gatana mode can use Nannos-held connections
  only if Gatana accepts a caller-supplied credential for a server. Until that is confirmed,
  Gatana mode keeps Gatana's own store.
- **Two logins during the transition.** While outside clients still reach tools through
  Gatana, a user who also uses Nannos-held connections logs in to the same upstream twice.
- **Sandbox in LiteLLM-only mode.** Features that need a sandbox are off until a second
  provider exists.
- **Web fetch.** It is a remote server with a shared key, so any gateway can serve it.
- **Gatana's own servers.** Code mode and artifacts are not used by Nannos; this needs
  confirming before LiteLLM-only mode.

## Rollout

Each phase leaves the product working. Nothing is released until phases 1 to 5 have run
together on staging in both reference configurations.

| Phase | Content |
|---|---|
| 0 | Spike: an upstream token held by Nannos, forwarded by LiteLLM's header to the function runtime, then to the upstream; a forced expiry exercises refresh and the single retry. Confirm the outside-client authorization options and Keycloak's registration restrictions. |
| 1 | Interfaces for features 1 to 3 with Gatana as the only implementation; the `(server, tool)` migration; the Nannos `need-credentials` contract; lazy sandbox imports; compression removed, after output compression is off on every Gatana server (section 8). |
| 2 | Nannos-held connections: storage, refresh, connect flow, connections page, pre-flight for scheduled jobs. |
| 3 | Function runtime; our hosted functions and stdio servers move to images. |
| 4 | LiteLLM gateway implementation and per-user policy projection. |
| 5 | Front door for outside chat clients. |
| 6 | Second sandbox provider, when needed. |

## Open questions

- Can the `custom_auth` hook return per-user MCP permissions directly, making the
  projection's LiteLLM side unnecessary? _Yes, but moot: Amendment 1 drops the hook._
- Does LiteLLM forward a caller-supplied upstream token to OpenAPI-served servers as it does
  to MCP servers? _Yes ([findings](../litellm-mcp-gateway-findings.md), B)._
- Does Gatana accept a caller-supplied credential for a server?
- Which authorization options does each outside chat client support (dynamic registration
  only, or a pre-registered client)? _Both, plus CIMD; see Amendment 5 and
  [../mcp-front-door.md](../mcp-front-door.md) §1._
