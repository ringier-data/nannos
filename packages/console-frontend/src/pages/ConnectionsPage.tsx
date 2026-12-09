import { useEffect, useMemo, useState } from 'react';
import { Link, useSearchParams } from 'react-router';
import { useAuth } from '@/contexts/AuthContext';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { AlertTriangle, CheckCircle2, Loader2, Plug, Unplug, X, XCircle } from 'lucide-react';

import {
  listConnectionsApiV1ConnectionsGetOptions,
  listConnectionsApiV1ConnectionsGetQueryKey,
} from '@/api/generated/@tanstack/react-query.gen';
import { disconnectApiV1ConnectionsServerDelete } from '@/api/generated/sdk.gen';
import type { DisconnectResult, UserConnection } from '@/api/generated/types.gen';
import { config } from '@/config';
import { EmptyState } from '@/components/EmptyState';
import { TableSkeleton } from '@/components/skeletons';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table';
import { getErrorMessage } from '@/lib/utils';

/**
 * The user's Nannos-held connections (ADR-0018): each tool server whose upstream account
 * Nannos keeps for them, with connect and disconnect.
 *
 * Connecting is a full-page trip through the upstream's sign-in; the browser comes back
 * here with `connection`, `connection_status` and `connection_error`, and the outcome
 * stays on the page until the user dismisses it. Disconnecting runs in a window that
 * stays open with its progress and result (the console's rule for multi-second actions:
 * no toasts, nothing that closes by itself).
 */

const RETURN_TO = '/app/connections';

function connectUrl(server: string): string {
  const query = new URLSearchParams({ return_to: RETURN_TO });
  return `${config.apiBaseUrl}/api/v1/connections/${encodeURIComponent(server)}/authorize?${query}`;
}

function formatDate(iso: string | null | undefined): string {
  if (!iso) return '—';
  return new Date(iso).toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' });
}

function connectErrorText(code: string, name: string): string {
  switch (code) {
    case 'access_denied':
      return `You declined the request at ${name}. Nothing was connected.`;
    case 'session_mismatch':
      return 'This connect was started by a different Nannos account than the one signed in here. Start it again from this page.';
    case 'exchange_failed':
      return `${name} did not accept the sign-in. Try again; if it keeps failing, tell your administrator.`;
    case 'unavailable':
      return `Nannos could not reach the sign-in service of ${name}. Try again later, or tell your administrator.`;
    case 'not_configured':
      return `Connecting ${name} isn't set up correctly in Nannos yet. Tell your administrator.`;
    case 'registration_expired':
      return `${name} no longer knows Nannos's registration. It has been reset: connect again.`;
    case 'not_registered':
      return `The connection settings for ${name} changed while you were signing in. Start again.`;
    case 'impersonation':
      return 'Accounts cannot be connected while you are impersonating another user.';
    default:
      return `Connecting ${name} failed (${code}). Try again.`;
  }
}

function StateBadge({ state }: { state: UserConnection['state'] }) {
  if (state === 'connected') {
    return (
      <Badge variant="default">
        <CheckCircle2 /> Connected
      </Badge>
    );
  }
  if (state === 'expired') {
    return (
      <Badge variant="destructive">
        <AlertTriangle /> Expired
      </Badge>
    );
  }
  return <Badge variant="outline">Not connected</Badge>;
}

interface ReturnOutcome {
  server: string;
  connected: boolean;
  error: string | null;
}

function ReturnPanel({
  outcome,
  name,
  onDismiss,
}: {
  outcome: ReturnOutcome;
  name: string;
  onDismiss: () => void;
}) {
  return (
    <div
      role="status"
      className={
        outcome.connected
          ? 'flex items-start gap-3 rounded-md border border-green-600/30 bg-green-600/5 px-4 py-3 text-sm'
          : 'flex items-start gap-3 rounded-md border border-destructive/40 bg-destructive/5 px-4 py-3 text-sm'
      }
    >
      {outcome.connected ? (
        <CheckCircle2 className="mt-0.5 h-4 w-4 flex-shrink-0 text-green-600" />
      ) : (
        <XCircle className="mt-0.5 h-4 w-4 flex-shrink-0 text-destructive" />
      )}
      <div className="min-w-0 flex-1 break-words">
        {outcome.connected
          ? `${name} is connected. Nannos can now use it on your behalf, also in scheduled jobs; jobs that were waiting for this connection continue.`
          : connectErrorText(outcome.error ?? 'error', name)}
      </div>
      <button type="button" onClick={onDismiss} className="text-muted-foreground hover:text-foreground" aria-label="Dismiss">
        <X className="h-4 w-4" />
      </button>
    </div>
  );
}

type DisconnectRun =
  | { phase: 'confirm'; connection: UserConnection }
  | { phase: 'running'; connection: UserConnection }
  | { phase: 'done'; connection: UserConnection; result: DisconnectResult }
  | { phase: 'failed'; connection: UserConnection; error: string };

function revocationText(result: DisconnectResult, name: string): { tone: 'ok' | 'warning'; text: string } {
  if (result.revoked === true) {
    return { tone: 'ok', text: `${name} confirmed that Nannos's access is revoked.` };
  }
  if (result.revoked === false) {
    return {
      tone: 'warning',
      text: `${name} did not confirm the revocation. Nannos no longer holds your connection, but to be sure, remove Nannos from the connected apps in your ${name} account settings.`,
    };
  }
  return {
    tone: 'warning',
    text: `Nannos can't ask ${name} to revoke its access. Nannos no longer holds your connection; remove Nannos from the connected apps in your ${name} account settings to end the grant there too.`,
  };
}

function DisconnectWindow({ run, setRun }: { run: DisconnectRun | null; setRun: (run: DisconnectRun | null) => void }) {
  const qc = useQueryClient();
  const [confirmClose, setConfirmClose] = useState(false);
  const mutation = useMutation({
    mutationFn: async (server: string) => {
      const { data } = await disconnectApiV1ConnectionsServerDelete({ path: { server }, throwOnError: true });
      return data;
    },
  });

  const start = (connection: UserConnection) => {
    setRun({ phase: 'running', connection });
    mutation.mutate(connection.server, {
      onSuccess: (result) => setRun({ phase: 'done', connection, result }),
      onError: (error) => setRun({ phase: 'failed', connection, error: getErrorMessage(error) }),
      onSettled: () => qc.invalidateQueries({ queryKey: listConnectionsApiV1ConnectionsGetQueryKey() }),
    });
  };

  const close = () => {
    setConfirmClose(false);
    setRun(null);
  };

  if (!run) return null;
  const name = run.connection.display_name;
  return (
    <Dialog open onOpenChange={(open) => (!open ? (run.phase === 'running' ? setConfirmClose(true) : close()) : undefined)}>
      <DialogContent className="max-w-lg">
        <DialogHeader>
          <DialogTitle>Disconnect {name}</DialogTitle>
          <DialogDescription>
            Nannos deletes your connection and asks {name} to revoke its access. Tools and scheduled jobs that use {name}{' '}
            will ask you to connect again.
          </DialogDescription>
        </DialogHeader>

        <div className="space-y-3 text-sm">
          {run.phase === 'running' && (
            <div className="flex items-center gap-2 text-muted-foreground">
              <span className="flex h-4 w-4 flex-shrink-0 overflow-hidden">
                <Loader2 className="h-4 w-4 animate-spin" />
              </span>
              Disconnecting and revoking access at {name}…
            </div>
          )}
          {run.phase === 'done' && (
            <>
              <div className="rounded-md border border-green-600/30 bg-green-600/5 px-3 py-2 break-words">
                Disconnected. Nannos no longer holds your {name} connection.
              </div>
              {(() => {
                const { tone, text } = revocationText(run.result, name);
                return (
                  <div
                    className={
                      tone === 'ok'
                        ? 'rounded-md border border-green-600/30 bg-green-600/5 px-3 py-2 break-words'
                        : 'rounded-md border border-amber-500/40 bg-amber-500/5 px-3 py-2 break-words'
                    }
                  >
                    {text}
                  </div>
                );
              })()}
            </>
          )}
          {run.phase === 'failed' && (
            <div className="rounded-md border border-destructive/40 bg-destructive/5 px-3 py-2 break-words">
              Disconnecting failed: {run.error}
            </div>
          )}
          {confirmClose && run.phase === 'running' && (
            <div className="rounded-md border border-amber-500/40 bg-amber-500/5 px-3 py-2 break-words">
              The disconnect continues on the server if you close this window; the list shows the result.
            </div>
          )}
        </div>

        <DialogFooter>
          {run.phase === 'confirm' && (
            <>
              <Button variant="outline" onClick={close}>
                Cancel
              </Button>
              <Button variant="destructive" onClick={() => start(run.connection)}>
                <Unplug className="mr-2 h-4 w-4" /> Disconnect
              </Button>
            </>
          )}
          {run.phase === 'running' &&
            (confirmClose ? (
              <>
                <Button variant="outline" onClick={() => setConfirmClose(false)}>
                  Keep watching
                </Button>
                <Button onClick={close}>Close</Button>
              </>
            ) : (
              <Button variant="outline" onClick={() => setConfirmClose(true)}>
                Close
              </Button>
            ))}
          {(run.phase === 'done' || run.phase === 'failed') && <Button onClick={close}>Close</Button>}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

export function ConnectionsPage() {
  const [searchParams, setSearchParams] = useSearchParams();
  // The browser comes back from a connect with the outcome in the query. It stays on the
  // page until dismissed, and leaves the URL so a reload does not repeat it.
  const [outcome, setOutcome] = useState<ReturnOutcome | null>(() => {
    const server = searchParams.get('connection');
    return server
      ? {
          server,
          connected: searchParams.get('connection_status') === 'connected',
          error: searchParams.get('connection_error'),
        }
      : null;
  });
  const [run, setRun] = useState<DisconnectRun | null>(null);
  const [redirecting, setRedirecting] = useState<string | null>(null);
  const { data, isLoading, error } = useQuery(listConnectionsApiV1ConnectionsGetOptions());

  useEffect(() => {
    if (searchParams.has('connection')) setSearchParams({}, { replace: true });
  }, [searchParams, setSearchParams]);

  // Stable order: by name, then slug, whatever the server returns after an update.
  const connections = useMemo(
    () =>
      [...(data ?? [])].sort(
        (a, b) => a.display_name.localeCompare(b.display_name) || a.server.localeCompare(b.server),
      ),
    [data],
  );
  const nameOf = (server: string) => connections.find((c) => c.server === server)?.display_name ?? server;

  const { isAdmin } = useAuth();

  const connect = (connection: UserConnection) => {
    setRedirecting(connection.server);
    window.location.assign(connectUrl(connection.server));
  };

  return (
    <div className="space-y-6 p-4">
      <div>
        <h1 className="text-2xl font-bold tracking-tight">Connections</h1>
        <p className="text-muted-foreground">
          Accounts at other services that Nannos uses on your behalf, in chats and in scheduled jobs.
        </p>
      </div>

      {outcome && <ReturnPanel outcome={outcome} name={nameOf(outcome.server)} onDismiss={() => setOutcome(null)} />}

      {isAdmin && (
        <p className="text-xs text-muted-foreground">
          Listed: the services your groups grant you. Being an administrator doesn't grant tools — grant access on{' '}
          <Link to="/app/admin/mcp-servers" className="underline">
            MCP Servers
          </Link>
          .
        </p>
      )}

      {isLoading ? (
        <TableSkeleton rows={3} columns={4} />
      ) : error ? (
        <div className="rounded-md border border-destructive/40 bg-destructive/5 px-4 py-3 text-sm">
          Could not load your connections: {getErrorMessage(error)}
        </div>
      ) : connections.length === 0 ? (
        <EmptyState
          icon={Plug}
          title="No services to connect"
          description="None of your groups is granted a service that needs your own sign-in. An administrator decides which services you can use."
        />
      ) : (
        <div className="rounded-lg border">
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>Service</TableHead>
                <TableHead>Status</TableHead>
                <TableHead>Connected</TableHead>
                <TableHead>Expires</TableHead>
                <TableHead className="text-right">Actions</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {connections.map((c) => (
                <TableRow key={c.server}>
                  <TableCell>
                    <div className="font-medium">{c.display_name}</div>
                    {c.description && <div className="text-xs text-muted-foreground">{c.description}</div>}
                    {c.available === false && (
                      <div className="text-xs text-amber-700">
                        Not available to you any more — no group of yours is granted it. You can disconnect it.
                      </div>
                    )}
                  </TableCell>
                  <TableCell>
                    <StateBadge state={c.state} />
                  </TableCell>
                  <TableCell className="text-sm text-muted-foreground">{formatDate(c.connected_at)}</TableCell>
                  <TableCell className="text-sm text-muted-foreground">{formatDate(c.expires_hint)}</TableCell>
                  <TableCell className="text-right">
                    <div className="flex justify-end gap-2">
                      {c.state !== 'connected' && c.available !== false && (
                        <Button size="sm" onClick={() => connect(c)} disabled={redirecting !== null}>
                          {redirecting === c.server ? (
                            <Loader2 className="mr-2 h-4 w-4 animate-spin" />
                          ) : (
                            <Plug className="mr-2 h-4 w-4" />
                          )}
                          {c.state === 'expired' ? 'Reconnect' : 'Connect'}
                        </Button>
                      )}
                      {c.state !== 'not_connected' && (
                        <Button
                          size="sm"
                          variant="outline"
                          onClick={() => setRun({ phase: 'confirm', connection: c })}
                          disabled={redirecting !== null}
                        >
                          <Unplug className="mr-2 h-4 w-4" /> Disconnect
                        </Button>
                      )}
                    </div>
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </div>
      )}

      <DisconnectWindow run={run} setRun={setRun} />
    </div>
  );
}
