import { createServer } from 'node:http';
import { readFileSync } from 'node:fs';
import { McpServer } from '@modelcontextprotocol/sdk/server/mcp.js';
import { StreamableHTTPServerTransport } from '@modelcontextprotocol/sdk/server/streamableHttp.js';
import z from 'zod';
import { classifyError, credentialsMissingResult, toToolResult } from './errors.js';
import { silentLogger } from './log.js';

const RUNTIME_VERSION = JSON.parse(readFileSync(new URL('../package.json', import.meta.url), 'utf8')).version;
const EMPTY_INPUT = z.object({});

// The `credentials` argument a tool function receives, in the hosted-function
// shape. Only the caller's upstream token is forwarded, always under
// `headers.authorization` whatever inbound header carried it. `apikeys` is
// always empty: server-wide keys belong in the server's environment.
export function buildCredentials(req, headerName) {
  const raw = req.headers[headerName];
  const value = Array.isArray(raw) ? raw[0] : raw;
  const headers = typeof value === 'string' && value.trim() !== '' ? { authorization: value } : {};
  return { headers, apikeys: [] };
}

function buildMcpServer({ tools, serverName, credentials, config, logger }) {
  const server = new McpServer({ name: serverName, version: RUNTIME_VERSION }, { capabilities: { tools: {} } });
  const hasCredentials = 'authorization' in credentials.headers;

  for (const tool of tools) {
    server.registerTool(
      tool.name,
      {
        title: tool.title,
        description: tool.description,
        inputSchema: tool.input ?? EMPTY_INPUT,
        annotations: tool.annotations,
      },
      async (args) => {
        const started = performance.now();
        const done = (outcome, extra = {}) =>
          logger.info('tool call', {
            tool: tool.name,
            outcome,
            durationMs: Math.round(performance.now() - started),
            hasCredentials,
            ...extra,
          });

        if (config.requireCredentials && !hasCredentials) {
          done('credentials_missing');
          return credentialsMissingResult(config.credentialsHeader);
        }
        try {
          const value = await tool.fn(args ?? {}, credentials);
          const result = toToolResult(value);
          done('ok');
          return result;
        } catch (err) {
          const { result, outcome, errorName } = classifyError(err, tool.annotations);
          done(outcome, { errorName });
          return result;
        }
      }
    );
  }
  return server;
}

function sendJson(res, status, body) {
  res.writeHead(status, { 'Content-Type': 'application/json' });
  res.end(JSON.stringify(body));
}

// An HTTP server that serves the tools at `config.mcpPath` (streamable HTTP,
// stateless: every POST is self-contained, no session) and a health check at
// `/health`. A fresh MCP server per request keeps one caller's credentials out
// of every other request.
export function createRuntimeServer({ tools, config, serverName = 'function', logger = silentLogger }) {
  return createServer(async (req, res) => {
    const pathname = new URL(req.url ?? '/', 'http://localhost').pathname;

    if (pathname === '/health' && req.method === 'GET') {
      sendJson(res, 200, { status: 'ok', tools: tools.length });
      return;
    }
    if (pathname !== config.mcpPath) {
      sendJson(res, 404, { error: 'not found' });
      return;
    }
    if (req.method !== 'POST') {
      // Stateless: no standalone SSE stream (GET) and no session to end (DELETE).
      res.writeHead(405, { Allow: 'POST', 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ jsonrpc: '2.0', error: { code: -32000, message: 'Method not allowed.' }, id: null }));
      return;
    }

    const credentials = buildCredentials(req, config.credentialsHeader);
    const server = buildMcpServer({ tools, serverName, credentials, config, logger });
    const transport = new StreamableHTTPServerTransport({ sessionIdGenerator: undefined, enableJsonResponse: true });
    res.on('close', () => {
      transport.close().catch(() => {});
      server.close().catch(() => {});
    });
    try {
      await server.connect(transport);
      await transport.handleRequest(req, res);
    } catch (err) {
      logger.error('mcp request failed', { errorName: err?.constructor?.name ?? typeof err });
      if (!res.headersSent) {
        sendJson(res, 500, { jsonrpc: '2.0', error: { code: -32603, message: 'Internal server error.' }, id: null });
      }
    }
  });
}
