import { useEffect, useMemo, useState } from 'react';
import { Link, useNavigate, useParams } from 'react-router';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { AlertTriangle, ArrowLeft, FlaskConical, Info, Loader2, MoreHorizontal, RefreshCw, ScrollText, Search } from 'lucide-react';
import {
  disableMcpServerContentLoggingApiV1AdminMcpServersNameContentLoggingDeleteMutation,
  enableMcpServerContentLoggingApiV1AdminMcpServersNameContentLoggingPutMutation,
  getMcpServerApiV1AdminMcpServersNameGetOptions,
  getMcpServerApiV1AdminMcpServersNameGetQueryKey,
  getMcpServerToolsApiV1AdminMcpServersNameToolsGetOptions,
  getMcpServerToolsApiV1AdminMcpServersNameToolsGetQueryKey,
  listMcpServersApiV1AdminMcpServersGetOptions,
  listMcpServersApiV1AdminMcpServersGetQueryKey,
  resetConnectionServerRegistrationApiV1AdminConnectionServersServerPkResetRegistrationPostMutation,
  testMcpServerApiV1AdminMcpServersNameTestPostMutation,
} from '@/api/generated/@tanstack/react-query.gen';
import type { GatewayMcpServer, GatewayMcpServerTestResult } from '@/api/generated';
import { formatApiError } from '@/api/scheduler';
import { Alert, AlertDescription } from '@/components/ui/alert';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import { Input } from '@/components/ui/input';
import { ScrollArea } from '@/components/ui/scroll-area';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu';
import { ConfirmDialog } from '@/components/admin/ConfirmDialog';
import { EditServerDialog } from '@/components/admin/mcp/EditServerDialog';
import { RemoveServerWindow } from '@/components/admin/mcp/RemoveServerWindow';
import { ServerAccessEditor } from '@/components/admin/mcp/ServerAccessEditor';
import { TestServerWindow } from '@/components/admin/mcp/TestServerWindow';
import { hasNoAccess, serverLabel } from '@/components/admin/mcp/access';
import { useGatanaServers } from '@/components/admin/mcp/gatanaServers';
import {
  GATANA_COPY_STAYS,
  isMoving,
  movingConfirmation,
  movingState,
  removeItemLabel,
  type MovingConfirmation,
} from '@/components/admin/mcp/takeover';
import { applyGrantChanges, draftsOf, type GrantDrafts } from '@/components/admin/mcp/grants';

const SIGN_IN = { none: 'No sign-in', shared_key: 'One shared key', user_login: 'Each user signs in' } as const;
const HOURS = [1, 4, 24] as const;

function ago(when: string | null | undefined, now: number): string {
  if (!when) return 'never';
  const minutes = Math.round((now - new Date(when).getTime()) / 60000);
  if (minutes < 1) return 'just now';
  if (minutes < 60) return `${minutes} min ago`;
  const hours = Math.round(minutes / 60);
  return hours < 48 ? `${hours} h ago` : new Date(when).toLocaleDateString();
}

/**
 * One tool server: who may use it (changes are written at once), how users sign in, its
 * tools as last listed (with which groups get each), and debug logging of its tool content.
 */
export function McpServerDetailPage() {
  const { name = '' } = useParams();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const serverQuery = useQuery(getMcpServerApiV1AdminMcpServersNameGetOptions({ path: { name } }));
  const listQuery = useQuery(listMcpServersApiV1AdminMcpServersGetOptions());
  const toolsQuery = useQuery(getMcpServerToolsApiV1AdminMcpServersNameToolsGetOptions({ path: { name } }));
  const server = serverQuery.data;
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const t = window.setInterval(() => setNow(Date.now()), 30_000);
    return () => window.clearInterval(t);
  }, []);

  const [accessError, setAccessError] = useState<string | null>(null);
  const [writing, setWriting] = useState(false);
  const [editing, setEditing] = useState(false);
  const [removing, setRemoving] = useState(false);
  const [removed, setRemoved] = useState(false);
  const [testing, setTesting] = useState(false);
  const [testResult, setTestResult] = useState<GatewayMcpServerTestResult | null>(null);
  const [testError, setTestError] = useState<string | null>(null);
  const [logHours, setLogHours] = useState<(typeof HOURS)[number] | null>(null);
  const [logError, setLogError] = useState<string | null>(null);
  const [toolQuery, setToolQuery] = useState('');
  const [confirmAccess, setConfirmAccess] = useState<{ ask: MovingConfirmation; next: GrantDrafts } | null>(null);
  const gatana = useGatanaServers(listQuery.data ? listQuery.data.gateways.some((g) => g.name === 'gatana') : undefined);

  const test = useMutation(testMcpServerApiV1AdminMcpServersNameTestPostMutation());
  const reset = useMutation(resetConnectionServerRegistrationApiV1AdminConnectionServersServerPkResetRegistrationPostMutation());
  const [resetting, setResetting] = useState(false);
  const [resetError, setResetError] = useState<string | null>(null);
  const [resetDone, setResetDone] = useState<string | null>(null);
  const enable = useMutation(enableMcpServerContentLoggingApiV1AdminMcpServersNameContentLoggingPutMutation());
  const disable = useMutation(disableMcpServerContentLoggingApiV1AdminMcpServersNameContentLoggingDeleteMutation());

  const refresh = async () => {
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: getMcpServerApiV1AdminMcpServersNameGetQueryKey({ path: { name } }) }),
      queryClient.invalidateQueries({ queryKey: listMcpServersApiV1AdminMcpServersGetQueryKey() }),
      queryClient.invalidateQueries({ queryKey: getMcpServerToolsApiV1AdminMcpServersNameToolsGetQueryKey({ path: { name } }) }),
    ]);
  };

  const tools = useMemo(() => toolsQuery.data?.tools ?? [], [toolsQuery.data]);
  const shownTools = useMemo(() => {
    const q = toolQuery.trim().toLowerCase();
    return q ? tools.filter((t) => t.name.toLowerCase().includes(q) || (t.description ?? '').toLowerCase().includes(q)) : tools;
  }, [tools, toolQuery]);

  if (serverQuery.isLoading) {
    return (
      <div className="flex justify-center p-12">
        <Loader2 className="h-6 w-6 animate-spin" />
      </div>
    );
  }
  if (!server) {
    return (
      <div className="space-y-4 p-4">
        <Link to="/app/admin/mcp-servers" className="inline-flex items-center gap-1 text-sm text-muted-foreground">
          <ArrowLeft className="h-4 w-4" /> MCP Servers
        </Link>
        <Alert variant="destructive">
          <AlertDescription>{serverQuery.error ? formatApiError(serverQuery.error) : `No server "${name}".`}</AlertDescription>
        </Alert>
      </div>
    );
  }

  const label = serverLabel(server);
  const fromFile = server.source === 'config';
  const severalGateways = (listQuery.data?.gateways ?? []).length > 1;
  const until = server.content_logging ? new Date(server.content_logging.until).getTime() : 0;
  const logging = until > now;
  const grantsForTool = (tool: string) =>
    (server.grants ?? []).filter((g) => g.tools === null || g.tools === undefined || g.tools.includes(tool)).length;

  const moving = isMoving(server, gatana.names);

  // Access on this page is written as it is changed, one grant at a time. On a moving server
  // a removal (members fall back to Gatana's copy) and a grant of per-user sign-in (members
  // sign in again here) are confirmed first.
  const changeAccess = async (next: GrantDrafts, confirmed = false) => {
    const ask = confirmed ? null : movingConfirmation(server, moving, draftsOf(server), next, gatana.state);
    if (ask) {
      setConfirmAccess({ ask, next });
      return;
    }
    setConfirmAccess(null);
    setAccessError(null);
    setWriting(true);
    try {
      const failed = (await applyGrantChanges(server.name, draftsOf(server), next)).filter((r) => r.error);
      if (failed.length) setAccessError(failed.map((r) => `${r.group}: ${r.error}`).join('; '));
    } finally {
      setWriting(false);
      await refresh();
    }
  };

  const runTest = async () => {
    setTesting(true);
    setTestResult(null);
    setTestError(null);
    try {
      setTestResult(await test.mutateAsync({ path: { name } }));
    } catch (e) {
      setTestError(formatApiError(e));
    }
    await refresh();
  };

  return (
    <div className="space-y-6 p-4">
      <Link to="/app/admin/mcp-servers" className="inline-flex items-center gap-1 text-sm text-muted-foreground hover:text-foreground">
        <ArrowLeft className="h-4 w-4" /> MCP Servers
      </Link>

      <div className="flex flex-wrap items-start justify-between gap-4">
        <div className="space-y-1">
          <div className="flex flex-wrap items-center gap-2">
            <h1 className="text-2xl font-bold tracking-tight">{label}</h1>
            <Badge variant="outline">{SIGN_IN[server.auth]}</Badge>
            {fromFile && <Badge variant="outline">config file</Badge>}
            {logging && (
              <Badge variant="destructive">
                <ScrollText className="h-3 w-3 mr-1" /> Logging content
              </Badge>
            )}
          </div>
          <p className="text-sm text-muted-foreground">
            <code>{server.name}</code> · {server.url} · {server.transport?.toUpperCase()}
            {severalGateways ? ` · ${server.gateway}` : ''}
          </p>
          {server.description && <p className="text-sm">{server.description}</p>}
        </div>
        <div className="flex items-center gap-2">
          <Button variant="outline" onClick={() => void runTest()}>
            <FlaskConical className="h-4 w-4 mr-1" /> Test
          </Button>
          <Button
            variant="outline"
            disabled={fromFile}
            title={fromFile ? "Defined in the gateway's configuration file — change it there." : undefined}
            onClick={() => setEditing(true)}
          >
            Edit details
          </Button>
          <DropdownMenu>
            <DropdownMenuTrigger asChild>
              <Button variant="ghost" size="icon" aria-label="More">
                <MoreHorizontal className="h-4 w-4" />
              </Button>
            </DropdownMenuTrigger>
            <DropdownMenuContent align="end">
              <DropdownMenuItem disabled={fromFile} className="text-destructive focus:text-destructive" onSelect={() => setRemoving(true)}>
                {removeItemLabel(moving)}
              </DropdownMenuItem>
            </DropdownMenuContent>
          </DropdownMenu>
        </div>
      </div>

      {moving && (
        <Alert className="border-amber-500/50 bg-amber-500/10" data-testid="moving-card">
          <Info className="h-4 w-4 text-amber-600" />
          <AlertDescription>
            <span className="font-medium">Moving to Nannos.</span> Gatana also serves {server.name}; in this environment
            this copy serves the groups granted it here. {movingState(server)} {GATANA_COPY_STAYS}
          </AlertDescription>
        </Alert>
      )}

      {hasNoAccess(server, moving) && (
        <Alert className="border-amber-500/50 bg-amber-500/10">
          <AlertTriangle className="h-4 w-4 text-amber-600" />
          <AlertDescription>
            No access — no group is granted {label}, so its tools appear for nobody, administrators included.
          </AlertDescription>
        </Alert>
      )}

      <Card>
        <CardHeader>
          <CardTitle>Access</CardTitle>
          <CardDescription>Changes are saved as you make them and apply within seconds.</CardDescription>
        </CardHeader>
        <CardContent className="space-y-2">
          {accessError && (
            <Alert variant="destructive">
              <AlertDescription>{accessError}</AlertDescription>
            </Alert>
          )}
          <ServerAccessEditor
            value={draftsOf(server)}
            onChange={(next) => void changeAccess(next)}
            serverName={server.name}
            serverLabel={label}
            totalTools={tools.length || null}
            disabled={writing}
          />
        </CardContent>
      </Card>

      <Card>
        <CardHeader className="flex flex-row items-start justify-between gap-4">
          <div className="space-y-1.5">
            <CardTitle>Sign-in</CardTitle>
            <CardDescription>
              {SIGN_IN[server.auth]}
              {server.login &&
                ` · ${server.login.auth_mode === 'mcp_oauth' ? 'automatic registration' : 'own OAuth app'}` +
                  ((server.login.scopes ?? []).length ? ` · scopes ${(server.login.scopes ?? []).join(' ')}` : '')}
              {server.auth === 'shared_key' && (server.shared_header_names ?? []).length > 0 &&
                ` · ${(server.shared_header_names ?? []).join(', ')}`}
            </CardDescription>
          </div>
          <Button variant="outline" size="sm" disabled={fromFile} onClick={() => setEditing(true)}>
            Edit sign-in
          </Button>
        </CardHeader>
        {server.login && (
          <CardContent className="text-sm">
            {server.login.connected_users} connected · {server.login.expired_users} expired
            {!server.login.revocation_url && server.login.auth_mode === 'preregistered' && (
              <p className="mt-1 text-xs text-amber-700">
                Without a revocation URL, Nannos can't revoke a user's access at the provider when they disconnect or
                when you remove the server.
              </p>
            )}
            {server.login.auth_mode === 'mcp_oauth' && !server.login.client_id && (
              <div className="mt-2 flex flex-wrap items-center gap-2">
                <Button variant="outline" size="sm" disabled={fromFile} onClick={() => setResetting(true)}>
                  Reset registration
                </Button>
                <span className="text-xs text-muted-foreground">
                  {resetDone ?? 'Registers Nannos with the server again on the next connect.'}
                </span>
              </div>
            )}
          </CardContent>
        )}
      </Card>

      <Card>
        <CardHeader className="flex flex-row items-start justify-between gap-4">
          <div className="space-y-1.5">
            <CardTitle>Tools</CardTitle>
            <CardDescription>
              {tools.length} tools · listed {ago(toolsQuery.data?.listed_at, now)}
            </CardDescription>
          </div>
          <Button variant="ghost" size="sm" onClick={() => void runTest()} disabled={test.isPending} aria-label="List again">
            <RefreshCw className={test.isPending ? 'h-4 w-4 animate-spin' : 'h-4 w-4'} />
          </Button>
        </CardHeader>
        <CardContent className="space-y-2">
          {tools.length === 0 ? (
            <p className="text-sm text-muted-foreground">Not listed yet — press ↻ to list its tools.</p>
          ) : (
            <>
              <div className="relative">
                <Search className="absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-muted-foreground" />
                <Input className="h-8 pl-8 text-sm" placeholder="Search tools…" value={toolQuery} onChange={(e) => setToolQuery(e.target.value)} />
              </div>
              <ScrollArea className="h-80 rounded-md border [&_[data-slot=scroll-area-viewport]>div]:!block">
                <ul className="divide-y">
                  {shownTools.map((tool) => {
                    const n = grantsForTool(tool.name);
                    return (
                      <li key={tool.name} className="flex items-start justify-between gap-2 px-3 py-1.5">
                        <div className="min-w-0">
                          <code className="text-xs">{tool.name}</code>
                          {tool.description && (
                            <span className="block line-clamp-2 break-words text-xs text-muted-foreground" title={tool.description}>
                              {tool.description}
                            </span>
                          )}
                        </div>
                        <span className={n ? 'shrink-0 text-xs text-muted-foreground' : 'shrink-0 text-xs text-amber-700'}>
                          {n ? `granted to ${n} group${n === 1 ? '' : 's'}` : 'no group'}
                        </span>
                      </li>
                    );
                  })}
                </ul>
              </ScrollArea>
            </>
          )}
        </CardContent>
      </Card>

      {server.content_logging_supported && (
        <Card>
          <CardHeader>
            <CardTitle>Debug logging</CardTitle>
            <CardDescription>
              {logging
                ? `Logging arguments and results, personal data masked, until ${new Date(until).toLocaleTimeString()}` +
                  (server.content_logging?.enabled_by_name ? ` — switched on by ${server.content_logging.enabled_by_name}` : '')
                : 'Metadata only: who called which tool, when, and how it ended.'}
            </CardDescription>
          </CardHeader>
          <CardContent className="flex flex-wrap gap-2">
            {logging ? (
              <Button
                variant="outline"
                size="sm"
                disabled={disable.isPending}
                onClick={() => void disable.mutateAsync({ path: { name } }).finally(() => void refresh())}
              >
                Stop now
              </Button>
            ) : (
              HOURS.map((h) => (
                <Button key={h} variant="outline" size="sm" onClick={() => setLogHours(h)}>
                  Log tool content for {h}h
                </Button>
              ))
            )}
          </CardContent>
        </Card>
      )}

      <TestServerWindow
        server={testing ? server : null}
        moving={moving}
        result={testResult}
        error={testError}
        running={test.isPending}
        onRunAgain={() => void runTest()}
        onClose={() => setTesting(false)}
      />
      {editing && (
        <EditServerDialog
          key={server.name}
          server={server}
          onClose={() => setEditing(false)}
          onSaved={() => void refresh()}
        />
      )}
      {removing && (
        <RemoveServerWindow
          key={server.name}
          server={server as GatewayMcpServer}
          moving={moving}
          gatana={gatana.state}
          onClose={() => {
            setRemoving(false);
            if (removed) navigate('/app/admin/mcp-servers');
          }}
          onRemoved={(gone) => {
            void queryClient.invalidateQueries({ queryKey: listMcpServersApiV1AdminMcpServersGetQueryKey() });
            if (gone) setRemoved(true);
            else void refresh();
          }}
        />
      )}
      {resetting && server.login && (
        <ConfirmDialog
          open
          onOpenChange={(o) => !o && !reset.isPending && setResetting(false)}
          title={`Reset ${label}'s registration?`}
          description={
            'Nannos forgets the client it registered with this server and registers a new one on the next connect. ' +
            `The ${server.login.connected_users} connected user(s) may have to connect again. Use it when connecting ` +
            'fails although the server is set up correctly, or the registered client may have leaked.'
          }
          confirmLabel="Reset registration"
          isLoading={reset.isPending}
          error={resetError}
          onConfirm={() => {
            setResetError(null);
            void reset
              .mutateAsync({ path: { server_pk: server.login!.connection_server_id } })
              .then(
                (result) => {
                  setResetting(false);
                  setResetDone(
                    result.had_registration
                      ? 'Registration reset: the next connect registers again.'
                      : 'There was no registration to reset.'
                  );
                },
                (e) => setResetError(formatApiError(e))
              )
              .finally(() => void refresh());
          }}
        />
      )}
      {logHours && (
        <ConfirmDialog
          open
          onOpenChange={(o) => !o && !enable.isPending && setLogHours(null)}
          title={`Log ${label}'s tool content?`}
          description={`Log ${label}'s tool arguments and results, with personal data and secrets masked, for ${logHours} hour${
            logHours === 1 ? '' : 's'
          }? It stops by itself and is recorded in the audit log.`}
          confirmLabel="Start logging"
          isLoading={enable.isPending}
          error={logError}
          onConfirm={() => {
            setLogError(null);
            void enable
              .mutateAsync({ path: { name }, body: { hours: logHours } })
              .then(() => setLogHours(null), (e) => setLogError(formatApiError(e)))
              .finally(() => void refresh());
          }}
        />
      )}
      {confirmAccess && (
        <ConfirmDialog
          open
          onOpenChange={(o) => !o && setConfirmAccess(null)}
          title={confirmAccess.ask.title}
          description={confirmAccess.ask.description}
          confirmLabel={confirmAccess.ask.confirmLabel}
          onConfirm={() => void changeAccess(confirmAccess.next, true)}
        />
      )}
    </div>
  );
}
