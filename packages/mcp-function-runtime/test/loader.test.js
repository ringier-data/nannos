import { spawn } from 'node:child_process';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { afterAll, describe, expect, it } from 'vitest';
import { FunctionModuleError, collectTools, loadFunctionModule, resolveModulePath } from '../src/loader.js';
import { BROKEN_MODULE, EXAMPLE_MODULE, connectClient } from './helpers.js';

const MAIN = fileURLToPath(new URL('../src/main.js', import.meta.url));

describe('module loading', () => {
  it('resolves a directory to its index.js', () => {
    expect(resolveModulePath(EXAMPLE_MODULE)).toBe(path.join(EXAMPLE_MODULE, 'index.js'));
  });

  it('refuses a missing path or an unset FUNCTION_MODULE', () => {
    expect(() => resolveModulePath(undefined)).toThrow(FunctionModuleError);
    expect(() => resolveModulePath('/does/not/exist')).toThrow(/not found/);
  });

  it('refuses a schema entry without its function', async () => {
    await expect(loadFunctionModule(BROKEN_MODULE)).rejects.toThrow(/schema\.missing has no matching exported function/);
  });

  it('refuses a module without a schema export or with invalid tool names', () => {
    expect(() => collectTools({ hello: async () => 'x' })).toThrow(/no `schema`/);
    expect(() => collectTools({ schema: { 'a/b': {} }, 'a/b': async () => 'x' })).toThrow(/not a valid MCP tool name/);
    expect(() => collectTools({ schema: {} })).toThrow(/declares no tools/);
  });
});

// The real process, with a tool module outside the package that ships no
// node_modules: `import z from 'zod'` must resolve to the runtime's copy, as on
// hosted functions.
describe('runtime process', () => {
  const dir = mkdtempSync(path.join(tmpdir(), 'fn-runtime-'));
  let child;
  afterAll(() => {
    child?.kill('SIGTERM');
    rmSync(dir, { recursive: true, force: true });
  });

  it('serves a module that imports zod without shipping it, and logs no token', async () => {
    writeFileSync(
      path.join(dir, 'index.js'),
      [
        "import z from 'zod';",
        'export const schema = {',
        "  shout: { description: 'Upper-case a word.', input: z.object({ word: z.string() }), annotations: { readOnlyHint: true } },",
        '};',
        'export async function shout(args, credentials) {',
        "  return { word: args.word.toUpperCase(), authorized: Boolean(credentials.headers.authorization) };",
        '}',
      ].join('\n')
    );
    // No package.json near the module: Node detects ESM from the syntax.
    child = spawn(process.execPath, [MAIN], {
      env: { ...process.env, FUNCTION_MODULE: dir, PORT: '0', HOST: '127.0.0.1', FUNCTION_SERVER_NAME: 'shouter' },
      stdio: ['ignore', 'pipe', 'pipe'],
    });
    let output = '';
    child.stderr.on('data', (d) => (output += d));
    const port = await new Promise((resolve, reject) => {
      child.stdout.on('data', (d) => {
        output += d;
        const match = output.match(/"msg":"mcp function runtime listening".*?"port":(\d+)/);
        if (match) resolve(Number(match[1]));
      });
      child.on('exit', (code) => reject(new Error(`runtime exited ${code}: ${output}`)));
    });

    const client = await connectClient(new URL(`http://127.0.0.1:${port}/mcp`), { Authorization: 'Bearer process-secret' });
    expect(client.getServerVersion()?.name).toBe('shouter');
    const { tools } = await client.listTools();
    expect(tools.map((t) => t.name)).toEqual(['shout']);
    const result = await client.callTool({ name: 'shout', arguments: { word: 'hey' } });
    expect(JSON.parse(result.content[0].text)).toEqual({ word: 'HEY', authorized: true });
    await client.close();

    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(output).toContain('"tool":"shout"');
    expect(output).not.toContain('process-secret');
  });
});
