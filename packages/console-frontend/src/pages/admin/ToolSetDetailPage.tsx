import { useMemo, useRef, useState } from 'react';
import { Link, useNavigate, useParams } from 'react-router';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { AlertTriangle, ArrowLeft, Loader2, MoreHorizontal, X } from 'lucide-react';
import { toast } from 'sonner';
import {
  deleteToolSetMutation,
  getToolSetOptions,
  getToolSetQueryKey,
  listToolSetsQueryKey,
  updateToolSetMutation,
} from '@/api/generated/@tanstack/react-query.gen';
import type { ToolSet, ToolSetGroup, ToolSetUpdate } from '@/api/generated';
import type { ActionOutcome } from '@nannos/embed-sdk';
import { formatApiError } from '@/api/scheduler';
import { Alert, AlertDescription } from '@/components/ui/alert';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { ConfirmDialog } from '@/components/admin/ConfirmDialog';
import { CopyButton } from '@/components/admin/mcp/CopyButton';
import { GroupGrantPicker } from '@/components/GroupGrantPicker';
import { NannosForm } from '@/components/nannos/NannosForm';
import { ToolSetCoverage } from '@/components/admin/toolsets/ToolSetCoverage';
import { ToolSetToolPicker, type PickerShow } from '@/components/admin/toolsets/ToolSetToolPicker';
import {
  MAX_ENTRIES,
  coverage as coverageOf,
  describeToolChanges,
  draftOf,
  removeEntries,
  sameEntries,
  staleReferences,
  type Catalogue,
  type ServerLabeller,
  type ToolDraft,
} from '@/components/admin/toolsets/toolSetDraft';
import { GroupAccessCheck } from '@/components/admin/toolsets/GroupAccessCheck';
import { useToolCatalogue } from '@/components/admin/toolsets/useToolCatalogue';
import { normalizeToolEntries } from '@/lib/mcpTools';
import type { McpServerNeedsConnection } from '@/api/generated/types.gen';

const LIST = '/app/admin/tool-sets';

function plural(n: number, one: string, many: string): string {
  return `${n} ${n === 1 ? one : many}`;
}

function BackLink() {
  return (
    <Link to={LIST} className="inline-flex items-center gap-1 text-sm text-muted-foreground hover:text-foreground">
      <ArrowLeft className="h-4 w-4" /> Tool Sets
    </Link>
  );
}

/**
 * One tool set: what it serves and to whom. The tools are picked per server (a whole
 * server, or chosen tools), the groups from the group list, and nothing changes until
 * Save: the bar at the bottom says what saving would do.
 */
export function ToolSetDetailPage() {
  const { id = '' } = useParams<{ id: string }>();
  const setId = Number(id);
  const valid = Number.isInteger(setId) && setId > 0;
  const setQuery = useQuery({ ...getToolSetOptions({ path: { set_id: setId } }), enabled: valid, retry: false });
  const tools = useToolCatalogue();

  if (valid && setQuery.isLoading) {
    return (
      <div className="flex justify-center p-12">
        <Loader2 className="h-6 w-6 animate-spin" />
      </div>
    );
  }
  if (!setQuery.data) {
    return (
      <div className="space-y-4 p-4">
        <BackLink />
        <Alert variant="destructive">
          <AlertDescription>
            {setQuery.error ? formatApiError(setQuery.error) : `No tool set "${id}".`}
          </AlertDescription>
        </Alert>
      </div>
    );
  }
  // Keyed by the set as saved: after a save (or another administrator's change) the
  // editor starts again from what is stored.
  return (
    <ToolSetEditor
      key={`${setQuery.data.id}|${setQuery.data.updated_at}`}
      toolSet={setQuery.data}
      catalogue={tools.catalogue}
      catalogueLoading={tools.isLoading}
      catalogueError={tools.error}
      needs={tools.needs}
      label={tools.label}
    />
  );
}

function ToolSetEditor({
  toolSet,
  catalogue,
  catalogueLoading,
  catalogueError,
  needs,
  label,
}: {
  toolSet: ToolSet;
  catalogue: Catalogue | null;
  catalogueLoading: boolean;
  catalogueError: unknown;
  needs: McpServerNeedsConnection[];
  label: ServerLabeller;
}) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const groupsRef = useRef<HTMLDivElement>(null);
  const toolsRef = useRef<HTMLDivElement>(null);

  const savedGroups = useMemo(() => toolSet.groups ?? [], [toolSet.groups]);
  // The stored entries as the picker reads them: an entry kept under a legacy gateway name
  // is the key of the tool it names once the tool list is known.
  const baseline = useMemo(
    () => (catalogue ? normalizeToolEntries(toolSet.tools ?? [], [...catalogue.tools]) : (toolSet.tools ?? [])),
    [toolSet.tools, catalogue],
  );

  const [name, setName] = useState(toolSet.name);
  const [description, setDescription] = useState(toolSet.description ?? '');
  const [groups, setGroups] = useState<ToolSetGroup[]>(savedGroups);
  // `null` until the tools are touched: the draft is then the stored list itself.
  const [toolDraft, setToolDraft] = useState<ToolDraft | null>(null);
  const [server, setServer] = useState<string | null>(null);
  const [show, setShow] = useState<PickerShow>('all');
  const [removing, setRemoving] = useState(false);
  // From the click on Save until the saved set is back: the stored set replaces the draft
  // only then, so Save must not be offered again in between.
  const [busy, setBusy] = useState(false);

  const draft = useMemo(() => toolDraft ?? draftOf(baseline), [toolDraft, baseline]);
  const covered = useMemo(() => coverageOf(draft.entries, catalogue, label), [draft.entries, catalogue, label]);
  const stale = useMemo(() => staleReferences(draft.entries, catalogue), [draft.entries, catalogue]);

  const toolsChanged = toolDraft !== null && !sameEntries(toolDraft.entries, baseline);
  const nameChanged = name.trim() !== toolSet.name;
  const descriptionChanged = description.trim() !== (toolSet.description ?? '');
  const savedGroupIds = new Set(savedGroups.map((g) => g.id));
  const groupIds = new Set(groups.map((g) => g.id));
  const groupsAdded = groups.filter((g) => !savedGroupIds.has(g.id)).length;
  const groupsRemoved = savedGroups.filter((g) => !groupIds.has(g.id)).length;
  const dirty = toolsChanged || nameChanged || descriptionChanged || groupsAdded > 0 || groupsRemoved > 0;

  const changes = [
    ...(toolsChanged ? describeToolChanges(baseline, draft.entries, label) : []),
    ...(groupsAdded ? [`${plural(groupsAdded, 'group', 'groups')} added`] : []),
    ...(groupsRemoved ? [`${plural(groupsRemoved, 'group', 'groups')} removed`] : []),
    ...(nameChanged ? ['name changed'] : []),
    ...(descriptionChanged ? ['description changed'] : []),
  ];

  const overCap = draft.entries.length > MAX_ENTRIES;
  const problem = !name.trim()
    ? 'A name is required.'
    : overCap
      ? `A set holds at most ${MAX_ENTRIES} entries; this one has ${draft.entries.length}. Remove some, or switch a server to all tools.`
      : null;

  const refresh = () =>
    Promise.all([
      queryClient.invalidateQueries({ queryKey: getToolSetQueryKey({ path: { set_id: toolSet.id } }) }),
      queryClient.invalidateQueries({ queryKey: listToolSetsQueryKey() }),
    ]);

  const updateMutation = useMutation({
    ...updateToolSetMutation(),
    onError: (error) => {
      toast.error(`Failed to save tool set: ${formatApiError(error)}`);
    },
  });
  const deleteMutation = useMutation({
    ...deleteToolSetMutation(),
    onSuccess: async () => {
      toast.success('Tool set removed');
      await queryClient.invalidateQueries({ queryKey: listToolSetsQueryKey() });
      navigate(LIST);
    },
    onError: (error) => {
      toast.error(`Failed to remove tool set: ${formatApiError(error)}`);
    },
  });

  // The mutation's onError toasts; this only reports the outcome to the assistant.
  const save = async (): Promise<ActionOutcome> => {
    if (problem) return { ok: false, detail: problem };
    if (!dirty) return true;
    const body: ToolSetUpdate = {};
    if (nameChanged) body.name = name.trim();
    if (descriptionChanged) body.description = description.trim() || null;
    // Only what was changed is sent: an untouched tool list is never rewritten.
    if (toolsChanged) body.tools = draft.entries;
    if (groupsAdded > 0 || groupsRemoved > 0) body.group_ids = groups.map((g) => g.id);
    setBusy(true);
    try {
      await updateMutation.mutateAsync({ path: { set_id: toolSet.id }, body });
      toast.success('Tool set saved');
      // The refreshed set remounts the editor (see the key above), so the draft resets.
      await refresh();
      return true;
    } catch (error) {
      return { ok: false, detail: formatApiError(error) };
    } finally {
      setBusy(false);
    }
  };

  const discard = () => {
    setName(toolSet.name);
    setDescription(toolSet.description ?? '');
    setGroups(savedGroups);
    setToolDraft(null);
  };

  const review = () => {
    if (stale.length === 0) return;
    setServer(stale[0].server);
    setShow('in_set');
    toolsRef.current?.scrollIntoView({ behavior: 'smooth', block: 'start' });
  };

  const toggleGroup = (group: ToolSetGroup) =>
    setGroups((current) =>
      current.some((g) => g.id === group.id) ? current.filter((g) => g.id !== group.id) : [...current, group],
    );

  const unassigned = savedGroups.length === 0;
  const saving = busy || updateMutation.isPending;

  return (
    <div className="space-y-6 p-4">
      <NannosForm
        type="ToolSet"
        id={toolSet.id}
        fields={{ name: [name, setName], description: [description, setDescription] }}
        save={save}
        dirty={dirty}
      />
      <BackLink />

      <div className="flex flex-wrap items-start justify-between gap-4">
        <div className="min-w-0 space-y-2">
          <div className="flex flex-wrap items-center gap-2">
            <h1 className="text-2xl font-bold tracking-tight">{toolSet.name}</h1>
            {unassigned && (
              <Badge variant="outline" className="border-amber-500 text-amber-700">
                Not assigned
              </Badge>
            )}
          </div>
          {toolSet.description && <p className="text-sm">{toolSet.description}</p>}
          <div className="flex flex-wrap items-center gap-2">
            <code className="break-all rounded bg-muted px-1.5 py-0.5 text-xs">{toolSet.url ?? `…/sets/${toolSet.slug}`}</code>
            {toolSet.url && <CopyButton text={toolSet.url} label="Copy URL" />}
          </div>
          <ToolSetCoverage coverage={covered} max={6} />
        </div>
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <Button variant="ghost" size="icon" aria-label="More">
              <MoreHorizontal className="h-4 w-4" />
            </Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align="end">
            <DropdownMenuItem className="text-destructive focus:text-destructive" onSelect={() => setRemoving(true)}>
              Remove tool set
            </DropdownMenuItem>
          </DropdownMenuContent>
        </DropdownMenu>
      </div>

      {unassigned && (
        <Alert className="border-amber-500/50 bg-amber-500/10" data-testid="not-assigned-alert">
          <AlertTriangle className="h-4 w-4 text-amber-600" />
          <AlertDescription className="flex flex-wrap items-center justify-between gap-2">
            <span>
              Not assigned to any group, so nobody can use this set.
              {groups.length > 0 && ' Save to assign the groups you picked.'}
            </span>
            <Button
              type="button"
              size="sm"
              variant="outline"
              onClick={() => groupsRef.current?.scrollIntoView({ behavior: 'smooth', block: 'start' })}
            >
              Assign groups
            </Button>
          </AlertDescription>
        </Alert>
      )}

      {stale.length > 0 && (
        <Alert className="border-amber-500/50 bg-amber-500/10" data-testid="stale-alert">
          <AlertTriangle className="h-4 w-4 text-amber-600" />
          <AlertDescription className="flex flex-wrap items-center justify-between gap-2">
            <span>
              <span className="font-medium">
                {stale.length === 1
                  ? '1 tool in this set was not found in your tool list.'
                  : `${stale.length} tools in this set were not found in your tool list.`}
              </span>{' '}
              {stale.length === 1 ? 'It' : 'They'} may have been removed or renamed, or you may not have access to{' '}
              {stale.length === 1 ? 'it' : 'them'} yourself. A member who does have {stale.length === 1 ? 'it' : 'one'}{' '}
              still sees it.
            </span>
            <span className="flex gap-2">
              <Button type="button" size="sm" variant="outline" onClick={review}>
                Review
              </Button>
              <Button
                type="button"
                size="sm"
                variant="outline"
                disabled={saving}
                onClick={() =>
                  setToolDraft(
                    removeEntries(
                      draft,
                      stale.map((ref) => ref.entry),
                    ),
                  )
                }
              >
                {stale.length === 1 ? 'Remove it' : `Remove all ${stale.length}`}
              </Button>
            </span>
          </AlertDescription>
        </Alert>
      )}

      <Card ref={toolsRef}>
        <CardHeader>
          <CardTitle>Tools</CardTitle>
          <CardDescription>
            Picked from your own tools, server by server. A member sees the tools of this set that they already have,
            and no others.
          </CardDescription>
        </CardHeader>
        <CardContent>
          <ToolSetToolPicker
            draft={draft}
            onChange={setToolDraft}
            catalogue={catalogue}
            loading={catalogueLoading}
            error={catalogueError}
            needs={needs}
            label={label}
            server={server}
            onServerChange={setServer}
            show={show}
            onShowChange={setShow}
            disabled={saving}
          />
        </CardContent>
      </Card>

      <Card ref={groupsRef}>
        <CardHeader>
          <CardTitle>Groups</CardTitle>
          <CardDescription>
            Members of these groups can add the set's URL to an app. Assigning a group offers it this
            set; it does not give its members the tools.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          <div className="flex min-h-6 flex-wrap gap-1" data-testid="assigned-groups">
            {groups.length === 0 ? (
              <span className="text-sm text-muted-foreground">
                No group yet: nobody can use this set until it is assigned to one.
              </span>
            ) : (
              groups.map((group) => (
                <Badge key={group.id} variant="secondary" className="gap-1">
                  {group.name}
                  <button
                    type="button"
                    aria-label={`Remove ${group.name}`}
                    className="hover:text-destructive"
                    disabled={saving}
                    onClick={() => toggleGroup(group)}
                  >
                    <X className="h-3 w-3" />
                  </button>
                </Badge>
              ))
            )}
          </div>
          <GroupAccessCheck groups={groups} entries={draft.entries} label={label} />
          <GroupGrantPicker
            scope="all"
            // Assignment has no role: the Access cell is the Assign button below.
            roleOf={() => undefined}
            onGrant={() => undefined}
            emptyMessage="There are no groups yet."
            accessHeader="This set"
            renderAccess={(group) => {
              const assigned = groupIds.has(group.id);
              return (
                <Button
                  type="button"
                  size="sm"
                  variant={assigned ? 'secondary' : 'outline'}
                  aria-pressed={assigned}
                  disabled={saving}
                  onClick={() => toggleGroup({ id: group.id, name: group.name })}
                >
                  {assigned ? 'Assigned' : 'Assign'}
                </Button>
              );
            }}
          />
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle>Details</CardTitle>
        </CardHeader>
        <CardContent className="grid gap-4 sm:grid-cols-2">
          <div className="space-y-2">
            <Label htmlFor="tool-set-name">Name</Label>
            <Input id="tool-set-name" value={name} disabled={saving} onChange={(e) => setName(e.target.value)} />
          </div>
          <div className="space-y-2">
            <Label htmlFor="tool-set-slug">Slug</Label>
            <Input id="tool-set-slug" className="font-mono" value={toolSet.slug} disabled readOnly />
            <p className="text-xs text-muted-foreground">The last part of the URL. It cannot change: apps store the URL.</p>
          </div>
          <div className="space-y-2 sm:col-span-2">
            <Label htmlFor="tool-set-description">Description (optional)</Label>
            <Input
              id="tool-set-description"
              value={description}
              disabled={saving}
              onChange={(e) => setDescription(e.target.value)}
            />
          </div>
        </CardContent>
      </Card>

      {dirty && (
        <div
          className="sticky bottom-0 z-10 -mx-4 flex flex-wrap items-center justify-between gap-3 border-t bg-background px-4 py-3 shadow-[0_-2px_8px_rgba(0,0,0,0.06)]"
          role="region"
          aria-label="Unsaved changes"
          data-testid="save-bar"
        >
          <p className="min-w-0 text-sm">
            <span className="font-medium">Unsaved changes</span>
            {changes.length > 0 && <span className="text-muted-foreground"> · {changes.join(' · ')}</span>}
            {problem && <span className="block text-destructive">{problem}</span>}
          </p>
          <div className="flex gap-2">
            <Button type="button" variant="outline" disabled={saving} onClick={discard}>
              Discard
            </Button>
            <Button type="button" disabled={saving || !!problem} onClick={() => void save()}>
              {saving ? 'Saving…' : 'Save'}
            </Button>
          </div>
        </div>
      )}

      <ConfirmDialog
        open={removing}
        onOpenChange={(open) => !open && setRemoving(false)}
        title="Remove Tool Set"
        description={`Remove "${toolSet.name}"? Apps connected to its URL will list no tools from then on. Nobody loses access to a tool: the full Nannos MCP URL still serves each user's own tools.`}
        confirmLabel="Remove"
        variant="destructive"
        onConfirm={() => deleteMutation.mutate({ path: { set_id: toolSet.id } })}
        isLoading={deleteMutation.isPending}
      />
    </div>
  );
}
