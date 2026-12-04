import { useEffect, useMemo, useState } from 'react';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { Plus, Pencil, Trash2, FlaskConical, Loader2, CheckCircle2, XCircle, ExternalLink, Search, ScrollText } from 'lucide-react';
import {
  createMcpServerApiV1AdminMcpServersPostMutation,
  deleteMcpServerApiV1AdminMcpServersNameDeleteMutation,
  disableMcpServerContentLoggingApiV1AdminMcpServersNameContentLoggingDeleteMutation,
  enableMcpServerContentLoggingApiV1AdminMcpServersNameContentLoggingPutMutation,
  discoverMcpServerApiV1AdminMcpServersDiscoverPostMutation,
  listGroupsApiV1AdminGroupsGetOptions,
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

type Auth = 'none' | 'shared_key' | 'user_login';
type Transport = 'http' | 'sse';

const AUTH_LABEL: Record<Auth, string> = {
  none: 'No login',
  shared_key: 'Shared key',
  user_login: "Each user's own login",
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

/**
 * Tool-call content logging of one server (ADR-0018 Amendment 3). Off by default: the gateway
 * logs who called which tool, when, and how it ended, never the arguments or the result. An
 * admin can log them, with PII and secrets masked, for 1, 4 or 24 hours; the session then ends
 * by itself. Every switch is audited.
 */
function ContentLoggingCell({
  server,
  now,
  onChanged,
}: {
  server: GatewayMcpServer;
  now: number;
  onChanged: () => void;
}) {
  const enable = useMutation(enableMcpServerContentLoggingApiV1AdminMcpServersNameContentLoggingPutMutation());
  const disable = useMutation(disableMcpServerContentLoggingApiV1AdminMcpServersNameContentLoggingDeleteMutation());
  const [error, setError] = useState<string | null>(null);
  if (!server.content_logging_supported) {
    return (
      <span className="text-xs text-muted-foreground" title="Only servers on LiteLLM can log tool-call content">
        —
      </span>
    );
  }
  const session = server.content_logging;
  const until = session ? new Date(session.until).getTime() : 0;
  const running = session !== null && session !== undefined && until > now;
  const busy = enable.isPending || disable.isPending;
  const run = async (action: () => Promise<unknown>) => {
    setError(null);
    try {
      await action();
    } catch (e) {
      setError(formatApiError(e));
    }
    onChanged();
  };
  return (
    <div className="space-y-1" data-testid={`content-logging-${server.name}`}>
      {running ? (
        <>
          <Badge
            variant="destructive"
            title={`Arguments and results are logged with PII masked, until ${new Date(until).toLocaleString()}${
              session.enabled_by_name ? `, switched on by ${session.enabled_by_name}` : ''
            }`}
          >
            <ScrollText className="h-3 w-3 mr-1" />
            Logging content · {timeLeft(until, now)}
          </Badge>
          <div>
            <Button
              variant="link"
              size="sm"
              className="h-auto p-0 text-xs"
              disabled={busy}
              onClick={() => void run(() => disable.mutateAsync({ path: { name: server.name } }))}
            >
              Stop now
            </Button>
          </div>
        </>
      ) : (
        <Select
          value=""
          disabled={busy}
          onValueChange={(hours) =>
            void run(() =>
              enable.mutateAsync({ path: { name: server.name }, body: { hours: Number(hours) as 1 | 4 | 24 } }),
            )
          }
        >
          <SelectTrigger className="h-8 w-36 text-xs" title="Metadata only. Log arguments and results (PII masked) for a while:">
            <SelectValue placeholder="Metadata only" />
          </SelectTrigger>
          <SelectContent>
            {CONTENT_LOGGING_HOURS.map((h) => (
              <SelectItem key={h} value={String(h)}>
                Log content for {h}h
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      )}
      {error && <p className="text-xs text-destructive">{error}</p>}
    </div>
  );
}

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

interface GrantState {
  checked: boolean;
  /** Empty: every tool. */
  tools: string;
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
  grants: Record<number, GrantState>;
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
  const grants: Record<number, GrantState> = {};
  for (const g of server.grants ?? []) grants[g.group_id] = { checked: true, tools: (g.tools ?? []).join(', ') };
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
    grants,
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
  return Object.entries(form.grants)
    .filter(([, g]) => g.checked)
    .map(([id, g]) => {
      const tools = splitTokens(g.tools);
      return { group_id: Number(id), tools: tools.length ? tools : null };
    });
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

  const { data, isLoading, error: listError } = useQuery(listMcpServersApiV1AdminMcpServersGetOptions());
  const { data: groupsData } = useQuery(listGroupsApiV1AdminGroupsGetOptions({ query: { limit: 100 } }));
  const groups = groupsData?.data ?? [];
  const servers = data?.servers ?? [];
  // A clock for the time left of content-logging sessions; a session that ran out is
  // re-read so the page shows "Metadata only" again without a reload.
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 30_000);
    return () => window.clearInterval(timer);
  }, []);
  const adminGateways = useMemo(() => (data?.gateways ?? []).filter((g) => g.supports_admin), [data]);

  const refreshList = () =>
    queryClient.invalidateQueries({ queryKey: listMcpServersApiV1AdminMcpServersGetQueryKey() });

  const createMutation = useMutation(createMcpServerApiV1AdminMcpServersPostMutation());
  const updateMutation = useMutation(updateMcpServerApiV1AdminMcpServersNamePatchMutation());
  const deleteMutation = useMutation(deleteMcpServerApiV1AdminMcpServersNameDeleteMutation());
  const testMutation = useMutation(testMcpServerApiV1AdminMcpServersNameTestPostMutation());
  const discoverMutation = useMutation(discoverMcpServerApiV1AdminMcpServersDiscoverPostMutation());
  const isSaving = createMutation.isPending || updateMutation.isPending;

  const set = <K extends keyof FormState>(key: K, value: FormState[K]) => setForm((f) => ({ ...f, [key]: value }));
  const setGrant = (groupId: number, patch: Partial<GrantState>) =>
    setForm((f) => ({
      ...f,
      grants: { ...f.grants, [groupId]: { ...(f.grants[groupId] ?? { checked: false, tools: '' }), ...patch } },
    }));

  const openForm = (server: GatewayMcpServer | null) => {
    setEditing(server);
    setForm(server ? formFrom(server) : emptyForm(adminGateways[0]?.name ?? 'litellm'));
    setFormError(null);
    setDiscovery(null);
    setDiscoveryError(null);
    setNeedsConfirm(false);
    setConfirmReconnect(false);
    setFormOpen(true);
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
          grants: grantsBody(form),
        };
        if (form.auth === 'shared_key' && sharedHeaders) body.shared_headers = sharedHeaders;
        if (form.auth === 'user_login') body.login = loginBody(form, editing);
        if (confirmReconnect) body.confirm_reconnect = true;
        await updateMutation.mutateAsync({ path: { name: editing.name }, body });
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
            Tool servers served through a gateway: where they run, how users log in, and which groups may use them
          </p>
        </div>
        <Button onClick={() => openForm(null)} disabled={adminGateways.length === 0}>
          <Plus className="h-4 w-4 mr-2" />
          Add server
        </Button>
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

      {listError && (
        <Alert variant="destructive">
          <AlertDescription>{formatApiError(listError)}</AlertDescription>
        </Alert>
      )}

      <div className="border rounded-lg">
        <Table>
          <TableHeader>
            <TableRow>
              <TableHead>Server</TableHead>
              <TableHead>Gateway</TableHead>
              <TableHead>URL</TableHead>
              <TableHead>Login</TableHead>
              <TableHead>Groups</TableHead>
              <TableHead>Content logging</TableHead>
              <TableHead className="w-32"></TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {isLoading ? (
              <TableRowsSkeleton columns={7} />
            ) : servers.length === 0 ? (
              <TableEmptyRow colSpan={7} title="No servers yet" />
            ) : (
              servers.map((server) => (
                <TableRow key={`${server.gateway}/${server.name}`}>
                  <TableCell>
                    <div className="font-medium">{server.display_name || server.name}</div>
                    <code className="text-xs text-muted-foreground">{server.name}</code>
                    {server.description && <p className="text-xs text-muted-foreground mt-0.5">{server.description}</p>}
                  </TableCell>
                  <TableCell>
                    <div className="flex flex-wrap gap-1">
                      <Badge variant="secondary">{server.gateway}</Badge>
                      {server.source === 'config' && (
                        <Badge variant="outline" title="From the gateway's configuration file: change it there">
                          config file
                        </Badge>
                      )}
                    </div>
                  </TableCell>
                  <TableCell>
                    <span className="text-xs font-mono break-all">{server.url}</span>
                    {server.transport && <span className="text-xs text-muted-foreground"> · {server.transport}</span>}
                  </TableCell>
                  <TableCell>
                    <div className="space-y-0.5">
                      <Badge variant="outline">{AUTH_LABEL[server.auth]}</Badge>
                      {server.auth === 'shared_key' && (server.shared_header_names ?? []).length > 0 && (
                        <div className="text-xs text-muted-foreground">
                          {(server.shared_header_names ?? []).join(', ')}
                        </div>
                      )}
                      {server.login && (
                        <div className="text-xs text-muted-foreground">
                          {server.login.auth_mode === 'mcp_oauth' ? 'Discovered OAuth' : 'Registered OAuth client'}
                          {!server.login.revocation_url && server.login.auth_mode === 'preregistered' && ' · no revocation URL'}
                        </div>
                      )}
                    </div>
                  </TableCell>
                  <TableCell>
                    <div className="flex flex-wrap gap-1">
                      {(server.grants ?? []).length === 0 && <span className="text-xs text-muted-foreground">None</span>}
                      {(server.grants ?? []).map((g) => (
                        <Badge
                          key={g.group_id}
                          variant="secondary"
                          title={g.tools ? `Tools: ${g.tools.join(', ')}` : 'Every tool'}
                        >
                          {g.group_name ?? `#${g.group_id}`}
                          {g.tools ? ` (${g.tools.length})` : ''}
                        </Badge>
                      ))}
                    </div>
                  </TableCell>
                  <TableCell>
                    <ContentLoggingCell server={server} now={now} onChanged={refreshList} />
                  </TableCell>
                  <TableCell>
                    <div className="flex items-center gap-1">
                      <Button
                        variant="ghost"
                        size="icon"
                        className="h-8 w-8"
                        title="Test: list its tools"
                        onClick={() => void runTest(server)}
                      >
                        <FlaskConical className="h-4 w-4" />
                      </Button>
                      <Button
                        variant="ghost"
                        size="icon"
                        className="h-8 w-8"
                        title={server.editable ? 'Edit' : 'From the configuration file'}
                        disabled={!server.editable}
                        onClick={() => openForm(server)}
                      >
                        <Pencil className="h-4 w-4" />
                      </Button>
                      <Button
                        variant="ghost"
                        size="icon"
                        className="h-8 w-8 text-destructive hover:text-destructive"
                        title={server.editable ? 'Remove' : 'From the configuration file'}
                        disabled={!server.editable}
                        onClick={() => {
                          setDeleteError(null);
                          setDeleting(server);
                        }}
                      >
                        <Trash2 className="h-4 w-4" />
                      </Button>
                    </div>
                  </TableCell>
                </TableRow>
              ))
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
              Registered at the gateway, with its login and the groups that may use it, in one step.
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
                title="Probe the URL and fill in what it tells"
              >
                {discoverMutation.isPending ? (
                  <Loader2 className="h-4 w-4 mr-2 animate-spin" />
                ) : (
                  <Search className="h-4 w-4 mr-2" />
                )}
                Discover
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
            {discovery && (
              <div className="rounded-md border p-3 space-y-2 text-sm">
                <div className="font-medium">
                  Discovered{discovery.server_name ? `: ${discovery.server_name}` : ''}
                  {discovery.login?.resource_name ? ` (${discovery.login.resource_name})` : ''}
                </div>
                <ul className="space-y-0.5 text-xs">
                  {(discovery.steps ?? [])
                    .filter((st) => st.step !== 'total')
                    .map((st) => (
                      <li key={st.step} className="flex items-start gap-1">
                        {st.ok ? (
                          <CheckCircle2 className="h-3 w-3 mt-0.5 text-green-600 shrink-0" />
                        ) : (
                          <XCircle className="h-3 w-3 mt-0.5 text-muted-foreground shrink-0" />
                        )}
                        <span>
                          <span className="font-mono">{st.step}</span>: {st.detail}
                        </span>
                      </li>
                    ))}
                </ul>
                {discovery.note && <p className="text-xs">{discovery.note}</p>}
                {discovery.tools && (
                  <p className="text-xs text-muted-foreground">
                    {discovery.tools.length} tool(s): {discovery.tools.slice(0, 12).join(', ')}
                    {discovery.tools.length > 12 ? ', …' : ''}
                  </p>
                )}
                {discovery.login && !discovery.login.registration_supported && (
                  <p className="text-xs">
                    The provider doesn't register clients automatically: create an OAuth app at the provider with the
                    redirect URI{' '}
                    <code className="break-all">
                      {discovery.redirect_uri_template.replace('{name}', form.name || 'name')}
                    </code>
                    , then enter its client ID and secret below.
                  </p>
                )}
                <p className="text-xs text-muted-foreground">Fields below were filled in; review them before saving.</p>
              </div>
            )}
            <div className="grid grid-cols-2 gap-4">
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
                  Lowercase letters, digits and <code>-</code>. Tools are named <code>{form.name || 'name'}/tool</code>;
                  fixed once added.
                </p>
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
              <Label htmlFor="mcp-auth">Login</Label>
              <Select value={form.auth} onValueChange={(v) => set('auth', v as Auth)}>
                <SelectTrigger id="mcp-auth">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="none">No login</SelectItem>
                  <SelectItem value="shared_key">Shared key (the gateway sends it on every call)</SelectItem>
                  <SelectItem value="user_login">Each user's own login (held by Nannos)</SelectItem>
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
                  <Label htmlFor="mcp-login-mode">OAuth</Label>
                  <Select
                    value={form.loginMode}
                    onValueChange={(v) => set('loginMode', v as AuthModeEnum)}
                  >
                    <SelectTrigger id="mcp-login-mode">
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      <SelectItem value="preregistered">A client registered at the provider</SelectItem>
                      <SelectItem value="mcp_oauth">Discovered from the server (MCP OAuth)</SelectItem>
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
                      <Label htmlFor="mcp-revocation-url">Revocation URL (recommended)</Label>
                      <Input
                        id="mcp-revocation-url"
                        value={form.revocationUrl}
                        onChange={(e) => set('revocationUrl', e.target.value)}
                      />
                      <p className="text-xs text-muted-foreground">
                        Without it, Nannos can't revoke a user's access when they disconnect.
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
                            <SelectItem value="default">Default (Basic auth with a secret)</SelectItem>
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
                <p className="text-xs text-muted-foreground">
                  The provider's redirect URI for this server is{' '}
                  <code className="break-all">
                    {window.location.origin}/api/v1/connections/{form.name || 'name'}/callback
                  </code>
                  .
                </p>
              </div>
            )}

            <div className="space-y-2">
              <Label>Groups</Label>
              {groups.length === 0 && <p className="text-xs text-muted-foreground">No groups yet.</p>}
              <div className="space-y-2">
                {groups.map((group) => {
                  const grant = form.grants[group.id];
                  return (
                    <div key={group.id} className="flex items-center gap-3">
                      <Checkbox
                        id={`mcp-group-${group.id}`}
                        checked={!!grant?.checked}
                        onCheckedChange={(checked) => setGrant(group.id, { checked: checked === true })}
                      />
                      <Label htmlFor={`mcp-group-${group.id}`} className="w-40 shrink-0 font-normal">
                        {group.name}
                      </Label>
                      {grant?.checked && (
                        <Input
                          className="h-8 text-xs"
                          placeholder="Every tool (or list tools: search, read)"
                          value={grant.tools}
                          onChange={(e) => setGrant(group.id, { tools: e.target.value })}
                        />
                      )}
                    </div>
                  );
                })}
              </div>
            </div>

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
      <Dialog open={!!testing} onOpenChange={(open) => !open && !testMutation.isPending && setTesting(null)}>
        <DialogContent className="sm:max-w-lg">
          <DialogHeader>
            <DialogTitle>Test {testing?.display_name || testing?.name}</DialogTitle>
            <DialogDescription>Lists the server's tools through the {testing?.gateway} gateway, as you.</DialogDescription>
          </DialogHeader>
          <div className="space-y-3 py-2 min-h-24">
            {testMutation.isPending && (
              <div className="flex items-center gap-2 text-sm text-muted-foreground">
                <Loader2 className="h-4 w-4 animate-spin" />
                Listing tools…
              </div>
            )}
            {testError && (
              <Alert variant="destructive">
                <AlertDescription>{testError}</AlertDescription>
              </Alert>
            )}
            {testResult && !testResult.ok && (
              <div className="space-y-2">
                <div className="flex items-center gap-2 text-sm">
                  <XCircle className="h-4 w-4 text-destructive" />
                  {testResult.error}
                </div>
                {testResult.needs_login && testResult.connect_url && (
                  <Button asChild variant="outline" size="sm">
                    <a href={testResult.connect_url} target="_blank" rel="noreferrer">
                      Connect your account
                      <ExternalLink className="h-3 w-3 ml-2" />
                    </a>
                  </Button>
                )}
              </div>
            )}
            {testResult?.ok && (
              <div className="space-y-2">
                <div className="flex items-center gap-2 text-sm">
                  <CheckCircle2 className="h-4 w-4 text-green-600" />
                  {testResult.tools?.length ?? 0} tool(s) in {testResult.elapsed_ms} ms
                </div>
                <ul className="max-h-64 overflow-y-auto space-y-1 text-sm">
                  {(testResult.tools ?? []).map((tool) => (
                    <li key={tool.name}>
                      <code className="text-xs">{tool.name}</code>
                      {tool.description && <span className="text-xs text-muted-foreground"> — {tool.description}</span>}
                    </li>
                  ))}
                </ul>
              </div>
            )}
          </div>
          <DialogFooter>
            {testing && !testMutation.isPending && (
              <Button variant="outline" onClick={() => void runTest(testing)}>
                Run again
              </Button>
            )}
            <Button onClick={() => setTesting(null)} disabled={testMutation.isPending}>
              Close
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {deleting && (
        <ConfirmDialog
          open={!!deleting}
          onOpenChange={(open) => !open && !deleteMutation.isPending && setDeleting(null)}
          title="Remove MCP server"
          description={
            `Remove "${deleting.display_name || deleting.name}" from the ${deleting.gateway} gateway? ` +
            'Its groups lose access at once' +
            (deleting.login ? ", and every user's login to it is revoked and deleted" : '') +
            '. Agents and scheduled jobs that use its tools stop being able to call them.' +
            (deleteError ? `\n\n${deleteError}` : '')
          }
          confirmLabel="Remove"
          variant="destructive"
          onConfirm={() => void confirmDelete()}
          isLoading={deleteMutation.isPending}
        />
      )}
    </div>
  );
}
