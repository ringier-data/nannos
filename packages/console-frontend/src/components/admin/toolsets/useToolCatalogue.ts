import { useCallback, useMemo } from 'react';
import { useQuery } from '@tanstack/react-query';
import { consoleListMcpToolsOptions, listMcpServersOptions } from '@/api/generated/@tanstack/react-query.gen';
import type { McpServerNeedsConnection, McpToolsResponse } from '@/api/generated/types.gen';
import { serverLabel } from '@/components/admin/mcp/access';
import { slugLabel, type Catalogue, type ServerLabeller } from './toolSetDraft';

const NO_NEEDS: McpServerNeedsConnection[] = [];

/**
 * The administrator's own tool list (what a tool set is picked from and checked against)
 * and the names servers go by. `catalogue` is `null` until the list has loaded and when it
 * failed: nothing is called "not found" without it. Server names come from the server
 * registry when it answers; a slug is shown otherwise.
 */
export function useToolCatalogue(): {
  catalogue: Catalogue | null;
  needs: McpServerNeedsConnection[];
  isLoading: boolean;
  error: unknown;
  label: ServerLabeller;
} {
  const toolsQuery = useQuery(consoleListMcpToolsOptions({}));
  const serversQuery = useQuery({ ...listMcpServersOptions(), retry: false });

  const data = toolsQuery.data as McpToolsResponse | undefined;
  const needs = data?.needs_connection ?? NO_NEEDS;
  const catalogue = useMemo<Catalogue | null>(
    () => (data ? { tools: data.tools ?? [], needsConnection: needs.map((need) => need.server) } : null),
    [data, needs],
  );

  const names = useMemo(
    () => new Map((serversQuery.data?.servers ?? []).map((server) => [server.name, serverLabel(server)])),
    [serversQuery.data],
  );
  const label = useCallback<ServerLabeller>((server) => names.get(server) ?? slugLabel(server), [names]);

  return { catalogue, needs, isLoading: toolsQuery.isLoading, error: toolsQuery.error, label };
}
