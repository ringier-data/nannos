import { useMemo, useState } from 'react';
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
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs';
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
import {
  accessSummary,
  groupsTabLabel,
  pinnedServers,
  toolsTabLabel,
  unsavedGroupIds,
  withTouched,
} from '@/components/admin/toolsets/toolSetPage';
import { useGroupAccess } from '@/components/admin/toolsets/useGroupAccess';
import { useToolCatalogue } from '@/components/admin/toolsets/useToolCatalogue';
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

type PageTab = 'tools' | 'groups';

/**
 * One tool set: what it serves and to whom. The header is the summary (name, URL, the
 * servers it serves, the groups it is available to) and always shows the draft; the two
 * things edited are the tabs below it, Tools and Groups. Nothing changes until Save: the
 * bar at the bottom says what saving would do, and is the only "not saved yet" marker.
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

  const savedGroups = useMemo(() => toolSet.groups ?? [], [toolSet.groups]);
  // The stored entries, as they are: a set holds keys and console tool names only (the backend
  // refuses anything else), so there is no legacy spelling to read as something else.
  const baseline = useMemo(() => toolSet.tools ?? [], [toolSet.tools]);

  const [name, setName] = useState(toolSet.name);
  const [description, setDescription] = useState(toolSet.description ?? '');
  const [groups, setGroups] = useState<ToolSetGroup[]>(savedGroups);
  // `null` until the tools are touched: the draft is then the stored list itself.
  const [toolDraft, setToolDraft] = useState<ToolDraft | null>(null);
  // Servers whose tools were changed since the set was loaded: they keep their place in
  // the picker's rail until the saved set is back (this editor is remounted then).
  const [touched, setTouched] = useState<ReadonlySet<string>>(new Set());
  // Page state, so it survives a switch between the tabs.
  const [tab, setTab] = useState<PageTab>('tools');
  const [server, setServer] = useState<string | null>(null);
  const [show, setShow] = useState<PickerShow>('all');
  const [editingDetails, setEditingDetails] = useState(false);
  const [removing, setRemoving] = useState(false);
  // From the click on Save until the saved set is back: the stored set replaces the draft
  // only then, so Save must not be offered again in between.
  const [busy, setBusy] = useState(false);

  const draft = useMemo(() => toolDraft ?? draftOf(baseline), [toolDraft, baseline]);
  const covered = useMemo(() => coverageOf(draft.entries, catalogue, label), [draft.entries, catalogue, label]);
  const stale = useMemo(() => staleReferences(draft.entries, catalogue), [draft.entries, catalogue]);
  const pinned = useMemo(() => pinnedServers(baseline, touched), [baseline, touched]);
  const access = useGroupAccess(groups, draft.entries);
  const accessLine = accessSummary(access);

  const changeTools = (next: ToolDraft) => {
    setTouched((current) => withTouched(current, draft.entries, next.entries));
    setToolDraft(next);
  };

  const toolsChanged = toolDraft !== null && !sameEntries(toolDraft.entries, baseline);
  const nameChanged = name.trim() !== toolSet.name;
  const descriptionChanged = description.trim() !== (toolSet.description ?? '');
  const unsaved = unsavedGroupIds(savedGroups, groups);
  const groupIds = new Set(groups.map((g) => g.id));
  const groupsAdded = unsaved.size;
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
    setTouched(new Set());
  };

  const review = () => {
    setTab('tools');
    if (stale.length === 0) return;
    setServer(stale[0].server);
    setShow('in_set');
  };

  const toggleGroup = (group: ToolSetGroup) =>
    setGroups((current) =>
      current.some((g) => g.id === group.id) ? current.filter((g) => g.id !== group.id) : [...current, group],
    );

  const saving = busy || updateMutation.isPending;
  const shownName = name.trim() || toolSet.name;
  const groupsWarning = groups.length === 0 || accessLine !== null;

  return (
    <div className="space-y-4 p-4">
      <NannosForm
        type="ToolSet"
        id={toolSet.id}
        fields={{ name: [name, setName], description: [description, setDescription] }}
        save={save}
        dirty={dirty}
      />
      <BackLink />

      {/* The summary: what this is, what it serves, to whom. Always the draft. */}
      <div className="space-y-3" data-testid="tool-set-header">
        <div className="flex flex-wrap items-start justify-between gap-4">
          <div className="min-w-0 space-y-1">
            <h1 className="text-2xl font-bold tracking-tight">{shownName}</h1>
            {description.trim() && <p className="text-sm">{description.trim()}</p>}
            <div className="flex flex-wrap items-center gap-2 pt-1">
              <code className="break-all rounded bg-muted px-1.5 py-0.5 text-xs">
                {toolSet.url ?? `…/sets/${toolSet.slug}`}
              </code>
              {toolSet.url && <CopyButton text={toolSet.url} label="Copy URL" />}
              {toolSet.url && (
                <span title="The same set as two tools, search and execute, for apps that cannot take a long tool list. Use it when the set is large, for example a whole server.">
                  <CopyButton text={`${toolSet.url}/code`} label="Copy code-mode URL" />
                </span>
              )}
            </div>
          </div>
          <div className="flex items-center gap-2">
            <Button type="button" variant="outline" size="sm" disabled={saving} onClick={() => setEditingDetails(true)}>
              Edit details
            </Button>
            <DropdownMenu>
              <DropdownMenuTrigger asChild>
                <Button variant="ghost" size="icon" aria-label="More">
                  <MoreHorizontal className="h-4 w-4" />
                </Button>
              </DropdownMenuTrigger>
              <DropdownMenuContent align="end">
                <DropdownMenuItem
                  className="text-destructive focus:text-destructive"
                  onSelect={() => setRemoving(true)}
                >
                  Remove tool set
                </DropdownMenuItem>
              </DropdownMenuContent>
            </DropdownMenu>
          </div>
        </div>

        <dl className="grid grid-cols-[6.5rem_minmax(0,1fr)] items-start gap-x-3 gap-y-2 text-sm">
          <dt className="pt-0.5 text-muted-foreground">Serves</dt>
          <dd data-testid="serves-row">
            {covered.servers.length === 0 && (covered.staleCount ?? 0) === 0 ? (
              <span className="text-muted-foreground">No tools yet.</span>
            ) : (
              <ToolSetCoverage coverage={covered} max={6} inline onStaleClick={review} />
            )}
          </dd>
          <dt className="pt-0.5 text-muted-foreground">Available to</dt>
          <dd className="flex flex-wrap items-center gap-x-2 gap-y-1" data-testid="available-to-row">
            {groups.length === 0 ? (
              <>
                <span className="inline-flex items-center gap-1 text-amber-700">
                  <AlertTriangle className="h-3.5 w-3.5" />
                  No group yet, so nobody can use this set.
                </span>
                <Button type="button" size="sm" variant="outline" className="h-7" onClick={() => setTab('groups')}>
                  Assign groups
                </Button>
              </>
            ) : (
              <>
                {groups.map((group) => (
                  <Badge key={group.id} variant={unsaved.has(group.id) ? 'outline' : 'secondary'}>
                    {group.name}
                  </Badge>
                ))}
                {unsaved.size > 0 && <span className="text-xs text-muted-foreground">not saved yet</span>}
                {accessLine && (
                  <button
                    type="button"
                    className={
                      accessLine.certain
                        ? 'inline-flex items-center gap-1 text-xs text-amber-700 underline'
                        : 'inline-flex items-center gap-1 text-xs text-muted-foreground underline'
                    }
                    onClick={() => setTab('groups')}
                  >
                    {accessLine.certain && <AlertTriangle className="h-3 w-3" />}
                    {accessLine.text}
                  </button>
                )}
              </>
            )}
          </dd>
        </dl>
        <p className="text-xs text-muted-foreground">
          A member sees a tool here only if they are in one of these groups and already have that tool.
        </p>
      </div>

      <Tabs value={tab} onValueChange={(value) => setTab(value as PageTab)}>
        <TabsList>
          <TabsTrigger value="tools" className="gap-1.5">
            {toolsTabLabel(covered.toolCount, covered.wholeServers)}
            {stale.length > 0 && (
              <span className="inline-flex items-center gap-0.5 text-amber-700" title={`${stale.length} not found`}>
                <AlertTriangle className="h-3 w-3" />
                {stale.length}
              </span>
            )}
          </TabsTrigger>
          <TabsTrigger value="groups" className="gap-1.5">
            {groupsTabLabel(groups.length)}
            {groupsWarning && (
              <AlertTriangle
                className={accessLine?.certain || groups.length === 0 ? 'h-3 w-3 text-amber-700' : 'h-3 w-3'}
                aria-label={groups.length === 0 ? 'No group assigned' : 'A group may lack tools of this set'}
              />
            )}
          </TabsTrigger>
        </TabsList>

        {/* Both tabs stay mounted: the picker keeps its searches and the groups their page. */}
        <TabsContent value="tools" forceMount className="space-y-3 data-[state=inactive]:hidden">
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
                  {stale.length === 1 ? 'it' : 'them'} yourself. A member who does have{' '}
                  {stale.length === 1 ? 'it' : 'one'} still sees it.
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
                      changeTools(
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
          <ToolSetToolPicker
            draft={draft}
            onChange={changeTools}
            catalogue={catalogue}
            loading={catalogueLoading}
            error={catalogueError}
            needs={needs}
            label={label}
            server={server}
            onServerChange={setServer}
            show={show}
            onShowChange={setShow}
            pinned={pinned}
            disabled={saving}
          />
        </TabsContent>

        <TabsContent value="groups" forceMount className="space-y-4 data-[state=inactive]:hidden">
          <div className="flex min-h-6 flex-wrap gap-1" data-testid="assigned-groups">
            {groups.length === 0 ? (
              <span className="text-sm text-muted-foreground">
                No group yet. Assign one below: its members can then add the set's URL to an app.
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
          <GroupAccessCheck access={access} label={label} />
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
        </TabsContent>
      </Tabs>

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

      {editingDetails && (
        <EditDetailsDialog
          slug={toolSet.slug}
          name={name}
          description={description}
          onClose={() => setEditingDetails(false)}
          onApply={(next) => {
            setName(next.name);
            setDescription(next.description);
            setEditingDetails(false);
          }}
        />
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

/**
 * The set's name and description. "Apply" changes the page's draft only: the header shows
 * it at once, the save bar says "name changed", and Save stores it with everything else. It
 * must not save by itself: the editor starts again from the stored set after any save, which
 * would drop an unsaved tool selection. Mounted only while open, so it starts from the draft.
 */
function EditDetailsDialog({
  slug,
  name,
  description,
  onClose,
  onApply,
}: {
  slug: string;
  name: string;
  description: string;
  onClose: () => void;
  onApply: (next: { name: string; description: string }) => void;
}) {
  const [nextName, setNextName] = useState(name);
  const [nextDescription, setNextDescription] = useState(description);
  const valid = nextName.trim().length > 0;
  const apply = () => valid && onApply({ name: nextName, description: nextDescription });

  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent className="sm:max-w-md">
        <DialogHeader>
          <DialogTitle>Edit details</DialogTitle>
          <DialogDescription>Applied to this page; nothing is stored until you save.</DialogDescription>
        </DialogHeader>
        <form
          className="space-y-4 py-2"
          onSubmit={(event) => {
            event.preventDefault();
            apply();
          }}
        >
          <div className="space-y-2">
            <Label htmlFor="tool-set-name">Name</Label>
            <Input id="tool-set-name" value={nextName} autoFocus onChange={(e) => setNextName(e.target.value)} />
          </div>
          <div className="space-y-2">
            <Label htmlFor="tool-set-description">Description (optional)</Label>
            <Input
              id="tool-set-description"
              value={nextDescription}
              onChange={(e) => setNextDescription(e.target.value)}
            />
          </div>
          <div className="space-y-2">
            <Label htmlFor="tool-set-slug">Slug</Label>
            <Input id="tool-set-slug" className="font-mono" value={slug} disabled readOnly />
            <p className="text-xs text-muted-foreground">
              The last part of the URL. It cannot change: apps store the URL.
            </p>
          </div>
          <DialogFooter>
            <Button type="button" variant="outline" onClick={onClose}>
              Cancel
            </Button>
            <Button type="submit" disabled={!valid}>
              Apply
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
