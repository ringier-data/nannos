import { useQueries, useQuery } from '@tanstack/react-query';
import { getUserApiV1AdminUsersUserIdGetOptions } from '@/api/generated/@tanstack/react-query.gen';
import { shortId } from '@/lib/urlFilters';

const USER_STALE_MS = 5 * 60_000;

/** How the console names a user: "First Last", else the e-mail. */
export function userDisplayName(user: {
  first_name?: string | null;
  last_name?: string | null;
  email: string;
}): string {
  return `${user.first_name ?? ''} ${user.last_name ?? ''}`.trim() || user.email;
}

/** "First Last" of a console user by id, from the admin user lookup (cached; shared across rows). */
export function useUserName(userId: string | null | undefined): string | null {
  const { data } = useQuery({
    ...getUserApiV1AdminUsersUserIdGetOptions({ path: { user_id: userId ?? '' } }),
    enabled: !!userId,
    staleTime: USER_STALE_MS,
    retry: false,
  });
  if (!data) return null;
  return userDisplayName(data.data);
}

/**
 * The values of a user filter as a person reads them: the caller's names for them (`known`),
 * else (for console ids) the user lookup's, else the start of the value.
 */
export function useUserFilterLabels(
  by: 'id' | 'sub',
  values: readonly string[],
  known: Record<string, string> = {}
): Record<string, string> {
  const lookups = by === 'id' ? values.filter((v) => !known[v]) : [];
  const answers = useQueries({
    queries: lookups.map((id) => ({
      ...getUserApiV1AdminUsersUserIdGetOptions({ path: { user_id: id } }),
      staleTime: USER_STALE_MS,
      retry: false,
    })),
  });
  const labels: Record<string, string> = {};
  for (const value of values) {
    const i = lookups.indexOf(value);
    const user = i >= 0 ? answers[i]?.data?.data : undefined;
    const looked = user ? userDisplayName(user) : null;
    labels[value] = known[value] || looked || shortId(value);
  }
  return labels;
}
