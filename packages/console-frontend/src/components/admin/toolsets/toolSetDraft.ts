/**
 * What a tool set covers and how its tool list is edited: pure logic, shared by the list
 * page (coverage chips) and the set's page (picker, stale references, save bar).
 *
 * A set's `tools` is a list of entries: `<server>/<tool>`, a console tool's name, or
 * `<server>/*` for a whole server (every tool it has, and every tool it adds later).
 * A whole-server entry replaces that server's individual entries and counts as one.
 */
import type { McpTool } from '@/api/generated/types.gen';
import {
  CONSOLE_SERVER,
  groupEntriesByServer,
  isWholeServer,
  normalizeToolEntries,
  splitToolKey,
  toolServer,
  wholeServerEntry,
} from '@/lib/mcpTools';

/** The backend's cap on a set's entries (`MAX_TOOLS`), and where the meter turns amber. */
export const MAX_ENTRIES = 500;
export const WARN_ENTRIES = 450;

/** The administrator's own tool list, once it has loaded; `null` while it has not (or failed). */
export interface Catalogue {
  tools: readonly McpTool[];
  /** Servers the administrator must connect before their tools are listed. */
  needsConnection: readonly string[];
}

/**
 * Why a stored entry was not found in the administrator's own tool list. A hint, never
 * proof: a member may have a tool the administrator lacks.
 * - `not_listed`: the administrator has the server, and it does not list this tool now.
 * - `no_server`: the administrator does not have the server at all.
 */
export type StaleKind = 'not_listed' | 'no_server';

export interface StaleReference {
  entry: string;
  server: string;
  kind: StaleKind;
}

/** The name people read for a server: its display name when known, "Console", else the slug. */
export type ServerLabeller = (server: string) => string;

export const slugLabel: ServerLabeller = (server) => (server === CONSOLE_SERVER ? 'Console' : server);

/** The catalogue's tools by server, and the stored key of each (`tool.name`). */
export function toolsByServer(tools: readonly McpTool[]): Map<string, McpTool[]> {
  const byServer = new Map<string, McpTool[]>();
  for (const tool of tools) {
    const server = toolServer(tool);
    const list = byServer.get(server);
    if (list) list.push(tool);
    else byServer.set(server, [tool]);
  }
  return byServer;
}

/**
 * The stored entries that match nothing in the administrator's tool list. Nothing is
 * flagged without a catalogue (still loading, or it failed), nor for a server the
 * administrator has yet to connect: its tools cannot be checked.
 */
export function staleReferences(entries: readonly string[], catalogue: Catalogue | null): StaleReference[] {
  if (!catalogue) return [];
  const listed = new Set(catalogue.tools.map((tool) => tool.name));
  const servers = new Set(catalogue.tools.map((tool) => toolServer(tool)));
  const unchecked = new Set(catalogue.needsConnection);
  const stale: StaleReference[] = [];
  for (const entry of normalizeToolEntries([...entries], [...catalogue.tools])) {
    const server = splitToolKey(entry)?.server ?? CONSOLE_SERVER;
    if (unchecked.has(server)) continue;
    if (!servers.has(server)) {
      // Console tools come with the console itself: an administrator always has that server.
      stale.push({ entry, server, kind: server === CONSOLE_SERVER ? 'not_listed' : 'no_server' });
    } else if (!isWholeServer(entry) && !listed.has(entry)) {
      stale.push({ entry, server, kind: 'not_listed' });
    }
  }
  return stale;
}

export interface ServerCoverage {
  server: string;
  label: string;
  whole: boolean;
  /** Individually named tools (0 for a whole server). */
  count: number;
  /** Entries of this server not found in the administrator's tool list. */
  stale: number;
}

export interface Coverage {
  /** Whole servers first, then by number of tools, most first. */
  servers: ServerCoverage[];
  /** Individually named tools across all servers. */
  toolCount: number;
  wholeServers: number;
  /** Entries as stored: a whole server is one. */
  entryCount: number;
  /** `null` while the administrator's tool list is not known. */
  staleCount: number | null;
  /** "14 tools + 1 whole server", "11 tools", "2 whole servers", "No tools yet". */
  summary: string;
}

function plural(n: number, one: string, many: string): string {
  return `${n} ${n === 1 ? one : many}`;
}

export function coverageSummary(toolCount: number, wholeServers: number): string {
  if (toolCount === 0 && wholeServers === 0) return 'No tools yet';
  const parts: string[] = [];
  if (toolCount > 0) parts.push(plural(toolCount, 'tool', 'tools'));
  if (wholeServers > 0) parts.push(plural(wholeServers, 'whole server', 'whole servers'));
  return parts.join(' + ');
}

/** What a set's entries cover, per server, with its stale references when the catalogue is known. */
export function coverage(
  entries: readonly string[],
  catalogue: Catalogue | null,
  label: ServerLabeller = slugLabel,
): Coverage {
  const stale = staleReferences(entries, catalogue);
  const staleByServer = new Map<string, number>();
  for (const ref of stale) staleByServer.set(ref.server, (staleByServer.get(ref.server) ?? 0) + 1);

  const normalized = catalogue ? normalizeToolEntries([...entries], [...catalogue.tools]) : [...entries];
  const servers = groupEntriesByServer(normalized).map<ServerCoverage>((group) => ({
    server: group.server,
    label: label(group.server),
    whole: group.whole,
    count: group.whole ? 0 : group.tools.length,
    stale: staleByServer.get(group.server) ?? 0,
  }));
  servers.sort(
    (a, b) => Number(b.whole) - Number(a.whole) || b.count - a.count || a.label.localeCompare(b.label),
  );
  const toolCount = servers.reduce((sum, s) => sum + s.count, 0);
  const wholeServers = servers.filter((s) => s.whole).length;
  return {
    servers,
    toolCount,
    wholeServers,
    entryCount: toolCount + wholeServers,
    staleCount: catalogue ? stale.length : null,
    summary: coverageSummary(toolCount, wholeServers),
  };
}

// --------------------------------------------------------------------------- the draft

/**
 * A set's tool list while it is edited: the entries as they would be saved, plus the
 * individual picks a server had before it was switched to "all tools", kept for this
 * editing session only so that switching back restores them.
 */
export interface ToolDraft {
  entries: string[];
  remembered: Record<string, string[]>;
}

export function draftOf(entries: readonly string[]): ToolDraft {
  return { entries: [...entries], remembered: {} };
}

function serverOf(entry: string): string {
  return splitToolKey(entry)?.server ?? CONSOLE_SERVER;
}

/** The draft's individually named entries of one server. */
export function pickedOf(draft: ToolDraft, server: string): string[] {
  return draft.entries.filter((entry) => serverOf(entry) === server && !isWholeServer(entry));
}

export function isWhole(draft: ToolDraft, server: string): boolean {
  return draft.entries.includes(wholeServerEntry(server));
}

/**
 * Switch a server to "all tools": its whole-server entry replaces its individual
 * entries, which are remembered. Console tools have no whole-server form.
 */
export function switchToWhole(draft: ToolDraft, server: string): ToolDraft {
  if (server === CONSOLE_SERVER || isWhole(draft, server)) return draft;
  const picked = pickedOf(draft, server);
  return {
    entries: [...draft.entries.filter((entry) => serverOf(entry) !== server), wholeServerEntry(server)],
    remembered: { ...draft.remembered, [server]: picked },
  };
}

/**
 * Switch a server back to "chosen tools". The picks from before the switch come back
 * exactly (including none). A set that was loaded with the whole server has no earlier
 * picks: it starts from every tool the server lists now (`listedNow`, as stored keys),
 * which `startedFromAll` reports so the page can say so.
 */
export function switchToChosen(
  draft: ToolDraft,
  server: string,
  listedNow: readonly string[],
): { draft: ToolDraft; startedFromAll: boolean } {
  if (!isWhole(draft, server)) return { draft, startedFromAll: false };
  const earlier = draft.remembered[server];
  const picks = earlier ?? [...listedNow];
  const remembered = { ...draft.remembered };
  delete remembered[server];
  return {
    draft: {
      entries: [...draft.entries.filter((entry) => serverOf(entry) !== server), ...picks],
      remembered,
    },
    startedFromAll: earlier === undefined,
  };
}

/** Replace one server's individual entries (no effect on a whole server). */
export function setPicked(draft: ToolDraft, server: string, picked: readonly string[]): ToolDraft {
  if (isWhole(draft, server)) return draft;
  const kept = draft.entries.filter((entry) => serverOf(entry) !== server);
  return { ...draft, entries: [...kept, ...new Set(picked)] };
}

export function removeEntries(draft: ToolDraft, remove: readonly string[]): ToolDraft {
  const gone = new Set(remove);
  return { ...draft, entries: draft.entries.filter((entry) => !gone.has(entry)) };
}

/** Whether two tool lists are the same set of entries (order does not matter). */
export function sameEntries(a: readonly string[], b: readonly string[]): boolean {
  if (a.length !== b.length) return false;
  const set = new Set(a);
  return b.every((entry) => set.has(entry));
}

/**
 * What saving would change, for the save bar: "4 tools added", "2 tools removed",
 * "GitHub set to all tools", "CRM set to chosen tools". A server that changes mode is
 * named once and its tools are not counted as added or removed.
 */
export function describeToolChanges(
  saved: readonly string[],
  next: readonly string[],
  label: ServerLabeller = slugLabel,
): string[] {
  const before = new Map(groupEntriesByServer(saved).map((group) => [group.server, group]));
  const after = new Map(groupEntriesByServer(next).map((group) => [group.server, group]));
  const modeChanges: string[] = [];
  let added = 0;
  let removed = 0;
  for (const server of new Set([...before.keys(), ...after.keys()])) {
    const was = before.get(server);
    const now = after.get(server);
    if (now?.whole && !was?.whole) {
      modeChanges.push(`${label(server)} set to all tools`);
    } else if (was?.whole && !now?.whole) {
      modeChanges.push(now ? `${label(server)} set to chosen tools` : `${label(server)} removed`);
    } else if (!now?.whole) {
      const wasTools = new Set(was?.tools ?? []);
      const nowTools = new Set(now?.tools ?? []);
      for (const tool of nowTools) if (!wasTools.has(tool)) added += 1;
      for (const tool of wasTools) if (!nowTools.has(tool)) removed += 1;
    }
  }
  const parts: string[] = [];
  if (added) parts.push(`${plural(added, 'tool', 'tools')} added`);
  if (removed) parts.push(`${plural(removed, 'tool', 'tools')} removed`);
  return [...parts, ...modeChanges.sort()];
}
