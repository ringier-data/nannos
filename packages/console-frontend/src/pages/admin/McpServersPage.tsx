import { useEffect, useMemo, useState } from 'react';
import { Link } from 'react-router';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { AlertTriangle, FlaskConical, MoreHorizontal, Plus, ScrollText, Search } from 'lucide-react';
import {
  disableMcpServerContentLoggingApiV1AdminMcpServersNameContentLoggingDeleteMutation,
  enableMcpServerContentLoggingApiV1AdminMcpServersNameContentLoggingPutMutation,
  listMcpServersApiV1AdminMcpServersGetOptions,
  listMcpServersApiV1AdminMcpServersGetQueryKey,
  testMcpServerApiV1AdminMcpServersNameTestPostMutation,
} from '@/api/generated/@tanstack/react-query.gen';
import type { GatewayMcpServer, GatewayMcpServerTestResult } from '@/api/generated';
import { formatApiError } from '@/api/scheduler';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Badge } from '@/components/ui/badge';
import { Alert, AlertDescription } from '@/components/ui/alert';
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuSub,
  DropdownMenuSubContent,
  DropdownMenuSubTrigger,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu';
import { TableRowsSkeleton } from '@/components/skeletons';
import { TableEmptyRow } from '@/components/EmptyState';
import { ConfirmDialog } from '@/components/admin/ConfirmDialog';
import { AddServerWizard } from '@/components/admin/mcp/AddServerWizard';
import { EditServerDialog } from '@/components/admin/mcp/EditServerDialog';
import { RemoveServerWindow } from '@/components/admin/mcp/RemoveServerWindow';
import { ServerAccessDialog } from '@/components/admin/mcp/ServerAccessDialog';
import { TestServerWindow } from '@/components/admin/mcp/TestServerWindow';
import { accessDetail, accessSummary, hasNoAccess, serverLabel } from '@/components/admin/mcp/access';
import { useGatanaServers } from '@/components/admin/mcp/gatanaServers';
import { GATANA_COPY_STAYS, isMoving, movingState, removeItemLabel } from '@/components/admin/mcp/takeover';

type Auth = 'none' | 'shared_key' | 'user_login';

const AUTH_LABEL: Record<Auth, string> = {
  none: 'No sign-in',
  shared_key: 'One shared key',
  user_login: 'Each user signs in',
};

/** "2h 14m left" / "9m left" / "ending"; `now` and `until` in ms. */
function timeLeft(until: number, now: number): string {
  const minutes = Math.ceil((until - now) / 60000);
  if (minutes <= 0) return 'ending';
  const h = Math.floor(minutes / 60);
  const m = minutes % 60;
  return h > 0 ? `${h}h ${m}m left` : `${m}m left`;
}

const CONTENT_LOGGING_HOURS = [1, 4, 24] as const;
type LoggingHours = (typeof CONTENT_LOGGING_HOURS)[number];

/** The end of a server's running content-logging session (ms), else null. */
function loggingUntil(server: GatewayMcpServer, now: number): number | null {
  const until = server.content_logging ? new Date(server.content_logging.until).getTime() : 0;
  return until > now ? until : null;
}

function hostOf(url: string | null | undefined): string {
  try {
    return url ? new URL(url).host : '';
  } catch {
    return url ?? '';
  }
}

type Filter = 'no_access' | 'logging' | 'config';

/** Why nothing can be added here, and how a deployment would allow it. */
const NO_ADMIN_GATEWAY =
  "Servers are managed in Gatana and can't be added here. To add servers from the console, the deployment " +
  'lists the LiteLLM gateway in TOOL_GATEWAYS (for example "gatana,litellm").';

/**
 * The MCP Servers list: every tool server the console manages, who may use it, how users
 * sign in. Adding is a step-by-step wizard; editing, access, testing, content logging and
 * removing each open their own window from the row.
 */
export function McpServersPage() {
  const queryClient = useQueryClient();
  const [adding, setAdding] = useState(false);
  const [editing, setEditing] = useState<GatewayMcpServer | null>(null);
  const [deleting, setDeleting] = useState<GatewayMcpServer | null>(null);
  const [testing, setTesting] = useState<GatewayMcpServer | null>(null);
  const [testResult, setTestResult] = useState<GatewayMcpServerTestResult | null>(null);
  const [testError, setTestError] = useState<string | null>(null);
  const [accessOf, setAccessOf] = useState<GatewayMcpServer | null>(null);
  const [logging, setLogging] = useState<{ server: GatewayMcpServer; hours: LoggingHours } | null>(null);
  const [loggingError, setLoggingError] = useState<string | null>(null);
  const [query, setQuery] = useState('');
  const [filters, setFilters] = useState<Set<Filter>>(new Set());

  const { data, isLoading, error: listError } = useQuery(listMcpServersApiV1AdminMcpServersGetOptions());
  const servers = useMemo(() => data?.servers ?? [], [data]);
  // A clock for the time left of content-logging sessions.
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 30_000);
    return () => window.clearInterval(timer);
  }, []);
  const adminGateways = useMemo(() => (data?.gateways ?? []).filter((g) => g.supports_admin), [data]);
  // A gateway name is shown only when there is a choice to make.
  const severalGateways = (data?.gateways ?? []).length > 1;
  // Gatana's servers, for names served by both (the takeover rule: "Moving to Nannos").
  const gatana = useGatanaServers((data?.gateways ?? []).some((g) => g.name === 'gatana'));
  const moving = (s: GatewayMcpServer) => isMoving(s, gatana.names);
  const noAccess = (s: GatewayMcpServer) => hasNoAccess(s, moving(s));
  const withoutAccess = servers.filter(noAccess);
  const shown = useMemo(() => {
    const q = query.trim().toLowerCase();
    return servers.filter((s) => {
      if (filters.has('no_access') && !hasNoAccess(s, isMoving(s, gatana.names))) return false;
      if (filters.has('logging') && loggingUntil(s, now) === null) return false;
      if (filters.has('config') && s.source !== 'config') return false;
      return (
        !q ||
        s.name.toLowerCase().includes(q) ||
        (s.display_name ?? '').toLowerCase().includes(q) ||
        (s.url ?? '').toLowerCase().includes(q)
      );
    });
  }, [servers, query, filters, now, gatana.names]);
  const toggleFilter = (f: Filter) =>
    setFilters((prev) => {
      const next = new Set(prev);
      if (next.has(f)) next.delete(f);
      else next.add(f);
      return next;
    });

  const refreshList = () =>
    queryClient.invalidateQueries({ queryKey: listMcpServersApiV1AdminMcpServersGetQueryKey() });

  const testMutation = useMutation(testMcpServerApiV1AdminMcpServersNameTestPostMutation());
  const enableLogging = useMutation(enableMcpServerContentLoggingApiV1AdminMcpServersNameContentLoggingPutMutation());
  const disableLogging = useMutation(disableMcpServerContentLoggingApiV1AdminMcpServersNameContentLoggingDeleteMutation());

  const runTest = async (server: GatewayMcpServer) => {
    setTesting(server);
    setTestResult(null);
    setTestError(null);
    try {
      setTestResult(await testMutation.mutateAsync({ path: { name: server.name } }));
    } catch (error) {
      setTestError(formatApiError(error));
    }
  };

  const startLogging = async () => {
    if (!logging) return;
    setLoggingError(null);
    try {
      await enableLogging.mutateAsync({ path: { name: logging.server.name }, body: { hours: logging.hours } });
      setLogging(null);
      refreshList();
    } catch (error) {
      setLoggingError(formatApiError(error));
    }
  };
  const stopLogging = async (server: GatewayMcpServer) => {
    try {
      await disableLogging.mutateAsync({ path: { name: server.name } });
    } finally {
      refreshList();
    }
  };

  return (
    <div className="space-y-6 p-4">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-2xl font-bold tracking-tight">MCP Servers</h1>
          <p className="text-muted-foreground">
            Tool servers your users' agents can call, who may use them, and how they sign in.
          </p>
        </div>
        <span title={data && adminGateways.length === 0 ? NO_ADMIN_GATEWAY : undefined}>
          <Button
            onClick={() => setAdding(true)}
            disabled={adminGateways.length === 0}
            aria-describedby={data && adminGateways.length === 0 ? 'no-admin-gateway' : undefined}
          >
            <Plus className="h-4 w-4 mr-2" />
            Add server
          </Button>
        </span>
      </div>

      {data && (
        <div className="flex flex-wrap items-center gap-2 text-sm text-muted-foreground">
          <span>Gateways:</span>
          {data.gateways.map((g) => (
            <Badge
              key={g.name}
              variant={g.supports_admin ? 'secondary' : 'outline'}
              title={
                g.supports_admin ? 'Servers can be added here' : 'Servers are managed in this gateway, not in the console'
              }
            >
              {g.name}
              {!g.supports_admin && ' (managed there)'}
            </Badge>
          ))}
        </div>
      )}
      {data && adminGateways.length === 0 && (
        <p id="no-admin-gateway" className="text-sm text-muted-foreground" data-testid="no-admin-gateway">
          {NO_ADMIN_GATEWAY}
        </p>
      )}

      {listError && (
        <Alert variant="destructive">
          <AlertDescription>{formatApiError(listError)}</AlertDescription>
        </Alert>
      )}

      {withoutAccess.length > 0 && (
        <Alert className="border-amber-500/50 bg-amber-500/10" data-testid="no-access-banner">
          <AlertTriangle className="h-4 w-4 text-amber-600" />
          <AlertDescription className="flex flex-wrap items-center justify-between gap-2">
            <span>
              {withoutAccess.length === 1
                ? "1 server isn't granted to any group."
                : `${withoutAccess.length} servers aren't granted to any group.`}{' '}
              Nobody can use their tools — administrators included.
            </span>
            {!filters.has('no_access') && (
              <Button size="sm" variant="outline" onClick={() => toggleFilter('no_access')}>
                Show them
              </Button>
            )}
          </AlertDescription>
        </Alert>
      )}

      <div className="flex flex-wrap items-center gap-2">
        <div className="relative min-w-64 flex-1">
          <Search className="absolute left-2.5 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" />
          <Input
            className="pl-8"
            placeholder="Search name or URL…"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            aria-label="Search servers"
          />
        </div>
        {(
          [
            ['no_access', `Without access (${withoutAccess.length})`],
            ['logging', `Logging content (${servers.filter((s) => loggingUntil(s, now) !== null).length})`],
            ['config', 'Config file'],
          ] as Array<[Filter, string]>
        ).map(([f, text]) => (
          <Button
            key={f}
            size="sm"
            variant={filters.has(f) ? 'default' : 'outline'}
            onClick={() => toggleFilter(f)}
            aria-pressed={filters.has(f)}
          >
            {text}
          </Button>
        ))}
      </div>

      <div className="border rounded-lg">
        <Table>
          <TableHeader>
            <TableRow>
              <TableHead>Server</TableHead>
              <TableHead>Access</TableHead>
              <TableHead>Sign-in</TableHead>
              <TableHead className="w-36"></TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {isLoading ? (
              <TableRowsSkeleton columns={4} />
            ) : servers.length === 0 ? (
              adminGateways.length === 0 ? (
                <TableEmptyRow
                  colSpan={4}
                  title="Servers are managed in Gatana"
                  description={NO_ADMIN_GATEWAY}
                />
              ) : (
                <TableEmptyRow
                  colSpan={4}
                  title="No tool servers yet"
                  description="Add a server by its URL — Nannos finds out how to connect and sign in."
                />
              )
            ) : shown.length === 0 ? (
              <TableEmptyRow colSpan={4} title="No server matches" />
            ) : (
              shown.map((server) => {
                const until = loggingUntil(server, now);
                const fromFile = server.source === 'config';
                const isMovingRow = moving(server);
                return (
                  <TableRow key={`${server.gateway}/${server.name}`} data-testid={`server-row-${server.name}`}>
                    <TableCell>
                      <div className="flex flex-wrap items-center gap-2">
                        <Link to={`/app/admin/mcp-servers/${server.name}`} className="font-medium hover:underline">
                          {serverLabel(server)}
                        </Link>
                        {fromFile && (
                          <Badge variant="outline" title="Defined in the gateway's configuration file">
                            config file
                          </Badge>
                        )}
                        {severalGateways && <Badge variant="secondary">{server.gateway}</Badge>}
                        {isMovingRow && (
                          <Badge
                            variant="outline"
                            className="border-amber-500 text-amber-700"
                            title={GATANA_COPY_STAYS}
                            data-testid="moving-badge"
                          >
                            Moving to Nannos
                          </Badge>
                        )}
                        {until !== null && (
                          <Badge
                            variant="destructive"
                            title={`Arguments and results are logged with personal data masked, until ${new Date(
                              until,
                            ).toLocaleString()}${
                              server.content_logging?.enabled_by_name
                                ? `, switched on by ${server.content_logging.enabled_by_name}`
                                : ''
                            }`}
                          >
                            <ScrollText className="h-3 w-3 mr-1" />
                            Logging content · {timeLeft(until, now)}
                          </Badge>
                        )}
                      </div>
                      <div className="text-xs text-muted-foreground">
                        <code>{server.name}</code>
                        {server.url && ` · ${hostOf(server.url)}`}
                      </div>
                      {server.description && <p className="text-xs text-muted-foreground mt-0.5">{server.description}</p>}
                    </TableCell>
                    <TableCell>
                      {isMovingRow ? (
                        <div className="space-y-0.5" data-testid="moving-state">
                          <span className="text-sm" title={accessDetail(server, true)}>
                            {movingState(server)}
                          </span>
                          <p className="text-xs text-muted-foreground">{GATANA_COPY_STAYS}</p>
                        </div>
                      ) : hasNoAccess(server) ? (
                        <Badge
                          variant="outline"
                          className="border-amber-500 text-amber-700"
                          title={accessDetail(server)}
                          data-testid="no-access"
                        >
                          No access
                        </Badge>
                      ) : (
                        <span className="text-sm" title={accessDetail(server)}>
                          {accessSummary(server)}
                        </span>
                      )}
                    </TableCell>
                    <TableCell>
                      <div className="text-sm">{AUTH_LABEL[server.auth]}</div>
                      {server.auth === 'shared_key' && (server.shared_header_names ?? []).length > 0 && (
                        <div className="text-xs text-muted-foreground">{(server.shared_header_names ?? []).join(', ')}</div>
                      )}
                      {server.login && (
                        <div className="text-xs text-muted-foreground">
                          {server.login.auth_mode === 'mcp_oauth' ? 'Automatic registration' : 'Own OAuth app'}
                          {!server.login.revocation_url && server.login.auth_mode === 'preregistered' && (
                            <span
                              className="text-amber-700"
                              title="Without a revocation URL, Nannos can't revoke a user's access at the provider."
                            >
                              {' '}
                              · no revocation URL
                            </span>
                          )}
                        </div>
                      )}
                    </TableCell>
                    <TableCell>
                      <div className="flex items-center justify-end gap-1">
                        <Button variant="outline" size="sm" onClick={() => void runTest(server)}>
                          <FlaskConical className="h-4 w-4 mr-1" />
                          Test
                        </Button>
                        <DropdownMenu>
                          <DropdownMenuTrigger asChild>
                            <Button variant="ghost" size="icon" className="h-8 w-8" aria-label={`More for ${serverLabel(server)}`}>
                              <MoreHorizontal className="h-4 w-4" />
                            </Button>
                          </DropdownMenuTrigger>
                          <DropdownMenuContent align="end">
                            <DropdownMenuItem
                              disabled={fromFile}
                              title={fromFile ? "Defined in the gateway's configuration file — change it there." : undefined}
                              onSelect={() => setEditing(server)}
                            >
                              Edit details and sign-in
                            </DropdownMenuItem>
                            <DropdownMenuItem onSelect={() => setAccessOf(server)}>Manage access</DropdownMenuItem>
                            {server.content_logging_supported &&
                              (until !== null ? (
                                <DropdownMenuItem onSelect={() => void stopLogging(server)}>Stop logging</DropdownMenuItem>
                              ) : (
                                <DropdownMenuSub>
                                  <DropdownMenuSubTrigger>Log tool content…</DropdownMenuSubTrigger>
                                  <DropdownMenuSubContent>
                                    {CONTENT_LOGGING_HOURS.map((hours) => (
                                      <DropdownMenuItem
                                        key={hours}
                                        onSelect={() => {
                                          setLoggingError(null);
                                          setLogging({ server, hours });
                                        }}
                                      >
                                        For {hours} hour{hours === 1 ? '' : 's'}
                                      </DropdownMenuItem>
                                    ))}
                                  </DropdownMenuSubContent>
                                </DropdownMenuSub>
                              ))}
                            <DropdownMenuSeparator />
                            <DropdownMenuItem
                              disabled={fromFile}
                              className="text-destructive focus:text-destructive"
                              onSelect={() => setDeleting(server)}
                            >
                              {removeItemLabel(isMovingRow)}
                            </DropdownMenuItem>
                          </DropdownMenuContent>
                        </DropdownMenu>
                      </div>
                    </TableCell>
                  </TableRow>
                );
              })
            )}
          </TableBody>
        </Table>
      </div>

      <AddServerWizard
        open={adding}
        gateways={adminGateways.map((g) => g.name)}
        existingNames={servers.map((s) => s.name)}
        gatanaNames={gatana.names}
        onClose={() => setAdding(false)}
        onAdded={refreshList}
      />

      {editing && (
        <EditServerDialog
          key={editing.name}
          server={editing}
          onClose={() => setEditing(null)}
          onSaved={refreshList}
        />
      )}

      {/* Test: a persistent window with progress and results; closed only by the admin. */}
      <TestServerWindow
        server={testing}
        moving={testing ? moving(testing) : false}
        result={testResult}
        error={testError}
        running={testMutation.isPending}
        onRunAgain={() => testing && void runTest(testing)}
        onClose={() => setTesting(null)}
        onGrantAccess={() => {
          const server = testing;
          setTesting(null);
          setAccessOf(server);
        }}
      />

      {accessOf && (
        <ServerAccessDialog
          key={accessOf.name}
          server={accessOf}
          moving={moving(accessOf)}
          onClose={() => setAccessOf(null)}
          onSaved={refreshList}
        />
      )}

      {deleting && (
        <RemoveServerWindow key={deleting.name} server={deleting} onClose={() => setDeleting(null)} onRemoved={refreshList} />
      )}

      {logging && (
        <ConfirmDialog
          open
          onOpenChange={(open) => !open && !enableLogging.isPending && setLogging(null)}
          title={`Log ${serverLabel(logging.server)}'s tool content?`}
          description={
            `Log ${serverLabel(logging.server)}'s tool arguments and results, with personal data and secrets ` +
            `masked, for ${logging.hours} hour${logging.hours === 1 ? '' : 's'}? It stops by itself and is ` +
            'recorded in the audit log.'
          }
          confirmLabel="Start logging"
          onConfirm={() => void startLogging()}
          isLoading={enableLogging.isPending}
          error={loggingError}
        />
      )}
    </div>
  );
}
