# Nannos Model Gateway = upstream LiteLLM proxy + our cost-capture callback.
#
# Deployment-AGNOSTIC: the image bakes only the product code (the cost-capture
# callback). The `config.yaml` (model_list, regions, costs) is deployment-specific
# and is mounted at runtime (a ConfigMap in k8s, a bind-mount locally) — never baked.
#
# Base is the upstream LiteLLM image, pinned to an exact version+digest. Reproducible
# builds matter here: Vertex `eu` multi-region routing is version-dependent.
#
# Bumped v1.89.2 -> v1.90.0-rc.1 -> v1.90.0 (final, released 2026-06-26) to pick up the
# Vertex multi-region context-caching fix (BerriAI/litellm#29573, merged 2026-06-09): the
# cachedContents call hardcoded `https://{location}-aiplatform.googleapis.com`, which 404s for
# the `eu`/`us` multi-regions (only the inference path used the correct
# `aiplatform.{geo}.rep.googleapis.com` REP host — hence completions worked but any cache_control
# on a Vertex Gemini model 404'd). The fix was NOT backported to the 1.89.x stable line (still
# broken in v1.89.4), so the rc carried it first; then pinned to the v1.90.0 final tag.
#
# v1.90.0 -> v1.90.7, same stable line: the backport of GHSA-3cv6-jpf6-8222 (authenticated SSRF
# and provider-credential exfiltration through unvalidated request-body routing fields). No
# database migrations between the two.
#
# v1.90.7 -> v1.103.0, a new line (#283). Gains: adaptive-thinking Claude returns its thinking
# text again (v1.90.x sent no `display`, so Anthropic defaulted to "omitted"), and the
# capability flags `supports_forced_tool_use` / `thinking_always_on` that the Claude 5.5
# generation needs (forced tool_choice and `thinking: disabled` are a 400 there). The LiteLLM
# database migrates on boot (128 -> 185 migrations), so a rollback needs a database snapshot.
# v1.103.0 -> v1.103.11, same line: CVE-2026-114612 (privilege escalation to proxy admin via
# cross-domain reuse of the salt key; fixed in 1.103.1) plus the patched aiohttp, pyjwt, urllib3,
# certifi, tornado, fsspec and ddtrace the newer image bundles. Same migration set (184), so no
# database change.
#
# v1.103.11 -> v1.111.1 (stable, 2026-11-29), a new line and the version the MCP gateway work
# targets. It keeps the CVE-2026-114612 fix: session tokens are sealed and opened through
# `encrypt_bearer_token` / `decrypt_bearer_token` in `proxy/auth/auth_checks.py`.
# Request bodies and billing records are unchanged for the calls we make, with two differences:
# a Claude model that thinks without being asked (Opus 5.5, `thinking_always_on` in the map) now
# gets Bedrock's real thinking-token count, so its output splits into `reasoning_output_tokens` +
# `base_output_tokens` (same total, same cost while reasoning is priced as output); and the
# bundled map turns on Bedrock's native structured output by default for Opus 4.8, Opus 5 and
# 5.5, Sonnet 5 and Haiku 5.5, so `response_format` there is sent as `outputConfig` instead of a
# `json_tool_call` tool. The base image runs as a non-root user (65532) with entrypoint
# `/app/docker-entrypoint.sh`; arguments starting with `-` (our CMD) still start the
# single-process proxy. It refuses to start on an unset, empty or publicly known master key, and
# idles at about twice the memory (~1.0 GiB). The database migrates on boot (184 -> 252
# migrations); v1.103.11 still starts and serves on a migrated copy, but a rollback should
# restore a database snapshot.
FROM ghcr.io/berriai/litellm:v1.111.1@sha256:83ead050a8e93842f3468a6cad3c43a0abb267915cdc84a0db8354cfd42dfd7c

WORKDIR /app

# Proxy-side cost/usage capture callback (product logic, not deployment config).
# LiteLLM resolves a `module.attr` callback RELATIVE TO THE CONFIG DIR, so the
# logger must live next to the (runtime-mounted) config at /etc/litellm.
COPY custom_logger.py /etc/litellm/custom_logger.py

# Identity-provider access tokens on the MCP routes (ADR-0018). Inert until a deployment names it
# in `general_settings.custom_auth` AND sets NANNOS_MCP_JWT_ISSUER; LiteLLM keys never reach it.
COPY nannos_mcp_auth.py /etc/litellm/nannos_mcp_auth.py

# Trace-export filter, shared with the other services. Copied as a single file
# rather than installing the SDK: this image has no Python build, and the module
# is written with no intra-package imports for exactly this reason. custom_logger
# imports it at proxy startup.
#
# Why the proxy needs it: streaming a completion back to a caller costs one OTel
# span per forwarded chunk (116 of them for a single call, measured), which
# swamps every trace that crosses the gateway.
COPY --from=ringier-a2a-sdk ringier_a2a_sdk/telemetry/span_filter.py /etc/litellm/nannos_span_filter.py

# The harness's request shapes and the capability flags the registration probe records on a
# deployment (nannos#318): console-backend writes them, this hook reads them off the serving
# deployment. Same single-file copy, same no-intra-package-imports rule — and unlike the span
# filter it is load-bearing, so custom_logger imports it unguarded.
COPY --from=ringier-a2a-sdk ringier_a2a_sdk/model_capabilities.py /etc/litellm/nannos_model_capabilities.py

# So `callbacks: custom_logger.proxy_handler_instance` resolves — and so
# `import nannos_span_filter` does. Not relied on for the SDK imports: a mutating webhook can
# replace the pod's PYTHONPATH (OpenTelemetry Python auto-instrumentation does), so
# custom_logger puts its own directory on sys.path before importing them.
ENV PYTHONPATH=/etc/litellm

EXPOSE 4000

# Config is provided at runtime by the deployment, mounted at /etc/litellm/config.yaml
# (via subPath so it doesn't hide the baked custom_logger.py). DATABASE_URL /
# LITELLM_MASTER_KEY / provider creds come from the pod environment.
CMD ["--config", "/etc/litellm/config.yaml", "--port", "4000"]
