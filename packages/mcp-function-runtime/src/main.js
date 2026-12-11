#!/usr/bin/env node
// Entry point: load the tool module named by FUNCTION_MODULE and serve it.
import path from 'node:path';
import { readConfig } from './config.js';
import { loadFunctionModule } from './loader.js';
import { createLogger } from './log.js';
import { createRuntimeServer } from './server.js';

const config = readConfig();
const logger = createLogger({ level: config.logLevel });

let loaded;
try {
  loaded = await loadFunctionModule(config.modulePath);
} catch (err) {
  // Start-up errors are about the module's shape or path, never about a call,
  // so the message is safe to log.
  logger.error('tool module failed to load', { errorName: err?.name, error: err?.message });
  process.exit(1);
}

const serverName = config.serverName ?? path.basename(path.dirname(loaded.file));
const server = createRuntimeServer({ tools: loaded.tools, config, serverName, logger });

server.listen(config.port, config.host, () => {
  const address = server.address();
  logger.info('mcp function runtime listening', {
    server: serverName,
    port: typeof address === 'object' && address ? address.port : config.port,
    mcpPath: config.mcpPath,
    credentialsHeader: config.credentialsHeader,
    requireCredentials: config.requireCredentials,
    tools: loaded.tools.map((t) => t.name),
  });
});

for (const signal of ['SIGTERM', 'SIGINT']) {
  process.on(signal, () => {
    logger.info('shutting down', { signal });
    server.close(() => process.exit(0));
    setTimeout(() => process.exit(0), 5000).unref();
  });
}
