import { useMemo, useState, type ReactNode } from 'react';
import { ChevronDown, Search, Trash2 } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Checkbox } from '@/components/ui/checkbox';
import { Input } from '@/components/ui/input';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu';
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table';
import { toolsLabel } from './access';

/** One grant: a group on a server's page, a server on a group's page. */
export interface GrantRow {
  key: string;
  title: string;
  subtitle?: ReactNode;
  /** null: all tools, including ones added later. */
  tools: string[] | null;
}

const FILTER_FROM = 10;

/**
 * The one access table, shared by a server's Access (rows are groups) and a group's Tools
 * card (rows are servers): group × server × (All tools | N chosen tools). Each row changes
 * through its menu; checked rows change together (Bulk). The table only reports intents —
 * the owner decides whether they are drafts or written at once.
 */
export function ToolGrantEditor({
  rows,
  rowNoun,
  totalTools,
  onSetAll,
  onChoose,
  onRemove,
  empty,
  disabled = false,
}: {
  rows: GrantRow[];
  /** "Group" or "Server": the first column's header. */
  rowNoun: string;
  /** How many tools the server lists, when one server is in question. */
  totalTools?: number | null;
  onSetAll: (keys: string[]) => void;
  /** Open the tool picker for these rows. */
  onChoose: (keys: string[]) => void;
  onRemove: (keys: string[]) => void;
  empty: ReactNode;
  disabled?: boolean;
}) {
  const [checked, setChecked] = useState<Set<string>>(new Set());
  const [filter, setFilter] = useState('');
  const shown = useMemo(() => {
    const q = filter.trim().toLowerCase();
    return q ? rows.filter((r) => r.title.toLowerCase().includes(q)) : rows;
  }, [rows, filter]);
  const selected = rows.filter((r) => checked.has(r.key)).map((r) => r.key);

  if (rows.length === 0) return <>{empty}</>;

  const toggle = (key: string) =>
    setChecked((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  const allShownChecked = shown.length > 0 && shown.every((r) => checked.has(r.key));

  return (
    <div className="space-y-2" data-testid="tool-grant-editor">
      <div className="flex flex-wrap items-center gap-2">
        {rows.length > FILTER_FROM && (
          <div className="relative min-w-48 flex-1">
            <Search className="absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-muted-foreground" />
            <Input
              className="h-8 pl-8 text-sm"
              placeholder={`Filter by ${rowNoun.toLowerCase()}…`}
              value={filter}
              onChange={(e) => setFilter(e.target.value)}
            />
          </div>
        )}
        <div className="ml-auto flex items-center gap-2 text-xs text-muted-foreground">
          {selected.length > 0 && <span>Selected: {selected.length}</span>}
          <DropdownMenu>
            <DropdownMenuTrigger asChild>
              <Button size="sm" variant="outline" className="h-8 text-xs" disabled={disabled || selected.length === 0}>
                Bulk <ChevronDown className="h-3 w-3 ml-1" />
              </Button>
            </DropdownMenuTrigger>
            <DropdownMenuContent align="end">
              <DropdownMenuItem onSelect={() => onSetAll(selected)}>Set to all tools</DropdownMenuItem>
              <DropdownMenuItem onSelect={() => onChoose(selected)}>Apply these tools…</DropdownMenuItem>
              <DropdownMenuSeparator />
              <DropdownMenuItem
                className="text-destructive focus:text-destructive"
                onSelect={() => {
                  onRemove(selected);
                  setChecked(new Set());
                }}
              >
                Remove access
              </DropdownMenuItem>
            </DropdownMenuContent>
          </DropdownMenu>
        </div>
      </div>
      <div className="rounded-md border">
        <Table>
          <TableHeader>
            <TableRow>
              <TableHead className="w-8">
                <Checkbox
                  checked={allShownChecked}
                  onCheckedChange={() =>
                    setChecked((prev) => {
                      const next = new Set(prev);
                      for (const r of shown) {
                        if (allShownChecked) next.delete(r.key);
                        else next.add(r.key);
                      }
                      return next;
                    })
                  }
                  aria-label="Select all shown"
                />
              </TableHead>
              <TableHead>{rowNoun}</TableHead>
              <TableHead>Tools</TableHead>
              <TableHead className="w-40" />
            </TableRow>
          </TableHeader>
          <TableBody>
            {shown.map((row) => (
              <TableRow key={row.key} data-testid={`grant-row-${row.key}`}>
                <TableCell>
                  <Checkbox
                    checked={checked.has(row.key)}
                    onCheckedChange={() => toggle(row.key)}
                    aria-label={`Select ${row.title}`}
                  />
                </TableCell>
                <TableCell>
                  <div className="font-medium">{row.title}</div>
                  {row.subtitle && <div className="text-xs text-muted-foreground">{row.subtitle}</div>}
                </TableCell>
                <TableCell className="text-sm">
                  <span title={row.tools ? row.tools.join(', ') : undefined}>{toolsLabel(row.tools, totalTools)}</span>
                </TableCell>
                <TableCell>
                  <div className="flex items-center justify-end gap-1">
                    <DropdownMenu>
                      <DropdownMenuTrigger asChild>
                        <Button size="sm" variant="outline" className="h-8 text-xs" disabled={disabled}>
                          Change <ChevronDown className="h-3 w-3 ml-1" />
                        </Button>
                      </DropdownMenuTrigger>
                      <DropdownMenuContent align="end">
                        <DropdownMenuItem onSelect={() => onSetAll([row.key])}>All tools</DropdownMenuItem>
                        <DropdownMenuItem onSelect={() => onChoose([row.key])}>Choose tools…</DropdownMenuItem>
                      </DropdownMenuContent>
                    </DropdownMenu>
                    <Button
                      variant="ghost"
                      size="icon"
                      className="h-8 w-8 text-destructive hover:text-destructive"
                      aria-label={`Remove access for ${row.title}`}
                      disabled={disabled}
                      onClick={() => onRemove([row.key])}
                    >
                      <Trash2 className="h-4 w-4" />
                    </Button>
                  </div>
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </div>
    </div>
  );
}
