import { useMemo, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { toast } from 'sonner';
import { formatApiError } from '@/api/scheduler';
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
 * "Gatana serves nothing". `refresh()` reads Gatana again, past the backend's cache; a failed
 * request shows a toast and leaves the data as it was.
 */
/** What is known about Gatana's servers: not configured (`none`), still being read (`loading`,
 * also while the caller's own gateway list is unresolved), read (`known`), or not readable. */
export type GatanaState = 'none' | 'loading' | 'known' | 'unreadable';

/** Whether a state settles which names Gatana serves. */
export const gatanaSettled = (state: GatanaState): boolean => state === 'none' || state === 'known';

export function useGatanaServers(
  /** Whether Gatana is configured; `undefined` while the caller's gateway list is unresolved. */
  enabled: boolean | undefined,
  { access = false }: { access?: boolean } = {}
): {
  data: GatanaServerList | undefined;
  names: string[];
  /** Whether `names` is Gatana's real answer; see {@link GatanaState}. Until it is settled, a
   * name missing from `names` may still be a server Gatana serves. */
  state: GatanaState;
  isLoading: boolean;
  refreshing: boolean;
  refresh: () => Promise<void>;
} {
  const queryClient = useQueryClient();
  const options = { query: { access } };
  const query = useQuery({
    ...listGatanaServersApiV1AdminMcpServersGatanaServersGetOptions(options),
    enabled: enabled === true,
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
    } catch (error) {
      // Gatana's own failures come back as a 200 with a status; this is the console's request failing.
      toast.error("Couldn't read Gatana again", { description: formatApiError(error) });
    } finally {
      setRefreshing(false);
    }
  };
  const state: GatanaState =
    enabled === false
      ? 'none'
      : enabled === undefined || query.isPending
        ? 'loading'
        : query.data?.available
          ? 'known'
          : 'unreadable';
  return { data: query.data, names, state, isLoading: enabled === true && query.isLoading, refreshing, refresh };
}
