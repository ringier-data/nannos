// Runtime configuration, read from the environment once at start-up.

function parseBool(value, fallback) {
  if (value === undefined || value === '') return fallback;
  return ['1', 'true', 'yes', 'on'].includes(String(value).toLowerCase());
}

function parsePort(value, fallback) {
  if (value === undefined || value === '') return fallback;
  const port = Number(value);
  if (!Number.isInteger(port) || port < 0 || port > 65535) throw new Error(`PORT must be an integer 0-65535, got "${value}".`);
  return port;
}

export function readConfig(env = process.env) {
  return {
    modulePath: env.FUNCTION_MODULE,
    serverName: env.FUNCTION_SERVER_NAME || undefined,
    host: env.HOST || '0.0.0.0',
    port: parsePort(env.PORT, 8080),
    mcpPath: env.FUNCTION_MCP_PATH || '/mcp',
    // The inbound header that carries the caller's upstream token. A gateway
    // that forwards a per-server credential (for example LiteLLM's
    // `x-mcp-<server>-authorization`, sent upstream as `Authorization`) or a
    // custom header can be matched here. Node lower-cases header names.
    credentialsHeader: (env.FUNCTION_CREDENTIALS_HEADER || 'authorization').toLowerCase(),
    // When true, a call without that header is refused with
    // `credentials-missing` before the tool runs. Off by default: on hosted
    // functions the tool decides, and some tools need no upstream token.
    requireCredentials: parseBool(env.FUNCTION_REQUIRE_CREDENTIALS, false),
    logLevel: env.LOG_LEVEL || 'info',
  };
}
