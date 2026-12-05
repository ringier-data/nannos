import type { GatewayMcpServer } from '@/api/generated';

/** Copy for a server no group is granted: its tools appear for nobody, admins included. */
export const NO_ACCESS_TOOLTIP =
  'No group is granted this server, so its tools appear for nobody. Grant it to a group.';

/**
 * Whether nobody can use the server. A moving server (its name is a Gatana server too, see
 * `takeover.ts`) without a grant here is not "no access": Gatana's copy still serves everyone
 * here it served before.
 */
export function hasNoAccess(server: GatewayMcpServer, moving = false): boolean {
  return !moving && (server.grants ?? []).length === 0;
}

/** "3 groups · All tools", "1 group · 5 tools", "2 groups · mixed"; a moving server says
 * who still uses Gatana's copy. */
export function accessSummary(server: GatewayMcpServer, moving = false): string {
  const grants = server.grants ?? [];
  if (grants.length === 0) return moving ? "Gatana's copy (not granted here yet)" : 'No access';
  const here = summaryOf(grants);
  return moving ? `${here} here · others: Gatana's copy` : here;
}

function summaryOf(grants: NonNullable<GatewayMcpServer['grants']>): string {
  const groups = `${grants.length} group${grants.length === 1 ? '' : 's'}`;
  const all = grants.every((g) => !g.tools);
  const chosen = grants.every((g) => !!g.tools);
  if (all) return `${groups} · All tools`;
  if (chosen && grants.length === 1) {
    const n = grants[0].tools?.length ?? 0;
    return `${groups} · ${n} tool${n === 1 ? '' : 's'}`;
  }
  return chosen ? `${groups} · chosen tools` : `${groups} · mixed`;
}

/** The groups and what each may use, for a tooltip. */
export function accessDetail(server: GatewayMcpServer, moving = false): string {
  const grants = server.grants ?? [];
  if (grants.length === 0) {
    return moving ? "No group is granted this copy yet: everyone here still uses Gatana's copy." : NO_ACCESS_TOOLTIP;
  }
  const lines = grants.map(
    (g) => `${g.group_name ?? `#${g.group_id}`}: ${g.tools ? `${g.tools.length} chosen tools` : 'all tools'}`,
  );
  if (moving) lines.push("Everyone else here: Gatana's copy");
  return lines.join('\n');
}

/** The server's name to show people. */
export function serverLabel(server: Pick<GatewayMcpServer, 'name' | 'display_name'>): string {
  return server.display_name || server.name;
}

/** "All tools (including ones added later)" / "5 of 46 tools" / "5 tools". */
export function toolsLabel(tools: string[] | null, total?: number | null): string {
  if (tools === null) return 'All tools (including ones added later)';
  return total ? `${tools.length} of ${total} tools` : `${tools.length} tool${tools.length === 1 ? '' : 's'}`;
}

/** "1 group", "2 groups"; "1 person", "5 people". */
export function count(n: number, one: string, many: string): string {
  return `${n} ${n === 1 ? one : many}`;
}

/** "1 group (1 person)", "2 groups (5 people)". */
export function groupsAndPeople(groups: number, people: number): string {
  return `${count(groups, 'group', 'groups')} (${count(people, 'person', 'people')})`;
}

/** A server's name with its slug when they differ: "hello (hello-qa)". Display names repeat. */
export function serverLabelWithSlug(server: { name: string; display_name?: string | null }): string {
  const label = server.display_name || server.name;
  return label === server.name ? label : `${label} (${server.name})`;
}
