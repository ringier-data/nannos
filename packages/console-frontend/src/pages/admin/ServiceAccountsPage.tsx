import { useState } from 'react';
import { useSearchParams } from 'react-router';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Bot, Check, Copy, Eye, EyeOff, KeyRound, Plus, RotateCw, Search, Trash2 } from 'lucide-react';
import { toast } from 'sonner';
import {
  consoleListSubAgentsOptions,
  createServiceAccountMutation,
  deleteResourceGrantMutation,
  deleteServiceAccountMutation,
  listResourceGrantsOptions,
  listResourceGrantsQueryKey,
  listServiceAccountsOptions,
  listServiceAccountsQueryKey,
  putResourceGrantMutation,
  rotateServiceAccountSecretMutation,
  updateServiceAccountMutation,
} from '@/api/generated/@tanstack/react-query.gen';
import type {
  GrantRole,
  PlatformRole,
  ResourceType,
  ServiceAccount,
  ServiceAccountSecret,
} from '@/api/generated/types.gen';
import { cn, getErrorMessage } from '@/lib/utils';
import { urlFilters } from '@/lib/urlFilters';
import { matchServiceAccounts } from '@/lib/serviceAccounts';
import { Button } from '@/components/ui/button';
import { config } from '@/config';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { Badge } from '@/components/ui/badge';
import { Switch } from '@/components/ui/switch';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table';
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
import { SearchableSelect, type SearchableSelectOption } from '@/components/SearchableSelect';

/** A service account's platform role (ADR-0019): what it may do on the admin routes. */
const PLATFORM_ROLES: { value: PlatformRole; label: string; help: string }[] = [
  { value: 'none', label: 'None', help: 'No admin routes. It can do only what its grants allow.' },
  {
    value: 'editor',
    label: 'Editor',
    help: 'Every admin route except managing service accounts, broker clients and SCIM tokens.',
  },
  { value: 'owner', label: 'Owner', help: 'Every admin route, including managing identities. Use sparingly.' },
];

const RESOURCE_TYPES: { value: ResourceType; label: string }[] = [
  { value: 'mcp_server', label: 'MCP server' },
  { value: 'sub_agent', label: 'Sub-agent' },
];
const ROLES: GrantRole[] = ['viewer', 'maintainer', 'owner'];

const formatDate = (value: string | null | undefined) =>
  value
    ? new Date(value).toLocaleString(undefined, {
        year: 'numeric',
        month: 'short',
        day: 'numeric',
        hour: '2-digit',
        minute: '2-digit',
      })
    : '—';

/** Shows a client secret once, after create or rotate. Nothing else keeps it. */
function SecretDialog({ secret, onClose }: { secret: ServiceAccountSecret | null; onClose: () => void }) {
  const [copied, setCopied] = useState<string | null>(null);
  const [revealed, setRevealed] = useState(false);
  const copy = async (label: string, value: string) => {
    await navigator.clipboard.writeText(value);
    setCopied(label);
    setTimeout(() => setCopied(null), 2000);
  };
  const close = () => {
    setRevealed(false);
    onClose();
  };
  const row = (label: string, value: string, masked = false) => {
    const hidden = masked && !revealed;
    return (
      <div className="space-y-1.5">
        <Label>{label}</Label>
        <div className="flex items-center gap-2">
          <code
            className={cn(
              'flex-1 min-w-0 text-sm bg-muted p-2.5 rounded-md break-all',
              hidden ? 'select-none tracking-widest text-muted-foreground' : 'select-all',
            )}
            aria-label={hidden ? `${label} (hidden)` : undefined}
          >
            {hidden ? '•'.repeat(24) : value}
          </code>
          {masked && (
            <Button
              variant="outline"
              size="icon"
              onClick={() => setRevealed((r) => !r)}
              aria-label={revealed ? `Hide ${label}` : `Show ${label}`}
              aria-pressed={revealed}
            >
              {revealed ? <EyeOff className="h-4 w-4" /> : <Eye className="h-4 w-4" />}
            </Button>
          )}
          <Button variant="outline" size="icon" onClick={() => copy(label, value)} aria-label={`Copy ${label}`}>
            {copied === label ? <Check className="h-4 w-4" /> : <Copy className="h-4 w-4" />}
          </Button>
        </div>
      </div>
    );
  };
  return (
    <Dialog open={!!secret} onOpenChange={(open) => !open && close()}>
      <DialogContent className="max-w-xl">
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2">
            <KeyRound className="h-5 w-5" />
            Client credentials
          </DialogTitle>
          <DialogDescription>
            Copy the secret now: it cannot be retrieved later. Store it where the caller reads it (a CI secret, a vault).
          </DialogDescription>
        </DialogHeader>
        {secret && (
          <div className="space-y-4 py-2">
            {row('Client ID', secret.client_id)}
            {row('Client secret', secret.client_secret, true)}
            {row('Token URL', secret.token_url)}
            <p className="text-xs text-muted-foreground">
              The caller requests a token with the client-credentials grant and sends it as{' '}
              <code>Authorization: Bearer …</code>.
            </p>
          </div>
        )}
        <DialogFooter>
          <Button onClick={close}>Done</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

/** The resource grants of one service account. */
function GrantsDialog({ account, onClose }: { account: ServiceAccount | null; onClose: () => void }) {
  const queryClient = useQueryClient();
  const [resourceType, setResourceType] = useState<ResourceType>('mcp_server');
  const [resourceId, setResourceId] = useState('');
  const [role, setRole] = useState<GrantRole>('maintainer');
  const query = {
    principal_type: 'service_account' as const,
    principal_id: account ? String(account.id) : '',
  };
  const { data, isLoading } = useQuery({
    ...listResourceGrantsOptions({ query }),
    enabled: !!account,
  });
  const refresh = () => queryClient.invalidateQueries({ queryKey: listResourceGrantsQueryKey({ query }) });
  const put = useMutation({
    ...putResourceGrantMutation(),
    onSuccess: () => {
      setResourceId('');
      void refresh();
    },
    onError: (error) => toast.error(getErrorMessage(error)),
  });
  const remove = useMutation({
    ...deleteResourceGrantMutation(),
    onSuccess: () => void refresh(),
    onError: (error) => toast.error(getErrorMessage(error)),
  });
  const grants = data?.grants ?? [];
  // A sub-agent grant names an agent by id (the API refuses anything else): pick it, searched
  // server-side, so every agent is reachable, not only the newest page.
  const [agentSearch, setAgentSearch] = useState('');
  const { data: agentsData, isFetching: agentsLoading } = useQuery({
    ...consoleListSubAgentsOptions({ query: { limit: 50, search: agentSearch || undefined } }),
    enabled: !!account && resourceType === 'sub_agent',
  });
  // "Every sub-agent" is pinned above the results, not one of them: shown only without a search,
  // and counted in the total so the empty state and "Showing N of M" stay true.
  const pinned: SearchableSelectOption[] = agentSearch ? [] : [{ value: '*', label: 'Every sub-agent (*)' }];
  const agentOptions: SearchableSelectOption[] = [
    ...pinned,
    ...(agentsData?.items ?? []).map((agent) => ({
      value: String(agent.id),
      label: agent.name,
      hint: `#${agent.id}${agent.owner?.name ? ` · ${agent.owner.name}` : ''}`,
    })),
  ];
  return (
    <Dialog open={!!account} onOpenChange={(open) => !open && onClose()}>
      <DialogContent className="max-w-2xl">
        <DialogHeader>
          <DialogTitle>Grants of {account?.name}</DialogTitle>
          <DialogDescription>
            What this account may manage. Viewer reads, maintainer also changes, owner also deletes and decides who
            else may use it. Use <code>*</code> for every resource of a type.
          </DialogDescription>
        </DialogHeader>
        <div className="border rounded-lg">
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>Resource</TableHead>
                <TableHead>Role</TableHead>
                <TableHead className="w-12"></TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {isLoading ? (
                <TableRowsSkeleton columns={3} />
              ) : grants.length === 0 ? (
                <TableEmptyRow colSpan={3} title="No grants yet" />
              ) : (
                grants.map((grant) => (
                  <TableRow key={grant.id}>
                    <TableCell>
                      <span className="text-muted-foreground">
                        {RESOURCE_TYPES.find((t) => t.value === grant.resource_type)?.label}
                      </span>{' '}
                      <code className="text-xs">{grant.resource_id}</code>
                    </TableCell>
                    <TableCell>
                      <Badge variant="secondary">{grant.role}</Badge>
                    </TableCell>
                    <TableCell>
                      <Button
                        variant="ghost"
                        size="icon"
                        className="h-8 w-8 text-destructive hover:text-destructive"
                        aria-label="Remove grant"
                        onClick={() => remove.mutate({ path: { grant_id: grant.id } })}
                      >
                        <Trash2 className="h-4 w-4" />
                      </Button>
                    </TableCell>
                  </TableRow>
                ))
              )}
            </TableBody>
          </Table>
        </div>
        <div className="flex items-end gap-2">
          <div className="space-y-1.5">
            <Label>Type</Label>
            <Select
              value={resourceType}
              onValueChange={(v) => {
                setResourceType(v as ResourceType);
                setResourceId('');
              }}
            >
              <SelectTrigger className="w-36">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                {RESOURCE_TYPES.map((t) => (
                  <SelectItem key={t.value} value={t.value}>
                    {t.label}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>
          <div className="flex-1 space-y-1.5">
            <Label htmlFor="grant-resource">Resource</Label>
            {resourceType === 'sub_agent' ? (
              <SearchableSelect
                id="grant-resource"
                value={resourceId}
                onChange={setResourceId}
                options={agentOptions}
                onSearchChange={setAgentSearch}
                total={agentsData ? agentsData.total + pinned.length : undefined}
                isLoading={agentsLoading}
                placeholder="Select a sub-agent…"
                searchPlaceholder="Search agents..."
                emptyLabel="No agents match"
              />
            ) : (
              <Input
                id="grant-resource"
                placeholder="server name, or *"
                value={resourceId}
                onChange={(e) => setResourceId(e.target.value)}
              />
            )}
          </div>
          <div className="space-y-1.5">
            <Label>Role</Label>
            <Select value={role} onValueChange={(v) => setRole(v as GrantRole)}>
              <SelectTrigger className="w-32">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                {ROLES.map((r) => (
                  <SelectItem key={r} value={r}>
                    {r}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>
          <Button
            disabled={!account || !resourceId.trim() || put.isPending}
            onClick={() =>
              account &&
              put.mutate({
                body: {
                  principal_type: 'service_account',
                  principal_id: String(account.id),
                  resource_type: resourceType,
                  resource_id: resourceId.trim(),
                  role,
                },
              })
            }
          >
            Grant
          </Button>
        </div>
        <DialogFooter>
          <Button variant="outline" onClick={onClose}>
            Close
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

// `?q=` narrows the list (name, client ID, description), so a page can link one account: the
// audit log's API-request rows link `?q=<client ID>`.
const FILTERS = urlFilters(['q'] as const);

export function ServiceAccountsPage() {
  const queryClient = useQueryClient();
  const [params, setParams] = useSearchParams();
  const query = FILTERS.filtersFromParams(params).q ?? '';
  const [createOpen, setCreateOpen] = useState(false);
  const [slug, setSlug] = useState('');
  const [name, setName] = useState('');
  const [description, setDescription] = useState('');
  const [platformRole, setPlatformRole] = useState<PlatformRole>('none');
  const [secret, setSecret] = useState<ServiceAccountSecret | null>(null);
  const [grantsFor, setGrantsFor] = useState<ServiceAccount | null>(null);
  const [confirm, setConfirm] = useState<{ kind: 'rotate' | 'delete'; account: ServiceAccount } | null>(null);

  const { data, isLoading } = useQuery(listServiceAccountsOptions());
  const refresh = () => queryClient.invalidateQueries({ queryKey: listServiceAccountsQueryKey() });

  const resetForm = () => {
    setSlug('');
    setName('');
    setDescription('');
    setPlatformRole('none');
  };

  const createMutation = useMutation({
    ...createServiceAccountMutation(),
    onSuccess: (created) => {
      setSecret(created);
      setCreateOpen(false);
      resetForm();
      void refresh();
    },
    onError: (error) => toast.error(getErrorMessage(error)),
  });
  const rotateMutation = useMutation({
    ...rotateServiceAccountSecretMutation(),
    onSuccess: (rotated) => {
      setSecret(rotated);
      setConfirm(null);
      void refresh();
    },
    onError: (error) => toast.error(getErrorMessage(error)),
  });
  const updateMutation = useMutation({
    ...updateServiceAccountMutation(),
    onSuccess: () => void refresh(),
    onError: (error) => toast.error(getErrorMessage(error)),
  });
  const deleteMutation = useMutation({
    ...deleteServiceAccountMutation(),
    onSuccess: () => {
      setConfirm(null);
      void refresh();
      toast.success('Service account deleted');
    },
    onError: (error) => toast.error(getErrorMessage(error)),
  });

  const create = async () => {
    if (!slug.trim() || !name.trim()) return;
    try {
      await createMutation.mutateAsync({
        body: {
          slug: slug.trim(),
          name: name.trim(),
          description: description.trim() || undefined,
          platform_role: platformRole,
        },
      });
    } catch {
      // createMutation's onError has already shown the error.
    }
  };

  const allAccounts = data?.service_accounts ?? [];
  const accounts = matchServiceAccounts(allAccounts, query);

  return (
    <div className="space-y-6 p-4">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-2xl font-bold tracking-tight">Service Accounts</h1>
          <p className="text-muted-foreground">
            Machine identities for CLIs, CI and integrations. Each one can do what its grants and its platform role allow.
          </p>
        </div>
        <Button onClick={() => setCreateOpen(true)}>
          <Plus className="h-4 w-4 mr-2" />
          Create service account
        </Button>
      </div>

      <div className="flex items-center gap-4">
        <div className="relative flex-1 max-w-sm">
          <Search className="absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" />
          <Input
            placeholder="Search name, client ID or description..."
            aria-label="Search service accounts"
            value={query}
            onChange={(e) => setParams(FILTERS.withFilter(params, 'q', e.target.value), { replace: true })}
            className="pl-9"
          />
        </div>
        {query.trim() && !isLoading && (
          <p className="text-sm text-muted-foreground">
            {accounts.length} of {allAccounts.length} match{' '}
            <Button variant="link" className="h-auto p-0" onClick={() => setParams(FILTERS.withoutFilters(params))}>
              Show all
            </Button>
          </p>
        )}
      </div>

      <div className="border rounded-lg">
        <Table>
          <TableHeader>
            <TableRow>
              <TableHead>Name</TableHead>
              <TableHead>Client ID</TableHead>
              <TableHead>Access</TableHead>
              <TableHead>Last used</TableHead>
              <TableHead>Secret rotated</TableHead>
              <TableHead>Enabled</TableHead>
              <TableHead className="w-36"></TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {isLoading ? (
              <TableRowsSkeleton columns={7} />
            ) : allAccounts.length === 0 ? (
              <TableEmptyRow colSpan={7} title="No service accounts yet" />
            ) : accounts.length === 0 ? (
              <TableEmptyRow
                colSpan={7}
                title="No service account matches"
                description={`Nothing matches “${query.trim()}”.`}
              />
            ) : (
              accounts.map((account) => (
                <TableRow key={account.id}>
                  <TableCell>
                    <div className="flex items-center gap-2">
                      <Bot className="h-4 w-4 text-muted-foreground" />
                      <span className="font-medium">{account.name}</span>
                    </div>
                    {account.description && (
                      <p className="text-xs text-muted-foreground mt-0.5">{account.description}</p>
                    )}
                  </TableCell>
                  <TableCell>
                    <code className="text-xs bg-muted px-1.5 py-0.5 rounded">{account.client_id}</code>
                  </TableCell>
                  <TableCell>
                    <div className="flex items-center gap-3">
                      <Select
                        value={account.platform_role}
                        disabled={updateMutation.isPending}
                        onValueChange={(value) =>
                          updateMutation.mutate({
                            path: { account_id: account.id },
                            body: { platform_role: value as PlatformRole },
                          })
                        }
                      >
                        <SelectTrigger className="h-8 w-28" aria-label="Platform role">
                          <SelectValue />
                        </SelectTrigger>
                        <SelectContent>
                          {PLATFORM_ROLES.map((r) => (
                            <SelectItem key={r.value} value={r.value}>
                              {r.label}
                            </SelectItem>
                          ))}
                        </SelectContent>
                      </Select>
                      <Button variant="link" className="h-auto p-0" onClick={() => setGrantsFor(account)}>
                        Grants
                      </Button>
                    </div>
                  </TableCell>
                  <TableCell className="text-sm">{formatDate(account.last_used_at)}</TableCell>
                  <TableCell className="text-sm">{formatDate(account.secret_rotated_at)}</TableCell>
                  <TableCell>
                    <Switch
                      checked={account.enabled}
                      disabled={updateMutation.isPending}
                      aria-label={account.enabled ? 'Disable' : 'Enable'}
                      onCheckedChange={(enabled) =>
                        updateMutation.mutate({ path: { account_id: account.id }, body: { enabled } })
                      }
                    />
                  </TableCell>
                  <TableCell className="text-right">
                    <Button
                      variant="ghost"
                      size="icon"
                      className="h-8 w-8"
                      aria-label="Rotate secret"
                      onClick={() => setConfirm({ kind: 'rotate', account })}
                    >
                      <RotateCw className="h-4 w-4" />
                    </Button>
                    <Button
                      variant="ghost"
                      size="icon"
                      className="h-8 w-8 text-destructive hover:text-destructive"
                      aria-label="Delete"
                      onClick={() => setConfirm({ kind: 'delete', account })}
                    >
                      <Trash2 className="h-4 w-4" />
                    </Button>
                  </TableCell>
                </TableRow>
              ))
            )}
          </TableBody>
        </Table>
      </div>

      <Dialog
        open={createOpen}
        onOpenChange={(open) => {
          setCreateOpen(open);
          if (!open) resetForm();
        }}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle>Create service account</DialogTitle>
            <DialogDescription>
              Creates a client in the identity provider. Its secret is shown once.
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-4 py-2">
            <div className="space-y-1.5">
              <Label htmlFor="sa-slug">Identifier</Label>
              <div className="flex items-stretch">
                <span className="inline-flex items-center whitespace-nowrap rounded-l-md border border-r-0 bg-muted px-3 font-mono text-sm text-muted-foreground">
                  {config.serviceAccountClientPrefix}
                </span>
                <Input
                  id="sa-slug"
                  className="rounded-l-none font-mono"
                  placeholder="ci-deploy"
                  value={slug}
                  onChange={(e) => setSlug(e.target.value.toLowerCase())}
                  aria-describedby="sa-slug-help"
                />
              </div>
              <p id="sa-slug-help" className="text-xs text-muted-foreground">
                Lowercase letters, digits and dashes. Client ID:{' '}
                <code className="font-mono">
                  {config.serviceAccountClientPrefix}
                  {slug || 'ci-deploy'}
                </code>
              </p>
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="sa-name">Name</Label>
              <Input id="sa-name" placeholder="CI deploys" value={name} onChange={(e) => setName(e.target.value)} />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="sa-description">Description (optional)</Label>
              <Input
                id="sa-description"
                placeholder="What uses it, and who to ask"
                value={description}
                onChange={(e) => setDescription(e.target.value)}
              />
            </div>
            <div className="space-y-1.5">
              <Label id="sa-platform-role">Access to admin routes</Label>
              <div role="radiogroup" aria-labelledby="sa-platform-role" className="grid gap-2">
                {PLATFORM_ROLES.map((r) => {
                  const selected = platformRole === r.value;
                  return (
                    <button
                      key={r.value}
                      type="button"
                      role="radio"
                      aria-checked={selected}
                      onClick={() => setPlatformRole(r.value)}
                      className={cn(
                        'flex items-start gap-3 rounded-md border p-3 text-left transition-colors',
                        selected ? 'border-primary bg-primary/5' : 'hover:bg-muted/50',
                      )}
                    >
                      <span
                        className={cn(
                          'mt-0.5 flex h-4 w-4 shrink-0 items-center justify-center rounded-full border',
                          selected ? 'border-primary' : 'border-muted-foreground/50',
                        )}
                        aria-hidden
                      >
                        {selected && <span className="h-2 w-2 rounded-full bg-primary" />}
                      </span>
                      <span className="space-y-0.5">
                        <span className="block text-sm font-medium">{r.label}</span>
                        <span className="block text-xs text-muted-foreground">{r.help}</span>
                      </span>
                    </button>
                  );
                })}
              </div>
              <p className="text-xs text-muted-foreground">
                Most accounts need none: give them grants on the resources they use instead.
              </p>
            </div>
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setCreateOpen(false)}>
              Cancel
            </Button>
            <Button onClick={() => void create()} disabled={!slug.trim() || !name.trim() || createMutation.isPending}>
              {createMutation.isPending ? 'Creating…' : 'Create'}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <SecretDialog secret={secret} onClose={() => setSecret(null)} />
      <GrantsDialog account={grantsFor} onClose={() => setGrantsFor(null)} />

      {confirm && (
        <ConfirmDialog
          open
          onOpenChange={(open) => !open && setConfirm(null)}
          title={confirm.kind === 'rotate' ? 'Rotate secret' : 'Delete service account'}
          description={
            confirm.kind === 'rotate'
              ? `Issue a new secret for "${confirm.account.name}"? The current one stops working at once.`
              : `Delete "${confirm.account.name}", its grants and its identity-provider client? Callers using it lose access at once.`
          }
          confirmLabel={confirm.kind === 'rotate' ? 'Rotate' : 'Delete'}
          variant={confirm.kind === 'rotate' ? 'default' : 'destructive'}
          onConfirm={() =>
            confirm.kind === 'rotate'
              ? rotateMutation.mutate({ path: { account_id: confirm.account.id } })
              : deleteMutation.mutate({ path: { account_id: confirm.account.id } })
          }
          isLoading={rotateMutation.isPending || deleteMutation.isPending}
        />
      )}
    </div>
  );
}
