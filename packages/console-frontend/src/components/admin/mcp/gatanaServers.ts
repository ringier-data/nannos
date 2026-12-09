import { useMemo, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import type { GatanaServerList } from '@/api/generated';
import { listGatanaServersApiV1AdminMcpServersGatanaServersGet } from '@/api/generated';
import {
  listGatanaServersApiV1AdminMcpServersGatanaServersGetOptions,
  listGatanaServersApiV1AdminMcpServersGatanaServersGetQueryKey,
} from '@/api/generated/@tanstack/react-query.gen';

/**
 * The servers Gatana serves, read with the signed-in admin's own Gatana login: one request per
 * page (the backend caches it a short while), never per keystroke. `enabled` only when the
 * deployment lists the Gatana gateway. `access` adds which synced Nannos groups may use each
 * server (one Gatana call per synced group, backend-side). `names` is empty while loading or
 * when Gatana could not be listed — read `data.available` before treating an empty list as
 * "Gatana serves nothing". `refresh()` reads Gatana again, past the backend's cache.
 */
export function useGatanaServers(
  enabled: boolean,
  { access = false }: { access?: boolean } = {}
): {
  data: GatanaServerList | undefined;
  names: string[];
  /** Whether `names` is Gatana's real answer. False while loading or when it could not be
   * read: then a name missing from `names` may still be a server Gatana serves. */
  known: boolean;
  isLoading: boolean;
  refreshing: boolean;
  refresh: () => Promise<void>;
} {
  const queryClient = useQueryClient();
  const options = { query: { access } };
  const query = useQuery({
    ...listGatanaServersApiV1AdminMcpServersGatanaServersGetOptions(options),
    enabled,
    staleTime: 60_000,
  });
  const [refreshing, setRefreshing] = useState(false);
  const names = useMemo(
    () => (query.data?.available ? (query.data.servers?.map((s) => s.name) ?? []) : []),
    [query.data]
  );
  const refresh = async () => {
    setRefreshing(true);
    try {
      const { data } = await listGatanaServersApiV1AdminMcpServersGatanaServersGet({
        query: { access, refresh: true },
        throwOnError: true,
      });
      queryClient.setQueryData(listGatanaServersApiV1AdminMcpServersGatanaServersGetQueryKey(options), data);
    } finally {
      setRefreshing(false);
    }
  };
  const known = !enabled || query.data?.available === true;
  return { data: query.data, names, known, isLoading: enabled && query.isLoading, refreshing, refresh };
}
