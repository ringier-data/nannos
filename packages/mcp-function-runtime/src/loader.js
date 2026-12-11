import { statSync } from 'node:fs';
import { registerHooks } from 'node:module';
import path from 'node:path';
import { pathToFileURL } from 'node:url';

// Packages a tool module may import without shipping them itself, because the
// runtime provides them (hosted functions provide zod the same way). Resolution
// first tries the module's own node_modules; only a package it cannot find
// there falls back to the runtime's copy.
export const RUNTIME_PROVIDED_PACKAGES = ['zod'];

// MCP tool names: no `/` (a tool's stored identity is "<server>/<tool>").
const TOOL_NAME_RE = /^[A-Za-z0-9_.-]{1,128}$/;

export class FunctionModuleError extends Error {
  constructor(message) {
    super(message);
    this.name = 'FunctionModuleError';
  }
}

function packageNameOf(specifier) {
  if (specifier.startsWith('.') || specifier.startsWith('/') || specifier.includes(':')) return undefined;
  const parts = specifier.split('/');
  return specifier.startsWith('@') ? parts.slice(0, 2).join('/') : parts[0];
}

let hooksInstalled = false;

export function installRuntimePackageFallback() {
  if (hooksInstalled) return;
  hooksInstalled = true;
  const runtimeParent = import.meta.url;
  registerHooks({
    resolve(specifier, context, nextResolve) {
      try {
        return nextResolve(specifier, context);
      } catch (err) {
        const pkg = packageNameOf(specifier);
        if (err?.code !== 'ERR_MODULE_NOT_FOUND' || !pkg || !RUNTIME_PROVIDED_PACKAGES.includes(pkg)) throw err;
        return nextResolve(specifier, { ...context, parentURL: runtimeParent });
      }
    },
  });
}

// A directory means its index.js, the entry file of a hosted function package.
export function resolveModulePath(modulePath) {
  if (!modulePath) throw new FunctionModuleError('FUNCTION_MODULE is not set: point it at the tool module (a file or a directory with index.js).');
  const absolute = path.resolve(modulePath);
  let stats;
  try {
    stats = statSync(absolute);
  } catch {
    throw new FunctionModuleError(`Tool module not found: ${absolute}`);
  }
  return stats.isDirectory() ? path.join(absolute, 'index.js') : absolute;
}

// Read the tools out of a loaded module. Each key of the exported `schema`
// names a tool, and the module must export an (async) function of that name.
// Exported functions without a schema entry are helpers, not tools.
export function collectTools(mod) {
  const schema = mod?.schema;
  if (!schema || typeof schema !== 'object') {
    throw new FunctionModuleError('The tool module exports no `schema` object: each key of `schema` names a tool.');
  }
  const tools = [];
  for (const [name, def] of Object.entries(schema)) {
    if (!TOOL_NAME_RE.test(name)) {
      throw new FunctionModuleError(`Tool name "${name}" is not a valid MCP tool name (letters, digits, "_", "-", "."; at most 128).`);
    }
    if (typeof mod[name] !== 'function') {
      throw new FunctionModuleError(`schema.${name} has no matching exported function \`${name}(args, credentials)\`.`);
    }
    if (!def || typeof def !== 'object') {
      throw new FunctionModuleError(`schema.${name} must be an object ({ description, input, annotations }).`);
    }
    if (def.input !== undefined && (def.input === null || typeof def.input !== 'object')) {
      throw new FunctionModuleError(`schema.${name}.input must be a zod schema.`);
    }
    tools.push({
      name,
      fn: mod[name],
      description: typeof def.description === 'string' ? def.description : undefined,
      input: def.input,
      annotations: def.annotations && typeof def.annotations === 'object' ? { ...def.annotations } : undefined,
      title: typeof def.title === 'string' ? def.title : def.annotations?.title,
    });
  }
  if (tools.length === 0) throw new FunctionModuleError('The tool module declares no tools in `schema`.');
  return tools;
}

export async function loadFunctionModule(modulePath) {
  const file = resolveModulePath(modulePath);
  installRuntimePackageFallback();
  const mod = await import(pathToFileURL(file).href);
  return { file, tools: collectTools(mod) };
}
