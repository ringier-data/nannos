import type { GatewayMcpServer } from '@/api/generated';
import { count } from './access';
import type { GrantDrafts } from './grants';

/**
 * Taking a Gatana server over by name (ADR-0018, the takeover rule). Registering a server
 * here under the name of a server Gatana serves makes this copy the server, in THIS
 * environment, for the groups granted it here; everyone else keeps Gatana's copy. Nothing in
 * the console ever changes or removes Gatana's copy: every environment (dev, staging, prod)
 * shares one Gatana organization.
 */

/** One plain line about Gatana's copy, shown wherever a moving server is. */
export const GATANA_COPY_STAYS =
  "Gatana's copy is shared by every environment and stays; it's removed by hand in Gatana only after every environment has moved.";

/** The Add wizard's notice when the chosen name is a server Gatana serves, else null. */
export function takeoverNotice(name: string, gatanaNames: readonly string[]): string | null {
  if (!name || !gatanaNames.includes(name)) return null;
  return (
    `Gatana also serves a server named “${name}”. Adding it here takes it over in this environment only, ` +
    `for the groups you grant it to: their agents, skills and jobs that use ${name}/… switch to this copy, ` +
    "and everyone else keeps Gatana's. It never changes Gatana. " +
    GATANA_COPY_STAYS
  );
}

/** Whether a server on the MCP Servers list is being moved here: Gatana serves its name too. */
export function isMoving(server: Pick<GatewayMcpServer, 'name'>, gatanaNames: readonly string[]): boolean {
  return gatanaNames.includes(server.name);
}

/** "Serves 3 groups here; the others here still use Gatana's copy." */
export function movingState(server: GatewayMcpServer): string {
  const groups = (server.grants ?? []).length;
  if (groups === 0) return "Granted to no group here yet: everyone here still uses Gatana's copy.";
  return `Serves ${count(groups, 'group', 'groups')} here; the others here still use Gatana's copy.`;
}

/**
 * The row menu's remove item. On a moving server it removes THIS copy (members fall back to
 * Gatana's); nothing in the console removes or changes Gatana's copy.
 */
export function removeItemLabel(moving: boolean): string {
  return moving ? 'Remove this copy…' : 'Remove…';
}

/** The confirm text for removing a group's grant on a moving server: they fall back, not out. */
export function revokeMovingNotice(groupName: string, serverName: string): string {
  return (
    `${groupName} goes back to Gatana's copy of ${serverName} in this environment: its members keep access ` +
    "through Gatana, they don't lose it. Sign-ins they connected in Nannos stay until they disconnect them."
  );
}

/**
 * The note for granting a moving server whose users each sign in: members switch to this copy
 * and must sign in again here (Nannos keeps its own sign-ins). `people` when known.
 */
export function grantMovingNotice(serverName: string, people: number | null): string {
  const who = people !== null && people > 0 ? `${count(people, 'person', 'people')} in these groups` : 'Members';
  return (
    `${who} switch from Gatana's copy of ${serverName} to this one and must sign in to it again: ` +
    "Nannos keeps its own sign-ins, not Gatana's."
  );
}

/** What a grant change on a moving server must confirm first, or null when nothing. */
export interface MovingConfirmation {
  title: string;
  description: string;
  confirmLabel: string;
}

/**
 * The confirmation an access change on a moving server needs: removing a group's grant
 * (its members fall back to Gatana's copy, they don't lose access), or granting a server
 * whose users each sign in (members switch here and must sign in again, with their number).
 * Null for a server that is not moving, or a change that adds and removes nobody.
 */
export function movingConfirmation(
  server: Pick<GatewayMcpServer, 'name' | 'display_name' | 'auth'>,
  moving: boolean,
  current: GrantDrafts,
  next: GrantDrafts
): MovingConfirmation | null {
  if (!moving) return null;
  const label = server.display_name || server.name;
  const removed = Object.keys(current).filter((id) => !(id in next));
  const added = Object.keys(next).filter((id) => !(id in current));
  const parts: string[] = [];
  if (removed.length) {
    const names = removed.map((id) => current[Number(id)].name).join(', ');
    parts.push(revokeMovingNotice(names, label));
  }
  if (added.length && server.auth === 'user_login') {
    const counts = added.map((id) => next[Number(id)].memberCount);
    const people = counts.every((n) => typeof n === 'number') ? counts.reduce<number>((a, n) => a + (n ?? 0), 0) : null;
    parts.push(grantMovingNotice(label, people));
  }
  if (!parts.length) return null;
  return {
    title: removed.length ? `Remove access to this copy of ${label}?` : `Grant this copy of ${label}?`,
    description: parts.join(' '),
    confirmLabel: removed.length ? 'Remove access' : 'Grant',
  };
}
