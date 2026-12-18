import { CONSOLE_SERVER, groupEntriesByServer, sanitizeToolName, splitToolKey } from '@/lib/mcpTools';

/**
 * Whether an assigned group can reach a tool set's servers through its own grants.
 *
 * Assigning a group to a set offers it the selection; it gives nobody a tool. This check
 * is for the administrator's own configuration: a set that names a server the group was
 * never granted lists nothing of it for the group's members.
 *
 * Two kinds of server, two strengths of answer:
 * - `managed`: the console manages who may use the server (its group grants are the only
 *   way in). No grant, or a grant that leaves out tools of the set, is a real gap.
 * - anything else is held by an outside gateway. The console sees whether the group was
 *   granted the server there, not what else a member may have (another group, a server open
 *   to everyone), so a missing grant is a hint.
 *
 * A person's own sign-in to a server is not part of this: that is theirs to make.
 */
export interface ManagedServer {
  name: string;
  /** `tools: null` is every tool of the server. */
  grants: { group_id: number; tools?: string[] | null }[];
}

export interface GroupGatewayAccess {
  id: number;
  name: string;
  /**
   * Servers the outside gateway grants this group; `null` when that could not be read, and
   * `'loading'` while it is being read (nothing is said about the group until it is).
   */
  gatewayServers: string[] | null | 'loading';
}

export type AccessGapKind =
  /** A console-managed server the group has no grant for. */
  | 'no_grant'
  /** A console-managed server granted for some tools, not all the set names. */
  | 'partial_grant'
  /** A server of an outside gateway that is not granted to this group there. */
  | 'not_granted_at_gateway';

export interface AccessGap {
  server: string;
  kind: AccessGapKind;
  /** For `partial_grant`: the set's tools the grant leaves out (0: the set takes the whole server). */
  missing: number;
}

export interface GroupAccess {
  id: number;
  name: string;
  gaps: AccessGap[];
  /** The outside gateway's grants for this group could not be read: its servers are unchecked. */
  unchecked: boolean;
}


/**
 * The gaps per assigned group. `managed` is `null` while the server registry has not
 * answered (or failed): nothing can be told apart then, so nothing is reported.
 */
export function groupAccess(
  entries: readonly string[],
  groups: readonly GroupGatewayAccess[],
  managed: readonly ManagedServer[] | null,
): GroupAccess[] {
  if (managed === null) return [];
  const servers = groupEntriesByServer(entries).filter((s) => s.server !== CONSOLE_SERVER);
  const managedByName = new Map(managed.map((server) => [server.name, server]));

  return groups.map((group) => {
    const gaps: AccessGap[] = [];
    let unchecked = false;
    for (const { server, whole, tools } of servers) {
      const own = managedByName.get(server);
      if (own) {
        const grant = own.grants.find((g) => g.group_id === group.id);
        if (!grant) {
          gaps.push({ server, kind: 'no_grant', missing: 0 });
        } else if (grant.tools != null) {
          const granted = new Set(grant.tools.map(sanitizeToolName));
          const missing = tools.filter((entry) => !granted.has(sanitizeToolName(splitToolKey(entry)?.tool ?? entry))).length;
          if (whole || missing > 0) gaps.push({ server, kind: 'partial_grant', missing: whole ? 0 : missing });
        }
      } else if (group.gatewayServers === 'loading') {
        continue;
      } else if (group.gatewayServers === null) {
        unchecked = true;
      } else if (!group.gatewayServers.includes(server)) {
        gaps.push({ server, kind: 'not_granted_at_gateway', missing: 0 });
      }
    }
    return { id: group.id, name: group.name, gaps, unchecked };
  });
}
