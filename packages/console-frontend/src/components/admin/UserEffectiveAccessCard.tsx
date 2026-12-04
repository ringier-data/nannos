import { useMemo } from 'react';
import { Link } from 'react-router';
import { useQuery } from '@tanstack/react-query';
import { Loader2 } from 'lucide-react';
import {
  getUserGatewayKeyApiV1AdminUsersUserIdGatewayKeyGetOptions,
  getUserToolAccessApiV1AdminUsersUserIdToolAccessGetOptions,
  listMcpServersApiV1AdminMcpServersGetOptions,
} from '@/api/generated/@tanstack/react-query.gen';
import type { ConnectionState, GatewayKeyStatus } from '@/api/generated';
import { formatApiError } from '@/api/scheduler';
import { Badge } from '@/components/ui/badge';
import { Alert, AlertDescription } from '@/components/ui/alert';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table';

const CONNECTION: Record<ConnectionState, { label: string; variant: 'secondary' | 'outline' | 'destructive' }> = {
  connected: { label: 'Connected', variant: 'secondary' },
  expired: { label: 'Login expired', variant: 'destructive' },
  not_connected: { label: 'Not connected', variant: 'outline' },
};

function keyLabel(key: GatewayKeyStatus): string {
  if (key.state === 'revoking') return 'Being revoked';
  return key.projected ? 'Active, up to date' : 'Active, update pending';
}

/**
 * What a user can reach through the LiteLLM gateway and why: per server, the tools, the
 * groups granting them, and their own login where Nannos holds per-user logins; plus the
 * state of their gateway key (never the key).
 */
export function UserEffectiveAccessCard({ userId }: { userId: string }) {
  const access = useQuery(getUserToolAccessApiV1AdminUsersUserIdToolAccessGetOptions({ path: { user_id: userId } }));
  const keys = useQuery(getUserGatewayKeyApiV1AdminUsersUserIdGatewayKeyGetOptions({ path: { user_id: userId } }));
  const serversQuery = useQuery(listMcpServersApiV1AdminMcpServersGetOptions());
  const names = useMemo(
    () => new Map((serversQuery.data?.servers ?? []).map((s) => [s.name, s.display_name || s.name])),
    [serversQuery.data],
  );
  const servers = access.data?.servers ?? [];
  const userKeys = keys.data?.keys ?? [];

  return (
    <Card>
      <CardHeader>
        <CardTitle>Effective tool access</CardTitle>
        <CardDescription>
          What this user can reach through the LiteLLM gateway, and which of their groups grants it. Change it on a
          group's Tools card.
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
                <TableCell colSpan={4} className="text-center py-6 text-muted-foreground">
                  No group grants this user a tool server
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
      </CardContent>
    </Card>
  );
}
