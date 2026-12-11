/**
 * An admin list's filter bar, built from the page's dimension declarations (`@/lib/filterBar`):
 * the search box and the time range, then one button per field (dashed `+ Field` while unset, a
 * chip `Field · is · value` with × while set, both opening the same editor), "More filters" for
 * the fields that wait behind it, "Clear all", and the page's summary (announced politely).
 * Everything reads and writes the URL through the filter set.
 */
import { useEffect, useRef, useState, type FormEvent, type ReactNode } from 'react';
import { Check, ChevronDown, Clock, ListFilter, Plus, Search, X } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import {
  Command,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
  CommandSeparator,
} from '@/components/ui/command';
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover';
import { UserPicker } from '@/components/admin/UserFilter';
import { useUserFilterLabel } from '@/hooks/use-user-name';
import { cn } from '@/lib/utils';
import {
  OPERATOR_LABELS,
  TIME_PRESETS,
  addFilterLabel,
  chipFor,
  filterLayout,
  matchPreset,
  pickerOptions,
  presetRange,
  timeLabel,
  type FilterDimension,
  type FilterEdits,
  type FilterOption,
  type FilterSet,
  type FilterSource,
  type FilterSources,
} from '@/lib/filterBar';
import { isoToLocalInput, localInputToIso, type UrlFilters } from '@/lib/urlFilters';

type OnParams = (next: URLSearchParams, replace: boolean) => void;

/** Saves `edits` (one history entry); `focus` says where focus goes once they are rendered. */
type OnSave<K extends string> = (edits: FilterEdits<K>, focus: FocusTarget<K>) => void;

/** After a save: a field's button (its chip, or the dashed button that replaced it), or a fixed control. */
type FocusTarget<K extends string> = { field: K } | 'time' | 'first';

const chipClass =
  'inline-flex h-7 max-w-full items-center rounded-md border bg-secondary text-xs text-secondary-foreground';
const chipPartClass = 'outline-none focus-visible:ring-[3px] focus-visible:ring-ring/50';

/** "1,204" with "entries" for screen readers. */
function Count({ n }: { n: number }) {
  return (
    <span className="ml-auto pl-3 text-xs tabular-nums text-muted-foreground">
      {n.toLocaleString()}
      <span className="sr-only"> entries</span>
    </span>
  );
}

/**
 * An enum field's picker: type to narrow, the selected value first, counts where the page gives
 * them (zero dims a value, it stays pickable). Picking applies at once; the selected value again
 * removes the filter.
 */
function EnumPicker<K extends string>({
  dimension,
  value,
  source,
  onChange,
}: {
  dimension: FilterDimension<K>;
  value: string;
  source: FilterSource | undefined;
  onChange: (value: string) => void;
}) {
  const { selected, rest } = pickerOptions(dimension, value, source);
  const item = (o: FilterOption, isSelected: boolean) => (
    <CommandItem
      key={o.value}
      value={o.value}
      keywords={[o.label]}
      title={o.title}
      onSelect={() => onChange(isSelected ? '' : o.value)}
      className={cn(o.count === 0 && !isSelected && 'text-muted-foreground opacity-70')}
    >
      <Check className={isSelected ? 'opacity-100' : 'opacity-0'} aria-hidden />
      <span className={cn('truncate', dimension.mono && 'font-mono')}>{o.label}</span>
      {o.count !== undefined && <Count n={o.count} />}
    </CommandItem>
  );
  return (
    <Command loop>
      <CommandInput
        autoFocus
        placeholder={`Filter ${dimension.label.toLowerCase()}...`} aria-label={`Filter ${dimension.label.toLowerCase()} values`} />
      {source?.hint && <p className="border-b px-3 py-1.5 text-xs text-muted-foreground">{source.hint}</p>}
      <CommandList>
        <CommandEmpty>No values match</CommandEmpty>
        {selected && <CommandGroup heading="Selected">{item(selected, true)}</CommandGroup>}
        {rest.length > 0 && <CommandGroup>{rest.map((o) => item(o, false))}</CommandGroup>}
        {selected && (
          <>
            <CommandSeparator />
            <CommandGroup>
              <CommandItem value="__clear__" keywords={['clear', 'remove']} onSelect={() => onChange('')}>
                <X aria-hidden />
                Clear filter
              </CommandItem>
            </CommandGroup>
          </>
        )}
      </CommandList>
    </Command>
  );
}

/** An id field's editor: Enter applies, an empty value removes the filter, Escape (the popover) cancels. */
function IdEditor<K extends string>({
  dimension,
  value,
  onChange,
  onCancel,
}: {
  dimension: FilterDimension<K>;
  value: string;
  onChange: (value: string) => void;
  onCancel: () => void;
}) {
  const [draft, setDraft] = useState(value);
  const inputId = `filter-editor-${dimension.key}`;
  const submit = (e: FormEvent) => {
    e.preventDefault();
    onChange(draft.trim());
  };
  return (
    <form onSubmit={submit} className="space-y-3 p-3">
      <div className="space-y-1.5">
        <label htmlFor={inputId} className="text-sm font-medium">
          {dimension.label} {OPERATOR_LABELS.is}
        </label>
        <Input
          id={inputId}
          autoFocus
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          placeholder={dimension.placeholder}
          className="font-mono text-sm"
          autoComplete="off"
          spellCheck={false}
        />
      </div>
      <div className="flex items-center justify-between gap-2">
        {value ? (
          <Button type="button" variant="ghost" size="sm" className="text-muted-foreground" onClick={() => onChange('')}>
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

/** The editor of one field, by its kind; `onChange('')` removes the filter. */
function FieldEditor<K extends string>({
  dimension,
  value,
  source,
  onChange,
  onCancel,
}: {
  dimension: FilterDimension<K>;
  value: string;
  source: FilterSource | undefined;
  onChange: (value: string) => void;
  onCancel: () => void;
}) {
  if (dimension.kind === 'enum') return <EnumPicker dimension={dimension} value={value} source={source} onChange={onChange} />;
  if (dimension.kind === 'user') {
    return (
      <UserPicker
        label={dimension.label}
        by={source?.user?.by}
        value={value}
        onChange={onChange}
        selectedLabel={source?.user?.selectedLabel}
        suggestions={source?.user?.suggestions}
      />
    );
  }
  return <IdEditor dimension={dimension} value={value} onChange={onChange} onCancel={onCancel} />;
}

function editorWidth(kind: FilterDimension<string>['kind']): string {
  return kind === 'id' ? 'w-96' : 'w-72';
}

/**
 * One field: a dashed `+ Field` button while unset, a chip `Field · is · value` while set (its
 * body opens the editor, × removes it). Both carry `data-filter-field`, so focus can follow a
 * save to whichever is rendered.
 */
function FieldFilter<K extends string>({
  dimension,
  filters,
  source,
  onSave,
  restoreFocus,
}: {
  dimension: FilterDimension<K>;
  filters: UrlFilters<K>;
  source: FilterSource | undefined;
  onSave: OnSave<K>;
  restoreFocus: () => void;
}) {
  const [open, setOpen] = useState(false);
  const saved = useRef(false);
  const { key } = dimension;
  const value = filters[key] ?? '';
  const userLabel = useUserFilterLabel(source?.user?.by ?? 'id', dimension.kind === 'user' ? value : '', source?.user?.selectedLabel);
  const chip = chipFor(dimension, filters, source, dimension.kind === 'user' ? userLabel : null);
  const apply = (next: string) => {
    saved.current = true;
    setOpen(false);
    onSave({ [key]: next } as FilterEdits<K>, { field: key });
  };

  return (
    <Popover open={open} onOpenChange={setOpen}>
      {chip ? (
        <span data-slot="filter-chip" className={chipClass}>
          <PopoverTrigger asChild>
            <button
              type="button"
              data-filter-field={key}
              title={chip.title}
              aria-label={chip.editLabel}
              className={cn(chipPartClass, 'flex min-w-0 items-center gap-1 rounded-l-md py-0.5 pl-2 pr-1 hover:bg-secondary-foreground/10')}
            >
              <span className="text-muted-foreground">{dimension.label}</span>
              <span className="text-muted-foreground">·</span>
              <span className="text-muted-foreground">{OPERATOR_LABELS[chip.operator]}</span>
              <span className="text-muted-foreground">·</span>
              <span className={cn('truncate font-medium', dimension.mono && 'font-mono')}>{chip.text}</span>
            </button>
          </PopoverTrigger>
          <button
            type="button"
            aria-label={chip.removeLabel}
            title={chip.removeLabel}
            className={cn(chipPartClass, 'mr-0.5 shrink-0 rounded p-1 hover:bg-secondary-foreground/10')}
            onClick={() => onSave({ [key]: null } as FilterEdits<K>, { field: key })}
          >
            <X className="h-3 w-3" />
          </button>
        </span>
      ) : (
        <PopoverTrigger asChild>
          <Button
            data-filter-field={key}
            variant="outline"
            size="sm"
            className="h-7 border-dashed text-xs"
            aria-label={addFilterLabel(dimension)}
          >
            <Plus className="h-3 w-3" aria-hidden />
            {dimension.label}
          </Button>
        </PopoverTrigger>
      )}
      <PopoverContent
        align="start"
        className={cn('p-0', editorWidth(dimension.kind))}
        aria-label={`${dimension.label} filter`}
        // After a save the trigger may have changed (a chip for a dashed button): focus follows it.
        onCloseAutoFocus={(e) => {
          if (!saved.current) return;
          saved.current = false;
          e.preventDefault();
          restoreFocus();
        }}
      >
        <FieldEditor dimension={dimension} value={value} source={source} onChange={apply} onCancel={() => setOpen(false)} />
      </PopoverContent>
    </Popover>
  );
}

/**
 * "More filters": a list of the fields that wait behind it; picking one turns the same popover
 * into that field's editor (no popover opened from a menu, which the closing menu would dismiss).
 * Once set, the field is a chip in the row.
 */
function MoreFilters<K extends string>({
  dimensions,
  filters,
  sources,
  onSave,
  restoreFocus,
}: {
  dimensions: FilterDimension<K>[];
  filters: UrlFilters<K>;
  sources: FilterSources<K>;
  onSave: OnSave<K>;
  restoreFocus: () => void;
}) {
  const [open, setOpen] = useState(false);
  const [picked, setPicked] = useState<K | null>(null);
  const saved = useRef(false);
  const dimension = dimensions.find((d) => d.key === picked) ?? null;
  const onOpenChange = (next: boolean) => {
    setOpen(next);
    if (!next) setPicked(null);
  };
  return (
    <Popover open={open} onOpenChange={onOpenChange}>
      <PopoverTrigger asChild>
        <Button data-filter-more variant="ghost" size="sm" className="h-7 text-xs">
          <ListFilter className="h-3 w-3" aria-hidden />
          More filters
          <ChevronDown className="h-3 w-3" aria-hidden />
        </Button>
      </PopoverTrigger>
      <PopoverContent
        align="start"
        className={cn('p-0', dimension ? editorWidth(dimension.kind) : 'w-56')}
        aria-label={dimension ? `${dimension.label} filter` : 'More filters'}
        onCloseAutoFocus={(e) => {
          if (!saved.current) return;
          saved.current = false;
          e.preventDefault();
          restoreFocus();
        }}
      >
        {dimension ? (
          <>
            <p className="border-b px-3 py-2 text-sm font-medium">{dimension.label}</p>
            <FieldEditor
              key={dimension.key}
              dimension={dimension}
              value={filters[dimension.key] ?? ''}
              source={sources[dimension.key]}
              onChange={(next) => {
                saved.current = true;
                onOpenChange(false);
                onSave({ [dimension.key]: next } as FilterEdits<K>, { field: dimension.key });
              }}
              onCancel={() => onOpenChange(false)}
            />
          </>
        ) : (
          <Command loop>
            <CommandInput placeholder="Filter fields..." aria-label="Filter fields" />
            <CommandList>
              <CommandEmpty>No fields match</CommandEmpty>
              <CommandGroup>
                {dimensions.map((d) => (
                  <CommandItem key={d.key} value={d.key} keywords={[d.label]} onSelect={() => setPicked(d.key)}>
                    {d.label}
                  </CommandItem>
                ))}
              </CommandGroup>
            </CommandList>
          </Command>
        )}
      </PopoverContent>
    </Popover>
  );
}

/**
 * The time range: one button reading the range ("Last 24 h", "Since 3 Dec, 10:00"), opening the
 * presets and a custom range. A preset is stored as an absolute start (links stay reproducible).
 */
function TimeFilter<K extends string>({
  dimensions,
  filters,
  onSave,
  restoreFocus,
}: {
  dimensions: FilterDimension<K>[];
  filters: UrlFilters<K>;
  onSave: OnSave<K>;
  restoreFocus: () => void;
}) {
  const [fromDim, toDim] = dimensions;
  const from = filters[fromDim.key];
  const to = toDim ? filters[toDim.key] : undefined;
  const [open, setOpen] = useState(false);
  const [custom, setCustom] = useState(false);
  const [fromDraft, setFromDraft] = useState('');
  const [toDraft, setToDraft] = useState('');
  const saved = useRef(false);
  const presets = useRef<HTMLDivElement>(null);
  const label = timeLabel(from, to);
  const preset = matchPreset(from, to);
  const isSet = !!(from || to);

  const onOpenChange = (next: boolean) => {
    setOpen(next);
    if (next) {
      setCustom(isSet && !preset);
      setFromDraft(isoToLocalInput(from));
      setToDraft(isoToLocalInput(to));
    }
  };
  const save = (nextFrom: string | null, nextTo: string | null) => {
    saved.current = true;
    setOpen(false);
    const edits = { [fromDim.key]: nextFrom } as FilterEdits<K>;
    if (toDim) edits[toDim.key] = nextTo;
    onSave(edits, 'time');
  };
  const submitCustom = (e: FormEvent) => {
    e.preventDefault();
    save(localInputToIso(fromDraft) || null, localInputToIso(toDraft) || null);
  };

  return (
    <Popover open={open} onOpenChange={onOpenChange}>
      <PopoverTrigger asChild>
        <Button
          data-filter-time
          variant="outline"
          size="sm"
          className={cn('h-9', isSet && 'border-primary/40 bg-secondary')}
          aria-label={`Time range: ${label}`}
        >
          <Clock className="h-4 w-4 text-muted-foreground" aria-hidden />
          {label}
          <ChevronDown className="h-3 w-3 text-muted-foreground" aria-hidden />
        </Button>
      </PopoverTrigger>
      <PopoverContent
        align="start"
        className={cn('p-0', custom ? 'w-80' : 'w-56')}
        aria-label="Time range"
        // The preset list has no search box to take focus: focus the list itself, so the arrow
        // keys and Enter reach it.
        onOpenAutoFocus={(e) => {
          const list = presets.current;
          if (!list) return;
          e.preventDefault();
          list.focus();
        }}
        onCloseAutoFocus={(e) => {
          if (!saved.current) return;
          saved.current = false;
          e.preventDefault();
          restoreFocus();
        }}
      >
        {custom ? (
          <form onSubmit={submitCustom} className="space-y-3 p-3">
            {[
              { dim: fromDim, value: fromDraft, set: setFromDraft },
              ...(toDim ? [{ dim: toDim, value: toDraft, set: setToDraft }] : []),
            ].map(({ dim, value, set }, i) => (
              <div key={dim.key} className="space-y-1.5">
                <label htmlFor={`filter-time-${dim.key}`} className="text-sm font-medium">
                  {dim.label}
                </label>
                <Input
                  id={`filter-time-${dim.key}`}
                  type="datetime-local"
                  autoFocus={i === 0}
                  value={value}
                  onChange={(e) => set(e.target.value)}
                />
              </div>
            ))}
            <div className="flex items-center justify-between gap-2">
              <Button type="button" variant="ghost" size="sm" className="text-muted-foreground" onClick={() => {
                  setCustom(false);
                  requestAnimationFrame(() => presets.current?.focus());
                }}>
                Presets
              </Button>
              <div className="flex gap-2">
                <Button type="button" variant="outline" size="sm" onClick={() => setOpen(false)}>
                  Cancel
                </Button>
                <Button type="submit" size="sm">
                  Apply
                </Button>
              </div>
            </div>
          </form>
        ) : (
          <Command loop ref={presets} tabIndex={-1} label="Time range presets" className="outline-none">
            <CommandList>
              <CommandGroup>
                {isSet && (
                  <CommandItem value="any" onSelect={() => save(null, null)}>
                    <Check className="opacity-0" aria-hidden />
                    Any time
                  </CommandItem>
                )}
                {TIME_PRESETS.map((p) => (
                  <CommandItem
                    key={p.id}
                    value={p.id}
                    onSelect={() => {
                      const range = presetRange(p);
                      save(range.from, range.to);
                    }}
                  >
                    <Check className={preset?.id === p.id ? 'opacity-100' : 'opacity-0'} aria-hidden />
                    {p.label}
                  </CommandItem>
                ))}
                <CommandItem value="custom" onSelect={() => setCustom(true)}>
                  <Check className={isSet && !preset ? 'opacity-100' : 'opacity-0'} aria-hidden />
                  Custom range...
                </CommandItem>
              </CommandGroup>
            </CommandList>
          </Command>
        )}
      </PopoverContent>
    </Popover>
  );
}

/** A free-text box: typing replaces the history entry. */
function SearchBox<K extends string>({
  dimension,
  value,
  onChange,
}: {
  dimension: FilterDimension<K>;
  value: string;
  onChange: (value: string) => void;
}) {
  return (
    <div className="relative">
      <Search className="absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" aria-hidden />
      <Input
        type="search"
        placeholder={dimension.placeholder}
        aria-label={dimension.label}
        value={value}
        onChange={(e) => onChange(e.target.value)}
        className={cn(dimension.width ?? 'w-[240px]', 'pl-9', dimension.mono && 'font-mono text-sm')}
      />
    </div>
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
  /** Shown under the filters and announced politely, e.g. the result count. */
  summary?: ReactNode;
}) {
  const filters = set.filtersFromParams(params);
  const layout = filterLayout(set, filters);
  const anyFilter = Object.keys(filters).length > 0;
  // A save can replace the control that had focus (a chip for a dashed button, a chip that moves
  // back behind "More filters", "Clear all"): focus goes to the target once it is rendered.
  const root = useRef<HTMLDivElement>(null);
  const focusTarget = useRef<FocusTarget<K> | null>(null);
  const restoreFocus = () => {
    const target = focusTarget.current;
    if (!target || !root.current) return;
    const find = (selector: string) => root.current?.querySelector<HTMLElement>(selector) ?? null;
    let el: HTMLElement | null;
    if (target === 'time') el = find('[data-filter-time]');
    else if (target === 'first') el = find('[data-filter-field]') ?? find('input');
    else el = find(`[data-filter-field="${CSS.escape(target.field)}"]`) ?? find('[data-filter-more]');
    if (!el) return;
    focusTarget.current = null;
    el.focus();
  };
  useEffect(() => {
    restoreFocus();
  });
  const save: OnSave<K> = (edits, focus) => {
    focusTarget.current = focus;
    onParams(set.withEdits(params, edits), false);
  };

  return (
    <div ref={root} className="space-y-3">
      {(layout.search.length > 0 || layout.time.length > 0) && (
        <div className="flex flex-wrap items-center gap-3">
          {layout.search.map((d) => (
            <SearchBox
              key={d.key}
              dimension={d}
              value={filters[d.key] ?? ''}
              onChange={(v) => onParams(set.withEdits(params, { [d.key]: v } as FilterEdits<K>), true)}
            />
          ))}
          {layout.time.length > 0 && (
            <TimeFilter dimensions={layout.time} filters={filters} onSave={save} restoreFocus={restoreFocus} />
          )}
        </div>
      )}
      <div className="flex min-h-7 flex-wrap items-center gap-2">
        {layout.fields.map((d) => (
          <FieldFilter
            key={d.key}
            dimension={d}
            filters={filters}
            source={sources[d.key]}
            onSave={save}
            restoreFocus={restoreFocus}
          />
        ))}
        {layout.more.length > 0 && (
          <MoreFilters
            dimensions={layout.more}
            filters={filters}
            sources={sources}
            onSave={save}
            restoreFocus={restoreFocus}
          />
        )}
        {anyFilter && (
          <Button
            variant="ghost"
            size="sm"
            className="h-7 text-xs"
            onClick={() => {
              focusTarget.current = 'first';
              onParams(set.withoutFilters(params), false);
            }}
          >
            Clear all
          </Button>
        )}
      </div>
      <div role="status" aria-live="polite" className="min-h-5 text-sm text-muted-foreground">
        {summary}
      </div>
    </div>
  );
}
