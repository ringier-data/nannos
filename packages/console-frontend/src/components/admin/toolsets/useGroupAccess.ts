import { useQueries, useQuery } from '@tanstack/react-query';
import {
  getMcpGatewayStatusApiV1AdminGroupsGroupIdMcpGatewayStatusGetOptions,
  listMcpGatewayServersApiV1AdminGroupsGroupIdMcpGatewayServersGetOptions,
  listMcpServersOptions,
} from '@/api/generated/@tanstack/react-query.gen';
import type { ToolSetGroup } from '@/api/generated';
import { groupAccess, type GroupAccess, type GroupGatewayAccess } from './groupAccess';

/**
 * For each assigned group, the servers of the set that the group was not granted (see
 * `groupAccess`). Read once per page: the header's one-line result and the Groups tab's
 * detail are the same answer. Empty while there is nothing readable yet.
 */
export function useGroupAccess(groups: readonly ToolSetGroup[], entries: readonly string[]): GroupAccess[] {
  const serversQuery = useQuery({ ...listMcpServersOptions(), retry: false });
  const statuses = useQueries({
    queries: groups.map((group) => ({
      ...getMcpGatewayStatusApiV1AdminGroupsGroupIdMcpGatewayStatusGetOptions({ path: { group_id: group.id } }),
      retry: false,
    })),
  });
  const grants = useQueries({
    queries: groups.map((group, i) => ({
      ...listMcpGatewayServersApiV1AdminGroupsGroupIdMcpGatewayServersGetOptions({ path: { group_id: group.id } }),
      retry: false,
      // A group the gateway does not know has no grants there; there is nothing to read.
      enabled: statuses[i]?.data?.managed === true,
    })),
  });

  // Cheap, and its inputs are a list of query results whose length follows the groups: computed
  // on each render rather than memoized on a dependency list that would change size.
  const inputs: GroupGatewayAccess[] = groups.map((group, i) => {
    const status = statuses[i];
    const grant = grants[i];
    let gatewayServers: GroupGatewayAccess['gatewayServers'];
    if (status?.isError || grant?.isError) gatewayServers = null;
    else if (status?.data && !status.data.managed) gatewayServers = [];
    else if (grant?.data) gatewayServers = grant.data.permissions.map((p) => p.server_slug);
    else gatewayServers = 'loading';
    return { id: group.id, name: group.name, gatewayServers };
  });
  const managed = serversQuery.data
    ? serversQuery.data.servers.map((s) => ({ name: s.name, grants: s.grants ?? [] }))
    : null;
  return groupAccess(entries, inputs, managed);
}
