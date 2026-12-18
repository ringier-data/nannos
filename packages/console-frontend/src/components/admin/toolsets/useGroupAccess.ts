import { useMemo } from 'react';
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

  return useMemo(() => {
    const inputs: GroupGatewayAccess[] = groups.map((group, i) => {
      const status = statuses[i];
      let gatewayServers: string[] | null = null;
      if (status?.data && !status.data.managed) gatewayServers = [];
      else if (grants[i]?.data) gatewayServers = grants[i].data!.permissions.map((p) => p.server_slug);
      return { id: group.id, name: group.name, gatewayServers };
    });
    const managed = serversQuery.data
      ? serversQuery.data.servers.map((s) => ({ name: s.name, grants: s.grants ?? [] }))
      : null;
    return groupAccess(entries, inputs, managed);
    // The query results are compared by their data, which react-query keeps stable.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [groups, entries, serversQuery.data, ...statuses.map((s) => s.data), ...grants.map((g) => g.data)]);
}
