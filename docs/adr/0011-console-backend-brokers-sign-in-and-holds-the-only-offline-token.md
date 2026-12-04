---
status: proposed (2026-09-23); implemented in console-backend, the three chat clients, the
  cockpit BFF, the Keycloak provisioning and gitops, pending review. Every chat client
  defaults to its old sign-in until its flag is flipped; the cockpit BFF uses only the broker.
  Amended 2026-09-28 (Amendment 1: binding secret and reachable workspaces; Amendment 2:
  a subscription on a channel that cannot reach its subscriber).
---

# console-backend brokers sign-in and holds the only offline token

> **Amendment 1 (2026-09-28) — a sign-in is a binding with a secret and a reach.**
> Point 2's premise, that a leaked client secret "reaches the people who signed in
> through that client", was too generous: `/token` needed only the client's credentials
> and a `sub`, and a `sub` is not secret (the scheduler sends `user_sub` on every push to
> the client's webhook). So `/redeem` now records a **binding**
> (`broker_bindings`, migration 108) and returns its `binding_secret` once, kept only as
> a SHA-256. `/token` mints only when the secret names a binding of the calling client
> for that very `sub`; every refusal stays the 409 of point 2. A leaked client credential
> alone now reaches no one; the client's database is needed too (the chat clients store
> the secret in plain text, like the refresh tokens they held before, so a compromised
> client pod is not in scope).
>
> A binding is keyed by the client's own row for the sign-in (`account_key`: a Slack user
> in a team, an email address; the user when a client names none), so a sign-in into the
> same row replaces it and two rows of one person never evict each other.
>
> A **workspace** is the unit a chat client shares one sign-in across: a Slack team, a
> Google Chat project, or the one account of a client without either. It is deliberately
> not called a tenant: the chat clients already use "tenant" for an *installation* (a Slack
> app, the key its delivery channels and secrets are registered under), and a Slack
> workspace can hold several of those.
>
> Where a sign-in can be reached follows from the **workspace**, not the binding: a
> delivery channel names the workspace its installation belongs to
> (`delivery_channels.workspace_id`), and a sign-in bound to that workspace reaches it. A
> Slack sign-in is per team and a push is looked up by team, so it reaches every app the
> client has there, including one installed after the user signed in. The client names the
> workspace whenever it registers the channel, so it is exactly as current as the channels:
> Slack sends the app's team, Google Chat the project number its sign-ins are keyed by.
> Email and the cockpit BFF have no channel. A sign-in never writes it. This is what
> ringier-data/nannos#192 reads to tell whether a subscriber can receive on a channel.
> (First stored the other way round, as a table of each workspace's installations published
> separately; moved onto the channel by Amendment 2, since an installation belongs to
> exactly one workspace.)
>
> Enforcement is per client, because the cockpit BFF ships from another repository:
> `broker_clients.require_binding_secret`, audited admin data, off for clients registered
> before the amendment and on by default for new ones. While it is off, a `/token`
> without a secret falls back to the `broker_client_users` link; a secret that is sent is
> always checked. Turning it on makes that client's already-linked users sign in once
> more. Once every client requires it, the fallback and `broker_client_users` go.

> **Amendment 2 (2026-09-28) — a channel that cannot reach its subscriber is held, like a
> missing sign-in (ringier-data/nannos#192, #191).** Amendment 1's bindings and each channel's
> workspace give three answers for a user on a delivery channel. **Reachable**: a binding of
> theirs with the channel's client is in the channel's workspace. **Unreachable**: the
> channel's workspace is known and they have bindings with that client, none in it.
> **Unknown**: no binding with the client at all (an old local sign-in looks exactly like
> none) or a channel whose client has not named its workspace, or has cleared it because
> the installation was deactivated (a retired state of its own is ringier-data/nannos#310).
> It is one probe of the
> user's bindings, derived on every read. Only
> unreachable changes anything, following point 6. A channel the user picks themselves
> (create, change channel) or a job they switch on is refused with "message Nannos on
> <channel> once to activate it". A subscription that inherits the owner's channel (a group
> default, a subscribe, a copy) keeps it and is created switched off with a fixed reason
> instead: the subscriber may never be able to sign in from the owner's workspace, and a
> refusal would leave them no way in. It is never moved to another channel on their behalf.
> A sign-in bound to that channel's workspace switches those on, and so does the subscriber
> moving the job to a channel that does not refuse them. A run carries the channel it was
> sent to (migration 112), and a report is judged against that channel; it holds the
> subscription only while the subscription still notifies there.
> Unknown only warns in the console. A user still served in a workspace from an old local
> sign-in while holding a brokered one elsewhere reads as unreachable there; accepted, since
> it lasts only until old sign-ins drain. Because the webhook acknowledges a push before it
> looks the recipient up, a chat client that finds no one reports it separately, as itself
> (`POST /api/v1/delivery-channels/undelivered`). The run keeps its status and is marked
> undelivered; "no recipient" also holds the subscription with the same reason, or, for a
> subscriber who is unknown there (whose sign-in no release would ever see), with one that
> asks them to switch it back on. The binding is left alone, since it also mints the
> subscriber's tokens. Every stop of a subscription, the holds of point 6 included, is
> recorded as a code (`scheduled_job_subscriptions.pause_code`, with `pause_detail` for the
> values a sentence names; migration 110). Releases, counts and the claim's retry branch
> match the code, and `paused_reason` is only rendered from it for people to read, stored
> nowhere. A subscription with a code is always switched off, which the database enforces.

## Context

A scheduled run needs its subscriber's offline token in console-backend's vault
(`user_offline_tokens`, ADR-0010). Until now the vault had one writer: the console's own
login callback. The chat clients and the cockpit BFF each ran their own Keycloak login and
kept their own refresh token (`slack-client`, `email-client`, `google-chat-client`, and the
public `nannos-embedded` of ADR-0002 Amendment 5). A user who only ever used Slack was
signed in, but not scheduler-ready, and a group default (ADR-0010) could activate a job
under an identity that had no token to run it with.

Handing those tokens over does not work. Keycloak binds a refresh token to the client it
was issued to, and console-backend refreshes as `agent-console`, so a `slack-client` token
in the vault is dead weight. Four custodians also meant four copies of what is, per user,
one standing consent.

## Decision

1. **console-backend is a token broker.** A registered client sends the user's browser to
   `GET /api/v1/auth/broker/authorize` on the console's public URL (the browser opens it;
   the client's own calls may use an in-cluster URL). console-backend runs the ordinary
   console sign-in as `agent-console` (same claims, same user upsert, same vaulting), then
   sends the browser back to the client's registered callback with a one-time code and the
   client's own `state`. The client redeems the code (`POST /redeem`) for who signed in, and
   from then on asks `POST /token` for an access token for a given audience; the broker
   refreshes the vaulted token and exchanges it (RFC 8693). Signing in anywhere now makes a
   user scheduler-ready, and there is one offline token per user.

2. **A client reaches only its own users, calling as itself.** `/redeem` and `/token`
   accept only the client's own client-credentials token (a service account, addressed to
   `agent-console`); a user token issued to the same client is refused. What tells them
   apart is structural, not a name: Keycloak opens no user session for client credentials,
   so that token has no `sid`, and every user token has one. Redeeming records
   the user as signed in through that client (`broker_client_users`), and `/token` mints
   only for those users. The audiences are not registered: every client may have
   `orchestrator` and `agent-console` minted (`BROKER_ALWAYS_GRANTED_AUDIENCES`: what each
   chat client needs, for chat and for feedback and scheduled-run resumes), and its own
   client id, which is the audience an embedded host is bound by (point 5). Never another
   client's id: that token would act as the other host. A leaked client secret therefore
   reaches the people who signed in through that client, not everyone with a vaulted
   token. Every "cannot serve this user" answer is a 409, whose one remedy is to sign the
   user in again. Any other failure (a 403 audience, a 502 Keycloak)
   is not a reason to sign in: the client answers "try again later" and keeps the sign-in.

3. **Clients are admin data.** `broker_clients` (client id, exact redirect URIs with an
   optional `*` in the first host label for preview hosts, enabled) is managed
   through `/api/v1/admin/broker-clients` and audited like delivery channels.

4. **Old sign-ins drain.** Each chat client selects its mode with `USER_AUTH_MODE`. In
   broker mode, new sign-ins go through the broker, and a row signed in the old way keeps
   being served from its refresh token until it lapses or the user signs in again. Nobody is
   forced to sign in again; a drained user becomes scheduler-ready at their next sign-in.
   The cockpit BFF has no old mode: its users sign in once more, through the broker.

5. **An embedded host is bound by `azp` or, for a broker-minted token, `aud`.** A token for
   a client's own id is minted with two audiences in one exchange, the host's id and the
   console's (`aud=[cockpit-embed, agent-console]`, `azp=agent-console`), so it passes the
   console's plain Bearer rule (`aud` names the console) on every route, with no special
   acceptance. ADR-0006's binding also matches on `aud` when `azp` is console-backend's own
   client. Keycloak's exchange downscopes `aud` to exactly the requested audiences and adds
   nothing, so what tells a minted host token from a console session token is the shape of
   `aud`: the console plus exactly one other client (Keycloak's `account` aside). A login
   or refresh token of `agent-console` carries every audience its mappers add (gateway,
   orchestrator, runner, ...), so it binds to nothing. A token minted with the host's id
   alone (before the two-audience mint) still binds, but the Bearer rule refuses it in
   enforce mode. Old host tokens (`azp=nannos-embedded`) still match; the binding table is
   unchanged.

6. **A subscription that could not run is not created on.** What a user starts themselves —
   create, subscribe, copy, resume, switch on — is refused with a 400 carrying the console
   sign-in link when they have no vaulted token; the task-scheduler agent relays it. A group
   default creates such a member's subscription switched off, with a fixed reason and a
   console notification carrying the link; their first sign-in switches it on. A run that
   finds no vaulted token holds its subscription the same way, instead of counting failures
   until it pauses. The chat activation notice is skipped for them: it is sent under the
   subscriber's own token.

## Considered options

- **Clients forward their refresh token to the vault.** Rejected: the token is bound to
  the client that received it, and two services refreshing copies of one session breaks the
  day refresh-token rotation is turned on.
- **A second, silent login (`prompt=none`) from each client to the console.** Keeps every
  client's own token and adds a hop per client; rejected in favour of one custodian.
- **Asserting the chat platform's identity (e.g. Google Chat's email) to skip the click.**
  Rejected: it makes a chat client an identity authority for every user.
- **Email nudges for users who are not scheduler-ready.** Deferred: console-backend sends no
  email today, and the in-band answers above cover the paths users start themselves.

## Consequences

- The cockpit BFF no longer holds a refresh token (supersedes that part of ADR-0002
  Amendment 5); it keeps the user's Nannos subject and has tokens minted.
- The always-granted audiences apply to `cockpit-embed` too: the cockpit BFF can have
  `orchestrator` and `agent-console` tokens minted for its users, not only
  `cockpit-embed` ones. A minted `agent-console` token binds to no embedded agent
  (point 5), so it acts as a full console session of that user. Accepted: the cockpit
  BFF is a trusted server, and it reaches only the users who signed in through it.
- A host token (`aud=[cockpit-embed, agent-console]`) is a full console Bearer for its user
  on every route, not only the ones the embed SDK calls. Embed scoping narrows the
  conversation list and the socket to the bound agent; other routes (scheduled jobs,
  sub-agent edits, tool-approval settings, skills) are reachable with it. Unlike the
  minted `agent-console` token above, this one is held by the host *page*, so it is
  exposed to script injection on the host origin for its lifetime (the `agent-console`
  access-token lifespan). Accepted for one Bearer rule with no route list to keep in step
  with the embed SDK: it is no wider than the user's own console session, and before the
  audience check any realm token of the user worked everywhere. A host that cannot keep
  its page free of injected script should not embed. If this changes, the narrowing
  belongs in a route check keyed on the minted shape (`azp` the console, one host
  audience), not in a second audience rule.
- A client that needs an audience other than the shared ones and its own id needs a
  change to the broker. A client's own id is mintable only while Keycloak maps it, and
  `agent-console` itself, into `agent-console` tokens: the exchange can only narrow `aud`,
  and Keycloak rejects the whole request if one requested audience is unavailable.
- The binding's shape test relies on `agent-console` session tokens carrying more than one
  other audience. A realm whose `agent-console` mappers add only the console and one other
  client would bind its session tokens to that client.
- Deleting a broker client removes its user links, so all its users must sign in again,
  also if it is registered again. Switching it off keeps them.
- Keycloak: the broker callback is a redirect URI of `agent-console`; `email-client` gains
  the `agent-console` audience; `cockpit-embed` is a new service-only client whose audience
  `agent-console` maps, provisioned once its secret exists.
- Every minted token costs a KMS decrypt and two Keycloak calls; clients cache minted tokens
  until shortly before expiry.
- A group-default member who has never signed in is reached only by the console
  notification until they do. A chat notice would need a delivery path that does not run
  under the subscriber's own token.
- Cleanup once a client has drained: drop its local-login code path and its Keycloak
  redirect URIs; its service account stays (broker calls, delivery-channel registration).
