import { createHash } from 'node:crypto';
import { afterAll, afterEach, beforeAll, describe, expect, it } from 'vitest';
import { CREDENTIALS_MISSING, CREDENTIALS_REJECTED } from '../src/errors.js';
import { calls } from './fixtures/errors/index.js';
import { ERRORS_MODULE, EXAMPLE_MODULE, connectClient, memoryLogger, startRuntime, textOf } from './helpers.js';

const fingerprint = (token) => createHash('sha256').update(token).digest('hex').slice(0, 12);

describe('tool listing', () => {
  let runtime;
  beforeAll(async () => {
    runtime = await startRuntime(EXAMPLE_MODULE);
  });
  afterAll(() => runtime.close());

  it('lists every schema entry with its JSON schema, description and annotations', async () => {
    const client = await connectClient(runtime.mcpUrl);
    const { tools } = await client.listTools();
    expect(tools.map((t) => t.name)).toEqual(['greet', 'whoami', 'add_note', 'list_notes']);

    const greet = tools.find((t) => t.name === 'greet');
    expect(greet.title).toBe('Greet');
    expect(greet.description).toBe('Say hello. Needs no upstream login.');
    expect(greet.inputSchema).toMatchObject({
      type: 'object',
      properties: { name: { type: 'string', minLength: 1, maxLength: 100, description: 'Who to greet.' } },
      required: ['name'],
    });
    expect(greet.annotations).toEqual({
      title: 'Greet',
      readOnlyHint: true,
      destructiveHint: false,
      idempotentHint: true,
      openWorldHint: false,
    });

    const addNote = tools.find((t) => t.name === 'add_note');
    expect(addNote.annotations).toMatchObject({ readOnlyHint: false, idempotentHint: false });
    expect(addNote.inputSchema.required).toEqual(['text']);
    expect(addNote.inputSchema.properties.tags).toMatchObject({ type: 'array', maxItems: 10 });
    await client.close();
  });

  it('lists tools without any credentials header', async () => {
    const client = await connectClient(runtime.mcpUrl);
    const { tools } = await client.listTools();
    expect(tools).toHaveLength(4);
    await client.close();
  });

  it('does not list helper exports that have no schema entry', async () => {
    const errors = await startRuntime(ERRORS_MODULE);
    const client = await connectClient(errors.mcpUrl);
    const { tools } = await client.listTools();
    expect(tools.map((t) => t.name)).not.toContain('helperNotATool');
    await client.close();
    await errors.close();
  });

  it('serves a health check and refuses GET on the MCP path', async () => {
    const health = await fetch(new URL('/health', runtime.baseUrl));
    expect(health.status).toBe(200);
    expect(await health.json()).toEqual({ status: 'ok', tools: 4 });

    const get = await fetch(runtime.mcpUrl, { headers: { accept: 'text/event-stream' } });
    expect(get.status).toBe(405);
  });
});

describe('credential plumbing', () => {
  let runtime;
  afterEach(() => runtime?.close());

  it('hands the default authorization header to the tool as credentials.headers.authorization', async () => {
    runtime = await startRuntime(EXAMPLE_MODULE);
    const client = await connectClient(runtime.mcpUrl, { Authorization: 'Bearer token-a' });
    const result = await client.callTool({ name: 'whoami', arguments: {} });
    expect(result.isError).toBeFalsy();
    expect(JSON.parse(textOf(result))).toEqual({ account: fingerprint('token-a') });
    await client.close();
  });

  it('keeps callers apart: each request carries its own token', async () => {
    runtime = await startRuntime(EXAMPLE_MODULE);
    const alice = await connectClient(runtime.mcpUrl, { Authorization: 'Bearer alice' });
    const bob = await connectClient(runtime.mcpUrl, { Authorization: 'Bearer bob' });
    await alice.callTool({ name: 'add_note', arguments: { text: 'alice note' } });
    const bobs = JSON.parse(textOf(await bob.callTool({ name: 'list_notes', arguments: {} })));
    expect(bobs.notes).toEqual([]);
    const alices = JSON.parse(textOf(await alice.callTool({ name: 'list_notes', arguments: {} })));
    expect(alices.notes.map((n) => n.text)).toEqual(['alice note']);
    await alice.close();
    await bob.close();
  });

  it('reads the token from a configured header and still exposes it as authorization', async () => {
    runtime = await startRuntime(EXAMPLE_MODULE, { FUNCTION_CREDENTIALS_HEADER: 'X-Upstream-Authorization' });
    const client = await connectClient(runtime.mcpUrl, {
      Authorization: 'Bearer gateway-key-not-for-the-tool',
      'X-Upstream-Authorization': 'Bearer upstream-token',
    });
    const result = await client.callTool({ name: 'whoami', arguments: {} });
    expect(JSON.parse(textOf(result))).toEqual({ account: fingerprint('upstream-token') });
    await client.close();
  });

  it('passes the hosted-function credentials shape: headers + empty apikeys', async () => {
    runtime = await startRuntime(ERRORS_MODULE);
    const client = await connectClient(runtime.mcpUrl, { Authorization: 'Bearer x' });
    const result = await client.callTool({ name: 'echo_credentials_shape', arguments: {} });
    expect(JSON.parse(textOf(result))).toEqual({
      keys: ['apikeys', 'headers'],
      headerKeys: ['authorization'],
      apikeys: [],
      bearer: true,
    });
    await client.close();
  });

  it('without the header the tool runs with no authorization and decides itself (default)', async () => {
    runtime = await startRuntime(EXAMPLE_MODULE);
    const client = await connectClient(runtime.mcpUrl);
    const greet = await client.callTool({ name: 'greet', arguments: { name: 'Ada' } });
    expect(textOf(greet)).toBe('Hello, Ada!');
    const whoami = await client.callTool({ name: 'whoami', arguments: {} });
    expect(whoami.isError).toBe(true);
    expect(textOf(whoami)).toBe('No notes login on this call. Connect your notes account and retry.');
    await client.close();
  });

  it('with FUNCTION_REQUIRE_CREDENTIALS a call without the header is refused before the tool runs', async () => {
    runtime = await startRuntime(ERRORS_MODULE, { FUNCTION_REQUIRE_CREDENTIALS: 'true' });
    const before = calls.guarded;
    const client = await connectClient(runtime.mcpUrl);
    const result = await client.callTool({ name: 'guarded', arguments: {} });
    expect(result.isError).toBe(true);
    expect(JSON.parse(textOf(result))).toMatchObject({ errorCode: CREDENTIALS_MISSING });
    expect(calls.guarded).toBe(before);

    const withToken = await connectClient(runtime.mcpUrl, { Authorization: 'Bearer t' });
    expect(textOf(await withToken.callTool({ name: 'guarded', arguments: {} }))).toBe('ran');
    expect(calls.guarded).toBe(before + 1);
    await client.close();
    await withToken.close();
  });
});

describe('error mapping', () => {
  let runtime;
  let client;
  let logs;
  beforeAll(async () => {
    logs = memoryLogger();
    runtime = await startRuntime(ERRORS_MODULE, {}, logs.logger);
    client = await connectClient(runtime.mcpUrl, { Authorization: 'Bearer very-secret-token' });
  });
  afterAll(async () => {
    await client.close();
    await runtime.close();
  });

  const call = (name, args = {}) => client.callTool({ name, arguments: args });

  it('maps a CredentialsRejectedError (matched by class name) to credentials-rejected', async () => {
    const result = await call('rejected_plain_class');
    expect(result.isError).toBe(true);
    expect(JSON.parse(textOf(result))).toEqual({
      errorCode: CREDENTIALS_REJECTED,
      message: 'The service rejected the token',
    });
  });

  it('maps the example module\'s named CredentialsRejectedError too', async () => {
    const example = await startRuntime(EXAMPLE_MODULE);
    const revoked = await connectClient(example.mcpUrl, { Authorization: 'Bearer revoked' });
    const result = await revoked.callTool({ name: 'whoami', arguments: {} });
    expect(JSON.parse(textOf(result))).toEqual({
      errorCode: CREDENTIALS_REJECTED,
      message: 'Your notes login has expired or was revoked.',
    });
    await revoked.close();
    await example.close();
  });

  it('treats an HTTP library 401 as rejected only in a read-only or idempotent tool', async () => {
    const read = await call('http_401_read');
    expect(JSON.parse(textOf(read)).errorCode).toBe(CREDENTIALS_REJECTED);

    const write = await call('http_401_write');
    expect(write.isError).toBe(true);
    expect(textOf(write)).toBe('Request failed with status code 401');
  });

  it('returns an ordinary error as its message, without a stack trace', async () => {
    const result = await call('boom', { secret: 'hunter2' });
    expect(result.isError).toBe(true);
    expect(textOf(result)).toBe('Upstream said no to 7 characters');
    expect(textOf(result)).not.toMatch(/\n\s+at /);
  });

  it('turns thrown non-errors into a safe message', async () => {
    expect(textOf(await call('throws_string'))).toBe('plain string failure');
    const opaque = await call('throws_nothing_useful');
    expect(opaque.isError).toBe(true);
    expect(textOf(opaque)).toBe('The tool failed.');
  });

  it('rejects arguments that fail the zod schema without running the tool', async () => {
    const result = await call('boom', { secret: 123 });
    expect(result.isError).toBe(true);
    expect(textOf(result)).toMatch(/Input validation error/);
  });

  it('serializes non-string return values to JSON', async () => {
    expect(JSON.parse(textOf(await call('returns_object')))).toEqual({ ok: true, items: [1, 2] });
    expect(textOf(await call('returns_undefined'))).toBe('null');
  });

  it('logs tool, outcome and error class, never the token, arguments or messages', async () => {
    const serialized = JSON.stringify(logs.lines);
    expect(serialized).not.toContain('very-secret-token');
    expect(serialized).not.toContain('hunter2');
    expect(serialized).not.toContain('Upstream said no');
    expect(logs.lines).toContainEqual(
      expect.objectContaining({ msg: 'tool call', tool: 'rejected_plain_class', outcome: 'credentials_rejected', errorName: 'CredentialsRejectedError', hasCredentials: true })
    );
    expect(logs.lines).toContainEqual(expect.objectContaining({ tool: 'boom', outcome: 'error', errorName: 'Error' }));
  });
});
