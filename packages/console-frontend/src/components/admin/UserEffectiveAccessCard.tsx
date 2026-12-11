import { useMemo, useState } from 'react';
import { Link } from 'react-router';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Loader2, MoreHorizontal } from 'lucide-react';
import {
  getUserGatewayKeyApiV1AdminUsersUserIdGatewayKeyGetOptions,
  getUserGatewayKeyApiV1AdminUsersUserIdGatewayKeyGetQueryKey,
  getUserToolAccessApiV1AdminUsersUserIdToolAccessGetOptions,
  listMcpServersApiV1AdminMcpServersGetOptions,
  revokeUserGatewayKeyApiV1AdminUsersUserIdGatewayKeyDeleteMutation,
  rotateUserGatewayKeyApiV1AdminUsersUserIdGatewayKeyRotatePostMutation,
} from '@/api/generated/@tanstack/react-query.gen';
import { Button } from '@/components/ui/button';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu';
import { SearchableSelect } from '@/components/SearchableSelect';
import { ConfirmDialog } from '@/components/admin/ConfirmDialog';
import type { ConnectionState, GatewayKeyStatus } from '@/api/generated';
import { formatApiError } from '@/api/scheduler';
import { GATANA_ACCESS_ELSEWHERE, effectiveAccessEmptyText } from '@/components/admin/mcp/gatanaAccess';
import { Badge } from '@/components/ui/badge';
import { Alert, AlertDescription } from '@/components/ui/alert';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table';

const CONNECTION: Record<ConnectionState, { label: string; variant: 'secondary' | 'outline' | 'destructive' }> = {
  connected: { label: 'Connected', variant: 'secondary' },
  expired: { label: 'Expired — must reconnect on their Connections page', variant: 'destructive' },
  not_connected: { label: 'Not connected — connects on first use or on their Connections page', variant: 'outline' },
};

function keyLabel(key: GatewayKeyStatus): string {
  if (key.state === 'revoking') return 'Being revoked';
  return key.projected ? 'Active, up to date' : 'Active — applying a change (usually seconds)';
}

/**
 * What a user can use and why: per server, the tools, the
 * groups granting them, and their own login where Nannos holds per-user logins; plus the
 * state of their gateway key (never the key).
 */
export function UserEffectiveAccessCard({
  userId,
  firstName,
  groups = [],
}: {
  userId: string;
  firstName?: string;
  /** The user's group memberships, to answer "why can't they use X?". */
  groups?: Array<{ group_id: number; group_name?: string | null }>;
}) {
  const queryClient = useQueryClient();
  const access = useQuery(getUserToolAccessApiV1AdminUsersUserIdToolAccessGetOptions({ path: { user_id: userId } }));
  const keys = useQuery(getUserGatewayKeyApiV1AdminUsersUserIdGatewayKeyGetOptions({ path: { user_id: userId } }));
  const serversQuery = useQuery(listMcpServersApiV1AdminMcpServersGetOptions());
  const allServers = useMemo(() => serversQuery.data?.servers ?? [], [serversQuery.data]);
  // This card lists Nannos grants only: with Gatana configured it says where Gatana access is.
  const gatewayNames = (serversQuery.data?.gateways ?? []).map((g) => g.name);
  const gatanaConfigured = gatewayNames.includes('gatana');
  const nannosServers = (serversQuery.data?.gateways ?? []).some((g) => g.supports_admin);
  const names = useMemo(() => new Map(allServers.map((s) => [s.name, s.display_name || s.name])), [allServers]);
  const servers = useMemo(() => access.data?.servers ?? [], [access.data]);
  const userKeys = keys.data?.keys ?? [];
  const who = firstName || 'This user';
  const [checked, setChecked] = useState('');
  const [serverSearch, setServerSearch] = useState('');
  const [keyAction, setKeyAction] = useState<'rotate' | 'revoke' | null>(null);
  const [keyError, setKeyError] = useState<string | null>(null);
  const [keyDone, setKeyDone] = useState<string | null>(null);
  const rotate = useMutation(rotateUserGatewayKeyApiV1AdminUsersUserIdGatewayKeyRotatePostMutation());
  const revoke = useMutation(revokeUserGatewayKeyApiV1AdminUsersUserIdGatewayKeyDeleteMutation());

  const runKeyAction = async () => {
    setKeyError(null);
    try {
      if (keyAction === 'rotate') await rotate.mutateAsync({ path: { user_id: userId } });
      else await revoke.mutateAsync({ path: { user_id: userId } });
      setKeyDone(keyAction === 'rotate' ? 'A new key replaced the old one.' : 'The key is revoked; a new one is minted on next use.');
      setKeyAction(null);
    } catch (e) {
      setKeyError(formatApiError(e));
    }
    await queryClient.invalidateQueries({
      queryKey: getUserGatewayKeyApiV1AdminUsersUserIdGatewayKeyGetQueryKey({ path: { user_id: userId } }),
    });
  };

  // "Why can't they use X?", from the server's grants and the user's groups (both loaded).
  const verdict = useMemo(() => {
    const server = allServers.find((s) => s.name === checked);
    if (!server) return null;
    const label = server.display_name || server.name;
    const reach = servers.find((s) => s.server === server.name);
    if (reach) return { ok: true, text: `${who} can use ${label} (${reach.tools ? `${reach.tools.length} tools` : 'all tools'}).` };
    const granted = (server.grants ?? []).map((g) => g.group_name ?? `#${g.group_id}`);
    const mine = new Set(groups.map((g) => g.group_id));
    if (granted.length === 0) return { ok: false, text: `${who} can't use ${label}: no group is granted it.` };
    const overlap = (server.grants ?? []).filter((g) => mine.has(g.group_id));
    if (overlap.length === 0) {
      return {
        ok: false,
        text: `${who} can't use ${label}: it's granted to ${granted.join(', ')}; ${who} is in none of them.`,
      };
    }
    return { ok: false, text: `${label} is granted to one of ${who}'s groups; access is being applied (usually seconds).` };
  }, [allServers, checked, servers, groups, who]);

  return (
    <Card>
      <CardHeader>
        <CardTitle>Effective tool access</CardTitle>
        <CardDescription>
          What {who === 'This user' ? 'this user' : who} can use, and which of their groups grants it. Change access on a
          group or a server.
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-4">
        <div className="flex flex-wrap items-center gap-2 text-sm">
          <span className="text-muted-foreground">Gateway key:</span>
          {keys.isLoading && <Loader2 className="h-4 w-4 animate-spin" />}
          {keys.error && <span className="text-destructive">{formatApiError(keys.error)}</span>}
          {!keys.isLoading && !keys.error && userKeys.length === 0 && (
            <Badge variant="outline" title="Minted the first time the user needs a tool">
              None yet
            </Badge>
          )}
          {userKeys.length > 0 && (
            <DropdownMenu>
              <DropdownMenuTrigger asChild>
                <Button variant="ghost" size="icon" className="h-7 w-7" aria-label="Gateway key actions">
                  <MoreHorizontal className="h-4 w-4" />
                </Button>
              </DropdownMenuTrigger>
              <DropdownMenuContent align="start">
                <DropdownMenuItem onSelect={() => setKeyAction('rotate')}>Rotate key</DropdownMenuItem>
                <DropdownMenuItem className="text-destructive focus:text-destructive" onSelect={() => setKeyAction('revoke')}>
                  Revoke key
                </DropdownMenuItem>
              </DropdownMenuContent>
            </DropdownMenu>
          )}
          {keyDone && <span className="text-xs text-muted-foreground">{keyDone}</span>}
          {userKeys.map((key) => (
            <Badge
              key={key.key_alias}
              variant={key.state === 'active' && key.projected ? 'secondary' : 'outline'}
              title={`${key.key_alias}${key.projected_at ? ` · projected ${new Date(key.projected_at).toLocaleString()}` : ''}`}
            >
              {keyLabel(key)}
            </Badge>
          ))}
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <span className="text-sm text-muted-foreground">Check a server:</span>
          <SearchableSelect
            className="w-64"
            value={checked}
            onChange={setChecked}
            options={allServers
              .filter((s) => {
                const q = serverSearch.trim().toLowerCase();
                return !q || s.name.includes(q) || (s.display_name ?? '').toLowerCase().includes(q);
              })
              .map((s) => ({ value: s.name, label: s.display_name || s.name, hint: s.name }))}
            onSearchChange={setServerSearch}
            placeholder="Choose a server"
            searchPlaceholder="Search servers…"
          />
          {verdict && (
            <span className={verdict.ok ? 'text-sm' : 'text-sm text-amber-700'} data-testid="access-verdict">
              {verdict.text}{' '}
              {!verdict.ok && (
                <Link to="/app/admin/mcp-servers" className="underline">
                  Open MCP Servers
                </Link>
              )}
            </span>
          )}
        </div>

        {access.error && (
          <Alert variant="destructive">
            <AlertDescription>{formatApiError(access.error)}</AlertDescription>
          </Alert>
        )}

        <Table>
          <TableHeader>
            <TableRow>
              <TableHead>Server</TableHead>
              <TableHead>Tools</TableHead>
              <TableHead>Granted by</TableHead>
              <TableHead>Own login</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {access.isLoading ? (
              <TableRow>
                <TableCell colSpan={4} className="text-center py-6">
                  <Loader2 className="h-4 w-4 animate-spin inline" />
                </TableCell>
              </TableRow>
            ) : servers.length === 0 ? (
              <TableRow>
                <TableCell colSpan={4} className="text-center py-6 text-muted-foreground" data-testid="effective-access-empty">
                  {effectiveAccessEmptyText(gatanaConfigured, nannosServers)}
                </TableCell>
              </TableRow>
            ) : (
              servers.map((entry) => (
                <TableRow key={entry.server}>
                  <TableCell>
                    <div className="font-medium">{names.get(entry.server) ?? entry.server}</div>
                    <code className="text-xs text-muted-foreground">{entry.server}</code>
                  </TableCell>
                  <TableCell>
                    {entry.tools ? (
                      <div className="flex flex-wrap gap-1">
                        {entry.tools.map((tool) => (
                          <Badge key={tool} variant="secondary" className="font-mono text-xs">
                            {tool}
                          </Badge>
                        ))}
                      </div>
                    ) : (
                      <Badge variant="outline">All tools</Badge>
                    )}
                  </TableCell>
                  <TableCell>
                    <div className="flex flex-wrap gap-1">
                      {entry.groups.map((g) => (
                        <Link key={g.group_id} to={`/app/admin/groups/${g.group_id}`}>
                          <Badge
                            variant="outline"
                            className="hover:bg-muted"
                            title={g.tools ? `Tools: ${g.tools.join(', ')}` : 'Every tool'}
                          >
                            {g.group_name ?? `#${g.group_id}`}
                            {g.tools ? ` (${g.tools.length})` : ''}
                          </Badge>
                        </Link>
                      ))}
                    </div>
                  </TableCell>
                  <TableCell>
                    {entry.connection ? (
                      <Badge variant={CONNECTION[entry.connection].variant}>{CONNECTION[entry.connection].label}</Badge>
                    ) : (
                      <span className="text-xs text-muted-foreground">Not needed</span>
                    )}
                  </TableCell>
                </TableRow>
              ))
            )}
          </TableBody>
        </Table>
        {gatanaConfigured && servers.length > 0 && (
          <p className="text-xs text-muted-foreground" data-testid="gatana-access-elsewhere">
            {GATANA_ACCESS_ELSEWHERE}
          </p>
        )}
      </CardContent>
      {keyAction && (
        <ConfirmDialog
          open
          onOpenChange={(o) => !o && !rotate.isPending && !revoke.isPending && setKeyAction(null)}
          title={keyAction === 'rotate' ? 'Rotate the gateway key?' : 'Revoke the gateway key?'}
          description={
            keyAction === 'rotate'
              ? `A new key replaces ${who}'s current one; running calls finish with the old one.`
              : `${who}'s key stops working at once; a new one is minted the next time ${who} needs a tool.`
          }
          confirmLabel={keyAction === 'rotate' ? 'Rotate key' : 'Revoke key'}
          variant={keyAction === 'revoke' ? 'destructive' : 'default'}
          isLoading={rotate.isPending || revoke.isPending}
          error={keyError}
          onConfirm={() => void runKeyAction()}
        />
      )}
    </Card>
  );
}
