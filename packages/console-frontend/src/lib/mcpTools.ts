/**
 * Helpers for presenting MCP tools and their argument schemas.
 *
 * Kept out of the components that use them so both can be imported without
 * breaking fast refresh (a module exporting components must export nothing else).
 */
import type { McpTool } from '@/api/generated/types.gen';

/**
 * Server a tool belongs to. Every gateway tool is listed under its key
 * `<server>/<tool>` with `server` set (ADR-0018); a console tool's server is `console`.
 */
export function toolServer(tool: McpTool): string {
  if (tool.server) return tool.server;
  return splitToolKey(tool.name)?.server ?? 'other';
}

/**
 * Tool name without its server, for display only.
 *
 * In a list of several hundred tools the repeated server is a large share of the
 * horizontal space and carries no distinguishing signal — the server is shown once,
 * as a badge.
 */
export function toolShortName(tool: McpTool): string {
  if (tool.tool) return tool.tool;
  return splitToolKey(tool.name)?.tool ?? tool.name;
}

/**
 * A stored tool key `<server>/<tool>` split on its FIRST `/` (MCP tool names cannot
 * contain one), or null for a console tool name or a legacy name.
 */
export function splitToolKey(entry: string): { server: string; tool: string } | null {
  const slash = entry.indexOf('/');
  if (slash <= 0 || slash === entry.length - 1) return null;
  return { server: entry.slice(0, slash), tool: entry.slice(slash + 1) };
}

/** A stored tool entry as a person reads it: `tool (server)` for a key, else as stored. */
export function formatToolEntry(entry: string): string {
  const parts = splitToolKey(entry);
  return parts ? `${parts.tool} (${parts.server})` : entry;
}

/** The server every console tool is listed under. */
export const CONSOLE_SERVER = 'console';

/**
 * A tool set's "whole server" entry, `<server>/*`: every tool the server has, including
 * tools it adds later. `*` is no tool name, so the entry can only mean the whole server.
 */
export function isWholeServer(entry: string): boolean {
  return splitToolKey(entry)?.tool === '*';
}

/** The whole-server entry of `server`. */
export function wholeServerEntry(server: string): string {
  return `${server}/*`;
}

/** One server's share of a list of stored entries. */
export interface ServerEntries {
  server: string;
  /** The list holds the server's whole-server entry. */
  whole: boolean;
  /** The server's individually named tools, as stored (`<server>/<tool>`, or a console name). */
  tools: string[];
}

/** The server a stored entry belongs to: its key's server, or `console` for a console tool's name. */
export function serverOfEntry(entry: string): string {
  return splitToolKey(entry)?.server ?? CONSOLE_SERVER;
}

/**
 * Stored entries by server, in the order each server first appears. A key belongs to its
 * server; anything else (a console tool's name) to `console`.
 */
export function groupEntriesByServer(entries: readonly string[]): ServerEntries[] {
  const byServer = new Map<string, ServerEntries>();
  for (const entry of entries) {
    const server = serverOfEntry(entry);
    let group = byServer.get(server);
    if (!group) {
      group = { server, whole: false, tools: [] };
      byServer.set(server, group);
    }
    if (isWholeServer(entry)) group.whole = true;
    else if (!group.tools.includes(entry)) group.tools.push(entry);
  }
  return [...byServer.values()];
}

/** The PTC-safe folding the backend applies to every exposed tool name. */
export function sanitizeToolName(name: string): string {
  let safe = name.replace(/[^A-Za-z0-9_-]/g, '_');
  if (/^[0-9]/.test(safe)) safe = `_${safe}`;
  else if (safe.startsWith('-')) safe = `_${safe.slice(1)}`;
  return safe;
}

/**
 * Rewrite stored entries the backend migration could not split (the gateway-prefixed
 * name the model used to see, `<server>_<tool>`) to the key of the catalogue tool they
 * name. Keys, console names and names no catalogue tool answers to are left unchanged;
 * the backend keeps accepting an unchanged entry that was already stored.
 */
export function normalizeToolEntries(entries: string[], catalogue: McpTool[]): string[] {
  const byLegacyName = new Map<string, string>();
  for (const tool of catalogue) {
    if (tool.server && tool.tool && tool.server !== 'console') {
      byLegacyName.set(sanitizeToolName(`${tool.server}_${tool.tool}`), tool.name);
    }
  }
  const seen = new Set<string>();
  const out: string[] = [];
  for (const entry of entries) {
    const mapped = splitToolKey(entry) ? entry : (byLegacyName.get(entry) ?? entry);
    if (!seen.has(mapped)) {
      seen.add(mapped);
      out.push(mapped);
    }
  }
  return out;
}

/** A parameter that can be rendered as a single form control. */
export interface FlatParam {
  key: string;
  /** JSON Schema `type`, narrowed to what we render. `multi` is an array of enum values. */
  type: 'string' | 'number' | 'integer' | 'boolean' | 'multi';
  required: boolean;
  description?: string;
  enumValues?: string[];
  /** Set when the schema declares a default; shown as the placeholder. */
  placeholder?: string;
}

export interface ParsedToolSchema {
  params: FlatParam[];
  /** Parameter names the flat form cannot represent (objects, arrays, unions). */
  complex: string[];
}

const RENDERABLE = new Set(['string', 'number', 'integer', 'boolean']);

/**
 * A property spelled as Pydantic's `Optional[X]` — `anyOf: [X, {type: 'null'}]` — read
 * as `X`, with the outer description, title and default kept (they describe the
 * argument, not the branch). Anything else is returned as it is.
 *
 * Read here rather than relied on from the backend, which unwraps it for its own reasons
 * (model providers that reject the spelling), so the form does not depend on that
 * cleaning. Only an inline branch is read: a `$ref` to `$defs` (raw Pydantic output for
 * an enum) is left as it is, and the argument goes to the JSON editor — resolving refs
 * stays the backend's job.
 */
function unwrapOptional(prop: Record<string, unknown>): Record<string, unknown> {
  const variants = prop.anyOf ?? prop.oneOf;
  if (!Array.isArray(variants)) return prop;
  const nonNull = variants.filter(
    (v): v is Record<string, unknown> =>
      typeof v === 'object' && v !== null && (v as Record<string, unknown>).type !== 'null',
  );
  if (nonNull.length !== 1 || nonNull.length === variants.length) return prop;
  const unwrapped: Record<string, unknown> = { ...nonNull[0] };
  for (const key of ['description', 'title', 'default'] as const) {
    if (prop[key] !== undefined && prop[key] !== null) unwrapped[key] = prop[key];
  }
  return unwrapped;
}

/**
 * Whether the tool's schema says, explicitly, that it takes no arguments: an empty
 * `properties` object, with nothing else let in. A missing schema, a free-form one
 * (`additionalProperties: true`) or one whose properties could not be read is no such
 * statement, and leaves the raw JSON editor as the way in.
 */
export function declaresNoArguments(tool: McpTool | undefined): boolean {
  const schema = tool?.input_schema as
    | { properties?: unknown; additionalProperties?: unknown; required?: unknown }
    | undefined
    | null;
  if (!schema || typeof schema !== 'object') return false;
  const { properties, additionalProperties, required } = schema;
  // A required name that `properties` does not list is still an argument (supplied by
  // `allOf`, `patternProperties`, …, or dropped by a schema cleaner older than nannos#328).
  if (Array.isArray(required) && required.length > 0) return false;
  return (
    typeof properties === 'object' &&
    properties !== null &&
    Object.keys(properties).length === 0 &&
    additionalProperties !== true &&
    (typeof additionalProperties !== 'object' || additionalProperties === null)
  );
}

/**
 * Flatten a tool's input schema into renderable scalar fields.
 *
 * Anything nested is reported in `complex` rather than dropped silently, so the
 * caller can offer the raw JSON editor and no argument becomes unreachable.
 */
export function parseToolSchema(tool: McpTool | undefined): ParsedToolSchema {
  const schema = tool?.input_schema as
    | { properties?: Record<string, unknown>; required?: unknown }
    | undefined;
  const properties = schema?.properties;
  if (!properties || typeof properties !== 'object') return { params: [], complex: [] };

  const required = new Set(
    Array.isArray(schema?.required)
      ? schema.required.filter((r): r is string => typeof r === 'string')
      : [],
  );

  const params: FlatParam[] = [];
  const complex: string[] = [];

  for (const [key, rawProp] of Object.entries(properties)) {
    const prop = unwrapOptional((rawProp ?? {}) as Record<string, unknown>);

    // A union type (`["string", "null"]`) is renderable as long as exactly one
    // non-null member is; optional parameters are commonly spelled that way.
    const declared = Array.isArray(prop.type)
      ? prop.type.filter((t): t is string => typeof t === 'string' && t !== 'null')
      : typeof prop.type === 'string'
        ? [prop.type]
        : [];

    const enumValues = Array.isArray(prop.enum)
      ? prop.enum
          .filter((v): v is string | number => typeof v === 'string' || typeof v === 'number')
          .map(String)
      : undefined;

    if (enumValues?.length) {
      params.push({
        key,
        type: 'string',
        required: required.has(key),
        description: typeof prop.description === 'string' ? prop.description : undefined,
        enumValues,
      });
      continue;
    }

    // An array whose items are an enum is not "nested" in any way a JSON editor
    // helps with — it is a multi-select (metrics, dimensions), and calling it
    // complex sent people to raw JSON for a pick-from-a-list argument.
    if (declared.length === 1 && declared[0] === 'array') {
      const items = (prop.items ?? {}) as Record<string, unknown>;
      const itemEnum = Array.isArray(items.enum)
        ? items.enum
            .filter((v): v is string | number => typeof v === 'string' || typeof v === 'number')
            .map(String)
        : undefined;
      if (itemEnum?.length) {
        params.push({
          key,
          type: 'multi',
          required: required.has(key),
          description: typeof prop.description === 'string' ? prop.description : undefined,
          enumValues: itemEnum,
        });
        continue;
      }
    }

    if (declared.length !== 1 || !RENDERABLE.has(declared[0])) {
      complex.push(key);
      continue;
    }

    params.push({
      key,
      type: declared[0] as FlatParam['type'],
      required: required.has(key),
      description: typeof prop.description === 'string' ? prop.description : undefined,
      placeholder:
        prop.default !== undefined && prop.default !== null ? String(prop.default) : undefined,
    });
  }

  // Required parameters first — they are what stops a call from working.
  params.sort((a, b) => Number(b.required) - Number(a.required));
  return { params, complex };
}
