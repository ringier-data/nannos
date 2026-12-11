import { useEffect, useState } from 'react';
import { useMutation } from '@tanstack/react-query';
import { reserveMcpServerRedirectUriApiV1AdminMcpServersRedirectUriPostMutation } from '@/api/generated/@tanstack/react-query.gen';

export interface ReservedRedirectUri {
  callbackId: string;
  redirectUri: string;
}

/**
 * A redirect URI for a sign-in that does not exist yet, reserved once while `enabled`:
 * shown so the admin can register an OAuth app at the provider before saving, and its
 * `callbackId` sent with the login so the saved server keeps exactly that URI. The backend
 * stores nothing until then. A new one is reserved each time `enabled` turns on again (each
 * opening of the wizard): an id already given to a saved server is never offered twice.
 */
export function useReservedRedirectUri(enabled: boolean): ReservedRedirectUri | null {
  const [reserved, setReserved] = useState<ReservedRedirectUri | null>(null);
  const [wasEnabled, setWasEnabled] = useState(enabled);
  // Switched off (the wizard closed): forget the id, so the next opening reserves a new one.
  if (enabled !== wasEnabled) {
    setWasEnabled(enabled);
    if (!enabled) setReserved(null);
  }
  const { mutateAsync } = useMutation(reserveMcpServerRedirectUriApiV1AdminMcpServersRedirectUriPostMutation());
  useEffect(() => {
    if (!enabled || reserved) return;
    let cancelled = false;
    mutateAsync({})
      .then((r) => {
        if (!cancelled) setReserved({ callbackId: r.callback_id, redirectUri: r.redirect_uri });
      })
      .catch(() => {
        // Shown as "Preparing…"; saving without an id still works (the backend picks one).
      });
    return () => {
      cancelled = true;
    };
  }, [enabled, reserved, mutateAsync]);
  return reserved;
}
