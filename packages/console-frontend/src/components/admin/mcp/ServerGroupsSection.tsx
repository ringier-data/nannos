import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { AlertTriangle, Loader2, Search, Trash2 } from 'lucide-react';
import { listGroupsApiV1AdminGroupsGetOptions } from '@/api/generated/@tanstack/react-query.gen';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';
import { useDebouncedValue } from '@/hooks/use-debounced-value';
import { ToolChecklist, type ChecklistTool } from './ToolChecklist';

export interface GrantDraft {
  name: string;
  /** null: all tools, including ones added later. */
  tools: string[] | null;
}

export type GrantDrafts = Record<number, GrantDraft>;

const PAGE_SIZE = 10;

/**
 * Who may use the server, inside the server form: the granted groups (all of them, however
 * many groups exist — a grant is never hidden behind a page), and a server-searched, paged
 * list to add more. Each group gets all tools or only chosen ones, picked from the server's
 * tool list when there is one.
 */
export function ServerGroupsSection({
  value,
  onChange,
  tools,
  toolsLoading,
  onWantTools,
  serverName,
}: {
  value: GrantDrafts;
  onChange: (next: GrantDrafts) => void;
  /** The server's tools, when known (a test list, or what Check server listed). */
  tools: ChecklistTool[] | null;
  toolsLoading?: boolean;
  /** Asked when a group switches to chosen tools and no list is at hand. */
  onWantTools?: () => void;
  serverName: string;
}) {
  const [search, setSearch] = useState('');
  const [page, setPage] = useState(1);
  const [choosing, setChoosing] = useState<number | null>(null);
  const debounced = useDebouncedValue(search.trim());
  const groupsQuery = useQuery(
    listGroupsApiV1AdminGroupsGetOptions({
      query: { page, limit: PAGE_SIZE, ...(debounced ? { search: debounced } : {}) },
    }),
  );
  const found = groupsQuery.data?.data ?? [];
  const total = groupsQuery.data?.meta?.total ?? 0;
  const pages = Math.max(1, Math.ceil(total / PAGE_SIZE));
  const granted = Object.entries(value)
    .map(([id, g]) => ({ id: Number(id), ...g }))
    .sort((a, b) => a.name.localeCompare(b.name));

  const set = (id: number, patch: Partial<GrantDraft> | null, name?: string) => {
    const next = { ...value };
    if (patch === null) delete next[id];
    else {
      const current = value[id] ?? { name: name ?? `#${id}`, tools: null };
      next[id] = { ...current, ...patch };
    }
    onChange(next);
  };

  return (
    <div className="space-y-3" data-testid="server-groups">
      <div>
        <Label>Groups with access</Label>
        <p className="text-xs text-muted-foreground">
          Members of these groups can use {serverName || 'the server'}'s tools. Being an administrator doesn't grant
          tools.
        </p>
      </div>

      {granted.length === 0 ? (
        <div className="flex items-start gap-2 rounded-md border border-amber-500/50 bg-amber-500/10 p-2 text-xs">
          <AlertTriangle className="h-4 w-4 shrink-0 text-amber-600" />
          No groups have access yet — nobody can use this server, administrators included.
        </div>
      ) : (
        <ul className="divide-y rounded-md border">
          {granted.map((g) => (
            <li key={g.id} className="space-y-2 p-2">
              <div className="flex items-center gap-2">
                <span className="min-w-0 flex-1 truncate text-sm font-medium">{g.name}</span>
                <Select
                  value={g.tools === null ? 'all' : 'chosen'}
                  onValueChange={(mode) => {
                    if (mode === 'all') {
                      set(g.id, { tools: null });
                      if (choosing === g.id) setChoosing(null);
                    } else {
                      set(g.id, { tools: g.tools ?? [] });
                      setChoosing(g.id);
                      if (!tools) onWantTools?.();
                    }
                  }}
                >
                  <SelectTrigger className="h-8 w-60 text-xs" aria-label={`Tools for ${g.name}`}>
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="all">All tools (including ones added later)</SelectItem>
                    <SelectItem value="chosen">Only chosen tools</SelectItem>
                  </SelectContent>
                </Select>
                {g.tools !== null && (
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    className="h-8 text-xs"
                    onClick={() => {
                      setChoosing(choosing === g.id ? null : g.id);
                      if (!tools) onWantTools?.();
                    }}
                  >
                    {g.tools.length} chosen
                  </Button>
                )}
                <Button
                  type="button"
                  variant="ghost"
                  size="icon"
                  className="h-8 w-8 text-destructive hover:text-destructive"
                  title={`Remove ${g.name}'s access`}
                  onClick={() => set(g.id, null)}
                >
                  <Trash2 className="h-4 w-4" />
                </Button>
              </div>
              {choosing === g.id && g.tools !== null && (
                <div className="space-y-1">
                  {toolsLoading ? (
                    <div className="flex items-center gap-2 text-xs text-muted-foreground">
                      <Loader2 className="h-3 w-3 animate-spin" />
                      Listing the server's tools…
                    </div>
                  ) : tools ? (
                    <ToolChecklist
                      tools={tools}
                      selected={new Set(g.tools)}
                      onChange={(next) => set(g.id, { tools: Array.from(next) })}
                    />
                  ) : (
                    <>
                      <Input
                        className="h-8 font-mono text-xs"
                        placeholder="search, read"
                        defaultValue={g.tools.join(', ')}
                        aria-label={`Tool names for ${g.name}`}
                        onChange={(e) =>
                          set(g.id, {
                            tools: Array.from(new Set(e.target.value.split(/[\s,]+/).map((t) => t.trim()).filter(Boolean))),
                          })
                        }
                      />
                      <p className="text-xs text-amber-700">
                        The tool list isn't available here; names aren't checked against the server.
                      </p>
                    </>
                  )}
                  {g.tools.length === 0 && <p className="text-xs text-destructive">Choose at least one tool.</p>}
                </div>
              )}
            </li>
          ))}
        </ul>
      )}

      <div className="space-y-2 rounded-md border p-2">
        <div className="relative">
          <Search className="absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-muted-foreground" />
          <Input
            className="h-8 pl-8 text-sm"
            placeholder="Search groups to add…"
            value={search}
            onChange={(e) => {
              setSearch(e.target.value);
              setPage(1);
            }}
            aria-label="Search groups"
          />
        </div>
        {groupsQuery.isLoading ? (
          <div className="flex items-center gap-2 p-2 text-xs text-muted-foreground">
            <Loader2 className="h-3 w-3 animate-spin" />
            Loading groups…
          </div>
        ) : found.length === 0 ? (
          <p className="p-2 text-xs text-muted-foreground">{debounced ? 'No group matches.' : 'No groups yet.'}</p>
        ) : (
          <ul className="space-y-1">
            {found.map((group) => {
              const has = value[group.id];
              return (
                <li key={group.id} className="flex items-center gap-2 text-sm">
                  <span className="min-w-0 flex-1 truncate">{group.name}</span>
                  {has ? (
                    <span className="text-xs text-muted-foreground">
                      has access ({has.tools === null ? 'all tools' : `${has.tools.length} tools`})
                    </span>
                  ) : (
                    <Button
                      type="button"
                      variant="outline"
                      size="sm"
                      className="h-7 text-xs"
                      onClick={() => set(group.id, { tools: null }, group.name)}
                    >
                      Add
                    </Button>
                  )}
                </li>
              );
            })}
          </ul>
        )}
        {pages > 1 && (
          <div className="flex items-center justify-end gap-2 text-xs text-muted-foreground">
            <Button type="button" variant="ghost" size="sm" className="h-7" disabled={page <= 1} onClick={() => setPage(page - 1)}>
              Previous
            </Button>
            {page} / {pages}
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="h-7"
              disabled={page >= pages}
              onClick={() => setPage(page + 1)}
            >
              Next
            </Button>
          </div>
        )}
      </div>
    </div>
  );
}
