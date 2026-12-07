# Example Kubernetes deployment

Reference manifests for running the Nannos stack on Kubernetes (namespace `nannos`). They are
a starting point, not a turnkey install: replace every `YOUR_*` / `${...}` placeholder (image
tags, domains, Postgres host, OIDC, secrets) for your environment.

```
base/      Deployments + Services for each component (apps, clients, litellm-proxy)
overlay/   image patch, kustomization, and the Secret stubs you must fill in
```

## Identity provider (Keycloak)

The realm is yours to provision. Besides the clients, it needs a `groups` Group Membership mapper
on the console's, the orchestrator's and (if used) the MCP gateway's client: the console checks
it at startup but does not create it. See **Keycloak: the groups mapper** in the
[root README](../README.md#keycloak-the-groups-mapper) for the exact configuration and the
console admin client's roles.

### The tool gateway's client

`tool-gateway` (`base/tool-gateway.yaml`, the MCP front door) has a client of its own: confidential,
service account on (client credentials), standard token exchange on, standard flow and direct
grants off, with audience mappers `agent-console` (and Gatana's audience, if Gatana is used) so it
can trade front-door tokens at the console and exchange users' tokens for those audiences. The
console requests its own client-credentials token for the gateway's query API with an optional
client scope that adds the `tool-gateway` audience. See [docs/mcp-front-door.md](../docs/mcp-front-door.md).
`tool-gateway` reads `LLM_GATEWAY_URL` only to reach LiteLLM's MCP routes with each user's key; it
makes no model calls and holds no gateway virtual key.

## Model Gateway is the sole LLM path

Every LLM/embedding call goes through the LiteLLM proxy (`litellm-proxy.nannos.svc`); apps
never construct provider clients directly. Provider credentials (Azure/Bedrock/Vertex) live
**only** on the proxy (`litellm-proxy-secrets` + `litellm-proxy.yaml`) — the app pods hold no
provider keys, just their own gateway virtual key.

The four gateway-calling services — `orchestrator-agent`, `agent-runner`, `console` (backend),
and `catalog-worker` — set `LLM_GATEWAY_URL` and read `LLM_GATEWAY_API_KEY` from their secret.
`gateway_base_url()` raises if `LLM_GATEWAY_URL` is unset, so these pods cannot start serving
LLM traffic without it. (The clients and `voice-agent` make no gateway calls and have neither.)

### Virtual keys must be minted before the apps start

`LLM_GATEWAY_API_KEY` is a per-app **virtual key minted by the proxy** (for per-app cost
attribution) — not a static shared secret. The `YOUR_LLM_GATEWAY_VIRTUAL_KEY` placeholders in
`overlay/secrets.yaml` are filled in a two-phase bootstrap: deploy the proxy → mint one key per
app via `POST /key/generate` → deploy the apps with the minted keys.

See **Secrets & two-phase bootstrap** in [`packages/litellm-proxy/README.md`](../packages/litellm-proxy/README.md)
for the exact commands and ordering.
