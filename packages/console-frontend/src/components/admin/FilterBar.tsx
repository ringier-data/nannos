/**
 * An admin list's filter bar, built from the page's dimension declarations (`@/lib/filterBar`):
 * the always-visible controls, then a row with the page's summary, a chip per set filter that
 * has no control of its own (click it to edit, × to remove), "Add filter" for the ones not set,
 * and "Clear filters". Everything reads and writes the URL through the filter set.
 */
import { useEffect, useRef, useState, type ComponentProps, type FormEvent, type ReactNode } from 'react';
import { Calendar, Plus, Search, X } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu';
import { Popover, PopoverAnchor, PopoverContent, PopoverTrigger } from '@/components/ui/popover';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';
import { UserFilter } from '@/components/admin/UserFilter';
import { cn } from '@/lib/utils';
import {
  activeChips,
  addableDimensions,
  barGroups,
  valueLabel,
  type FilterChip,
  type FilterDimension,
  type FilterEdits,
  type FilterOption,
  type FilterSet,
  type FilterSource,
  type FilterSources,
} from '@/lib/filterBar';
import { isoToLocalInput, localInputToIso, type UrlFilters } from '@/lib/urlFilters';

/** A select's "any value" entry (Radix Select has no empty value). */
const ALL = '__all__';

type OnParams = (next: URLSearchParams, replace: boolean) => void;

/** Saves `edits`; `key` is the dimension the edit was made on (focus follows it). */
type OnSave<K extends string> = (edits: FilterEdits<K>, key: K) => void;

/** Where focus goes after a save: the chip of that dimension, else "Add filter". */
const ADD_TARGET = '__add__';

function countBadge(n: number | undefined) {
  return n === undefined ? null : <span className="ml-1 tabular-nums text-muted-foreground">({n.toLocaleString()})</span>;
}

/** `choices`, plus the current value when they lack it (an unknown value stays selectable). */
function withCurrent<K extends string>(
  choices: FilterOption[],
  value: string,
  dimension: FilterDimension<K>,
  source: FilterSource,
): FilterOption[] {
  if (!value || choices.some((o) => o.value === value)) return choices;
  return [...choices, { value, label: valueLabel(dimension, value, source) }];
}

/** A select over the source's options, with "All …" first; '' is "any value". */
function FilterSelect<K extends string>({
  dimension,
  source,
  value,
  onChange,
  className,
}: {
  dimension: FilterDimension<K>;
  source: FilterSource | undefined;
  value: string;
  onChange: (value: string) => void;
  className?: string;
}) {
  const options = source?.options ?? [];
  return (
    <Select value={value || ALL} onValueChange={(v) => onChange(v === ALL ? '' : v)}>
      <SelectTrigger className={cn(dimension.mono && 'font-mono text-sm', className)} aria-label={dimension.label}>
        <SelectValue placeholder={dimension.label} />
      </SelectTrigger>
      <SelectContent>
        <SelectItem value={ALL}>
          {dimension.placeholder ?? `Any ${dimension.label.toLowerCase()}`}
          {countBadge(source?.total)}
        </SelectItem>
        {options.map((o) => (
          <SelectItem key={o.value} value={o.value} title={o.title} className={cn(dimension.mono && 'font-mono text-sm')}>
            {o.label}
            {countBadge(o.count)}
          </SelectItem>
        ))}
      </SelectContent>
    </Select>
  );
}

function FilterUser<K extends string>({
  dimension,
  source,
  value,
  onChange,
  className,
}: {
  dimension: FilterDimension<K>;
  source: FilterSource | undefined;
  value: string;
  onChange: (value: string) => void;
  className?: string;
}) {
  return (
    <UserFilter
      by={source?.user?.by}
      value={value}
      onChange={onChange}
      selectedLabel={source?.user?.selectedLabel}
      suggestions={source?.user?.suggestions}
      placeholder={dimension.placeholder}
      clearLabel={`Any ${dimension.label.toLowerCase()}`}
      className={className}
    />
  );
}

/** One always-visible control (or a time range). Selects apply at once; typing replaces the history entry. */
function BarControl<K extends string>({
  group,
  set,
  params,
  filters,
  sources,
  onParams,
}: {
  group: FilterDimension<K>[];
  set: FilterSet<K>;
  params: URLSearchParams;
  filters: UrlFilters<K>;
  sources: FilterSources<K>;
  onParams: OnParams;
}) {
  const [dimension] = group;
  const { key, kind } = dimension;
  const value = filters[key] ?? '';
  const edit = (edits: FilterEdits<K>, replace = false) => onParams(set.withEdits(params, edits), replace);
  const width = dimension.width;

  if (kind === 'datetime') {
    return (
      <div className="flex items-center gap-2">
        <Calendar className="h-4 w-4 text-muted-foreground" aria-hidden />
        {group.map((d, i) => (
          <span key={d.key} className="contents">
            {i > 0 && <span className="text-muted-foreground">to</span>}
            <Input
              type="datetime-local"
              value={isoToLocalInput(filters[d.key])}
              onChange={(e) => edit({ [d.key]: localInputToIso(e.target.value) } as FilterEdits<K>, true)}
              className={d.width ?? 'w-[200px]'}
              aria-label={d.label}
            />
          </span>
        ))}
      </div>
    );
  }
  if (kind === 'select') {
    return (
      <FilterSelect
        dimension={dimension}
        source={sources[key]}
        value={value}
        onChange={(v) => edit({ [key]: v } as FilterEdits<K>)}
        className={width}
      />
    );
  }
  if (kind === 'user') {
    return (
      <FilterUser
        dimension={dimension}
        source={sources[key]}
        value={value}
        onChange={(v) => edit({ [key]: v } as FilterEdits<K>)}
        className={width}
      />
    );
  }
  // Free text or an id typed in place.
  return (
    <div className="relative">
      {kind === 'text' && <Search className="absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" />}
      <Input
        placeholder={dimension.placeholder}
        aria-label={dimension.label}
        value={value}
        onChange={(e) => edit({ [key]: e.target.value } as FilterEdits<K>, true)}
        className={cn(width ?? 'w-[240px]', kind === 'text' && 'pl-9', dimension.mono && 'font-mono text-sm')}
      />
    </div>
  );
}

/**
 * The editor of one dimension (and the one it is edited with), pre-filled with the current
 * values. Enter or Apply saves, an empty value removes the filter; Escape (the popover) cancels.
 */
function FilterEditor<K extends string>({
  set,
  dimension,
  filters,
  sources,
  onSave,
  onCancel,
}: {
  set: FilterSet<K>;
  dimension: FilterDimension<K>;
  filters: UrlFilters<K>;
  sources: FilterSources<K>;
  onSave: (edits: FilterEdits<K>) => void;
  onCancel: () => void;
}) {
  const companion = dimension.editWith ? set.dimension(dimension.editWith) : null;
  const initial = (d: FilterDimension<K>) =>
    d.kind === 'datetime' ? isoToLocalInput(filters[d.key]) : (filters[d.key] ?? '');
  const [draft, setDraft] = useState(() => initial(dimension));
  const [companionDraft, setCompanionDraft] = useState(() => (companion ? initial(companion) : ''));
  const isSet = !!filters[dimension.key];
  const inputId = `filter-editor-${dimension.key}`;

  const saved = (d: FilterDimension<K>, value: string) => (d.kind === 'datetime' ? localInputToIso(value) : value.trim());
  const submit = (e: FormEvent) => {
    e.preventDefault();
    const edits = { [dimension.key]: saved(dimension, draft) } as FilterEdits<K>;
    if (companion) edits[companion.key] = saved(companion, companionDraft);
    onSave(edits);
  };

  const control = (d: FilterDimension<K>, value: string, onChange: (v: string) => void, id?: string) => {
    switch (d.kind) {
      case 'select': {
        const source = sources[d.key];
        const editorSource = source?.choices ? { options: withCurrent(source.choices, value, d, source) } : source;
        return <FilterSelect dimension={d} source={editorSource} value={value} onChange={onChange} className="w-full" />;
      }
      case 'user':
        return <FilterUser dimension={d} source={sources[d.key]} value={value} onChange={onChange} className="w-full" />;
      case 'datetime':
        return <Input id={id} type="datetime-local" value={value} onChange={(e) => onChange(e.target.value)} />;
      default:
        return (
          <Input
            id={id}
            value={value}
            onChange={(e) => onChange(e.target.value)}
            placeholder={d.placeholder}
            className={cn(d.mono && 'font-mono text-sm')}
            autoComplete="off"
            spellCheck={false}
          />
        );
    }
  };

  return (
    <form onSubmit={submit} className="space-y-3">
      <div className="space-y-1.5">
        <label htmlFor={inputId} className="text-sm font-medium">
          {dimension.label}
        </label>
        {control(dimension, draft, setDraft, inputId)}
      </div>
      {companion && (
        <div className="space-y-1.5">
          <span className="text-sm font-medium">{companion.label}</span>
          {control(companion, companionDraft, setCompanionDraft)}
        </div>
      )}
      <div className="flex items-center justify-between gap-2">
        {isSet ? (
          <Button
            type="button"
            variant="ghost"
            size="sm"
            className="text-muted-foreground"
            onClick={() => onSave({ [dimension.key]: null } as FilterEdits<K>)}
          >
            Remove
          </Button>
        ) : (
          <span />
        )}
        <div className="flex gap-2">
          <Button type="button" variant="outline" size="sm" onClick={onCancel}>
            Cancel
          </Button>
          <Button type="submit" size="sm">
            Apply
          </Button>
        </div>
      </div>
    </form>
  );
}

/** Popover content holding an editor: wide enough for an id, focus on its first field. */
function EditorContent({ children, ...props }: ComponentProps<typeof PopoverContent>) {
  return (
    <PopoverContent align="start" className="w-80" {...props}>
      {children}
    </PopoverContent>
  );
}

/** A set filter as `Name: value`: the body opens its editor, × removes it. */
function Chip<K extends string>({
  chip,
  set,
  filters,
  sources,
  onSave,
  restoreFocus,
}: {
  chip: FilterChip<K>;
  set: FilterSet<K>;
  filters: UrlFilters<K>;
  sources: FilterSources<K>;
  onSave: OnSave<K>;
  /** Focuses where the last save sends focus, once it is rendered. */
  restoreFocus: () => void;
}) {
  const [open, setOpen] = useState(false);
  const saved = useRef(false);
  const { dimension } = chip;
  const name = dimension.label.toLowerCase();
  return (
    <Popover open={open} onOpenChange={setOpen}>
      <span
        data-slot="filter-chip"
        className="inline-flex max-w-full items-center rounded-full border border-transparent bg-secondary text-xs font-medium text-secondary-foreground"
      >
        <PopoverTrigger asChild>
          <button
            type="button"
            title={chip.title}
            aria-label={`Edit ${name} filter: ${chip.title}`}
            data-filter-chip={dimension.key}
            className="min-w-0 truncate rounded-l-full py-0.5 pl-2 pr-1 text-left outline-none hover:underline focus-visible:ring-[3px] focus-visible:ring-ring/50"
          >
            {chip.name}: <span className={cn(dimension.mono && 'font-mono')}>{chip.text}</span>
          </button>
        </PopoverTrigger>
        <button
          type="button"
          aria-label={`Remove ${name} filter`}
          title={`Remove ${name} filter`}
          className="mr-1 shrink-0 rounded-full p-0.5 outline-none hover:bg-muted-foreground/20 focus-visible:ring-[3px] focus-visible:ring-ring/50"
          onClick={() => onSave({ [dimension.key]: null } as FilterEdits<K>, dimension.key)}
        >
          <X className="h-3 w-3" />
        </button>
      </span>
      <EditorContent
        // After a save the chip may be gone (an empty value removed it): focus follows the save.
        onCloseAutoFocus={(e) => {
          if (!saved.current) return;
          saved.current = false;
          e.preventDefault();
          restoreFocus();
        }}
      >
        <FilterEditor
          set={set}
          dimension={dimension}
          filters={filters}
          sources={sources}
          onSave={(edits) => {
            saved.current = true;
            setOpen(false);
            onSave(edits, dimension.key);
          }}
          onCancel={() => setOpen(false)}
        />
      </EditorContent>
    </Popover>
  );
}

/** "Add filter": a menu of the chip dimensions not set yet, each opening its editor. */
function AddFilter<K extends string>({
  dimensions,
  set,
  filters,
  sources,
  onSave,
  restoreFocus,
}: {
  dimensions: FilterDimension<K>[];
  set: FilterSet<K>;
  filters: UrlFilters<K>;
  sources: FilterSources<K>;
  onSave: OnSave<K>;
  restoreFocus: () => void;
}) {
  const [adding, setAdding] = useState<K | null>(null);
  // The entry picked in the menu: its editor opens once the menu has closed. Opened any earlier,
  // the closing menu's focus handling counts as an outside interaction and dismisses it at once.
  const picked = useRef<K | null>(null);
  const saved = useRef(false);
  const button = useRef<HTMLButtonElement>(null);
  const dimension = adding ? set.dimension(adding) : null;
  return (
    <Popover open={!!dimension} onOpenChange={(open) => !open && setAdding(null)}>
      <DropdownMenu>
        <PopoverAnchor asChild>
          <DropdownMenuTrigger asChild>
            <Button ref={button} data-filter-add variant="outline" size="sm" className="h-7 border-dashed text-xs">
              <Plus className="mr-1 h-3 w-3" />
              Add filter
            </Button>
          </DropdownMenuTrigger>
        </PopoverAnchor>
        <DropdownMenuContent
          align="start"
          // The editor opens as the menu closes: focus goes to it, not back to the button.
          onCloseAutoFocus={(e) => {
            const key = picked.current;
            picked.current = null;
            if (key === null) return;
            e.preventDefault();
            setAdding(key);
          }}
        >
          {dimensions.map((d) => (
            <DropdownMenuItem
              key={d.key}
              onSelect={() => {
                picked.current = d.key;
              }}
            >
              {d.label}
            </DropdownMenuItem>
          ))}
        </DropdownMenuContent>
      </DropdownMenu>
      {dimension && (
        <EditorContent
          onCloseAutoFocus={(e) => {
            // No trigger to return to (the popover is anchored): after a save focus follows it,
            // after a cancel it goes back to the button.
            e.preventDefault();
            if (saved.current) restoreFocus();
            else button.current?.focus();
            saved.current = false;
          }}
        >
          <FilterEditor
            key={dimension.key}
            set={set}
            dimension={dimension}
            filters={filters}
            sources={sources}
            onSave={(edits) => {
              saved.current = true;
              setAdding(null);
              onSave(edits, dimension.key);
            }}
            onCancel={() => setAdding(null)}
          />
        </EditorContent>
      )}
    </Popover>
  );
}

export function FilterBar<K extends string>({
  set,
  params,
  onParams,
  sources = {},
  summary,
}: {
  set: FilterSet<K>;
  params: URLSearchParams;
  /** The new URL params; `replace` when they should not add a history entry (typing). */
  onParams: OnParams;
  sources?: FilterSources<K>;
  /** Shown first on the chips row, e.g. the result count. */
  summary?: ReactNode;
}) {
  const filters = set.filtersFromParams(params);
  const chips = activeChips(set, filters, sources);
  const addable = addableDimensions(set, filters);
  const anyFilter = Object.keys(filters).length > 0;
  // A save can remove the control that had focus (a chip, "Add filter" once nothing is left to
  // add): focus moves to the edited dimension's chip, else to "Add filter", once it is rendered.
  const root = useRef<HTMLDivElement>(null);
  const focusTarget = useRef<string | null>(null);
  const restoreFocus = () => {
    const target = focusTarget.current;
    if (!target) return;
    const el = root.current?.querySelector<HTMLElement>(
      target === ADD_TARGET ? '[data-filter-add]' : `[data-filter-chip="${CSS.escape(target)}"]`,
    );
    if (!el) return;
    focusTarget.current = null;
    el.focus();
  };
  useEffect(() => {
    restoreFocus();
  });
  const save: OnSave<K> = (edits, key) => {
    focusTarget.current = edits[key]?.trim() ? key : ADD_TARGET;
    onParams(set.withEdits(params, edits), false);
  };

  return (
    <div ref={root} className="space-y-3">
      <div className="flex flex-wrap items-center gap-3">
        {barGroups(set).map((group) => (
          <BarControl
            key={group[0].key}
            group={group}
            set={set}
            params={params}
            filters={filters}
            sources={sources}
            onParams={onParams}
          />
        ))}
      </div>
      <div className="flex min-h-7 flex-wrap items-center gap-2">
        {summary}
        {chips.map((chip) => (
          <Chip
            key={chip.dimension.key}
            chip={chip}
            set={set}
            filters={filters}
            sources={sources}
            onSave={save}
            restoreFocus={restoreFocus}
          />
        ))}
        {addable.length > 0 && (
          <AddFilter
            dimensions={addable}
            set={set}
            filters={filters}
            sources={sources}
            onSave={save}
            restoreFocus={restoreFocus}
          />
        )}
        {anyFilter && (
          <Button variant="ghost" size="sm" className="h-7 text-xs" onClick={() => onParams(set.withoutFilters(params), false)}>
            Clear filters
          </Button>
        )}
      </div>
    </div>
  );
}
