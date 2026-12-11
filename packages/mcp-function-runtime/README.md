# mcp-function-runtime

A small Node service that serves a **tool module** as a standard MCP server
(streamable HTTP, stateless). A tool module is the same source a hosted-function
gateway (for example Gatana's hosted functions) runs: an exported `schema` plus
one `async function tool(args, credentials)` per tool. The runtime lets such a
server run unchanged as our own container (ADR-0018, point 6).

Each tool server ships as an image: this runtime plus the server's source.
Engineers deploy it with the platform's usual manifests. There is no
self-service upload.

## The tool module contract

```js
import z from 'zod';

// Throw an error with exactly this class name when the upstream refuses the
// caller's token, before the tool has changed anything.
class CredentialsRejectedError extends Error {
  constructor(message) {
    super(message);
    this.name = 'CredentialsRejectedError';
  }
}

export const schema = {
  list_items: {
    description: 'List the caller\'s items.',
    input: z.object({ limit: z.number().int().max(100).optional() }),
    annotations: { readOnlyHint: true, destructiveHint: false, idempotentHint: true },
  },
};

export async function list_items(args, credentials) {
  const token = String(credentials.headers.authorization || '').replace(/^Bearer\s+/i, '');
  if (!token) throw new Error('Connect your account and retry.');
  const res = await fetch(`${process.env.API_URL}/items?limit=${args.limit ?? 20}`, {
    headers: { Authorization: `Bearer ${token}` },
  });
  if (res.status === 401) throw new CredentialsRejectedError('Your login has expired.');
  return res.json(); // a non-string result is serialized to JSON
}
```

- **Entry file.** `FUNCTION_MODULE` names a file, or a directory whose
  `index.js` is loaded. The module is ESM.
- **`schema`.** Each key names a tool, and the module must export a function
  of the same name; a missing function stops the runtime at start-up. An
  exported function without a `schema` entry is a helper, not a tool. Each
  entry takes `description`, `input` (a zod object; omitted means no
  arguments) and `annotations` (`title`, `readOnlyHint`, `destructiveHint`,
  `idempotentHint`, `openWorldHint`). Tool names use letters, digits, `_`,
  `-` and `.` only.
- **Arguments.** `args` is validated against `input` before the tool runs.
  Invalid arguments are a tool error, and the tool is not called.
- **`credentials`.** `{ headers: { authorization }, apikeys: [] }`.
  `headers.authorization` is the caller's upstream token exactly as the
  gateway forwarded it (usually `Bearer <token>`). It is absent when the call
  carried none. `apikeys` is always empty: a server-wide key belongs in the
  server's environment. There is no user email; the token is the identity.
- **Return value.** A string is returned as text. Anything else is
  serialized to JSON.
- **`zod`.** The runtime provides `zod` (v4). A module that ships no
  `node_modules` imports the runtime's copy. A module that ships its own copy
  uses its own.
- **Environment.** Server settings come from `process.env`, set on the
  container.

`examples/hello/index.js` is a complete module that runs without network
access.

## Error contract

The Python side detects credential failures from the tool result alone. A
credential failure is a tool error (`isError: true`) whose only content is
one text item holding a JSON object:

```json
{"errorCode": "credentials-rejected", "message": "Your login has expired."}
{"errorCode": "credentials-missing", "message": "This tool needs the caller's upstream credentials ..."}
```

| `errorCode` | When | Suggested caller handling |
|---|---|---|
| `credentials-rejected` | The tool threw an error whose class name is `CredentialsRejectedError` (matched by `name` or by constructor name, never `instanceof`). It also covers an HTTP-library error with status 401 (`status`, `statusCode` or `response.status`) from a tool annotated `readOnlyHint: true` or `idempotentHint: true`. | Refresh the token and re-run the call once, then raise `NeedCredentials(reason=REJECTED)`. |
| `credentials-missing` | Only with `FUNCTION_REQUIRE_CREDENTIALS=true`: the call carried no credentials header, so the tool was not run. | `NeedCredentials(reason=NOT_CONNECTED)`. |

`message` is the tool's own message, at most 1000 characters, and may be
absent. Every other failure is an ordinary tool error, and its text is the
error's message, or `The tool failed.` when the error has none. Stack traces
never reach the caller.

The shape follows the `{"errorCode": "need-credentials", ...}` payload that
hosted-function gateways return, so one parser reads both. The codes differ on
purpose: this runtime holds no connections and has no authorize URL.

A Python adapter can detect these errors like this:

```python
if result.isError and len(result.content) == 1 and result.content[0].type == "text":
    try:
        payload = json.loads(result.content[0].text)
    except ValueError:
        payload = None
    if isinstance(payload, dict) and payload.get("errorCode") in ("credentials-rejected", "credentials-missing"):
        ...
```

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `FUNCTION_MODULE` | `/app/function` in the image, unset otherwise | Tool module file, or a directory holding `index.js`. Required. |
| `FUNCTION_SERVER_NAME` | the module directory's name | The `serverInfo.name` the server reports at MCP initialize. |
| `FUNCTION_CREDENTIALS_HEADER` | `authorization` | Inbound header that carries the caller's upstream token. Whatever its name, the tool sees the value as `credentials.headers.authorization`. |
| `FUNCTION_REQUIRE_CREDENTIALS` | `false` | `true` refuses every tool call that has no credentials header with `credentials-missing`. Listing tools never needs it. |
| `FUNCTION_MCP_PATH` | `/mcp` | Path of the MCP endpoint. |
| `PORT` / `HOST` | `8080` / `0.0.0.0` | Listen address. |
| `LOG_LEVEL` | `info` | `debug`, `info`, `warn` or `error`. |

Endpoints:

- `POST /mcp`: MCP over streamable HTTP. It is stateless: there is no session
  id and responses are JSON. `GET` and `DELETE` answer 405.
- `GET /health`: `{"status": "ok", "tools": <count>}`, for liveness and
  readiness probes.

Each request gets its own MCP server instance, so one caller's credentials
never reach another caller's request.

Logs are one JSON object per line. A tool call logs the tool name, outcome
(`ok`, `error`, `credentials_rejected`, `credentials_missing`), duration,
whether credentials were present, and the error's class name. Tokens,
header values, argument values and error messages are never logged.

## Running a server locally

```sh
cd packages/mcp-function-runtime
npm ci
FUNCTION_MODULE=examples/hello PORT=8080 npm start

curl -s localhost:8080/mcp \
  -H 'content-type: application/json' -H 'accept: application/json, text/event-stream' \
  -H 'authorization: Bearer any-token' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"whoami","arguments":{}}}'
```

`FUNCTION_MODULE` can point at a tool server checked out anywhere. The
module imports this runtime's `zod`, so the checkout needs no
`node_modules`. Set the server's own environment variables as usual.

Tests: `npm test` (vitest).

## Building images

Images are `linux/arm64`.

**The runtime image** (`ghcr.io/ringier-data/nannos-mcp-function-runtime`) is
the Dockerfile's default target:

```sh
just build-pkg mcp-function-runtime
```

**A tool server image** is the runtime plus the server's source at
`/app/function`. There are two ways to build it:

1. From the tool server's own repository, with a two-line Dockerfile:

   ```dockerfile
   FROM ghcr.io/ringier-data/nannos-mcp-function-runtime:v0.1.0
   COPY . /app/function/
   ```

2. From this package, with the `server` target and a named build context:

   ```sh
   docker buildx build --platform linux/arm64 --target server \
     --build-context function=path/to/tool-server \
     -t <registry>/<tool-server>:<version> packages/mcp-function-runtime
   ```

   The `server` stage also runs `npm ci --omit=dev` when the source ships a
   `package.json` with a `package-lock.json`.

Keep the source root-owned. The container runs as the unprivileged `node`
user.

## How a gateway reaches it

Deploy the image as a cluster-internal service, for example
`http://<tool-server>.<namespace>.svc:8080/mcp`. The runtime does not
authenticate its caller. A call works only with the user's own upstream
token, but keep the service unreachable from outside the cluster anyway, and
let only the gateway reach it.

- **LiteLLM.** Register the service as an MCP server (`transport: http`,
  `url: .../mcp`). Nannos sends the user's upstream token per server
  (`x-mcp-<server>-authorization: Bearer <token>`), and LiteLLM forwards it
  upstream as the `Authorization` header, which the default
  `FUNCTION_CREDENTIALS_HEADER` reads. If a deployment forwards the token
  under another header name, set `FUNCTION_CREDENTIALS_HEADER` to that name.
  The ADR-0018 phase 0 spike confirms the forwarding against the deployed
  LiteLLM version.
- **A Gatana-compatible gateway.** Either upload the same source as a hosted
  function, which is the unchanged path, or register this container as a
  remote MCP server with user-scoped OAuth. A remote server's
  `credentials-rejected` reaches the gateway as an ordinary tool error, so the
  gateway's own refresh-and-retry, which keys on the hosted-function
  exception, does not run for it.
- Nannos reaches it only through a gateway (LiteLLM, or Gatana): there is
  no direct route from the agents to a server.
