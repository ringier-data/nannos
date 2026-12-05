import type { GatanaServer, GatanaServerList } from '@/api/generated';

/**
 * Gatana server roles, in words (docs.gatana.ai/permissions-and-roles): a member sees and
 * calls the tools; a maintainer can also modify the server's configuration; an admin can
 * also modify permissions (who has access), provide the server's default credentials and
 * delete the server. Granting means "can use its tools"; the other two are management rights
 * in Gatana, shared by every environment.
 */
export const GATANA_ROLE_TEXT = {
  member: 'Can use its tools',
  maintainer: 'Can use and configure it in Gatana',
  admin: 'Can use, configure, share and delete it in Gatana',
} as const;

/**
 * The Gatana grant picker's servers, from Gatana's own list (never a server only another
 * gateway serves): organization-visible ones are everyone's already (listed, not grantable);
 * the rest can be granted unless the group has them. Empty when Gatana could not be listed.
 */
export function gatanaGrantableServers(
  list: GatanaServerList | undefined,
  granted: readonly string[]
): { orgServers: GatanaServer[]; grantable: GatanaServer[] } {
  const servers = list?.available ? (list.servers ?? []) : [];
  const orgServers = servers.filter((s) => s.visibility === 'organization');
  const grantable = servers.filter((s) => s.visibility !== 'organization' && !granted.includes(s.name));
  return { orgServers, grantable };
}

/** Said on a user's effective tool access, which lists Nannos grants only: with Gatana in
 * the deployment, an empty table must not read as "no tool server at all". */
export const GATANA_ACCESS_ELSEWHERE =
  "Gatana servers aren't listed here: Gatana decides access to them, shown under Gatana servers on each of the user's group pages.";

/** The empty state of a user's effective tool access. */
export function effectiveAccessEmptyText(gatanaConfigured: boolean, nannosServers: boolean): string {
  if (!gatanaConfigured) return "None of this user's groups grants a tool server.";
  if (!nannosServers) return GATANA_ACCESS_ELSEWHERE;
  return `None of this user's groups grants a server managed here. ${GATANA_ACCESS_ELSEWHERE}`;
}
