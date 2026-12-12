import type { GatanaServer, GatanaServerList, GatewayMcpServer } from '@/api/generated';
import { count } from './access';
import { isMoving } from './takeover';

/**
 * The MCP Servers list: the servers managed here (Nannos rows) and, read-only, the servers
 * Gatana serves (Gatana rows), in one table. A name both serve is ONE row, the Nannos row
 * marked "Moving to Nannos" — never a second, Gatana row.
 */
export type ServerRow =
  | { kind: 'nannos'; key: string; name: string; server: GatewayMcpServer; moving: boolean }
  | { kind: 'gatana'; key: string; name: string; server: GatanaServer };

/** Where a row is managed: here, in Gatana, or moving from Gatana to here. */
export type Managed = 'here' | 'gatana' | 'moving';

export function buildServerRows(nannos: GatewayMcpServer[], gatana: GatanaServerList | undefined): ServerRow[] {
  const gatanaNames = gatana?.available ? (gatana.servers ?? []).map((s) => s.name) : [];
  const ours = new Set(nannos.map((s) => s.name));
  const rows: ServerRow[] = nannos.map((server) => ({
    kind: 'nannos',
    key: `${server.gateway}/${server.name}`,
    name: server.name,
    server,
    moving: isMoving(server, gatanaNames),
  }));
  for (const server of gatana?.available ? (gatana.servers ?? []) : []) {
    if (ours.has(server.name)) continue; // the moving row already stands for it
    rows.push({ kind: 'gatana', key: `gatana/${server.name}`, name: server.name, server });
  }
  return rows;
}

export function managedOf(row: ServerRow): Managed {
  if (row.kind === 'gatana') return 'gatana';
  return row.moving ? 'moving' : 'here';
}

/** A Gatana row's Access cell: what Gatana says, or why it couldn't be read — never "No access" from a failure. */
export function gatanaAccessCell(
  server: GatanaServer,
  list: GatanaServerList | undefined
): { text: string; title?: string; failed: boolean } {
  if (server.visibility === 'organization') return { text: 'Everyone (set in Gatana)', failed: false };
  if (list?.access_status && list.access_status !== 'ok') {
    return { text: "Couldn't load", title: list.access_detail ?? undefined, failed: true };
  }
  const groups = server.groups;
  if (groups === null || groups === undefined) {
    return { text: "Couldn't load", title: 'Access was not read from Gatana.', failed: true };
  }
  if (groups.length === 0) {
    return {
      text: 'No Nannos group (set in Gatana)',
      title: 'No group synced to Gatana has it; people or teams set up in Gatana alone may.',
      failed: false,
    };
  }
  return { text: count(groups.length, 'group', 'groups'), title: groups.map((g) => g.name).join('\n'), failed: false };
}

/** Why Gatana's servers aren't listed, in words, or null when they are. */
export function gatanaListProblem(list: GatanaServerList | undefined): string | null {
  if (!list || list.available || list.status === 'not_configured') return null;
  return list.status === 'unauthorized'
    ? `Gatana's servers couldn't be loaded: ${list.detail ?? 'your Gatana account has no rights to read them.'}`
    : `Gatana's servers couldn't be loaded: ${list.detail ?? 'Gatana is unreachable.'}`;
}

/** Why group access isn't shown although the servers are, in words, or null when it is. A refusal
 * (401/403) usually means a restrictive Gatana profile narrows the admin's login: the servers listed
 * may then be only part of Gatana's. */
export function gatanaAccessProblem(list: GatanaServerList | undefined): string | null {
  if (!list?.available || !list.access_status || list.access_status === 'ok') return null;
  return list.access_status === 'unauthorized'
    ? `Group access couldn't be read from Gatana, and the servers below may be only those your Gatana login may see. ${list.access_detail ?? ''}`.trim()
    : `Group access couldn't be read from Gatana: ${list.access_detail ?? 'Gatana is unreachable.'}`;
}

export interface RowFilters {
  query: string;
  /** "Managed" chips: any of these (none chosen: all). */
  managed: ReadonlySet<Managed>;
  /** The chips about Nannos servers; a Gatana row never matches them. */
  noAccess: boolean;
  logging: boolean;
  config: boolean;
  isNoAccess: (row: Extract<ServerRow, { kind: 'nannos' }>) => boolean;
  isLogging: (server: GatewayMcpServer) => boolean;
}

/** The rows the chips and the search leave. Chips combine with AND; the Managed chips with OR. */
export function filterRows(rows: ServerRow[], f: RowFilters): ServerRow[] {
  const q = f.query.trim().toLowerCase();
  return rows.filter((row) => {
    if (f.managed.size > 0 && !f.managed.has(managedOf(row))) return false;
    if (row.kind === 'gatana') {
      if (f.noAccess || f.logging || f.config) return false;
      return !q || row.name.toLowerCase().includes(q) || (row.server.description ?? '').toLowerCase().includes(q);
    }
    const s = row.server;
    if (f.noAccess && !f.isNoAccess(row)) return false;
    if (f.logging && !f.isLogging(s)) return false;
    if (f.config && s.source !== 'config') return false;
    return (
      !q ||
      s.name.toLowerCase().includes(q) ||
      (s.display_name ?? '').toLowerCase().includes(q) ||
      (s.url ?? '').toLowerCase().includes(q)
    );
  });
}
