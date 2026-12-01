# Nannos Model Gateway (LiteLLM proxy)

The single path for all LLM traffic in Nannos. An OpenAI-compatible
proxy that owns provider routing, credentials, timeouts, observability, runtime
model registration, and proxy-side cost capture. Apps talk to it via
`LLM_GATEWAY_URL` and never construct provider clients directly.

## Contents (deployment-agnostic)
- `litellm-settings.yaml` — the proxy settings themselves (`litellm_settings` + `router_settings`),
  committed and consumed: `scripts/start-local.sh` cats it into the local config, and a
  deployment's own `config.yaml` is expected to carry these blocks verbatim. It exists because
  these settings otherwise live once in the start-local heredoc and again in each deployment's
  mounted ConfigMap, kept in step only by comments claiming they match — which nothing verifies,
  so a deployment can sit on `num_retries: 0` indefinitely and turn every transient provider blip
  into a hard user-visible failure. It carries no
  secrets, no `general_settings` (whose env var names legitimately differ per environment) and no
  `model_list`.
- `custom_logger.py` — `NannosCostLogger`, the in-process callback that owns two
  provider-boundary jobs:
  - **Cost capture** (`async_log_success_event`): maps native usage (incl. cache/reasoning
    tokens) → Nannos billing units and POSTs to console-backend `/api/v1/usage/gateway-batch-log`
    with the attribution the app forwarded as `spend_logs_metadata`.
  - **Structured-output schema normalization** (`async_pre_call_hook`): forces
    `additionalProperties: false` on every object node of a `response_format` json_schema.
    Bedrock's Converse structured-output validator rejects schemas without it
    ("`additionalProperties: object` is not supported. Please set to false"); LangChain's
    native `ProviderStrategy`/`AutoStrategy` path emits non-strict schemas that omit it.
    Fixing it here covers every structured-output path uniformly and is safe across providers.
  - **Capability record** (`async_pre_call_deployment_hook`, nannos#318 / ADR-0015): the
    registration probe stores what each deployment accepts under `model_info.nannos_capabilities`,
    and the hook reads it off the deployment the router picked for *this attempt* — the fallback's
    own record on a failover attempt. A forced `tool_choice` is downgraded to `auto` where the record
    says forcing is rejected (LiteLLM's map-driven downgrade covers only models its map lists, and
    the map fetch is best-effort); `reasoning_effort: none` gets the recorded thinking-off switch
    (`disabled`, `between_tools`, or none at all) instead of the family heuristic. A `thinking` the
    caller sent is left alone — only the probe sends one. The flag names and the rewrite helpers live
    in `ringier_a2a_sdk/model_capabilities.py`, copied into the image as
    `nannos_model_capabilities.py`; unlike the span filter the import is unguarded, since without it
    a recorded limitation could not be honoured.
  - **Gemini cache_control stripping** (`async_pre_call_deployment_hook`): removes
    Anthropic-style `cache_control` markers from requests routed to gemini-format models
    (`_CACHE_CONTROL_KEEP_RULES`, an allowlist keyed provider + model markers — Anthropic-format
    deployments keep their markers, everything else is stripped; see ADR-0014). The app attaches the markers to every provider's messages (ADR-0001, one client);
    on Gemini, LiteLLM silently reinterprets them as *explicit* Vertex context caching: a
    `cachedContents` object is created before the first generate call, so the first call of a
    conversation reports its whole prefix as cache-read. The create call bills full-price input
    plus per-token-hour storage (default TTL ~1h) and emits no success event, so that cost was
    invisible to cost capture. LiteLLM documents no off-switch. At ~$1/M-tokens/hour storage, a
    15k-token conversation prefix costs more to store for the default hour than one cache-read
    saves — a net loss for short conversations even before the unbilled create.

    Worse for multi-turn traffic: **explicit caches are immutable — there is no incremental
    write.** A `cachedContents` object cannot be appended to or updated; LiteLLM reuses one only
    on an exact content-hash match of the marked block. The moment the marked block changes or
    grows (and the app's Anthropic-oriented markers move with the conversation on some turns),
    that turn silently creates a **new cache of the entire grown prefix**: full input tokens
    billed again at the standard rate plus a fresh storage object, with the superseded cache
    still accruing storage until its TTL expires — unlike Anthropic, where a moved breakpoint
    writes only the delta. Explicit caching fits static assets (a large fixed system prompt, a
    reference document), not growing chat logs.

    With markers stripped, Gemini's built-in **implicit** caching applies instead: free (no
    storage, no create), but **best-effort** — measured 2026-08-06 through the gateway
    (`gemini-3.5-flash-lite`, growing ~31k-token conversation prefix): hits on ~50–60% of
    turns, with misses interleaved; a burst of calls within seconds can see zero hits before
    the prefix propagates. Partial cache-read coverage on the usage page is therefore expected
    behavior, not a bug. Genuine implicit hits also never cover 100% of the prompt (a few
    hundred tokens past the last chunk boundary stay uncached) — a first call reporting its
    *entire* prompt as cache-read is the signature of the explicit-caching path leaking back.
- `nannos_mcp_auth.py` — the `custom_auth` hook that lets the MCP routes accept a user's
  identity-provider access token (ADR-0018). Inert unless configured; see
  [MCP routes: user tokens](#mcp-routes-user-tokens-adr-0018).
- `Dockerfile` — `FROM ghcr.io/berriai/litellm` + the callback and the auth hook.

The `config.yaml` (model_list, regions, `model_info` cost seeds, `store_model_in_db`)
is **deployment-specific and not committed here** — it's mounted at runtime:
- **k8s:** a ConfigMap in your deployment/GitOps repo, mounted at `/etc/litellm/config.yaml`.
- **local:** generated on the fly by `scripts/start-local.sh` (never committed).

## MCP routes: user tokens (ADR-0018)

When the proxy also serves MCP tools (the LiteLLM gateway of ADR-0018), Nannos calls its MCP
routes as the user, not with an app key. LiteLLM's own external-JWT validation
(`enable_jwt_auth`) is Enterprise; its `custom_auth` hook is not, and `nannos_mcp_auth.py` is that
hook. It is off unless a deployment names it **and** sets an issuer:

```yaml
general_settings:
  custom_auth: nannos_mcp_auth.user_api_key_auth   # resolved next to the config, like the callback
  # never set custom_auth_settings: `mode: off` skips the hook, `mode: auto` turns its errors into key lookups
```

```sh
NANNOS_MCP_JWT_ISSUER=https://idp.example/realms/main   # exact `iss`; unset = hook does nothing
NANNOS_MCP_JWT_AUDIENCE=nannos-llm-gateway               # the proxy's client id; required with the issuer
# optional: NANNOS_MCP_JWT_JWKS_URL (default: discovery), NANNOS_MCP_JWT_ALGORITHMS (RS256),
#           NANNOS_MCP_JWT_LEEWAY_SECONDS (10), NANNOS_MCP_JWKS_TTL_SECONDS (300)
NANNOS_MCP_GRANTS_URL='http://console-backend/<grants route>/{sub}'   # optional, see below
NANNOS_MCP_GRANTS_TOKEN=...                                         # bearer for that GET
# optional: NANNOS_MCP_GRANTS_TTL_SECONDS (30)
```

**How a request is classified.** A credential starting with `sk-` is a LiteLLM key (virtual or
master) and the hook returns `None`, so LiteLLM authenticates it exactly as without a hook — model
traffic never takes another branch. A compact JWS (three base64url segments, a JSON header with
`alg`) on an MCP data-plane route (`/mcp`, `/mcp/...`, `/{server}/mcp`, `/mcp-rest/tools/{list,call}`)
is validated offline against the issuer's JWKS (`iss` pinned, `aud`, `exp`, `nbf`, asymmetric
algorithms only, Keycloak `typ` must be `Bearer`) and becomes `user_id = sub`. A token anywhere
else falls through and LiteLLM rejects it as an unknown key, as it does today.

`None` falls through only because the upstream image calls the hook through a thin wrapper from
its bundled `litellm_enterprise` package (with `custom_auth_settings` unset it just forwards the
call); the plain OSS call site would reject `None`. The hook therefore refuses to load where the
wrapper is missing, rather than take every LiteLLM key down with it.

**Grants.** With `NANNOS_MCP_GRANTS_URL` set, the hook GETs the user's grants
(`{"servers": ["<server>"], "tools": {"<server>": ["<tool>"]}}`, a server without a `tools` entry
grants all its tools), caches them per user and returns them as the auth object's
`object_permission`; LiteLLM then filters `tools/list` and refuses calls outside the grant. An
empty grant is sent as LiteLLM's `no-mcp-servers` sentinel, because an empty list reads as
"unrestricted". A grants source that does not answer fails the request with 503. Without a grants
source a token caller sees only servers marked `allow_all_keys`; with one, those servers are added
on top of every non-empty grant — so when Nannos owns the policy, mark no server `allow_all_keys`.

**Upstream credentials** travel per call as `x-mcp-<server>-authorization: Bearer <upstream token>`;
the caller's own token is never forwarded upstream. Server config, findings (the open questions
of ADR-0018 answered with evidence) and the exact error strings an unauthorized upstream produces
are in [`docs/litellm-mcp-gateway-findings.md`](../../docs/litellm-mcp-gateway-findings.md).

## Failover

Provider failover is LiteLLM's, not ours: retries → cooldown → the next model in the chain.
Nannos only *declares* the chain, and does so in the proxy's own DB (`POST /fallback`, which
needs `store_model_in_db`) rather than in `config.yaml` — the model registry is DB-backed too, so
a chain written to Git would drift against the aliases it names. Console-backend is the sole
writer, projecting each chat tier's **tier group** (the tier's default followed by its fallback
aliases) onto the proxy whenever an admin edits it.

Two halves are needed and they live in different places: the *chain* is DB-backed as above, while
the *behaviour that makes it fire* — `num_retries`, `allowed_fails`, `cooldown_time` — is
config-only and ships in `litellm-settings.yaml`. A chain declared while `num_retries: 0` never
fires, so `custom_logger.py` warns at startup when it reads a config with retries disabled.

Chat tiers only. Embedding models must never fail over: a different model's vectors insert
cleanly into the same pgvector index (both sides are pinned to `EMBEDDING_DIMENSION`) and
silently degrade similarity search for everything embedded during the outage.

## Runtime configuration (env)
- `LITELLM_MASTER_KEY` — proxy admin/master key.
- `DATABASE_URL` — Postgres connection for the Prisma store (model registry + SpendLogs); Prisma migrates on boot.
- Provider auth for whatever you route: AWS creds + `AWS_BEDROCK_REGION` (Bedrock), `AZURE_API_BASE`/`AZURE_OPENAI_API_KEY` (Azure OpenAI, `azure/*`), `AZURE_AI_API_BASE`/`AZURE_AI_API_KEY` (Azure AI Studio, `azure_ai/*`), `GCP_PROJECT_ID`/`GCP_KEY` (Vertex) — or any other env var LiteLLM reads for a provider (`DEEPSEEK_API_KEY`, `ANTHROPIC_API_KEY`, …). Locally those go in `.env.gateway`.
- `CONSOLE_BACKEND_URL` + `GATEWAY_INGEST_TOKEN` — cost-ingestion target and its shared secret.

**Vertex auth is ADC, and the proxy is the authority.** Vertex credentials are resolved
via `google.auth.default()` from `GOOGLE_APPLICATION_CREDENTIALS` (the `GCP_KEY` JSON written to a
file): k8s projects the secret to `/secrets/gcp/sa.json`, and locally `scripts/start-local.sh` writes
the same file, which `scripts/local-dev/gateway.sh` mounts — so dev and prod authenticate identically. Consequently **model registrations
must carry no per-model `vertex_credentials`** (console-backend sends none). Runtime-registered
(DB) models do **not** resolve `os.environ/*` refs — the proxy config is settings-only with no
`model_list` — so an injected `vertex_credentials: os.environ/GCP_KEY` reaches `json.loads()` and
fails with "Unable to load vertex credentials … JSONDecodeError". Only config-defined `model_list`
entries resolve `os.environ/GCP_KEY`; DB models rely solely on ADC. (Pointing ADC at a real file
also avoids the GCE-metadata-probe startup hang you get when only `GCP_KEY` is set.)

## Build
```sh
just build-pkg litellm-proxy            # local image
just push=true build-pkg litellm-proxy  # build + push
```

## Deployment
Run as a **private, in-cluster** service: inference and especially the management
routes (`/model/*`) must not be publicly exposed — reach them only from
within the cluster, with console-backend as the sole writer of `/model/*`. Provide
the env/secrets above through your platform's secret manager. Concrete manifests,
secret names, and credential sources are deployment-specific and live with your
deployment/GitOps configuration, not in this package.

## Secrets & two-phase bootstrap

Three net-new secrets (none are fetched from an existing store), plus the proxy's DB password:

| Secret | Origin |
|---|---|
| `LITELLM_MASTER_KEY` | you generate (`echo sk-$(openssl rand -hex 32)`); goes to the proxy and to console-backend |
| `GATEWAY_INGEST_TOKEN` | you generate (`openssl rand -hex 32`); **same value** on the proxy and console-backend |
| `LLM_GATEWAY_API_KEY` | **minted by the proxy** via `/key/generate`; one per LLM-calling app |
| `DATABASE_URL` password | the Postgres password for the proxy's DB user, from your secret manager |

App pods get **only** their virtual `LLM_GATEWAY_API_KEY` — never the master key or ingest token.

Order matters because virtual keys are DB-minted:

1. **Deploy the proxy** with `LITELLM_MASTER_KEY`, `GATEWAY_INGEST_TOKEN`, provider creds and `DATABASE_URL` set (it migrates its schema and comes up).
2. **Mint an app key:**
   ```sh
   curl -s "$LLM_GATEWAY_URL/key/generate" \
     -H "Authorization: Bearer $LITELLM_MASTER_KEY" \
     -H "Content-Type: application/json" -d '{"key_alias":"apps"}'
   # → {"key":"sk-..."}  → store as each app's LLM_GATEWAY_API_KEY
   ```
3. **Deploy the apps** with `LLM_GATEWAY_URL` + `LLM_GATEWAY_API_KEY` set.

## Bring-your-own LiteLLM gateway

If you already operate a LiteLLM proxy you can skip provisioning this pod entirely
(toggle it off in your GitOps repo) and route Nannos at your existing endpoint via
`LLM_GATEWAY_URL`. Cost capture still works — `custom_logger.py` is a plain LiteLLM
`CustomLogger` with no dependency on this pod (only `litellm` + `httpx` + stdlib), so
you carry **four things** into your proxy:

1. **The callback module** — put `custom_logger.py` on the proxy's `PYTHONPATH`. LiteLLM
   resolves a `module.attr` callback **relative to the config dir**, so it must sit next
   to your mounted config (this image uses `/etc/litellm` + `PYTHONPATH=/etc/litellm`).
   Mount it as a ConfigMap/volume, or bake it into your own image layer.
2. **The config line** — `litellm_settings: { callbacks: custom_logger.proxy_handler_instance }`.
3. **Two env vars** — `CONSOLE_BACKEND_URL` and `GATEWAY_INGEST_TOKEN` (the latter must
   equal console-backend's `GATEWAY_INGEST_TOKEN`).
4. **A network path** — your proxy must be able to POST to console-backend
   `/api/v1/usage/gateway-batch-log`.

Two correctness contracts must hold regardless of which proxy serves traffic:

- **Alias names = rate-card patterns.** The logger bills on `metadata.model_group` (the
  public alias the caller requested, not the resolved deployment id), and console-backend
  matches Rate Cards against that name. If your `model_list` exposes different `model_name`s,
  rate cards miss and calls bill at **$0**. Keep aliases aligned with the Nannos rate cards.
- **Attribution passthrough — no app change.** Apps forward `user_sub`/`conversation_id`/etc.
  as `spend_logs_metadata` in request metadata; the logger reads it from
  `litellm_params.metadata.spend_logs_metadata`. Upstream LiteLLM preserves caller metadata,
  so this works on any LiteLLM proxy. Records with no `user_sub` are skipped (can't be billed).

**Caveat — LiteLLM version.** `_billing_unit_breakdown` parses LiteLLM's normalized usage
shapes (cache-inclusive vs additive token accounting), which is why the image is pinned to an
exact version (**v1.111.1**; the bump history and the reasons are in the Dockerfile). On a materially different version the
cache/reasoning bucketing can drift → mis-billing, so this bump MUST be validated: run a known
call (ideally one that exercises cache-read/cache-creation) and confirm the billing-unit
breakdown still matches before promoting past dev. Match this version or re-validate.

**Escape hatch.** If touching your proxy image is off the table, skip the in-process callback
and instead consume LiteLLM's native spend logs (DB / generic webhook), transforming them into
the `/api/v1/usage/gateway-batch-log` payload out-of-band. This decouples you from the version
pin but you must re-derive the billing-unit breakdown (base / cache-creation / cache-read /
reasoning) yourself — which is most of what `custom_logger.py` does.

See the **Model Gateway** section of the repo-root `AGENTS.md` for the design rationale.
