import { useQuery } from '@tanstack/react-query';
import { getUserApiV1AdminUsersUserIdGetOptions } from '@/api/generated/@tanstack/react-query.gen';
import { shortId } from '@/lib/urlFilters';

const USER_STALE_MS = 5 * 60_000;

/** "First Last" of a console user by id, from the admin user lookup (cached; shared across rows). */
export function useUserName(userId: string | null | undefined): string | null {
  const { data } = useQuery({
    ...getUserApiV1AdminUsersUserIdGetOptions({ path: { user_id: userId ?? '' } }),
    enabled: !!userId,
    staleTime: USER_STALE_MS,
    retry: false,
  });
  if (!data) return null;
  const user = data.data;
  return `${user.first_name ?? ''} ${user.last_name ?? ''}`.trim() || user.email;
}

/**
 * The current value of a user filter as a person reads it: the caller's name for it, else (for a
 * console id) the user lookup's, else the start of the value.
 */
export function useUserFilterLabel(by: 'id' | 'sub', value: string, selectedLabel?: string | null): string {
  const lookedUpName = useUserName(by === 'id' && !selectedLabel ? value || null : null);
  return selectedLabel || lookedUpName || shortId(value);
}
