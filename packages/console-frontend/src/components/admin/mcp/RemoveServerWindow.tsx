import { useState } from 'react';
import { useMutation } from '@tanstack/react-query';
import { AlertTriangle, CheckCircle2, Loader2, XCircle } from 'lucide-react';
import type { GatewayMcpServer } from '@/api/generated';
import { deleteMcpServerApiV1AdminMcpServersNameDeleteMutation } from '@/api/generated/@tanstack/react-query.gen';
import { formatApiError } from '@/api/scheduler';
import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { count, groupsAndPeople, serverLabelWithSlug } from './access';

interface Line {
  state: 'running' | 'ok' | 'failed' | 'warn';
  text: string;
}

/**
 * Remove a server: confirm (with who loses what), then a window that stays open while it
 * runs and shows how each step ended, from the backend's own count — access withdrawn,
 * sign-ins revoked at the provider (or only deleted), removed at the gateway — including the
 * partial outcome where access is gone but the gateway kept the server.
 */
export function RemoveServerWindow({
  server,
  onClose,
  onRemoved,
}: {
  /** Mount with `key={server.name}`. */
  server: GatewayMcpServer;
  onClose: () => void;
  /** True when the server is gone; false when something is left (retry). */
  onRemoved: (gone: boolean) => void;
}) {
  const [lines, setLines] = useState<Line[] | null>(null);
  const remove = useMutation(deleteMcpServerApiV1AdminMcpServersNameDeleteMutation());

  const grants = server.grants ?? [];
  const people = grants.reduce((n, g) => n + (g.member_count ?? 0), 0);
  const holders = (server.login?.connected_users ?? 0) + (server.login?.expired_users ?? 0);
  // With the slug: display names repeat (a config-file "hello" next to a registered one).
  const name = serverLabelWithSlug(server);

  const run = async () => {
    setLines([
      { state: 'running', text: 'Withdrawing access…' },
      ...(server.login ? [{ state: 'running' as const, text: 'Revoking sign-ins…' }] : []),
      { state: 'running', text: 'Removing from the gateway…' },
    ]);
    try {
      const raw = await remove.mutateAsync({ path: { name: server.name } });
      const result = {
        groups_withdrawn: raw.groups_withdrawn ?? 0,
        signins_deleted: raw.signins_deleted ?? 0,
        signins_revoked: raw.signins_revoked ?? 0,
        gateway_removed: raw.gateway_removed ?? true,
        gateway_error: raw.gateway_error,
      };
      const notRevoked = result.signins_deleted - result.signins_revoked;
      setLines([
        {
          state: 'ok',
          text: result.groups_withdrawn
            ? `Access withdrawn from ${count(result.groups_withdrawn, 'group', 'groups')}`
            : 'No group had access',
        },
        ...(server.login
          ? [
              {
                state: notRevoked > 0 ? ('warn' as const) : ('ok' as const),
                text: result.signins_deleted
                  ? `${result.signins_revoked} of ${count(result.signins_deleted, 'sign-in', 'sign-ins')} revoked at the provider` +
                    (notRevoked > 0 ? `; ${notRevoked} couldn't be (deleted in Nannos)` : '')
                  : 'No user had signed in',
              },
            ]
          : []),
        result.gateway_removed
          ? { state: 'ok', text: 'Removed from the gateway' }
          : { state: 'warn', text: `The gateway kept the server: ${result.gateway_error ?? ''} Remove again to retry.` },
      ]);
      onRemoved(result.gateway_removed);
    } catch (e) {
      setLines([{ state: 'failed', text: `Not removed: ${formatApiError(e)}` }]);
      onRemoved(false);
    }
  };

  const running = remove.isPending;
  return (
    <Dialog open onOpenChange={(o) => !o && !running && onClose()}>
      <DialogContent className="sm:max-w-lg">
        <DialogHeader>
          <DialogTitle>{lines ? `Removing ${name}` : `Remove ${name}?`}</DialogTitle>
          {!lines && (
            <DialogDescription>
              {grants.length
                ? `${groupsAndPeople(grants.length, people)} ${grants.length === 1 ? 'loses' : 'lose'} access at once. `
                : 'No group has access. '}
              {server.login
                ? `${holders} user${holders === 1 ? "'s sign-in is" : "s' sign-ins are"} revoked at the provider and deleted. `
                : ''}
              Agents and scheduled jobs that use its tools stop working.
            </DialogDescription>
          )}
        </DialogHeader>
        {lines && (
          <ul className="space-y-1.5 text-sm" data-testid="remove-run">
            {lines.map((line, i) => (
              <li key={i} className="flex items-start gap-2">
                {line.state === 'running' ? (
                  <Loader2 className="h-4 w-4 mt-0.5 animate-spin shrink-0" />
                ) : line.state === 'ok' ? (
                  <CheckCircle2 className="h-4 w-4 mt-0.5 text-green-600 shrink-0" />
                ) : line.state === 'warn' ? (
                  <AlertTriangle className="h-4 w-4 mt-0.5 text-amber-600 shrink-0" />
                ) : (
                  <XCircle className="h-4 w-4 mt-0.5 text-destructive shrink-0" />
                )}
                {line.text}
              </li>
            ))}
          </ul>
        )}
        <DialogFooter>
          {!lines ? (
            <>
              <Button variant="outline" onClick={onClose}>
                Cancel
              </Button>
              <Button variant="destructive" onClick={() => void run()}>
                Remove server
              </Button>
            </>
          ) : (
            <Button onClick={onClose} disabled={running}>
              Close
            </Button>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
