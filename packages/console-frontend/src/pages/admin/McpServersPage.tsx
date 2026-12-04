import { useEffect, useMemo, useState } from 'react';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import {
  AlertTriangle,
  FlaskConical,
  Loader2,
  MoreHorizontal,
  Plus,
  ScrollText,
  Search,
} from 'lucide-react';
import {
  createMcpServerApiV1AdminMcpServersPostMutation,
  deleteMcpServerApiV1AdminMcpServersNameDeleteMutation,
  disableMcpServerContentLoggingApiV1AdminMcpServersNameContentLoggingDeleteMutation,
  enableMcpServerContentLoggingApiV1AdminMcpServersNameContentLoggingPutMutation,
  discoverMcpServerApiV1AdminMcpServersDiscoverPostMutation,
  listMcpServersApiV1AdminMcpServersGetOptions,
  listMcpServersApiV1AdminMcpServersGetQueryKey,
  testMcpServerApiV1AdminMcpServersNameTestPostMutation,
  updateMcpServerApiV1AdminMcpServersNamePatchMutation,
} from '@/api/generated/@tanstack/react-query.gen';
import type {
  AuthModeEnum,
  GatewayMcpServer,
  GatewayMcpServerCreate,
  GatewayMcpServerDiscovery,
  GatewayMcpServerGrant,
  GatewayMcpServerLogin,
  GatewayMcpServerTestResult,
  GatewayMcpServerUpdate,
  TokenEndpointAuthMethodEnum,
} from '@/api/generated';
import { formatApiError } from '@/api/scheduler';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { Textarea } from '@/components/ui/textarea';
import { Badge } from '@/components/ui/badge';
import { Checkbox } from '@/components/ui/checkbox';
import { Alert, AlertDescription } from '@/components/ui/alert';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';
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
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { ConfirmDialog } from '@/components/admin/ConfirmDialog';
import { DiscoveryResult } from '@/components/admin/mcp/DiscoveryResult';
import { RedirectUri } from '@/components/admin/mcp/RedirectUri';
import { ServerAccessDialog } from '@/components/admin/mcp/ServerAccessDialog';
import { ServerGroupsSection, type GrantDrafts } from '@/components/admin/mcp/ServerGroupsSection';
import { TestServerWindow } from '@/components/admin/mcp/TestServerWindow';
import { accessDetail, accessSummary, hasNoAccess, serverLabel } from '@/components/admin/mcp/access';
import { applyGrantChanges, draftsOf, draftsProblem } from '@/components/admin/mcp/grants';

type Auth = 'none' | 'shared_key' | 'user_login';
type Transport = 'http' | 'sse';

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

/** "Header-Name: value" per line; blank lines dropped. Null when a line has no name. */
function parseSharedHeaders(text: string): Record<string, string> | null {
  const headers: Record<string, string> = {};
  for (const raw of text.split('\n')) {
    const line = raw.trim();
    if (!line) continue;
    const colon = line.indexOf(':');
    if (colon <= 0) return null;
    headers[line.slice(0, colon).trim()] = line.slice(colon + 1).trim();
  }
  return headers;
}

/** Space- or comma-separated tokens, de-duplicated. */
function splitTokens(value: string): string[] {
  return Array.from(new Set(value.split(/[\s,]+/).map((t) => t.trim()).filter(Boolean)));
}

interface FormState {
  gateway: string;
  name: string;
  displayName: string;
  description: string;
  url: string;
  transport: Transport;
  auth: Auth;
  /** Write-only: empty on edit keeps the stored headers. */
  sharedHeaders: string;
  loginMode: AuthModeEnum;
  resourceUrl: string;
  clientId: string;
  /** Write-only: empty on edit keeps the stored secret. */
  clientSecret: string;
  authorizeUrl: string;
  tokenUrl: string;
  revocationUrl: string;
  tokenAuthMethod: TokenEndpointAuthMethodEnum | 'default';
  scopes: string;
  /** Who may use it. Sent with a new server; for an existing one, written per grant. */
  grants: GrantDrafts;
}

function emptyForm(gateway: string): FormState {
  return {
    gateway,
    name: '',
    displayName: '',
    description: '',
    url: '',
    transport: 'http',
    auth: 'none',
    sharedHeaders: '',
    loginMode: 'preregistered',
    resourceUrl: '',
    clientId: '',
    clientSecret: '',
    authorizeUrl: '',
    tokenUrl: '',
    revocationUrl: '',
    tokenAuthMethod: 'default',
    scopes: '',
    grants: {},
  };
}

function formFrom(server: GatewayMcpServer): FormState {
  const login = server.login;
  return {
    ...emptyForm(server.gateway),
    name: server.name,
    displayName: server.display_name ?? '',
    description: server.description ?? '',
    url: server.url ?? '',
    transport: server.transport === 'sse' ? 'sse' : 'http',
    auth: server.auth,
    loginMode: login?.auth_mode ?? 'preregistered',
    resourceUrl: login?.resource_url ?? '',
    clientId: login?.client_id ?? '',
    authorizeUrl: login?.authorize_url ?? '',
    tokenUrl: login?.token_url ?? '',
    revocationUrl: login?.revocation_url ?? '',
    // An mcp_oauth login's stored method belongs to its discovered registration: when the
    // admin switches to a pre-registered client, it should not reappear as "None".
    tokenAuthMethod:
      login && login.auth_mode === 'preregistered' ? (login.token_endpoint_auth_method ?? 'default') : 'default',
    scopes: (login?.scopes ?? []).join(' '),
    grants: draftsOf(server),
  };
}

function loginBody(form: FormState, editing: GatewayMcpServer | null): GatewayMcpServerLogin {
  const body: GatewayMcpServerLogin = {
    auth_mode: form.loginMode,
    resource_url: form.resourceUrl.trim() || null,
    client_id: form.clientId.trim() || null,
    authorize_url: form.authorizeUrl.trim() || null,
    token_url: form.tokenUrl.trim() || null,
    revocation_url: form.revocationUrl.trim() || null,
    token_endpoint_auth_method: form.tokenAuthMethod === 'default' ? null : form.tokenAuthMethod,
    scopes: splitTokens(form.scopes),
  };
  // Write-only: left empty while editing keeps the stored secret.
  if (form.clientSecret || !editing?.login) body.client_secret = form.clientSecret || null;
  return body;
}

function grantsBody(form: FormState): GatewayMcpServerGrant[] {
  return Object.entries(form.grants).map(([id, g]) => ({ group_id: Number(id), tools: g.tools }));
}

export function McpServersPage() {
  const queryClient = useQueryClient();
  const [formOpen, setFormOpen] = useState(false);
  const [editing, setEditing] = useState<GatewayMcpServer | null>(null);
  const [form, setForm] = useState<FormState>(emptyForm('litellm'));
  const [formError, setFormError] = useState<string | null>(null);
  const [discovery, setDiscovery] = useState<GatewayMcpServerDiscovery | null>(null);
  const [discoveryError, setDiscoveryError] = useState<string | null>(null);
  const [needsConfirm, setNeedsConfirm] = useState(false);
  const [confirmReconnect, setConfirmReconnect] = useState(false);
  const [deleting, setDeleting] = useState<GatewayMcpServer | null>(null);
  const [deleteError, setDeleteError] = useState<string | null>(null);
  const [testing, setTesting] = useState<GatewayMcpServer | null>(null);
  const [testResult, setTestResult] = useState<GatewayMcpServerTestResult | null>(null);
  const [testError, setTestError] = useState<string | null>(null);
  const [accessOf, setAccessOf] = useState<GatewayMcpServer | null>(null);
  const [logging, setLogging] = useState<{ server: GatewayMcpServer; hours: LoggingHours } | null>(null);
  const [loggingError, setLoggingError] = useState<string | null>(null);
  const [query, setQuery] = useState('');
  const [filters, setFilters] = useState<Set<Filter>>(new Set());
  const [formTools, setFormTools] = useState<GatewayMcpServerTestResult | null>(null);

  const { data, isLoading, error: listError } = useQuery(listMcpServersApiV1AdminMcpServersGetOptions());
  const servers = useMemo(() => data?.servers ?? [], [data]);
  // A clock for the time left of content-logging sessions; a session that ran out is
  // re-read so the page shows "Metadata only" again without a reload.
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 30_000);
    return () => window.clearInterval(timer);
  }, []);
  const adminGateways = useMemo(() => (data?.gateways ?? []).filter((g) => g.supports_admin), [data]);
  // A gateway name is shown only when there is a choice to make.
  const severalGateways = (data?.gateways ?? []).length > 1;
  const redirectTemplate = data?.redirect_uri_template ?? '';
  const withoutAccess = servers.filter(hasNoAccess);
  const shown = useMemo(() => {
    const q = query.trim().toLowerCase();
    return servers.filter((s) => {
      if (filters.has('no_access') && !hasNoAccess(s)) return false;
      if (filters.has('logging') && loggingUntil(s, now) === null) return false;
      if (filters.has('config') && s.source !== 'config') return false;
      return (
        !q ||
        s.name.toLowerCase().includes(q) ||
        (s.display_name ?? '').toLowerCase().includes(q) ||
        (s.url ?? '').toLowerCase().includes(q)
      );
    });
  }, [servers, query, filters, now]);
  const toggleFilter = (f: Filter) =>
    setFilters((prev) => {
      const next = new Set(prev);
      if (next.has(f)) next.delete(f);
      else next.add(f);
      return next;
    });

  const refreshList = () =>
    queryClient.invalidateQueries({ queryKey: listMcpServersApiV1AdminMcpServersGetQueryKey() });

  const createMutation = useMutation(createMcpServerApiV1AdminMcpServersPostMutation());
  const updateMutation = useMutation(updateMcpServerApiV1AdminMcpServersNamePatchMutation());
  const deleteMutation = useMutation(deleteMcpServerApiV1AdminMcpServersNameDeleteMutation());
  const testMutation = useMutation(testMcpServerApiV1AdminMcpServersNameTestPostMutation());
  const discoverMutation = useMutation(discoverMcpServerApiV1AdminMcpServersDiscoverPostMutation());
  const formToolsMutation = useMutation(testMcpServerApiV1AdminMcpServersNameTestPostMutation());
  const enableLogging = useMutation(enableMcpServerContentLoggingApiV1AdminMcpServersNameContentLoggingPutMutation());
  const disableLogging = useMutation(disableMcpServerContentLoggingApiV1AdminMcpServersNameContentLoggingDeleteMutation());
  const [writingGrants, setWritingGrants] = useState(false);
  const isSaving = createMutation.isPending || updateMutation.isPending || writingGrants;

  const set = <K extends keyof FormState>(key: K, value: FormState[K]) => setForm((f) => ({ ...f, [key]: value }));

  const openForm = (server: GatewayMcpServer | null) => {
    setEditing(server);
    setForm(server ? formFrom(server) : emptyForm(adminGateways[0]?.name ?? 'litellm'));
    setFormError(null);
    setDiscovery(null);
    setDiscoveryError(null);
    setNeedsConfirm(false);
    setConfirmReconnect(false);
    setFormTools(null);
    setFormOpen(true);
  };

  // The server's tools for choosing a group's tools in the form: a live list of an existing
  // server; for a new one, what Check server listed (when it lists without a sign-in).
  const formToolList = editing
    ? formTools?.ok
      ? (formTools.tools ?? [])
      : null
    : discovery?.tools
      ? discovery.tools.map((name) => ({ name }))
      : null;
  const wantFormTools = () => {
    if (!editing || formToolsMutation.isPending || formTools) return;
    void formToolsMutation.mutateAsync({ path: { name: editing.name } }).then(setFormTools, () => setFormTools(null));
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

  // Probe the URL and prefill what it tells; the admin reviews and saves. Registers nothing.
  const discover = async () => {
    setDiscovery(null);
    setDiscoveryError(null);
    try {
      const found = await discoverMutation.mutateAsync({ body: { url: form.url.trim() } });
      setDiscovery(found);
      setForm((f) => {
        const next = { ...f };
        if (!editing && !f.name && found.suggested_name) next.name = found.suggested_name;
        if (!f.displayName && found.suggested_display_name) next.displayName = found.suggested_display_name;
        if (found.transport) next.transport = found.transport;
        if (found.auth) next.auth = found.auth;
        const login = found.login;
        if (login) {
          next.loginMode = login.auth_mode;
          next.resourceUrl = login.resource_url ?? f.resourceUrl;
          next.authorizeUrl = login.authorize_url ?? f.authorizeUrl;
          next.tokenUrl = login.token_url ?? f.tokenUrl;
          next.revocationUrl = login.revocation_url ?? f.revocationUrl;
          // From the provider's metadata, else RFC 8414's default for a client with a secret.
          if (login.suggested_token_endpoint_auth_method) {
            next.tokenAuthMethod = login.suggested_token_endpoint_auth_method;
          }
        }
        return next;
      });
    } catch (error) {
      setDiscoveryError(formatApiError(error));
    }
  };

  const toggleScope = (scope: string) =>
    setForm((f) => {
      const scopes = splitTokens(f.scopes);
      const next = scopes.includes(scope) ? scopes.filter((s) => s !== scope) : [...scopes, scope];
      return { ...f, scopes: next.join(' ') };
    });

  const headersParsed = parseSharedHeaders(form.sharedHeaders);
  // Mirrors the save check, so the form says it before the server refuses it.
  const hasSecret = !!form.clientSecret || !!(editing?.login?.has_client_secret && form.loginMode === 'preregistered');
  const authMethodProblem =
    form.auth !== 'user_login' || form.loginMode !== 'preregistered'
      ? null
      : form.tokenAuthMethod === 'none' && hasSecret
        ? '"None" is for a public client without a secret: choose a secret-based method or remove the secret.'
        : (form.tokenAuthMethod === 'client_secret_post' || form.tokenAuthMethod === 'client_secret_basic') &&
            !hasSecret
          ? 'This method needs a client secret.'
          : null;
  const needsHeaders = form.auth === 'shared_key' && !(editing && editing.auth === 'shared_key');
  const canSave =
    (editing || form.name.trim()) &&
    form.displayName.trim() &&
    form.url.trim() &&
    headersParsed !== null &&
    !authMethodProblem &&
    !draftsProblem(form.grants) &&
    (!needsHeaders || Object.keys(headersParsed).length > 0);

  const save = async () => {
    setFormError(null);
    const sharedHeaders = headersParsed && Object.keys(headersParsed).length > 0 ? headersParsed : undefined;
    try {
      if (editing) {
        const body: GatewayMcpServerUpdate = {
          display_name: form.displayName.trim(),
          description: form.description.trim() || null,
          url: form.url.trim(),
          transport: form.transport,
          auth: form.auth,
        };
        if (form.auth === 'shared_key' && sharedHeaders) body.shared_headers = sharedHeaders;
        if (form.auth === 'user_login') body.login = loginBody(form, editing);
        if (confirmReconnect) body.confirm_reconnect = true;
        await updateMutation.mutateAsync({ path: { name: editing.name }, body });
        // Access is never part of the details save: each changed grant is written on its own.
        setWritingGrants(true);
        try {
          const results = await applyGrantChanges(editing.name, draftsOf(editing), form.grants);
          const failed = results.filter((r) => r.error);
          if (failed.length > 0) {
            refreshList();
            setFormError(
              `Saved, but ${failed.length} access change${failed.length === 1 ? '' : 's'} failed: ` +
                failed.map((r) => `${r.group}: ${r.error}`).join('; '),
            );
            return;
          }
        } finally {
          setWritingGrants(false);
        }
      } else {
        const body: GatewayMcpServerCreate = {
          gateway: form.gateway,
          name: form.name.trim(),
          display_name: form.displayName.trim(),
          description: form.description.trim() || null,
          url: form.url.trim(),
          transport: form.transport,
          auth: form.auth,
          grants: grantsBody(form),
        };
        if (form.auth === 'shared_key') body.shared_headers = sharedHeaders ?? {};
        if (form.auth === 'user_login') body.login = loginBody(form, null);
        await createMutation.mutateAsync({ body });
      }
      setFormOpen(false);
      refreshList();
    } catch (error) {
      const message = formatApiError(error);
      // Switching the OAuth mode would make connected users reconnect: ask before doing it.
      if (message.includes('Confirm to switch')) setNeedsConfirm(true);
      setFormError(message);
    }
  };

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

  const confirmDelete = async () => {
    if (!deleting) return;
    setDeleteError(null);
    try {
      await deleteMutation.mutateAsync({ path: { name: deleting.name } });
      setDeleting(null);
      refreshList();
    } catch (error) {
      setDeleteError(formatApiError(error));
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
        <Button onClick={() => openForm(null)} disabled={adminGateways.length === 0}>
          <Plus className="h-4 w-4 mr-2" />
          Add server
        </Button>
      </div>

      {data && severalGateways && (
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
              <TableEmptyRow
                colSpan={4}
                title="No tool servers yet"
                description="Add a server by its URL — Nannos finds out how to connect and sign in."
              />
            ) : shown.length === 0 ? (
              <TableEmptyRow colSpan={4} title="No server matches" />
            ) : (
              shown.map((server) => {
                const until = loggingUntil(server, now);
                const fromFile = server.source === 'config';
                return (
                  <TableRow key={`${server.gateway}/${server.name}`} data-testid={`server-row-${server.name}`}>
                    <TableCell>
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="font-medium">{serverLabel(server)}</span>
                        {fromFile && (
                          <Badge variant="outline" title="Defined in the gateway's configuration file">
                            config file
                          </Badge>
                        )}
                        {severalGateways && <Badge variant="secondary">{server.gateway}</Badge>}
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
                      {hasNoAccess(server) ? (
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
                              onSelect={() => openForm(server)}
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
                              onSelect={() => {
                                setDeleteError(null);
                                setDeleting(server);
                              }}
                            >
                              Remove…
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

      {/* Add / Edit */}
      <Dialog open={formOpen} onOpenChange={(open) => !open && !isSaving && setFormOpen(false)}>
        <DialogContent className="sm:max-w-2xl max-h-[90vh] overflow-y-auto">
          <DialogHeader>
            <DialogTitle>{editing ? `Edit ${editing.display_name || editing.name}` : 'Add MCP server'}</DialogTitle>
            <DialogDescription>
              {editing
                ? 'Its details, how users sign in, and who may use it.'
                : 'Registered with how users sign in and who may use it, in one step.'}
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-4 py-2">
            <div className="grid grid-cols-[1fr_auto_8rem] items-end gap-2">
              <div className="space-y-2">
                <Label htmlFor="mcp-url">URL</Label>
                <Input
                  id="mcp-url"
                  placeholder="https://tools.example.com/mcp"
                  value={form.url}
                  onChange={(e) => set('url', e.target.value)}
                />
              </div>
              <Button
                variant="outline"
                onClick={() => void discover()}
                disabled={!form.url.trim() || discoverMutation.isPending}
                title="Check the URL and fill in what it tells"
              >
                {discoverMutation.isPending ? (
                  <Loader2 className="h-4 w-4 mr-2 animate-spin" />
                ) : (
                  <Search className="h-4 w-4 mr-2" />
                )}
                Check server
              </Button>
              <div className="space-y-2">
                <Label htmlFor="mcp-transport">Transport</Label>
                <Select value={form.transport} onValueChange={(v) => set('transport', v as Transport)}>
                  <SelectTrigger id="mcp-transport">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="http">HTTP</SelectItem>
                    <SelectItem value="sse">SSE</SelectItem>
                  </SelectContent>
                </Select>
              </div>
            </div>
            {discoveryError && (
              <Alert variant="destructive">
                <AlertDescription>{discoveryError}</AlertDescription>
              </Alert>
            )}
            {discovery && <DiscoveryResult discovery={discovery} name={form.name} />}
            <div className={severalGateways ? 'grid grid-cols-2 gap-4' : ''}>
              {severalGateways && (
              <div className="space-y-2">
                <Label htmlFor="mcp-gateway">Gateway</Label>
                <Select value={form.gateway} onValueChange={(v) => set('gateway', v)} disabled={!!editing}>
                  <SelectTrigger id="mcp-gateway">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    {(editing ? [{ name: editing.gateway }] : adminGateways).map((g) => (
                      <SelectItem key={g.name} value={g.name}>
                        {g.name}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
              )}
              <div className="space-y-2">
                <Label htmlFor="mcp-name">Name</Label>
                <Input
                  id="mcp-name"
                  placeholder="e.g. crm-api"
                  value={form.name}
                  disabled={!!editing}
                  onChange={(e) => set('name', e.target.value.toLowerCase())}
                />
                <p className="text-xs text-muted-foreground">
                  Lowercase letters, digits and “-”. Tools appear as <code>{form.name || 'name'}/create_issue</code>.
                  Users' sign-ins and the redirect URI use this name. It can't be changed later.
                </p>
                {!editing && form.name && !/^[a-z0-9][a-z0-9-]{0,62}$/.test(form.name) && (
                  <p className="text-xs text-destructive">Name: lowercase letters, digits and “-”, starting with a letter or digit.</p>
                )}
                {!editing && servers.some((s) => s.name === form.name) && (
                  <p className="text-xs text-destructive">Name: already used by another server.</p>
                )}
              </div>
            </div>
            <div className="space-y-2">
              <Label htmlFor="mcp-display-name">Display name</Label>
              <Input
                id="mcp-display-name"
                placeholder="e.g. CRM"
                value={form.displayName}
                onChange={(e) => set('displayName', e.target.value)}
              />
            </div>
            <div className="space-y-2">
              <Label htmlFor="mcp-description">Description (optional)</Label>
              <Input id="mcp-description" value={form.description} onChange={(e) => set('description', e.target.value)} />
            </div>
            <div className="space-y-2">
              <Label htmlFor="mcp-auth">How do users sign in?</Label>
              <Select value={form.auth} onValueChange={(v) => set('auth', v as Auth)}>
                <SelectTrigger id="mcp-auth">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="none">No sign-in — the server is open to the gateway</SelectItem>
                  <SelectItem value="shared_key">One shared key — the gateway sends the same key on every call</SelectItem>
                  <SelectItem value="user_login">Each user signs in — every user connects their own account</SelectItem>
                </SelectContent>
              </Select>
            </div>

            {form.auth === 'shared_key' && (
              <div className="space-y-2">
                <Label htmlFor="mcp-shared-headers">Headers (one per line: Name: value)</Label>
                <Textarea
                  id="mcp-shared-headers"
                  className="font-mono text-xs"
                  placeholder={editing?.auth === 'shared_key' ? 'Stored. Leave empty to keep.' : 'X-Api-Key: …'}
                  value={form.sharedHeaders}
                  onChange={(e) => set('sharedHeaders', e.target.value)}
                />
                {headersParsed === null && (
                  <p className="text-xs text-destructive">Each line needs a header name, a colon and a value.</p>
                )}
                <p className="text-xs text-muted-foreground">
                  Sent to the gateway only; Nannos keeps no copy and never shows it again.
                </p>
              </div>
            )}

            {form.auth === 'user_login' && (
              <div className="space-y-3 rounded-md border p-3">
                <div className="space-y-2">
                  <Label htmlFor="mcp-login-mode">OAuth app</Label>
                  <Select
                    value={form.loginMode}
                    onValueChange={(v) => set('loginMode', v as AuthModeEnum)}
                  >
                    <SelectTrigger id="mcp-login-mode">
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      <SelectItem value="preregistered">Your own OAuth app at the provider</SelectItem>
                      <SelectItem value="mcp_oauth">Automatic registration</SelectItem>
                    </SelectContent>
                  </Select>
                </div>
                {form.loginMode === 'mcp_oauth' ? (
                  <div className="space-y-2">
                    <Label htmlFor="mcp-resource-url">Resource URL</Label>
                    <Input
                      id="mcp-resource-url"
                      placeholder="The server's MCP URL as its OAuth metadata names it"
                      value={form.resourceUrl}
                      onChange={(e) => set('resourceUrl', e.target.value)}
                    />
                  </div>
                ) : (
                  <>
                    <div className="grid grid-cols-2 gap-3">
                      <div className="space-y-2">
                        <Label htmlFor="mcp-client-id">Client ID</Label>
                        <Input id="mcp-client-id" value={form.clientId} onChange={(e) => set('clientId', e.target.value)} />
                      </div>
                      <div className="space-y-2">
                        <Label htmlFor="mcp-client-secret">Client secret</Label>
                        <Input
                          id="mcp-client-secret"
                          type="password"
                          autoComplete="new-password"
                          placeholder={editing?.login?.has_client_secret ? 'Stored. Leave empty to keep.' : ''}
                          value={form.clientSecret}
                          onChange={(e) => {
                            const value = e.target.value;
                            setForm((f) => ({
                              ...f,
                              clientSecret: value,
                              // A secret makes "none" wrong: back to the default.
                              tokenAuthMethod: value && f.tokenAuthMethod === 'none' ? 'default' : f.tokenAuthMethod,
                            }));
                          }}
                        />
                      </div>
                    </div>
                    <div className="space-y-2">
                      <Label htmlFor="mcp-authorize-url">Authorize URL</Label>
                      <Input
                        id="mcp-authorize-url"
                        value={form.authorizeUrl}
                        onChange={(e) => set('authorizeUrl', e.target.value)}
                      />
                    </div>
                    <div className="space-y-2">
                      <Label htmlFor="mcp-token-url">Token URL</Label>
                      <Input id="mcp-token-url" value={form.tokenUrl} onChange={(e) => set('tokenUrl', e.target.value)} />
                    </div>
                    <div className="space-y-2">
                      <Label htmlFor="mcp-revocation-url">Revocation URL</Label>
                      <Input
                        id="mcp-revocation-url"
                        value={form.revocationUrl}
                        onChange={(e) => set('revocationUrl', e.target.value)}
                      />
                      <p className="text-xs text-muted-foreground">
                        Without a revocation URL, Nannos can't revoke a user's access at the provider when they disconnect
                        or when you remove the server.
                      </p>
                    </div>
                    <div className="grid grid-cols-2 gap-3">
                      <div className="space-y-2">
                        <Label htmlFor="mcp-token-auth">Client authentication</Label>
                        <Select
                          value={form.tokenAuthMethod}
                          onValueChange={(v) => set('tokenAuthMethod', v as FormState['tokenAuthMethod'])}
                        >
                          <SelectTrigger id="mcp-token-auth">
                            <SelectValue />
                          </SelectTrigger>
                          <SelectContent>
                            <SelectItem value="default">Automatic (what the provider supports)</SelectItem>
                            <SelectItem value="client_secret_post">Secret in the body</SelectItem>
                            <SelectItem value="client_secret_basic">Secret as Basic auth</SelectItem>
                            <SelectItem value="none">None (public client)</SelectItem>
                          </SelectContent>
                        </Select>
                        {authMethodProblem && <p className="text-xs text-destructive">{authMethodProblem}</p>}
                      </div>
                      <div className="space-y-2">
                        <Label htmlFor="mcp-scopes">Scopes</Label>
                        <Input
                          id="mcp-scopes"
                          placeholder="openid offline_access"
                          value={form.scopes}
                          onChange={(e) => set('scopes', e.target.value)}
                        />
                      </div>
                    </div>
                  </>
                )}
                {(discovery?.login?.scopes_supported ?? []).length > 0 && (
                  <div className="space-y-1">
                    <Label className="text-xs font-normal text-muted-foreground">
                      Scopes the server offers (choose what the tools need)
                    </Label>
                    <div className="flex flex-wrap gap-x-4 gap-y-1">
                      {(discovery?.login?.scopes_supported ?? []).map((scope) => (
                        <div key={scope} className="flex items-center gap-1">
                          <Checkbox
                            id={`mcp-scope-${scope}`}
                            checked={splitTokens(form.scopes).includes(scope)}
                            onCheckedChange={() => toggleScope(scope)}
                          />
                          <Label htmlFor={`mcp-scope-${scope}`} className="font-mono text-xs font-normal">
                            {scope}
                          </Label>
                        </div>
                      ))}
                    </div>
                  </div>
                )}
                {editing?.login && editing.login.auth_mode !== form.loginMode && (
                  <p className="text-xs text-muted-foreground">
                    Switching the OAuth mode keeps users' connections only when the client stays the same; otherwise
                    they must connect again (you'll be asked to confirm).
                  </p>
                )}
                {form.loginMode === 'preregistered' && (
                  <div className="space-y-1">
                    <Label className="text-xs font-normal text-muted-foreground">
                      The redirect URI to set in the provider's OAuth app
                    </Label>
                    <RedirectUri template={redirectTemplate} name={form.name} />
                  </div>
                )}
              </div>
            )}

            <ServerGroupsSection
              value={form.grants}
              onChange={(grants) => set('grants', grants)}
              serverName={form.displayName || form.name}
              tools={formToolList}
              toolsLoading={formToolsMutation.isPending}
              onWantTools={wantFormTools}
            />
            {draftsProblem(form.grants) && <p className="text-xs text-destructive">{draftsProblem(form.grants)}</p>}

            {formError && (
              <Alert variant="destructive">
                <AlertDescription>{formError}</AlertDescription>
              </Alert>
            )}
            {needsConfirm && (
              <div className="flex items-center gap-2">
                <Checkbox
                  id="mcp-confirm-reconnect"
                  checked={confirmReconnect}
                  onCheckedChange={(checked) => setConfirmReconnect(checked === true)}
                />
                <Label htmlFor="mcp-confirm-reconnect" className="font-normal">
                  Switch anyway: connected users must connect again
                </Label>
              </div>
            )}
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setFormOpen(false)} disabled={isSaving}>
              Cancel
            </Button>
            <Button onClick={() => void save()} disabled={!canSave || isSaving}>
              {isSaving && <Loader2 className="h-4 w-4 mr-2 animate-spin" />}
              {isSaving ? 'Saving…' : editing ? 'Save' : 'Add server'}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Test: a persistent window with progress and results; closed only by the admin. */}
      <TestServerWindow
        server={testing}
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

      <ServerAccessDialog server={accessOf} onClose={() => setAccessOf(null)} onSaved={refreshList} />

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

      {deleting && (
        <ConfirmDialog
          open={!!deleting}
          onOpenChange={(open) => !open && !deleteMutation.isPending && setDeleting(null)}
          title={`Remove ${serverLabel(deleting)}?`}
          description={
            ((deleting.grants ?? []).length > 0
              ? `${(deleting.grants ?? []).length} group${(deleting.grants ?? []).length === 1 ? '' : 's'} lose access at once. `
              : 'No group has access. ') +
            (deleting.login ? "Every user's sign-in is revoked at the provider and deleted. " : '') +
            'Agents and scheduled jobs that use its tools stop working.'
          }
          confirmLabel="Remove server"
          variant="destructive"
          onConfirm={() => void confirmDelete()}
          isLoading={deleteMutation.isPending}
          error={deleteError}
        />
      )}
    </div>
  );
}
