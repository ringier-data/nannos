import type { GatewayMcpServer } from '@/api/generated';
import { count, groupsAndPeople } from './access';
import type { GrantDrafts } from './grants';
import { gatanaSettled, type GatanaState } from './gatanaServers';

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

/**
 * The confirm text for removing a group's grant on a moving server: they fall back, not out.
 * `gatanaServer` names Gatana's copy by its own name (the server name both share), never the
 * Nannos copy's display name.
 */
export function revokeMovingNotice(groupName: string, gatanaServer: string): string {
  return (
    `${groupName} goes back to Gatana's copy of ${gatanaServer} in this environment: its members keep access ` +
    "through Gatana, they don't lose it. Sign-ins they connected in Nannos stay until they disconnect them."
  );
}

/**
 * The note for granting a moving server whose users each sign in: members switch to this copy
 * and must sign in again here (Nannos keeps its own sign-ins). `people` when known.
 */
export function grantMovingNotice(gatanaServer: string, people: number | null): string {
  const who = people !== null && people > 0 ? `${count(people, 'person', 'people')} in these groups` : 'Members';
  return (
    `${who} switch from Gatana's copy of ${gatanaServer} to this one and must sign in to it again: ` +
    "Nannos keeps its own sign-ins, not Gatana's."
  );
}

/**
 * What removing a server costs, said before it is removed. A moving server's copy here is
 * removed, not the server: the groups granted it go back to Gatana's copy in this environment
 * and their agents and jobs keep working through Gatana.
 */
/** Why it is not known whether Gatana serves a name too. */
function unknownWhy(state: GatanaState): string {
  return state === 'loading' ? "Gatana's servers are still being read" : "Gatana's servers could not be read";
}

export function removeServerDescription(
  server: GatewayMcpServer,
  moving: boolean,
  gatana: GatanaState = 'known'
): string {
  const grants = server.grants ?? [];
  const people = grants.reduce((n, g) => n + (g.member_count ?? 0), 0);
  const holders = (server.login?.connected_users ?? 0) + (server.login?.expired_users ?? 0);
  const signIns = server.login
    ? `${holders} user${holders === 1 ? "'s sign-in is" : "s' sign-ins are"} revoked at the provider and deleted` +
      (moving ? ' (Gatana keeps its own). ' : '. ')
    : '';
  if (moving) {
    const groups = grants.length
      ? `${groupsAndPeople(grants.length, people)} granted here ${grants.length === 1 ? 'goes' : 'go'} back to Gatana's copy of ${server.name} in this environment. `
      : `No group is granted this copy; everyone here already uses Gatana's copy of ${server.name}. `;
    return `${groups}${signIns}Agents and scheduled jobs that use ${server.name}/… keep working through Gatana.`;
  }
  if (!gatanaSettled(gatana)) {
    // Gatana's servers are not read (yet): it may serve this name too, and then members fall
    // back to its copy instead of losing access. Say what is known, not a guess.
    const groups = grants.length
      ? `${groupsAndPeople(grants.length, people)} granted here ${grants.length === 1 ? 'loses' : 'lose'} this copy. `
      : 'No group is granted this copy. ';
    return (
      `${groups}${signIns}${unknownWhy(gatana)}, so it is not known whether Gatana serves ` +
      `${server.name} too: if it does, they go back to Gatana's copy; if not, agents and scheduled jobs ` +
      'that use its tools stop working.'
    );
  }
  const groups = grants.length
    ? `${groupsAndPeople(grants.length, people)} ${grants.length === 1 ? 'loses' : 'lose'} access at once. `
    : 'No group has access. ';
  return `${groups}${signIns}Agents and scheduled jobs that use its tools stop working.`;
}

/** The confirm text for removing a group's grant while Gatana's servers are not read. */
export function revokeUnknownNotice(groupName: string, server: string, gatana: GatanaState = 'unreadable'): string {
  return (
    `${unknownWhy(gatana)}, so it is not known whether Gatana serves ${server} too: if it does, ` +
    `${groupName} goes back to Gatana's copy; if not, its members lose access to ${server}.`
  );
}

/** Granting a `user_login` server while Gatana's servers are not read: what may happen. */
export function grantUnknownNotice(server: string, gatana: GatanaState): string {
  return (
    `${unknownWhy(gatana)}: if Gatana serves ${server} too, the members granted here switch to this ` +
    'copy and must sign in again here.'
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
  next: GrantDrafts,
  gatana: GatanaState = 'known'
): MovingConfirmation | null {
  const label = server.display_name || server.name;
  if (!moving && !gatanaSettled(gatana)) {
    // Not known whether Gatana serves it too: say so instead of writing without a word.
    const removed = Object.keys(current).filter((id) => !(id in next));
    const added = Object.keys(next).filter((id) => !(id in current));
    const parts = removed.map((id) => revokeUnknownNotice(current[Number(id)].name, server.name, gatana));
    if (added.length && server.auth === 'user_login') parts.push(grantUnknownNotice(server.name, gatana));
    if (!parts.length) return null;
    return {
      title: removed.length ? `Remove access to ${label}?` : `Grant ${label}?`,
      description: parts.join(' '),
      confirmLabel: removed.length ? 'Remove access' : 'Grant',
    };
  }
  if (!moving) return null;
  // Gatana's copy goes by the name both copies share, never this copy's display name.
  const gatanaServer = server.name;
  const removed = Object.keys(current).filter((id) => !(id in next));
  const added = Object.keys(next).filter((id) => !(id in current));
  const parts: string[] = [];
  if (removed.length) {
    const names = removed.map((id) => current[Number(id)].name).join(', ');
    parts.push(revokeMovingNotice(names, gatanaServer));
  }
  if (added.length && server.auth === 'user_login') {
    const counts = added.map((id) => next[Number(id)].memberCount);
    const people = counts.every((n) => typeof n === 'number') ? counts.reduce<number>((a, n) => a + (n ?? 0), 0) : null;
    parts.push(grantMovingNotice(gatanaServer, people));
  }
  if (!parts.length) return null;
  return {
    title: removed.length ? `Remove access to this copy of ${label}?` : `Grant this copy of ${label}?`,
    description: parts.join(' '),
    confirmLabel: removed.length ? 'Remove access' : 'Grant',
  };
}
