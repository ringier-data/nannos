import { useMemo, useState } from 'react';
import { Link } from 'react-router';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Loader2, Plus } from 'lucide-react';
import {
  deleteToolGrantApiV1AdminGroupsGroupIdToolGrantsServerDeleteMutation,
  listMcpServersApiV1AdminMcpServersGetOptions,
  listToolGrantsApiV1AdminGroupsGroupIdToolGrantsGetOptions,
  listToolGrantsApiV1AdminGroupsGroupIdToolGrantsGetQueryKey,
  putToolGrantApiV1AdminGroupsGroupIdToolGrantsServerPutMutation,
} from '@/api/generated/@tanstack/react-query.gen';
import type { GatewayMcpServer } from '@/api/generated';
import { formatApiError } from '@/api/scheduler';
import { Button } from '@/components/ui/button';
import { Label } from '@/components/ui/label';
import { Alert, AlertDescription } from '@/components/ui/alert';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { SearchableSelect } from '@/components/SearchableSelect';
import { ToolGrantEditor, type GrantRow } from '@/components/admin/mcp/ToolGrantEditor';
import { ToolPickerDialog } from '@/components/admin/mcp/ToolPickerDialog';
import { serverLabel, toolsLabel } from '@/components/admin/mcp/access';
import { ConfirmDialog } from '@/components/admin/ConfirmDialog';
import { gatanaSettled, useGatanaServers } from '@/components/admin/mcp/gatanaServers';
import {
  grantMovingNotice,
  grantUnknownNotice,
  isMoving,
  revokeMovingNotice,
  revokeUnknownNotice,
} from '@/components/admin/mcp/takeover';

const SIGN_IN = { none: 'No sign-in', shared_key: 'One shared key', user_login: 'Each user signs in' } as const;

/**
 * The tool servers a group's members may use (ADR-0018): the same access table and tool
 * picker as a server's own Access, transposed — rows are servers. Every change is written
 * at once, one grant at a time. Administrators only (it reads and writes admin routes). A
 * server Gatana serves by the same name is moving here: removing its grant is confirmed
 * (members fall back to Gatana's copy), and granting one whose users each sign in says
 * they must sign in again.
 */
export function GroupToolGrantsCard({
  groupId,
  groupName,
  memberCount,
}: {
  groupId: number;
  groupName?: string;
  /** The group's members, for "N people must sign in again" (omitted: not said). */
  memberCount?: number;
}) {
  const queryClient = useQueryClient();
  const grantsQuery = useQuery(listToolGrantsApiV1AdminGroupsGroupIdToolGrantsGetOptions({ path: { group_id: groupId } }));
  const serversQuery = useQuery(listMcpServersApiV1AdminMcpServersGetOptions());
  const grants = useMemo(() => grantsQuery.data?.grants ?? [], [grantsQuery.data]);
  const servers = useMemo(() => serversQuery.data?.servers ?? [], [serversQuery.data]);
  const byName = useMemo(() => new Map(servers.map((s) => [s.name, s])), [servers]);
  const who = groupName || 'this group';
  const gatana = useGatanaServers(
    serversQuery.data ? serversQuery.data.gateways.some((g) => g.name === 'gatana') : undefined
  );
  const gatanaKnown = gatanaSettled(gatana.state);
  const [confirmRemove, setConfirmRemove] = useState<string[] | null>(null);

  const [error, setError] = useState<string | null>(null);
  const [picking, setPicking] = useState<{ servers: string[]; initial: string[] } | null>(null);
  const [granting, setGranting] = useState(false);
  const [newServer, setNewServer] = useState('');
  const [newTools, setNewTools] = useState<string[] | null>(null);
  const [serverSearch, setServerSearch] = useState('');
  const [pickingNew, setPickingNew] = useState(false);

  const put = useMutation(putToolGrantApiV1AdminGroupsGroupIdToolGrantsServerPutMutation());
  const del = useMutation(deleteToolGrantApiV1AdminGroupsGroupIdToolGrantsServerDeleteMutation());
  const busy = put.isPending || del.isPending;

  const refresh = () =>
    queryClient.invalidateQueries({
      queryKey: listToolGrantsApiV1AdminGroupsGroupIdToolGrantsGetQueryKey({ path: { group_id: groupId } }),
    });

  /** Each server in turn; every failure is named, the rest still apply. */
  const each = async (names: string[], write: (server: string) => Promise<unknown>) => {
    setError(null);
    const failed: string[] = [];
    for (const server of names) {
      try {
        await write(server);
      } catch (e) {
        failed.push(`${server}: ${formatApiError(e)}`);
      }
    }
    if (failed.length) setError(failed.join('; '));
    await refresh();
  };
  const setTools = (names: string[], tools: string[] | null) =>
    each(names, (server) => put.mutateAsync({ path: { group_id: groupId, server }, body: { tools } }));
  const remove = (names: string[]) => each(names, (server) => del.mutateAsync({ path: { group_id: groupId, server } }));
  /** Removing a moving server's grant asks first: its members fall back to Gatana's copy. */
  const askRemove = (names: string[]) => {
    if (!gatanaKnown || names.some((n) => isMoving({ name: n }, gatana.names))) setConfirmRemove(names);
    else void remove(names);
  };

  const rows: GrantRow[] = grants.map((g) => {
    const s = byName.get(g.server);
    return {
      key: g.server,
      title: s ? serverLabel(s) : g.server,
      subtitle: (
        <>
          <code>{g.server}</code>
          {s ? ` · ${SIGN_IN[s.auth]}` : serversQuery.data ? ' · not served now' : ''}
          {s?.source === 'config' ? ' · config file' : ''}
        </>
      ),
      tools: g.tools ?? null,
    };
  });
  const grantable = servers.filter((s) => !grants.some((g) => g.server === s.name));
  const q = serverSearch.trim().toLowerCase();
  const options = grantable
    .filter((s) => !q || s.name.includes(q) || (s.display_name ?? '').toLowerCase().includes(q))
    .map((s: GatewayMcpServer) => ({
      value: s.name,
      label: serverLabel(s),
      hint: `${s.name} · ${SIGN_IN[s.auth]}${isMoving(s, gatana.names) ? " · moving: takes over Gatana's copy for this group" : ''}`,
    }));
  const chosenServer = byName.get(newServer);
  const chosenMoving = !!chosenServer && isMoving(chosenServer, gatana.names);

  const closeGrant = () => {
    setGranting(false);
    setNewServer('');
    setNewTools(null);
  };

  return (
    <Card>
      <CardHeader className="flex flex-row items-start justify-between gap-4">
        <div className="space-y-1.5">
          <CardTitle>Tool servers</CardTitle>
          <CardDescription>
            Tool servers this group's members can use: all of a server's tools, or the ones you choose. Servers are
            added on the{' '}
            <Link to="/app/admin/mcp-servers" className="underline">
              MCP Servers
            </Link>{' '}
            page.
          </CardDescription>
        </div>
        <Button size="sm" onClick={() => setGranting(true)} disabled={grantable.length === 0}>
          <Plus className="h-4 w-4 mr-2" />
          Grant a tool server
        </Button>
      </CardHeader>
      <CardContent className="space-y-3">
        {serversQuery.error && (
          <Alert>
            <AlertDescription>The tool servers could not be listed: {formatApiError(serversQuery.error)}</AlertDescription>
          </Alert>
        )}
        {error && (
          <Alert variant="destructive">
            <AlertDescription>{error}</AlertDescription>
          </Alert>
        )}
        {grantsQuery.isLoading ? (
          <div className="flex justify-center py-6">
            <Loader2 className="h-4 w-4 animate-spin" />
          </div>
        ) : (
          <ToolGrantEditor
            rows={rows}
            rowNoun="Server"
            disabled={busy}
            onSetAll={(keys) => void setTools(keys, null)}
            onChoose={(keys) =>
              setPicking({
                servers: keys,
                initial: keys.length === 1 ? (grants.find((g) => g.server === keys[0])?.tools ?? []) : [],
              })
            }
            onRemove={(keys) => askRemove(keys)}
            empty={
              <div className="flex flex-col items-center gap-2 rounded-md border border-dashed p-6 text-center text-sm text-muted-foreground">
                This group can't use any tool server yet.
                <Button size="sm" onClick={() => setGranting(true)} disabled={grantable.length === 0}>
                  Grant a tool server
                </Button>
              </div>
            }
          />
        )}
      </CardContent>

      {/* Choose tools for existing grants (one server: its own list; several: typed or the first's list). */}
      <ToolPickerDialog
        open={!!picking}
        serverName={picking?.servers.length === 1 ? picking.servers[0] : undefined}
        serverLabel={
          picking?.servers.length === 1
            ? (byName.get(picking.servers[0]) ? serverLabel(byName.get(picking.servers[0])!) : picking.servers[0])
            : `${picking?.servers.length ?? 0} servers'`
        }
        forWhom={who}
        initial={picking?.initial ?? []}
        onCancel={() => setPicking(null)}
        onSave={(tools) => {
          if (picking) void setTools(picking.servers, tools);
          setPicking(null);
        }}
      />

      <Dialog open={granting} onOpenChange={(o) => !o && !busy && closeGrant()}>
        <DialogContent className="sm:max-w-lg">
          <DialogHeader>
            <DialogTitle>Grant a tool server to {who}</DialogTitle>
            <DialogDescription>Its members can use all of its tools, or only the ones you choose.</DialogDescription>
          </DialogHeader>
          <div className="space-y-4 py-2">
            <div className="space-y-2">
              <Label htmlFor="grant-server">Server</Label>
              <SearchableSelect
                id="grant-server"
                value={newServer}
                onChange={(v) => {
                  setNewServer(v);
                  setNewTools(null);
                }}
                options={options}
                onSearchChange={setServerSearch}
                total={options.length}
                placeholder="Choose a server"
                searchPlaceholder="Search servers…"
              />
            </div>
            <div className="space-y-1" role="radiogroup" aria-label="Tools">
              <Label>Tools</Label>
              <div className="flex flex-wrap gap-2">
                <Button
                  type="button"
                  size="sm"
                  role="radio"
                  aria-checked={newTools === null}
                  variant={newTools === null ? 'default' : 'outline'}
                  onClick={() => setNewTools(null)}
                >
                  All tools (including ones added later)
                </Button>
                <Button
                  type="button"
                  size="sm"
                  role="radio"
                  aria-checked={newTools !== null}
                  variant={newTools !== null ? 'default' : 'outline'}
                  disabled={!newServer}
                  onClick={() => setPickingNew(true)}
                >
                  {newTools === null ? 'Only chosen tools…' : `${toolsLabel(newTools)} — change`}
                </Button>
              </div>
            </div>
            {chosenServer && (chosenMoving || !gatanaKnown) && chosenServer.auth === 'user_login' && (
              <Alert className="border-amber-500/50 bg-amber-500/10" data-testid="grant-moving-notice">
                <AlertDescription className="text-xs">
                  {chosenMoving
                    ? grantMovingNotice(chosenServer.name, memberCount ?? null)
                    : grantUnknownNotice(chosenServer.name, gatana.state)}
                </AlertDescription>
              </Alert>
            )}
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={closeGrant} disabled={busy}>
              Cancel
            </Button>
            <Button
              disabled={!newServer || busy}
              onClick={() =>
                void setTools([newServer], newTools).then(() => {
                  closeGrant();
                })
              }
            >
              {busy && <Loader2 className="h-4 w-4 mr-2 animate-spin" />}
              Grant
            </Button>
          </DialogFooter>
          <ToolPickerDialog
            open={pickingNew}
            serverName={newServer || undefined}
            serverLabel={chosenServer ? serverLabel(chosenServer) : newServer}
            forWhom={who}
            initial={newTools ?? []}
            onCancel={() => setPickingNew(false)}
            onSave={(tools) => {
              setNewTools(tools);
              setPickingNew(false);
            }}
          />
        </DialogContent>
      </Dialog>
      {confirmRemove && (
        <ConfirmDialog
          open
          onOpenChange={(o) => !o && setConfirmRemove(null)}
          title={`Remove ${confirmRemove.length === 1 ? 'this server' : `${confirmRemove.length} servers`} from ${who}?`}
          description={
            gatanaKnown
              ? confirmRemove
                  .filter((n) => isMoving({ name: n }, gatana.names))
                  .map((n) => revokeMovingNotice(who, n))
                  .join(' ')
              : confirmRemove.map((n) => revokeUnknownNotice(who, n, gatana.state)).join(' ')
          }
          confirmLabel="Remove access"
          onConfirm={() => {
            const names = confirmRemove;
            setConfirmRemove(null);
            void remove(names);
          }}
        />
      )}
    </Card>
  );
}
