import { useQuery } from '@tanstack/react-query';
import { getUserApiV1AdminUsersUserIdGetOptions } from '@/api/generated/@tanstack/react-query.gen';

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
