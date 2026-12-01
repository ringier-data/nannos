import { Client } from '@modelcontextprotocol/sdk/client/index.js';
import { StreamableHTTPClientTransport } from '@modelcontextprotocol/sdk/client/streamableHttp.js';
import { fileURLToPath } from 'node:url';
import { readConfig } from '../src/config.js';
import { loadFunctionModule } from '../src/loader.js';
import { createRuntimeServer } from '../src/server.js';

export const EXAMPLE_MODULE = fileURLToPath(new URL('../examples/hello', import.meta.url));
export const ERRORS_MODULE = fileURLToPath(new URL('./fixtures/errors', import.meta.url));
export const BROKEN_MODULE = fileURLToPath(new URL('./fixtures/broken', import.meta.url));

// Collects log lines in memory so tests can assert what is (not) logged.
export function memoryLogger() {
  const lines = [];
  const log = (level) => (msg, fields) => lines.push({ level, msg, ...fields });
  return { lines, logger: { debug: log('debug'), info: log('info'), warn: log('warn'), error: log('error') } };
}

// Start a runtime on an ephemeral port for one module.
export async function startRuntime(modulePath, env = {}, logger) {
  const config = readConfig({ FUNCTION_MODULE: modulePath, PORT: '0', HOST: '127.0.0.1', ...env });
  const { tools } = await loadFunctionModule(config.modulePath);
  const server = createRuntimeServer({ tools, config, serverName: 'test', logger });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const { port } = server.address();
  const baseUrl = `http://127.0.0.1:${port}`;
  return {
    baseUrl,
    mcpUrl: new URL(config.mcpPath, baseUrl),
    close: () => new Promise((resolve) => server.close(resolve)),
  };
}

export async function connectClient(mcpUrl, headers = {}) {
  const client = new Client({ name: 'runtime-test', version: '0.0.0' });
  const transport = new StreamableHTTPClientTransport(mcpUrl, { requestInit: { headers } });
  await client.connect(transport);
  return client;
}

export function textOf(result) {
  return result.content.map((c) => c.text).join('');
}
