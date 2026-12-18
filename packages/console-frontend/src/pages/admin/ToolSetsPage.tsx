import { useState } from 'react';
import { useQuery, useMutation, useQueryClient, keepPreviousData } from '@tanstack/react-query';
import { Copy, Pencil, Plus, Search, Trash2, X } from 'lucide-react';
import { toast } from 'sonner';
import {
  createToolSetMutation,
  deleteToolSetMutation,
  listToolSetsOptions,
  listToolSetsQueryKey,
  updateToolSetMutation,
} from '@/api/generated/@tanstack/react-query.gen';
import { listGroupsApiV1AdminGroupsGet } from '@/api/generated/sdk.gen';
import type { ToolSet, ToolSetGroup, ToolSetUpdate } from '@/api/generated';
import type { ActionOutcome } from '@nannos/embed-sdk';
import { formatApiError } from '@/api/scheduler';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { Badge } from '@/components/ui/badge';
import { Checkbox } from '@/components/ui/checkbox';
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
import { MCPToolToggleList } from '@/components/settings/MCPToolToggleList';
import { NannosForm } from '@/components/nannos/NannosForm';
import { NannosActions } from '@/components/nannos/NannosActions';
import { useDebouncedValue } from '@/hooks/use-debounced-value';

const SLUG_PATTERN = /^[a-z0-9]+(-[a-z0-9]+)*$/;
const SLUG_MAX_LENGTH = 48;
const GROUP_RESULTS = 8;

/** A name as the slug it suggests: "Sales catalogs" -> "sales-catalogs". */
function slugFrom(name: string): string {
  return name
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '')
    .slice(0, SLUG_MAX_LENGTH)
    .replace(/-+$/, '');
}

function copyUrl(url: string) {
  navigator.clipboard.writeText(url).then(
    () => toast.success('URL copied'),
    () => toast.error('Could not copy the URL'),
  );
}

/** The groups a set is assigned to, and a searched list to add more from. */
function GroupAssignment({
  value,
  onChange,
}: {
  value: ToolSetGroup[];
  onChange: (groups: ToolSetGroup[]) => void;
}) {
  const [search, setSearch] = useState('');
  const term = useDebouncedValue(search.trim());
  const { data, isLoading } = useQuery({
    queryKey: ['tool-set-group-candidates', term],
    queryFn: async ({ signal }) => {
      const { data, error } = await listGroupsApiV1AdminGroupsGet({
        query: { page: 1, limit: GROUP_RESULTS, search: term || undefined },
        signal,
      });
      if (error) throw error;
      return { groups: data!.data.map((g) => ({ id: g.id, name: g.name })), total: data!.meta.total };
    },
    placeholderData: keepPreviousData,
  });
  const assigned = new Set(value.map((g) => g.id));
  const toggle = (group: ToolSetGroup, on: boolean) =>
    onChange(on ? [...value, group] : value.filter((g) => g.id !== group.id));

  return (
    <div className="space-y-2">
      <div className="flex flex-wrap gap-1 min-h-6">
        {value.length === 0 ? (
          <span className="text-xs text-muted-foreground">
            No group yet: nobody can use this set until it is assigned to one.
          </span>
        ) : (
          value.map((group) => (
            <Badge key={group.id} variant="secondary" className="gap-1">
              {group.name}
              <button
                type="button"
                aria-label={`Remove ${group.name}`}
                className="hover:text-destructive"
                onClick={() => toggle(group, false)}
              >
                <X className="h-3 w-3" />
              </button>
            </Badge>
          ))
        )}
      </div>
      <div className="relative">
        <Search className="absolute left-2.5 top-2.5 h-4 w-4 text-muted-foreground" />
        <Input
          className="pl-8"
          placeholder="Search groups..."
          value={search}
          onChange={(e) => setSearch(e.target.value)}
        />
      </div>
      <div className="border rounded-md divide-y max-h-48 overflow-y-auto">
        {isLoading ? (
          <p className="p-2 text-xs text-muted-foreground">Loading groups...</p>
        ) : (data?.groups.length ?? 0) === 0 ? (
          <p className="p-2 text-xs text-muted-foreground">No group matches.</p>
        ) : (
          data!.groups.map((group) => (
            <label key={group.id} className="flex items-center gap-2 p-2 text-sm cursor-pointer">
              <Checkbox
                checked={assigned.has(group.id)}
                onCheckedChange={(checked) => toggle(group, checked === true)}
              />
              {group.name}
            </label>
          ))
        )}
      </div>
      {data && data.total > data.groups.length && (
        <p className="text-xs text-muted-foreground">
          Showing {data.groups.length} of {data.total} groups; search to narrow.
        </p>
      )}
    </div>
  );
}

export function ToolSetsPage() {
  const queryClient = useQueryClient();
  const [formDialog, setFormDialog] = useState<{ open: boolean; toolSet: ToolSet | null }>({
    open: false,
    toolSet: null,
  });
  const [deleteDialog, setDeleteDialog] = useState<{ open: boolean; toolSet: ToolSet | null }>({
    open: false,
    toolSet: null,
  });

  // Form state
  const [name, setName] = useState('');
  const [slug, setSlug] = useState('');
  const [slugEdited, setSlugEdited] = useState(false);
  const [description, setDescription] = useState('');
  const [tools, setTools] = useState<string[]>([]);
  const [groups, setGroups] = useState<ToolSetGroup[]>([]);

  const editing = formDialog.toolSet;

  const { data, isLoading } = useQuery(listToolSetsOptions());
  const refreshList = () => queryClient.invalidateQueries({ queryKey: listToolSetsQueryKey() });

  const saved = (message: string) => () => {
    toast.success(message);
    closeForm();
    refreshList();
  };
  const createMutation = useMutation({
    ...createToolSetMutation(),
    onSuccess: saved('Tool set created'),
    onError: (error) => {
      toast.error(`Failed to save tool set: ${formatApiError(error)}`);
    },
  });
  const updateMutation = useMutation({
    ...updateToolSetMutation(),
    onSuccess: saved('Tool set updated'),
    onError: (error) => {
      toast.error(`Failed to save tool set: ${formatApiError(error)}`);
    },
  });
  const isSaving = createMutation.isPending || updateMutation.isPending;

  const deleteMutation = useMutation({
    ...deleteToolSetMutation(),
    onSuccess: () => {
      refreshList();
      toast.success('Tool set removed');
      setDeleteDialog({ open: false, toolSet: null });
    },
    onError: (error) => {
      toast.error(`Failed to remove tool set: ${formatApiError(error)}`);
    },
  });

  const openForm = (toolSet: ToolSet | null) => {
    setName(toolSet?.name ?? '');
    setSlug(toolSet?.slug ?? '');
    setSlugEdited(false);
    setDescription(toolSet?.description ?? '');
    setTools(toolSet?.tools ?? []);
    setGroups(toolSet?.groups ?? []);
    setFormDialog({ open: true, toolSet });
  };

  const closeForm = () => setFormDialog({ open: false, toolSet: null });

  const changeName = (value: string) => {
    setName(value);
    // Until the slug is typed by hand, it follows the name (a new set only: a slug never changes).
    if (!editing && !slugEdited) setSlug(slugFrom(value));
  };
  const changeSlug = (value: string) => {
    setSlug(value);
    setSlugEdited(true);
  };

  const slugValid = SLUG_PATTERN.test(slug) && slug.length <= SLUG_MAX_LENGTH;
  const canSave = name.trim() && (editing || slugValid);

  // The mutations' onError toasts; this only reports the outcome to the assistant.
  const save = async (): Promise<ActionOutcome> => {
    if (!canSave) return { ok: false, detail: 'A name and a valid slug are required' };
    const body = {
      name: name.trim(),
      description: description.trim() || null,
      tools,
      group_ids: groups.map((g) => g.id),
    } satisfies ToolSetUpdate;
    try {
      if (editing) {
        await updateMutation.mutateAsync({ path: { set_id: editing.id }, body });
      } else {
        await createMutation.mutateAsync({ body: { ...body, slug } });
      }
      return true;
    } catch (error) {
      return { ok: false, detail: formatApiError(error) };
    }
  };

  const toolSets = data?.tool_sets ?? [];

  return (
    <div className="space-y-6 p-4">
      {/* The create button, for the assistant: it opens the ToolSet form, which takes this
          type:id while the dialog is open. */}
      {!formDialog.open && (
        <NannosActions
          type="ToolSet"
          id={undefined}
          actions={{
            create: {
              label: 'Add tool set',
              description: 'Open the New Tool Set dialog with an empty, unsaved form; then fill it and submit.',
              run: () => openForm(null),
            },
          }}
        />
      )}
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-2xl font-bold tracking-tight">Tool Sets</h1>
          <p className="text-muted-foreground">
            A selection of tools served at its own MCP URL, for apps that should see only those. A set
            never gives a user a tool they do not already have.
          </p>
        </div>
        <Button onClick={() => openForm(null)}>
          <Plus className="h-4 w-4 mr-2" />
          New Tool Set
        </Button>
      </div>

      <div className="border rounded-lg">
        <Table>
          <TableHeader>
            <TableRow>
              <TableHead>Name</TableHead>
              <TableHead>MCP URL</TableHead>
              <TableHead>Tools</TableHead>
              <TableHead>Groups</TableHead>
              <TableHead className="w-24"></TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {isLoading ? (
              <TableRowsSkeleton columns={5} />
            ) : toolSets.length === 0 ? (
              <TableEmptyRow colSpan={5} title="No tool sets yet" />
            ) : (
              toolSets.map((toolSet) => (
                <TableRow key={toolSet.id}>
                  <TableCell>
                    <span className="font-medium">{toolSet.name}</span>
                    {toolSet.description && (
                      <p className="text-xs text-muted-foreground mt-0.5">{toolSet.description}</p>
                    )}
                  </TableCell>
                  <TableCell>
                    {toolSet.url ? (
                      <div className="flex items-center gap-1">
                        <code className="text-xs bg-muted px-1.5 py-0.5 rounded break-all">{toolSet.url}</code>
                        <Button
                          variant="ghost"
                          size="icon"
                          className="h-7 w-7 shrink-0"
                          aria-label="Copy URL"
                          onClick={() => copyUrl(toolSet.url!)}
                        >
                          <Copy className="h-3.5 w-3.5" />
                        </Button>
                      </div>
                    ) : (
                      <code className="text-xs bg-muted px-1.5 py-0.5 rounded">…/sets/{toolSet.slug}</code>
                    )}
                  </TableCell>
                  <TableCell>{toolSet.tools?.length ?? 0}</TableCell>
                  <TableCell>
                    <div className="flex flex-wrap gap-1">
                      {(toolSet.groups ?? []).length === 0 ? (
                        <Badge variant="outline" className="text-muted-foreground" title="Nobody can use this set yet">
                          Not assigned
                        </Badge>
                      ) : (
                        toolSet.groups!.map((group) => (
                          <Badge key={group.id} variant="secondary">
                            {group.name}
                          </Badge>
                        ))
                      )}
                    </div>
                  </TableCell>
                  <TableCell>
                    <div className="flex items-center gap-1">
                      <Button
                        variant="ghost"
                        size="icon"
                        className="h-8 w-8"
                        aria-label={`Edit ${toolSet.name}`}
                        onClick={() => openForm(toolSet)}
                      >
                        <Pencil className="h-4 w-4" />
                      </Button>
                      <Button
                        variant="ghost"
                        size="icon"
                        className="h-8 w-8 text-destructive hover:text-destructive"
                        aria-label={`Remove ${toolSet.name}`}
                        onClick={() => setDeleteDialog({ open: true, toolSet })}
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

      {/* Create / Edit Dialog */}
      <Dialog open={formDialog.open} onOpenChange={(open) => !open && closeForm()}>
        <DialogContent className="sm:max-w-4xl max-h-[90vh] overflow-y-auto">
          <NannosForm
            type="ToolSet"
            id={editing?.id}
            fields={{
              name: [name, changeName],
              // The slug is fixed once created (its input is disabled on edit).
              ...(editing ? {} : { slug: [slug, changeSlug] as const }),
              description: [description, setDescription],
            }}
            save={save}
          />
          <DialogHeader>
            <DialogTitle>{editing ? 'Edit Tool Set' : 'New Tool Set'}</DialogTitle>
            <DialogDescription>
              Members of the assigned groups can add the set's URL to an app such as ChatGPT. They see
              the tools picked here that they already have access to, and no others.
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-4 py-4">
            <div className="grid gap-4 sm:grid-cols-2">
              <div className="space-y-2">
                <Label htmlFor="tool-set-name">Name</Label>
                <Input
                  id="tool-set-name"
                  placeholder="e.g. Catalog search"
                  value={name}
                  onChange={(e) => changeName(e.target.value)}
                />
              </div>
              <div className="space-y-2">
                <Label htmlFor="tool-set-slug">Slug</Label>
                <Input
                  id="tool-set-slug"
                  className="font-mono"
                  placeholder="e.g. catalogs"
                  value={slug}
                  disabled={!!editing}
                  onChange={(e) => changeSlug(e.target.value)}
                />
                <p className="text-xs text-muted-foreground">
                  {editing
                    ? 'The last part of the URL. It cannot change: apps store the URL.'
                    : slug && !slugValid
                      ? 'Lowercase letters, digits and single hyphens, at most 48 characters.'
                      : 'The last part of the URL. It cannot be changed later.'}
                </p>
              </div>
            </div>
            <div className="space-y-2">
              <Label htmlFor="tool-set-description">Description (optional)</Label>
              <Input
                id="tool-set-description"
                value={description}
                onChange={(e) => setDescription(e.target.value)}
              />
            </div>
            <div className="space-y-2">
              <Label>Groups</Label>
              <GroupAssignment value={groups} onChange={setGroups} />
            </div>
            <div className="space-y-2">
              <Label>Tools ({tools.length} selected)</Label>
              <p className="text-xs text-muted-foreground">
                The list shows the tools you have yourself. A member who lacks one of the picked tools
                simply does not see it.
              </p>
              <MCPToolToggleList value={tools} onChange={setTools} disabled={isSaving} />
            </div>
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={closeForm}>
              Cancel
            </Button>
            <Button onClick={() => void save()} disabled={!canSave || isSaving}>
              {isSaving ? 'Saving...' : editing ? 'Save' : 'Create'}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Delete Confirm Dialog */}
      {deleteDialog.toolSet && (
        <ConfirmDialog
          open={deleteDialog.open}
          onOpenChange={(open) => !open && setDeleteDialog({ open: false, toolSet: null })}
          title="Remove Tool Set"
          description={`Remove "${deleteDialog.toolSet.name}"? Apps connected to its URL will list no tools from then on. Nobody loses access to a tool: the full Nannos MCP URL still serves each user's own tools.`}
          confirmLabel="Remove"
          variant="destructive"
          onConfirm={() => deleteMutation.mutate({ path: { set_id: deleteDialog.toolSet!.id } })}
          isLoading={deleteMutation.isPending}
        />
      )}
    </div>
  );
}
