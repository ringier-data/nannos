import { useMemo, useState } from 'react';
import { Search } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Checkbox } from '@/components/ui/checkbox';
import { Input } from '@/components/ui/input';
import { ScrollArea } from '@/components/ui/scroll-area';
import { cn } from '@/lib/utils';

export interface ChecklistTool {
  name: string;
  description?: string | null;
}

export type ChecklistFilter = 'all' | 'selected' | 'unselected';
type Filter = ChecklistFilter;

/**
 * A server's tools to tick, at the size real servers have (hundreds of tools): search over
 * name and description, an All / Selected / Not selected filter, and "Select all shown" /
 * "Clear shown", which act on the filtered set — search `get`, then Select all shown.
 *
 * Tools that are chosen but no longer listed by the server stay in the list, marked, so
 * they can be unticked. The same control as the user's own MCP Tools list (filter tabs and
 * search), so admins and users read one vocabulary.
 *
 * `locked` shows every tool ticked and unchangeable (a whole server: the list is what "all
 * tools" means today). `defaultQuery` / `defaultFilter` are where the search and the filter
 * start; remount (a `key`) to apply new ones. `fill` makes the list take the height its
 * parent has left (the parent must be a flex column with a height) instead of a fixed one;
 * `oneLine` keeps each description on one line, the full text in its `title`.
 */
export function ToolChecklist({
  tools,
  selected,
  onChange,
  disabled = false,
  locked = false,
  defaultQuery = '',
  defaultFilter = 'all',
  heightClassName = 'h-72',
  fill = false,
  oneLine = false,
  className,
}: {
  tools: ChecklistTool[];
  selected: ReadonlySet<string>;
  onChange: (next: Set<string>) => void;
  disabled?: boolean;
  locked?: boolean;
  defaultQuery?: string;
  defaultFilter?: ChecklistFilter;
  /** The list's height (a Tailwind class); ignored with `fill`. */
  heightClassName?: string;
  fill?: boolean;
  oneLine?: boolean;
  className?: string;
}) {
  const [query, setQuery] = useState(defaultQuery);
  const [filter, setFilter] = useState<Filter>(locked ? 'all' : defaultFilter);

  const rows = useMemo(() => {
    const listed = new Map(tools.map((t) => [t.name, t]));
    const all: Array<ChecklistTool & { gone: boolean }> = tools.map((t) => ({ ...t, gone: false }));
    if (!locked) {
      for (const name of selected) if (!listed.has(name)) all.push({ name, description: null, gone: true });
    }
    return all.sort((a, b) => a.name.localeCompare(b.name));
  }, [tools, selected, locked]);
  const isTicked = (name: string) => locked || selected.has(name);

  const shown = useMemo(() => {
    const q = query.trim().toLowerCase();
    return rows.filter((row) => {
      const ticked = locked || selected.has(row.name);
      if (filter === 'selected' && !ticked) return false;
      if (filter === 'unselected' && ticked) return false;
      return !q || row.name.toLowerCase().includes(q) || (row.description ?? '').toLowerCase().includes(q);
    });
  }, [rows, query, filter, selected, locked]);

  const toggle = (name: string) => {
    const next = new Set(selected);
    if (next.has(name)) next.delete(name);
    else next.add(name);
    onChange(next);
  };
  const selectShown = (on: boolean) => {
    const next = new Set(selected);
    for (const row of shown) {
      if (on) next.add(row.name);
      else next.delete(row.name);
    }
    onChange(next);
  };

  const counts = {
    all: rows.length,
    selected: rows.filter((r) => isTicked(r.name)).length,
    unselected: rows.filter((r) => !isTicked(r.name)).length,
  };
  const FILTERS: Array<[Filter, string]> = [
    ['all', `All ${counts.all}`],
    ['selected', `Selected ${counts.selected}`],
    ['unselected', `Not selected ${counts.unselected}`],
  ];

  return (
    // min-w-0: inside a dialog's grid, a long description must wrap, not widen the dialog.
    <div
      className={cn('min-w-0', fill ? 'flex min-h-0 flex-1 flex-col gap-2' : 'space-y-2', className)}
      data-testid="tool-checklist"
    >
      <div className="flex flex-wrap items-center gap-2">
        <div className="relative min-w-48 flex-1">
          <Search className="absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-muted-foreground" />
          <Input
            className="h-8 pl-8 text-sm"
            placeholder="Search name or description…"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            aria-label="Search tools"
          />
        </div>
        <div className="flex gap-1" role="group" aria-label="Show">
          {FILTERS.map(([value, text]) => (
            <Button
              key={value}
              type="button"
              size="sm"
              variant={filter === value ? 'default' : 'outline'}
              className="h-8 text-xs"
              onClick={() => setFilter(value)}
            >
              {text}
            </Button>
          ))}
        </div>
      </div>
      <div className={cn('flex gap-2', locked && 'hidden')}>
        <Button
          type="button"
          size="sm"
          variant="ghost"
          className="h-7 text-xs"
          disabled={disabled || shown.length === 0}
          onClick={() => selectShown(true)}
        >
          Select all shown
        </Button>
        <Button
          type="button"
          size="sm"
          variant="ghost"
          className="h-7 text-xs"
          disabled={disabled || shown.length === 0}
          onClick={() => selectShown(false)}
        >
          Clear shown
        </Button>
      </div>
      <ScrollArea
        className={cn(
          fill ? 'min-h-0 flex-1' : heightClassName,
          'rounded-md border [&_[data-slot=scroll-area-viewport]>div]:!block',
        )}
      >
        <ul className="divide-y">
          {shown.length === 0 && (
            <li className="p-3 text-xs text-muted-foreground">
              {rows.length === 0 ? 'The server lists no tools.' : 'No tool matches.'}
            </li>
          )}
          {shown.map((row) => {
            const id = `tool-check-${row.name}`;
            return (
              <li key={row.name} className="flex items-start gap-2 px-3 py-1.5">
                <Checkbox
                  id={id}
                  className="mt-0.5"
                  checked={isTicked(row.name)}
                  disabled={disabled || locked}
                  onCheckedChange={() => toggle(row.name)}
                />
                <label htmlFor={id} className={cn('min-w-0 flex-1', !locked && 'cursor-pointer')}>
                  <code className="break-all text-xs">{row.name}</code>
                  {locked && <span className="ml-2 text-xs text-muted-foreground">(locked)</span>}
                  {row.gone ? (
                    <span className="ml-2 text-xs text-amber-600">(no longer listed by the server)</span>
                  ) : (
                    row.description && (
                      <span
                        className={cn(
                          'block text-xs text-muted-foreground',
                          oneLine ? 'truncate' : 'line-clamp-2 break-words',
                        )}
                        title={row.description}
                      >
                        {row.description}
                      </span>
                    )
                  )}
                </label>
              </li>
            );
          })}
        </ul>
      </ScrollArea>
    </div>
  );
}
