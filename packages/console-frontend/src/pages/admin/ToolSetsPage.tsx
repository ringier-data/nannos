import { useState } from 'react';
import { Link, useNavigate } from 'react-router';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { Plus, Trash2 } from 'lucide-react';
import { toast } from 'sonner';
import {
  createToolSetMutation,
  deleteToolSetMutation,
  listToolSetsOptions,
  listToolSetsQueryKey,
} from '@/api/generated/@tanstack/react-query.gen';
import type { ToolSet } from '@/api/generated';
import type { ActionOutcome } from '@nannos/embed-sdk';
import { formatApiError } from '@/api/scheduler';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { Badge } from '@/components/ui/badge';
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
import { CopyButton } from '@/components/admin/mcp/CopyButton';
import { NannosForm } from '@/components/nannos/NannosForm';
import { NannosActions } from '@/components/nannos/NannosActions';
import { ToolSetCoverage } from '@/components/admin/toolsets/ToolSetCoverage';
import { coverage } from '@/components/admin/toolsets/toolSetDraft';
import { useToolCatalogue } from '@/components/admin/toolsets/useToolCatalogue';

const SLUG_PATTERN = /^[a-z0-9]+(-[a-z0-9]+)*$/;
const SLUG_MAX_LENGTH = 48;

const detailPath = (toolSet: Pick<ToolSet, 'id'>) => `/app/admin/tool-sets/${toolSet.id}`;

/** A name as the slug it suggests: "Sales catalogs" -> "sales-catalogs". */
function slugFrom(name: string): string {
  return name
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '')
    .slice(0, SLUG_MAX_LENGTH)
    .replace(/-+$/, '');
}

/** A long URL keeps its two ends: the host and the slug are what tell sets apart. */
function shortUrl(url: string): string {
  const at = url.indexOf('/mcp/sets/');
  return at > 0 ? `…${url.slice(at)}` : url;
}

/**
 * The Tool Sets list: what each set covers (per server, whole servers in amber), who may
 * use it, and its MCP URL. A set is opened on its own page; creating one asks only for a
 * name and a slug, then opens that page.
 */
export function ToolSetsPage() {
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const [creating, setCreating] = useState(false);
  const [deleting, setDeleting] = useState<ToolSet | null>(null);

  // Form state (the create dialog)
  const [name, setName] = useState('');
  const [slug, setSlug] = useState('');
  const [slugEdited, setSlugEdited] = useState(false);
  const [description, setDescription] = useState('');

  const { data, isLoading } = useQuery(listToolSetsOptions());
  // The administrator's own tools: server names for the chips, and what "not found" is
  // checked against. The list renders without it; the badge appears once it has loaded.
  const { catalogue, label } = useToolCatalogue();
  const refreshList = () => queryClient.invalidateQueries({ queryKey: listToolSetsQueryKey() });

  const createMutation = useMutation({
    ...createToolSetMutation(),
    onError: (error) => {
      toast.error(`Failed to create tool set: ${formatApiError(error)}`);
    },
  });
  const deleteMutation = useMutation({
    ...deleteToolSetMutation(),
    onSuccess: () => {
      void refreshList();
      toast.success('Tool set removed');
      setDeleting(null);
    },
    onError: (error) => {
      toast.error(`Failed to remove tool set: ${formatApiError(error)}`);
    },
  });

  const openCreate = () => {
    setName('');
    setSlug('');
    setSlugEdited(false);
    setDescription('');
    setCreating(true);
  };

  const changeName = (value: string) => {
    setName(value);
    // Until the slug is typed by hand, it follows the name.
    if (!slugEdited) setSlug(slugFrom(value));
  };
  const changeSlug = (value: string) => {
    setSlug(value);
    setSlugEdited(true);
  };

  // 'code' is reserved: <url>/sets/<slug>/code is a set in code mode.
  const slugValid = SLUG_PATTERN.test(slug) && slug.length <= SLUG_MAX_LENGTH && slug !== 'code';
  const canCreate = !!name.trim() && slugValid;

  // The mutation's onError toasts; this only reports the outcome to the assistant.
  const create = async (): Promise<ActionOutcome> => {
    if (!canCreate) return { ok: false, detail: 'A name and a valid slug are required' };
    try {
      const created = await createMutation.mutateAsync({
        body: { name: name.trim(), slug, description: description.trim() || null, tools: [], group_ids: [] },
      });
      toast.success('Tool set created. Pick its tools and groups.');
      setCreating(false);
      void refreshList();
      // The set serves nothing yet (no tool, no group): its page is where it is filled.
      navigate(detailPath(created));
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
      {!creating && (
        <NannosActions
          type="ToolSet"
          id={undefined}
          actions={{
            create: {
              label: 'Add tool set',
              description:
                'Open the New Tool Set dialog with an empty, unsaved form; then fill it and submit. Its tools and ' +
                'groups are picked on the page that opens after it is created.',
              run: openCreate,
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
        <Button onClick={openCreate}>
          <Plus className="h-4 w-4 mr-2" />
          New Tool Set
        </Button>
      </div>

      <div className="border rounded-lg">
        <Table>
          <TableHeader>
            <TableRow>
              <TableHead>Name</TableHead>
              <TableHead>Covers</TableHead>
              <TableHead>Groups</TableHead>
              <TableHead>MCP URL</TableHead>
              <TableHead className="w-12"></TableHead>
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
                  <TableCell className="align-top whitespace-normal">
                    <Link to={detailPath(toolSet)} className="font-medium hover:underline">
                      {toolSet.name}
                    </Link>
                    {toolSet.description && (
                      <p className="mt-0.5 line-clamp-2 break-words text-xs text-muted-foreground">{toolSet.description}</p>
                    )}
                  </TableCell>
                  <TableCell className="align-top whitespace-normal">
                    <ToolSetCoverage
                      coverage={coverage(toolSet.tools ?? [], catalogue, label)}
                      staleHref={detailPath(toolSet)}
                    />
                  </TableCell>
                  <TableCell className="align-top whitespace-normal">
                    {(toolSet.groups ?? []).length === 0 ? (
                      <div>
                        <Badge variant="outline" className="border-amber-500 text-amber-700">
                          Not assigned
                        </Badge>
                        <p className="mt-0.5 text-xs text-muted-foreground">Nobody can use it</p>
                      </div>
                    ) : (
                      <div className="flex flex-wrap gap-1">
                        {toolSet.groups!.map((group) => (
                          <Badge key={group.id} variant="secondary">
                            {group.name}
                          </Badge>
                        ))}
                      </div>
                    )}
                  </TableCell>
                  <TableCell className="align-top">
                    {toolSet.url ? (
                      <div className="flex items-center gap-2">
                        <code className="max-w-64 truncate rounded bg-muted px-1.5 py-0.5 text-xs" title={toolSet.url}>
                          {shortUrl(toolSet.url)}
                        </code>
                        <CopyButton text={toolSet.url} label="Copy URL" />
                      </div>
                    ) : (
                      <code className="rounded bg-muted px-1.5 py-0.5 text-xs">…/sets/{toolSet.slug}</code>
                    )}
                  </TableCell>
                  <TableCell className="align-top">
                    <Button
                      variant="ghost"
                      size="icon"
                      className="h-8 w-8 text-destructive hover:text-destructive"
                      aria-label={`Remove ${toolSet.name}`}
                      onClick={() => setDeleting(toolSet)}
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

      {/* Create Dialog */}
      <Dialog open={creating} onOpenChange={(open) => !open && setCreating(false)}>
        <DialogContent className="sm:max-w-lg">
          <NannosForm
            type="ToolSet"
            id={undefined}
            fields={{
              name: [name, changeName],
              slug: [slug, changeSlug],
              description: [description, setDescription],
            }}
            save={create}
          />
          <DialogHeader>
            <DialogTitle>New Tool Set</DialogTitle>
            <DialogDescription>
              Name it here; its tools and the groups that may use it are picked on the page that opens next.
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-4 py-4">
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
                onChange={(e) => changeSlug(e.target.value)}
              />
              <p className="text-xs text-muted-foreground">
                {slug && !slugValid
                  ? 'Lowercase letters, digits and single hyphens, at most 48 characters.'
                  : 'The last part of the URL. It cannot be changed later: apps store the URL.'}
              </p>
            </div>
            <div className="space-y-2">
              <Label htmlFor="tool-set-description">Description (optional)</Label>
              <Input
                id="tool-set-description"
                value={description}
                onChange={(e) => setDescription(e.target.value)}
              />
            </div>
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setCreating(false)}>
              Cancel
            </Button>
            <Button onClick={() => void create()} disabled={!canCreate || createMutation.isPending}>
              {createMutation.isPending ? 'Creating…' : 'Create'}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Delete Confirm Dialog */}
      {deleting && (
        <ConfirmDialog
          open
          onOpenChange={(open) => !open && setDeleting(null)}
          title="Remove Tool Set"
          description={`Remove "${deleting.name}"? Apps connected to its URL will list no tools from then on. Nobody loses access to a tool: the full Nannos MCP URL still serves each user's own tools.`}
          confirmLabel="Remove"
          variant="destructive"
          onConfirm={() => deleteMutation.mutate({ path: { set_id: deleting.id } })}
          isLoading={deleteMutation.isPending}
        />
      )}
    </div>
  );
}
