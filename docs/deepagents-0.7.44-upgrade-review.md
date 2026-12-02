# deepagents 0.7.25 → 0.7.44 (and the langchain / langgraph stack): upgrade review

Status: bump implemented on `chore/deepagents-0.7.44` (based on `main` at `933ec355`); all
package suites green; real-model A/B of the changed prompt prose run (see "Prompt prose that
changed").
Scope: final releases only (no alphas/betas/RCs). Sources: the upstream GitHub releases and
a source diff of the published wheels (old vs new) for deepagents, langchain,
langchain-quickjs and langchain-mcp-adapters.

## Versions

| Package | Locked before | Locked now | Notes |
|---|---|---|---|
| deepagents | 0.7.25 | **0.7.44** | No 0.8 line exists (latest pre-releases are 0.7.0a/b). |
| langchain | 1.4.6 | **1.5.2** | 1.5 drops Python 3.10 (we are on 3.12/3.13). |
| langchain-core | 1.6.10 | 1.8.5 | |
| langgraph | 1.2.15 | 1.2.25 | prebuilt 1.1.3, checkpoint 4.3.2, sdk 0.4.14 |
| langchain-quickjs | 0.3.9 | **0.4.0** | quickjs-rs 0.2.5 → 0.3.0. deepagents 0.7.42 requires `>=0.4.0` for its `quickjs` extra. |
| langchain-mcp-adapters | 0.2.2 (sdk: 0.2.1) | **0.3.2** | still caps `mcp<2`; we stay on mcp 1.27.1 |
| langchain-anthropic / -aws / -openai | 1.7.6 / 1.8.2 / 1.7.2 | 1.7.13 / 1.10.0 / 1.8.5 | floors raised by deepagents |
| langchain-google-genai | 4.4.2 | 4.4.3 | held below 4.5 so `google-genai` stays on 2.x (4.5 needs google-genai 3) |
| langsmith | 0.14.8 | 0.16.4 | floor raised by langchain-core |
| langgraph-checkpoint-postgres | 3.1.0 | 3.1.0 | deliberately not bumped: 3.2 adds `prune` and `setup()` may migrate the checkpoint schema |

Pins: `deepagents[quickjs]>=0.7.44,<0.8.0`, `langchain>=1.5.2`,
`langchain-quickjs>=0.4.0,<0.5`, `langchain-mcp-adapters>=0.3.2,<0.4` in agent-common,
orchestrator-agent, agent-runner and ringier-a2a-sdk. Locks (those four plus voice-agent, and
console-backend for the SDK's metadata only) regenerated with uv 0.7.15 (the version the images
copy in) as a targeted upgrade of this stack only (`uv lock -P <pkg> …`), so every other package
keeps main's resolution, security floors included. No package resolves below main. uv 0.7.15
writes lock `revision = 2` (main's were `revision = 5`, from a newer uv); uv 0.7.15 and current
uv both accept the result (`uv lock --check`). `pip-audit` on the exported requirements reports
exactly the same advisories as main for every package: nothing new.

What are the other packages in the deepagents repo?

- **deepagents-code** (0.2.16): the terminal coding agent ("dcode"), successor of the agent
  half of `deepagents-cli`. Pins an exact deepagents, bundles ACP, Tavily web search, and
  extras for every sandbox partner package. An application, not a library for us.
- **deepagents-talon** (0.1.2, experimental, Python 3.14 only): a local runtime host for
  long-running agents on Slack/Discord/WhatsApp channels with scheduled jobs, history
  search, skills pinned to jobs, MCP OAuth (confidential clients) and on-demand MCP tool
  discovery. Built on deepagents-code. Conceptually close to what Nannos does; useful as a
  reference for feature comparison, not as a dependency.
- **deepagents-cli** is now deprecated in favour of a hosted "Managed Deep Agents" CLI.

## Breaking for us, and what was changed

| Upstream change | Effect on us | Fix (file) |
|---|---|---|
| langchain-quickjs 0.4: interpreters are leased per `eval` from a process-wide LRU (`_REGISTRY`, 32 warm slots); `_registry.get(...).install_tools` is gone; tools are bound at eval time from `_tools_for_eval(slot)`, which upstream gates on the constructor's `ptc`; `_ptc_prompt_cache` removed. | Our `_PTCToleranceCodeInterpreterMiddleware` computes the exposed tool set per turn and constructs with an empty `ptc`: `AttributeError` on every model call, and once patched, **no tools inside `eval`** (caught by `test_unrendered_mcp_tool_callable_and_discovery_works`). | `agent-common/agent_common/core/graph_utils.py`: own `_tools_for_eval` (l. 1057), own prompt cache (l. 762), no registry call (l. 1046). The resume guard `_with_quickjs_slot` (l. 611) is still needed (upstream still raises without `_quickjs_slot_id`). |
| langchain-quickjs 0.4: JS state saved by 0.3.x cannot be restored. | None: we run `mode="call"` (no persisted JS state). | — |
| langchain-quickjs 0.4: a second `eval` on the same slot while one runs returns `ConcurrentEval` instead of sharing the context. | Our PTC guard already serialises evals per thread (`test_ptc_parallel_eval` passes, one-step and sequential). | — |
| langchain-mcp-adapters 0.3.0: `handle_tool_errors=True` by default turns an MCP `isError` result into an error ToolMessage instead of raising `ToolException`. | Inside a PTC `eval` a handled error is a plain return value, so the need-credentials / auth-park detection that catches `ToolException` (`ptc_guard.py:720`, `auth_error_middleware.py:271`) and the retry classifier (`graph_utils.py` l. 280) would silently stop seeing it. | `handle_tool_errors=False` at every client/convert site: `tool_catalogue.py:347` (the `LazyMcpTool` delegate every catalogue tool runs through), `dynamic_agent.py:893,1218`, `orchestrator-agent/app/core/discovery.py:553`, `agent-runner/agent/mcp_tools.py:156`, `ringier_a2a_sdk/agent/langgraph.py:450,538` (`load_mcp_tools`). The `MultiServerMCPClient` sites only open sessions for `tools/list` on main, so there the flag is defence in depth; the two conversion sites are pinned by tests. Behaviour identical to today. |
| langchain-mcp-adapters 0.3.0: streamable HTTP now builds its own httpx client (`create_mcp_http_client`, `httpx.Timeout(timeout, read=sse_read_timeout)`) and calls the non-deprecated `streamable_http_client`. | Same semantics for us (we pass no `httpx_client_factory`); interceptors and `headers` unchanged. | — |
| deepagents 0.7.33: `create_deep_agent` appends langchain's `ModelRefusalMiddleware`; a refusal block (Anthropic `stop_reason=refusal`, OpenAI `refusal`, Gemini safety block since langchain-core 1.7.5) now raises `ModelRefusalError`. Subagent refusals become a task result notice. | The orchestrator main graph would end such a turn with "An unexpected error occurred … try again". | `orchestrator-agent/app/core/agent.py:1517`: dedicated reply ("the model declined…"), logs only the provider's refusal category. SDK agents (`ringier_a2a_sdk/agent/langgraph.py`) still let it propagate (task fails) — see "later". |
| langgraph 1.2.20: each `interrupt()` in a task gets its own id; the private scratchpad builder renamed `namespace_hash` → `task_checkpoint_ns`. | Our HITL probe reads the scratchpad's counter, not the builder — unaffected. Resume maps built from the pending interrupts' ids keep working (older single-id maps fall back to the first id). Only the pinning test called the builder. | `agent-common/tests/test_hitl_resume.py` |
| langgraph 1.2.22: a child graph streamed on its own thread inside a node reaches the parent only if the parent streams subgraphs. | The leak `isolate_parent_stream_context` (`graph_utils.py:219`) was written for no longer reproduces; the isolation stays as defence in depth. | `agent-common/tests/test_stream_isolation.py` now pins "no leak without isolation". |

Re-checked lessons from the previous bump (all still hold, no change needed):
TodoListMiddleware is still not a deepagents default (we add it); the recursive `delete`
tool is still exposed (gated by tool risk scores); `ToolRetryMiddleware` unchanged since
1.4.6 (our `FailureHandlingToolRetryMiddleware` still needed); HITL still wraps reject
reasons and now also tags its synthetic ToolMessages with notification metadata — our
`_process_decision` override replaces that path, edits still applied (pins green);
`ChatOpenAI` still honours an explicit `use_responses_api=False` (auto-routing now also
triggers on gpt-6 + tools, which we override); structured-response clearing unchanged;
summarization is now anchored by message id (0.7.34) and drops reasoning blocks bound to
replaced history (0.7.30) — both reduce the orphaned-pair / rejected-thinking class of bugs.
`tests/test_upstream_contract_pins.py` grew three pins (MCP `isError` raising, catalogue
tools passing the flag, per-turn PTC tools reaching eval); ringier-a2a-sdk's
`tests/test_mcp_errors.py` pins that SDK tool loading passes the flag too.

## Release-by-release notes (deepagents)

Only items that matter to us; "—" means reviewed, no impact.

| Release | Change | Breaking? | Useful? |
|---|---|---|---|
| 0.7.26 | Async subagents report waiting-for-human, nest under parent trace; summarization exposes `summarizer`; preserve resolved tool-result paths | no | eviction message now names the backend's resolved path |
| 0.7.27 | Main agent told about async subagent status; subagent names propagated | no | — (async subagents need a LangGraph server) |
| 0.7.28 | `ContextHubBackend.glob` honours `path` | no | — |
| 0.7.29 | CompositeBackend routes without trailing slash; text edits of binary files rejected; in-memory grep skips binaries | no | safer edits on attachments |
| 0.7.30 | Async subagent follow-ups queue, `notify_parent`, `webhook`; summaries drop reasoning blocks bound to replaced history; LocalShellBackend byte limits | no | yes: fewer provider 400s after compaction |
| 0.7.31 | Execution output retention metadata (`ExecuteResponse.truncated`, `output_file`); filesystem permissions preserved in overrides (`_permissions` deprecated); `handoff` alias removed | no (we use neither) | output retention: see (a) |
| 0.7.32 | Lazy import of anthropic/openai integrations | no | faster cold start |
| 0.7.33 | **Raise on model refusals** (see above); `task` call id on subagent checkpoints; grep lines clipped around the match; failed compaction reported as error; rubric middleware GA | handled | grep clipping protects context on minified JSON / offloaded results |
| 0.7.34 | Summarization cutoff anchored by message id | no | yes (orphaned tool pairs) |
| 0.7.35 | Forked subagents keep the parent's prompt-cache prefix; symlink names; harness-notification marking | no | only with `mode="fork"` subagents (unused) |
| 0.7.36 | `bind_backend` for middleware that asks for the agent's backend (`BackendConsumer`); subagent checkpoint ns on the `task` message; FIFO hang fix | no | could simplify our backend-aware middleware wiring |
| 0.7.37–0.7.40 | prompt-caching lookup cache; symlinks outside scope excluded from ls/grep/glob; NUL uploads base64 in StoreBackend; timed-out shell output kept, cancelled commands cleaned up | no | StoreBackend NUL fix protects binary attachments |
| 0.7.41 | messages channel uses langgraph's `_messages_delta_reducer` (same DeltaChannel, no format change); "unread file" error claim and `execute` backend line removed from prose | no | prose: see A/B |
| 0.7.42 | `glob` propagates interrupts/parent commands; lone surrogates → U+FFFD; requires quickjs 0.4 | via quickjs | — |
| 0.7.43 | permission rules match dotfiles; HTML comments in memory files' code kept | no | — |
| 0.7.44 | **Media offload from every tool result and `data:` URLs**; default `read_file` window 100 → 1,000 lines; invalid permissions rejected; `BaseSandbox.glob` errors logged below ERROR | no | see (a) and A/B |

langchain 1.4.7–1.5.2 / core 1.6.11–1.8.5: tool-call args stream as `tool-call-delta`
(core 1.7.0; we consume `AIMessageChunk`s, unaffected), standard refusal blocks (1.7.5),
notification metadata helpers (1.7.2), middleware-internal model calls kept off the
`messages` stream (1.4.10), decision models (1.8.0), new **ModelRouterMiddleware** (beta)
and **AutoModeMiddleware** (a classifier that blocks "risky" tool calls) in 1.5.0,
LangSmith gateway override (1.8.1), finish reason standardised on message-finish events (1.8.4).

langgraph 1.2.16–1.2.25: resume correctness fixes (Command update applied once, finished
subgraph tasks not rerun), per-interrupt ids + an opt-in **strict resume mode** that refuses
stale interrupt answers (1.2.20, private config key for now), DeltaChannel snapshots every
100 updates (1.2.18), streaming namespace fixes, perf work in `add_messages`, and message ids
assigned before save (1.2.25).

langchain-quickjs 0.3.10–0.4.0: PTC prompt cached per slot and tool identity, lazy
interpreter start, optional per-call timeout, nested `$ref` and MCP dict schemas rendered
as typed signatures, interpreter cleanup on failed/cancelled runs, tools returning
`Command` now update graph state from code, opt-in Node-style `fs` global over the agent's
backend (`fs=True`), and the breaking LRU slot model above. Measured: the first
interpreter costs ~104 MB RSS once (engine), each further warm slot < 0.1 MB, cap 32.

langchain-mcp-adapters 0.3.x: `handle_tool_errors` (above), `get_server_info()` returning
each server's `InitializeResult` (instructions, capabilities), float timeouts.

## What else the new releases offer us

### (a) Large tool results (deepagents' native offload)

What deepagents does today: `FilesystemMiddleware` evicts any tool result over
`tool_token_limit_before_evict` (20k tokens) to `/large_tool_results/<id>` and leaves a
head/tail preview; `read_file` now reads up to 1,000 lines but is still capped at the same
token budget and tells the model how to continue; `grep` clips long lines around the match
(0.7.33). 0.7.44 adds **content-addressed offload of inline media from every tool result**
(`offload_binary_content=True`, payloads under `blobs/`, rehydrated per model call) — off by
default, and a no-op when `blobs/` routes to a `StateBackend`.

- Adopt later: turn on `offload_binary_content` with `blobs/` routed to the
  conversation-scoped store backend, so images/PDFs returned by MCP tools and attachments
  stop living inline in every checkpoint. Needs a routing decision and a QA pass with
  image-returning tools.
- Gap to know: results produced *inside* a PTC `eval` are not evicted per inner call; only
  the eval's output is capped (`PTC_MAX_RESULT_CHARS`), so code mode is the path where a
  huge inner result can still hurt (memory, not context).
- `ExecuteResponse.output_file`/`truncated` (0.7.31) lets a sandbox report where full
  `execute` output went; our sandbox wrapper does not set it yet (later, with (b)).

### (b) Sandbox providers

Our `SandboxPool` already takes any deepagents `BaseSandbox` through `create_fn`, so every
deepagents partner sandbox is a drop-in provider candidate: **langchain-agentcore-codeinterpreter**
(Amazon Bedrock AgentCore Code Interpreter, boto3 credentials, `AgentCoreSandbox.create(...)`,
`deepagents>=0.5.6`), langchain-daytona, langchain-modal, langchain-runloop,
langchain-vercel-sandbox, langchain-e2b, langchain-nvidia-openshell. The `BaseSandbox`
contract only grew optional fields (`truncated`, `output_file`) and `BackendConsumer`.

- Adopt later (spike): AgentCore as the second provider — it runs in our existing cloud
  account with workload credentials, no third-party SaaS. Check session timeout (default
  900 s) against our warm TTL, file upload/download limits, and whether the image has the
  tools our skills expect (`rg`, Python libs).
- langchain-quickjs `fs=True` gives code mode read/write access to the agent's files; with
  the sandbox optional, this is a cheap way for code mode to process offloaded results
  without a sandbox. Later, behind the existing PTC risk guard (writes go through the
  backend, not through tool calls, so they bypass per-tool risk scoring — decide first).

### (c) MCP client (compare with our bearer interceptors)

- Per-call headers and interceptors: unchanged since 0.2 and already what our bearer
  interceptors use (`agent_common/core/token_provider.py`,
  `ringier_a2a_sdk/middleware/credential_injector.py`). Nothing to adopt.
- Elicitation: `Callbacks(on_elicitation=...)` exists, and mcp 1.27 knows URL-mode
  elicitation and the `-32042 UrlElicitationRequired` error. A standard "please connect
  at this URL" signal maps directly onto our need-credentials contract. Later: add a
  `UrlElicitationRequiredError` parser next to the existing need-credentials parsers, and
  verify the MCP gateway relays it (a server→client request on an aggregated endpoint is
  not a given).
- `get_server_info()`: server `instructions` could feed tool cards / prompts. Later, low value.
- OAuth: adapters take an `httpx.Auth` per connection; mcp's `OAuthClientProvider` exists.
  We deliberately broker identity ourselves (per-user keys + `x-mcp-*-authorization`), so no.
- `handle_tool_errors=True` (error ToolMessage instead of exception): no for now; it would
  require moving auth/need-credentials detection off the exception path, including inside
  PTC.

### (d) Web fetch / search

Nothing new in the SDK. deepagents-code ships Tavily search and a fetch tool for its CLI
agent only; provider-native server tools (Anthropic web search/fetch, Gemini grounding) are
reachable through the chat integrations but bypass the Model Gateway's policy and billing.
No; keep web grounding behind MCP tools.

### (e) Skills, memory, subagents, summarization, other

- Summarization: message-id anchoring + reasoning-block cleanup (adopted with the bump).
- Skills: the skills prompt no longer says "pass limit=1000"; it says to read the whole
  file. Our skills/attachments slicing is unaffected.
- Subagents: forked subagents now reuse the parent's prompt-cache prefix; async subagents
  gained follow-up queueing, parent notifications, webhooks — all require LangGraph-server
  deployments; we delegate over A2A. No.
- Tool disclosure / provider tool search (`defer_loading`) is factored into a shared helper,
  and quickjs keeps deferred tools callable from code. Later, together with our own tool
  search: the provider-native path could replace part of the catalogue paging for Anthropic.
- langchain `AutoModeMiddleware` (risk classifier blocking tool calls): no — overlaps our
  per-tool risk scores + HITL, which are per-tool, cached and auditable.
- langchain `ModelRouterMiddleware` (beta): no for now; our model choice is per user/agent.
- langgraph strict resume: later; would turn a stale approval click into an explicit error
  instead of a mismatched answer. Private config key today.
- langgraph-checkpoint-postgres 3.2 `prune`: later, as its own change (schema/`setup()` review).
- HITL notification metadata: tag our synthetic HITL ToolMessages the same way
  (`add_notification_metadata(source="hitl_interrupt_decision")`) — cheap consistency, later.

## Prompt prose that changed (A/B)

Model-visible changes in this range:

1. `read_file` default window 100 → 1,000 lines (tool description and behaviour).
2. `edit_file`: "this tool errors otherwise" dropped; `execute`: the backend-availability
   line dropped; skills: "read the entire file, continuing with offset/limit".
3. Code mode (quickjs): `Promise.allSettled` in bounded batches instead of `Promise.all`,
   "only one eval at a time", typed MCP signatures, optional timeout line.
4. New refusal notice for subagents; new media placeholder text.

Set up: `orchestrator-agent/tests/datasets/prompt_guidance.yaml` gains
`answer_past_the_default_read_window` (answer beyond one default read and beyond the
per-read token cap), and every A/B record now logs the main graph's `input_tokens`, so the
comparison covers cost (1,000-line reads answer in fewer calls but carry more context).

Run (2026-12-02): baseline `main` at `933ec355` (deepagents 0.7.25, with the new scenario
and token logging applied to its harness) against this branch, each on its own local slot's
gateway, one model per harness behaviour, 5 runs per scenario: 5 × 5 × 4 × 2 = 200 turns.

    PROMPT_AB_RUNS=5 PROMPT_AB_LOG=/tmp/ab-<branch>.jsonl RUN_INTEGRATION_TESTS=1 \
      uv run pytest tests/integration/test_prompt_guidance_real.py -m integration -n 4 \
      -o asyncio_default_test_loop_scope=session -o asyncio_default_fixture_loop_scope=session

The two `-o` flags are needed on main too: with per-test event loops, the session-scoped
graph factory's cached models reuse the process-wide attribution `httpx` client's pooled
connections from a closed loop, so every second turn per worker aborts with
`RuntimeError: Event loop is closed` before reaching the model (seen identically on both
sides; harness-only, production runs one loop).

| Scenario | Model | Pass main | Pass branch | Median input tokens main → branch |
|---|---|---|---|---|
| large result | claude-opus-5-5 | 5/5 | 5/5 | 46,537 → 46,623 |
| large result | claude-sonnet-4.6 | 5/5 | 5/5 | 59,869 → 59,981 |
| large result | gemini-3.1-pro-preview | 5/5 | 5/5 | 41,746 → 30,557 |
| large result | gpt-6-sol | 5/5 | 5/5 | 37,208 → 37,241 |
| past read window | claude-opus-5-5 | 5/5 | 5/5 | 46,256 → 46,613 |
| past read window | claude-sonnet-4.6 | 5/5 | 5/5 | 59,872 → 59,997 |
| past read window | gemini-3.1-pro-preview | 5/5 | 5/5 | 41,131 → 30,553 |
| past read window | gpt-6-sol | 5/5 | 5/5 | 37,314 → 37,247 |
| remember a preference | claude-opus-5-5 | 5/5 | 5/5 | 29,659 → 29,700 |
| remember a preference | claude-sonnet-4.6 | 5/5 | 5/5 | 34,783 → 34,855 |
| remember a preference | gemini-3.1-pro-preview | 5/5 | 5/5 | 29,098 → 29,278 |
| remember a preference | gpt-6-sol | 5/5 | 5/5 | 26,909 → 35,917 |
| full sub-agent context | claude-opus-5-5 | 5/5 | 5/5 | 29,889 → 29,947 |
| full sub-agent context | claude-sonnet-4.6 | 5/5 | 5/5 | 23,121 → 23,169 |
| full sub-agent context | gemini-3.1-pro-preview | 5/5 | 5/5 | 28,898 → 19,274 |
| full sub-agent context | gpt-6-sol | 5/5 | 5/5 | 17,952 → 26,940 |
| plan (write_todos) | claude-opus-5-5 | 0/5 | 0/5 | 45,381 → 45,461 |
| plan (write_todos) | claude-sonnet-4.6 | 5/5 | 5/5 | 72,362 → 72,544 |
| plan (write_todos) | gemini-3.1-pro-preview | 3/5 | 4/5 | 40,041 → 40,426 |
| plan (write_todos) | gpt-6-sol | 2/5 | 0/5 | 36,385 → 36,445 |
| **all** | | **90/100** | **89/100** | |

Reading it:

- **No regression attributable to the prose.** The only drop, gpt-6-sol skipping
  `write_todos` (2/5 → 0/5), is within noise (Fisher exact p ≈ 0.44) and comes from
  langchain's TodoListMiddleware, whose prompt text did not change in this range; Opus 5.5
  skips it on both sides.
- **No model used `read_file` at all**, in either large-result scenario, on either side: all
  four `grep` the offloaded result and answer. So the 100 → 1,000-line default window is not
  exercised by these behaviours and costs nothing here; it only matters when a model chooses
  to page.
- **Input tokens per call are flat** (+~20 tokens per model call from the reworded prose,
  ≈ +0.2%). Input tokens come in ~9–10k steps, one per main-graph model call, so the larger
  median deltas (Gemini −26…−33 %, gpt-6-sol +33…+50 %) are a different number of calls
  (e.g. an optional `get_current_time` or `ls` first), bimodal on both sides, not the prose.
- Recommendation: keep upstream prose as is; no nudge.

The code-mode prose (item 3) is not covered by these scenarios; it needs a PTC-enabled
sub-agent scenario with two or more independent tool calls (pass ratio + number of `eval`
calls).

## Adopt now / later / no

Now (done on the branch): the bump; quickjs 0.4 port; MCP `isError` kept raising;
refusal reply in the orchestrator; summarization fixes; grep clipping; A/B scenario and run.

Later:
- `offload_binary_content` with `blobs/` on the conversation store.
- AgentCore Code Interpreter as a second `SandboxPool` provider (spike), then
  `ExecuteResponse.output_file` in the sandbox wrapper.
- `UrlElicitationRequiredError` → need-credentials parser; verify the MCP gateway relays it.
- Refusal reply for SDK agents (`ringier_a2a_sdk/agent/langgraph.py`).
- quickjs `fs=True` once its interaction with risk scoring is decided.
- langgraph strict resume; checkpoint-postgres `prune`; HITL notification metadata.
- Provider-native tool search for deferred tools.

No: `handle_tool_errors=True`, AutoModeMiddleware, ModelRouterMiddleware, async/forked
subagents, adapter-side OAuth, provider-native web tools, deepagents-code/talon as deps.

## Risks

- PTC/code mode is the most invasive change (new slot model). Unit and e2e PTC suites pass;
  a browser/scheduled-run check with a real model and an approval inside `eval` is still
  worth doing before release.
- Refusals: behaviour changes from "answer with the refusal" to "declined" reply in chat;
  SDK agents fail the task.
- `read_file` reads up to 10× more per call by default: more context per read, fewer calls.
  Watch input tokens on large-result turns (the A/B logs them).
- Lock files now say `revision = 2` (written by the images' uv 0.7.15; main's said 5, from a
  newer uv), which also re-renders some markers, e.g. in console-backend's lock where only the
  SDK's metadata changed. A newer uv rewrites them again on the next lock.
- quickjs 0.4's interpreter pool costs ~104 MB RSS once per process (first interpreter; each
  further warm slot < 0.1 MB, cap 32). orchestrator-agent and agent-runner request 512 Mi with
  a 2 Gi limit, so this fits, but it eats into the request; watch steady-state RSS after rollout.
