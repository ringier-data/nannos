import { useMemo } from 'react';
import { useQuery } from '@tanstack/react-query';
import type { GatanaServerList } from '@/api/generated';
import { listGatanaServersApiV1AdminMcpServersGatanaServersGetOptions } from '@/api/generated/@tanstack/react-query.gen';

/**
 * The servers Gatana serves, as the signed-in admin's Gatana account lists them: one request
 * per page (cached a minute), never per keystroke. `enabled` only when the deployment lists
 * the Gatana gateway. `names` is empty while loading or when Gatana could not be listed —
 * read `data.available` before treating an empty list as "Gatana serves nothing".
 */
export function useGatanaServers(enabled: boolean): {
  data: GatanaServerList | undefined;
  names: string[];
  isLoading: boolean;
} {
  const query = useQuery({
    ...listGatanaServersApiV1AdminMcpServersGatanaServersGetOptions(),
    enabled,
    staleTime: 60_000,
  });
  const names = useMemo(
    () => (query.data?.available ? (query.data.servers?.map((s) => s.name) ?? []) : []),
    [query.data]
  );
  return { data: query.data, names, isLoading: enabled && query.isLoading };
}
