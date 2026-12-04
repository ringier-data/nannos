import { useMemo, useState } from 'react';
import { Link } from 'react-router';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { ExternalLink, Loader2, Pencil, Plus, RefreshCw, Trash2 } from 'lucide-react';
import {
  deleteToolGrantApiV1AdminGroupsGroupIdToolGrantsServerDeleteMutation,
  listMcpServersApiV1AdminMcpServersGetOptions,
  listToolGrantsApiV1AdminGroupsGroupIdToolGrantsGetOptions,
  listToolGrantsApiV1AdminGroupsGroupIdToolGrantsGetQueryKey,
  putToolGrantApiV1AdminGroupsGroupIdToolGrantsServerPutMutation,
  testMcpServerApiV1AdminMcpServersNameTestPostMutation,
} from '@/api/generated/@tanstack/react-query.gen';
import type { GatewayMcpServer, GatewayMcpServerTestResult, ToolServerGrant } from '@/api/generated';
import { formatApiError } from '@/api/scheduler';
import { Button } from '@/components/ui/button';
import { Badge } from '@/components/ui/badge';
import { Checkbox } from '@/components/ui/checkbox';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { Alert, AlertDescription } from '@/components/ui/alert';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { ConfirmDialog } from '@/components/admin/ConfirmDialog';

type Mode = 'all' | 'chosen';

/** Tool names typed by hand (when the live list can't be loaded): space- or comma-separated. */
function splitTools(value: string): string[] {
  return Array.from(new Set(value.split(/[\s,]+/).map((t) => t.trim()).filter(Boolean)));
}

/**
 * The group's tool grants on the LiteLLM gateway (ADR-0018): which servers its members may
 * use, every tool or a chosen list. Covers every server the gateway serves, config-file
 * servers included, which the MCP Servers page shows read-only.
 */
export function GroupToolGrantsCard({ groupId }: { groupId: number }) {
  const queryClient = useQueryClient();
  const grantsQuery = useQuery(listToolGrantsApiV1AdminGroupsGroupIdToolGrantsGetOptions({ path: { group_id: groupId } }));
  const serversQuery = useQuery(listMcpServersApiV1AdminMcpServersGetOptions());
  const grants = grantsQuery.data?.grants ?? [];
  const servers = useMemo(() => serversQuery.data?.servers ?? [], [serversQuery.data]);
  const byName = useMemo(() => new Map(servers.map((s) => [s.name, s])), [servers]);

  const [dialogOpen, setDialogOpen] = useState(false);
  const [editing, setEditing] = useState<ToolServerGrant | null>(null);
  const [server, setServer] = useState('');
  const [mode, setMode] = useState<Mode>('all');
  const [chosen, setChosen] = useState<Set<string>>(new Set());
  const [typed, setTyped] = useState('');
  const [toolList, setToolList] = useState<GatewayMcpServerTestResult | null>(null);
  const [toolListError, setToolListError] = useState<string | null>(null);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [removing, setRemoving] = useState<ToolServerGrant | null>(null);
  const [removeError, setRemoveError] = useState<string | null>(null);

  const putMutation = useMutation(putToolGrantApiV1AdminGroupsGroupIdToolGrantsServerPutMutation());
  const deleteMutation = useMutation(deleteToolGrantApiV1AdminGroupsGroupIdToolGrantsServerDeleteMutation());
  const toolsMutation = useMutation(testMcpServerApiV1AdminMcpServersNameTestPostMutation());

  const refresh = () =>
    queryClient.invalidateQueries({
      queryKey: listToolGrantsApiV1AdminGroupsGroupIdToolGrantsGetQueryKey({ path: { group_id: groupId } }),
    });

  const loadTools = async (name: string) => {
    setToolList(null);
    setToolListError(null);
    if (!name) return;
    try {
      setToolList(await toolsMutation.mutateAsync({ path: { name } }));
    } catch (error) {
      setToolListError(formatApiError(error));
    }
  };

  const open = (grant: ToolServerGrant | null) => {
    setEditing(grant);
    setServer(grant?.server ?? '');
    setMode(grant?.tools ? 'chosen' : 'all');
    setChosen(new Set(grant?.tools ?? []));
    setTyped('');
    setSaveError(null);
    setToolList(null);
    setToolListError(null);
    setDialogOpen(true);
    if (grant?.tools) void loadTools(grant.server);
  };

  const listed = toolList?.ok ? (toolList.tools ?? []).map((t) => t.name) : [];
  // Tools granted earlier but no longer listed stay visible, so they can be unticked.
  const choices = Array.from(new Set([...listed, ...chosen])).sort();
  const picked = mode === 'all' ? null : Array.from(new Set([...chosen, ...splitTools(typed)]));
  const canSave = !!server && (picked === null || picked.length > 0);

  const save = async () => {
    setSaveError(null);
    try {
      await putMutation.mutateAsync({ path: { group_id: groupId, server }, body: { tools: picked } });
      setDialogOpen(false);
      refresh();
    } catch (error) {
      setSaveError(formatApiError(error));
    }
  };

  const remove = async () => {
    if (!removing) return;
    setRemoveError(null);
    try {
      await deleteMutation.mutateAsync({ path: { group_id: groupId, server: removing.server } });
      setRemoving(null);
      refresh();
    } catch (error) {
      setRemoveError(formatApiError(error));
    }
  };

  const grantable = servers.filter((s) => s.name === editing?.server || !grants.some((g) => g.server === s.name));
  const label = (s: GatewayMcpServer | undefined, name: string) => s?.display_name || name;

  return (
    <Card>
      <CardHeader className="flex flex-row items-start justify-between gap-4">
        <div className="space-y-1.5">
          <CardTitle>Tools</CardTitle>
          <CardDescription>
            The tool servers this group's members may use through the LiteLLM gateway, every tool or a chosen list.
            Servers are added on the{' '}
            <Link to="/app/admin/mcp-servers" className="underline">
              MCP Servers
            </Link>{' '}
            page.
          </CardDescription>
        </div>
        <Button size="sm" onClick={() => open(null)} disabled={servers.length === 0}>
          <Plus className="h-4 w-4 mr-2" />
          Grant a server
        </Button>
      </CardHeader>
      <CardContent className="space-y-3">
        {serversQuery.error && (
          <Alert>
            <AlertDescription>
              The gateway's servers could not be listed: {formatApiError(serversQuery.error)}
            </AlertDescription>
          </Alert>
        )}
        <Table>
          <TableHeader>
            <TableRow>
              <TableHead>Server</TableHead>
              <TableHead>Tools</TableHead>
              <TableHead className="w-24"></TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {grantsQuery.isLoading ? (
              <TableRow>
                <TableCell colSpan={3} className="text-center py-6">
                  <Loader2 className="h-4 w-4 animate-spin inline" />
                </TableCell>
              </TableRow>
            ) : grants.length === 0 ? (
              <TableRow>
                <TableCell colSpan={3} className="text-center py-6 text-muted-foreground">
                  No tool servers granted
                </TableCell>
              </TableRow>
            ) : (
              grants.map((grant) => {
                const s = byName.get(grant.server);
                return (
                  <TableRow key={grant.server}>
                    <TableCell>
                      <div className="font-medium">{label(s, grant.server)}</div>
                      <div className="flex items-center gap-2">
                        <code className="text-xs text-muted-foreground">{grant.server}</code>
                        {s?.source === 'config' && (
                          <Badge variant="outline" className="text-xs">
                            config file
                          </Badge>
                        )}
                        {!s && serversQuery.data && (
                          <Badge variant="outline" className="text-xs" title="The gateway does not serve it now">
                            not served
                          </Badge>
                        )}
                      </div>
                    </TableCell>
                    <TableCell>
                      {grant.tools ? (
                        <div className="flex flex-wrap gap-1">
                          {grant.tools.map((tool) => (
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
                      <div className="flex items-center gap-1">
                        <Button variant="ghost" size="icon" className="h-8 w-8" title="Change tools" onClick={() => open(grant)}>
                          <Pencil className="h-4 w-4" />
                        </Button>
                        <Button
                          variant="ghost"
                          size="icon"
                          className="h-8 w-8 text-destructive hover:text-destructive"
                          title="Remove"
                          onClick={() => {
                            setRemoveError(null);
                            setRemoving(grant);
                          }}
                        >
                          <Trash2 className="h-4 w-4" />
                        </Button>
                      </div>
                    </TableCell>
                  </TableRow>
                );
              })
            )}
          </TableBody>
        </Table>
      </CardContent>

      <Dialog open={dialogOpen} onOpenChange={(o) => !o && !putMutation.isPending && setDialogOpen(false)}>
        <DialogContent className="sm:max-w-lg max-h-[90vh] overflow-y-auto">
          <DialogHeader>
            <DialogTitle>{editing ? `Tools of ${label(byName.get(editing.server), editing.server)}` : 'Grant a server'}</DialogTitle>
            <DialogDescription>Members of this group may use every tool, or only the ones you choose.</DialogDescription>
          </DialogHeader>
          <div className="space-y-4 py-2">
            <div className="space-y-2">
              <Label htmlFor="grant-server">Server</Label>
              <Select
                value={server}
                onValueChange={(v) => {
                  setServer(v);
                  setChosen(new Set());
                  if (mode === 'chosen') void loadTools(v);
                }}
                disabled={!!editing}
              >
                <SelectTrigger id="grant-server">
                  <SelectValue placeholder="Choose a server" />
                </SelectTrigger>
                <SelectContent>
                  {(editing && !byName.get(editing.server) ? [{ name: editing.server } as GatewayMcpServer] : grantable).map(
                    (s) => (
                      <SelectItem key={s.name} value={s.name}>
                        {label(s, s.name)} ({s.name}){s.source === 'config' ? ' · config file' : ''}
                      </SelectItem>
                    ),
                  )}
                </SelectContent>
              </Select>
            </div>
            <div className="space-y-2">
              <Label htmlFor="grant-mode">Tools</Label>
              <Select
                value={mode}
                onValueChange={(v) => {
                  setMode(v as Mode);
                  if (v === 'chosen' && server && !toolList) void loadTools(server);
                }}
              >
                <SelectTrigger id="grant-mode">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="all">All tools (including ones added later)</SelectItem>
                  <SelectItem value="chosen">Chosen tools</SelectItem>
                </SelectContent>
              </Select>
            </div>

            {mode === 'chosen' && server && (
              <div className="space-y-2 rounded-md border p-3">
                <div className="flex items-center justify-between">
                  <span className="text-sm font-medium">The server's tools</span>
                  <Button
                    variant="ghost"
                    size="sm"
                    onClick={() => void loadTools(server)}
                    disabled={toolsMutation.isPending}
                  >
                    <RefreshCw className="h-3 w-3 mr-1" />
                    Reload
                  </Button>
                </div>
                {toolsMutation.isPending && (
                  <div className="flex items-center gap-2 text-sm text-muted-foreground">
                    <Loader2 className="h-4 w-4 animate-spin" />
                    Listing tools through the gateway…
                  </div>
                )}
                {toolListError && <p className="text-sm text-destructive">{toolListError}</p>}
                {toolList && !toolList.ok && (
                  <div className="space-y-2 text-sm">
                    <p className="text-muted-foreground">{toolList.error}</p>
                    {toolList.needs_login && toolList.connect_url && (
                      <Button asChild variant="outline" size="sm">
                        <a href={toolList.connect_url} target="_blank" rel="noreferrer">
                          Connect your account to list them
                          <ExternalLink className="h-3 w-3 ml-2" />
                        </a>
                      </Button>
                    )}
                  </div>
                )}
                <div className="max-h-56 overflow-y-auto space-y-1">
                  {choices.map((tool) => (
                    <div key={tool} className="flex items-center gap-2">
                      <Checkbox
                        id={`grant-tool-${tool}`}
                        checked={chosen.has(tool)}
                        onCheckedChange={(checked) =>
                          setChosen((prev) => {
                            const next = new Set(prev);
                            if (checked === true) next.add(tool);
                            else next.delete(tool);
                            return next;
                          })
                        }
                      />
                      <Label htmlFor={`grant-tool-${tool}`} className="font-mono text-xs font-normal">
                        {tool}
                      </Label>
                      {!listed.includes(tool) && toolList?.ok && (
                        <span className="text-xs text-muted-foreground">(not listed now)</span>
                      )}
                    </div>
                  ))}
                </div>
                <div className="space-y-1">
                  <Label htmlFor="grant-typed" className="text-xs font-normal text-muted-foreground">
                    Or type tool names
                  </Label>
                  <Input
                    id="grant-typed"
                    className="h-8 text-xs font-mono"
                    placeholder="search, read"
                    value={typed}
                    onChange={(e) => setTyped(e.target.value)}
                  />
                </div>
              </div>
            )}

            {saveError && (
              <Alert variant="destructive">
                <AlertDescription>{saveError}</AlertDescription>
              </Alert>
            )}
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setDialogOpen(false)} disabled={putMutation.isPending}>
              Cancel
            </Button>
            <Button onClick={() => void save()} disabled={!canSave || putMutation.isPending}>
              {putMutation.isPending && <Loader2 className="h-4 w-4 mr-2 animate-spin" />}
              {editing ? 'Save' : 'Grant'}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {removing && (
        <ConfirmDialog
          open={!!removing}
          onOpenChange={(o) => !o && !deleteMutation.isPending && setRemoving(null)}
          title="Remove tool access"
          description={
            `Members of this group lose ${label(byName.get(removing.server), removing.server)} ` +
            '(unless another of their groups grants it), within a few seconds.' +
            (removeError ? `\n\n${removeError}` : '')
          }
          confirmLabel="Remove"
          variant="destructive"
          onConfirm={() => void remove()}
          isLoading={deleteMutation.isPending}
        />
      )}
    </Card>
  );
}
