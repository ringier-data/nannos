// The oauth-whoami example: every call is checked at an authorization server's userinfo.
import http from 'node:http';
import { fileURLToPath } from 'node:url';
import { afterAll, beforeAll, describe, expect, it } from 'vitest';
import { connectClient, startRuntime } from './helpers.js';

const OAUTH_MODULE = fileURLToPath(new URL('../examples/oauth-whoami', import.meta.url));

const textOf = (result) => result.content.map((c) => c.text).join('');

describe('oauth-whoami example', () => {
  let userinfo;
  let runtime;

  beforeAll(async () => {
    // A userinfo endpoint that knows one token.
    userinfo = http.createServer((req, res) => {
      if (req.headers.authorization === 'Bearer good') {
        res.writeHead(200, { 'content-type': 'application/json' });
        res.end(JSON.stringify({ sub: 'u1', iss: 'http://as.test/nannos' }));
      } else {
        res.writeHead(401).end();
      }
    });
    await new Promise((resolve) => userinfo.listen(0, '127.0.0.1', resolve));
    // Read when the module is first imported, which startRuntime does.
    process.env.OAUTH_USERINFO_URL = `http://127.0.0.1:${userinfo.address().port}/userinfo`;
    runtime = await startRuntime(OAUTH_MODULE);
  });

  afterAll(async () => {
    await runtime?.close();
    await new Promise((resolve) => userinfo.close(resolve));
    delete process.env.OAUTH_USERINFO_URL;
  });

  it('answers with the account the authorization server reports', async () => {
    const client = await connectClient(runtime.mcpUrl, { authorization: 'Bearer good' });
    const result = await client.callTool({ name: 'whoami', arguments: {} });
    expect(result.isError).toBeFalsy();
    expect(JSON.parse(textOf(result))).toEqual({ subject: 'u1', issuer: 'http://as.test/nannos' });
    expect(JSON.parse(textOf(await client.callTool({ name: 'count', arguments: {} })))).toEqual({ label: 'default', value: 1 });
    expect(JSON.parse(textOf(await client.callTool({ name: 'count', arguments: {} })))).toEqual({ label: 'default', value: 2 });
  });

  it('turns a token the authorization server refuses into credentials-rejected', async () => {
    const client = await connectClient(runtime.mcpUrl, { authorization: 'Bearer expired' });
    const result = await client.callTool({ name: 'whoami', arguments: {} });
    expect(result.isError).toBe(true);
    expect(JSON.parse(textOf(result)).errorCode).toBe('credentials-rejected');
  });

  it('refuses a call without a login as an ordinary tool error', async () => {
    const client = await connectClient(runtime.mcpUrl);
    const result = await client.callTool({ name: 'whoami', arguments: {} });
    expect(result.isError).toBe(true);
    expect(textOf(result)).toMatch(/Connect the demo account/);
  });
});
