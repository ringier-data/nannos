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
import { serverLabel } from './access';

interface Line {
  state: 'running' | 'ok' | 'failed' | 'warn';
  text: string;
}

/**
 * Remove a server: confirm (with who loses what), then a window that stays open while it
 * runs and shows how it ended — access withdrawn, sign-ins revoked, the server removed at
 * the gateway — including the partial outcome where access is gone but the gateway kept
 * the server.
 */
export function RemoveServerWindow({
  server,
  onClose,
  onRemoved,
}: {
  /** Mount with `key={server.name}`. */
  server: GatewayMcpServer;
  onClose: () => void;
  onRemoved: () => void;
}) {
  const [lines, setLines] = useState<Line[] | null>(null);
  const remove = useMutation(deleteMcpServerApiV1AdminMcpServersNameDeleteMutation());

  const grants = server.grants ?? [];
  const people = grants.reduce((n, g) => n + (g.member_count ?? 0), 0);
  const holders = (server.login?.connected_users ?? 0) + (server.login?.expired_users ?? 0);
  const name = serverLabel(server);

  const run = async () => {
    const steps: Line[] = [
      { state: 'running', text: 'Withdrawing access…' },
      ...(server.login ? [{ state: 'running' as const, text: 'Revoking sign-ins…' }] : []),
      { state: 'running', text: 'Removing from the gateway…' },
    ];
    setLines(steps);
    try {
      await remove.mutateAsync({ path: { name: server.name } });
      setLines([
        { state: 'ok', text: grants.length ? `Access withdrawn from ${grants.length} group(s)` : 'No group had access' },
        ...(server.login
          ? [
              {
                state: 'ok' as const,
                text: holders
                  ? `${holders} sign-in(s) revoked${server.login.revocation_url ? ' at the provider' : ''} and deleted`
                  : 'No user had signed in',
              },
            ]
          : []),
        { state: 'ok', text: 'Removed from the gateway' },
      ]);
    } catch (e) {
      const message = formatApiError(e);
      // "Access was withdrawn, but the … gateway refused the removal": the Nannos side is done.
      const partial = /access was withdrawn/i.test(message);
      setLines(
        partial
          ? [
              { state: 'ok', text: 'Access withdrawn and sign-ins removed' },
              { state: 'warn', text: `The gateway kept the server: ${message} Remove again to retry.` },
            ]
          : [{ state: 'failed', text: `Not removed: ${message}` }],
      );
    }
    onRemoved();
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
                ? `${grants.length} group${grants.length === 1 ? '' : 's'} (${people} people) lose access at once. `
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
