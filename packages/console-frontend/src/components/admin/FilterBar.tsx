/**
 * An admin list's filter bar, built from the page's dimension declarations (`@/lib/filterBar`):
 * the search box and the time range, then one button per field (dashed `+ Field` while unset, a
 * chip `Field · operator · values` with × while set, both opening the same editor), "More
 * filters" for the fields that wait behind it, "Clear all", and the page's summary (announced
 * politely). Everything reads and writes the URL through the filter set.
 *
 * In an enum or user editor each toggle applies at once; while the editor is open, every toggle
 * after the first replaces the history entry, so Back undoes the whole edit.
 */
import {
  createContext,
  useContext,
  useEffect,
  useRef,
  useState,
  type FormEvent,
  type KeyboardEvent,
  type ReactNode,
} from 'react';
import { Check, ChevronDown, Clock, ListFilter, Plus, Search, X } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Checkbox } from '@/components/ui/checkbox';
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
import { Popover, PopoverAnchor, PopoverContent, PopoverTrigger } from '@/components/ui/popover';
import { UserPicker } from '@/components/admin/UserFilter';
import { useUserFilterLabels } from '@/hooks/use-user-name';
import { cn } from '@/lib/utils';
import {
  OPERATOR_LABELS,
  excludes,
  TIME_PRESETS,
  addFilterLabel,
  chipFor,
  filterLayout,
  matchPreset,
  operatorsFor,
  pickerOptions,
  presetRange,
  textOf,
  timeLabel,
  toggled,
  type FilterDimension,
  type FilterEdits,
  type FilterOperator,
  type FilterOption,
  type FilterSet,
  type FilterSource,
  type FilterSources,
  type FilterValue,
  type FilterValues,
} from '@/lib/filterBar';
import { isoToLocalInput, localInputToIso } from '@/lib/urlFilters';

type OnParams = (next: URLSearchParams, replace: boolean) => void;

/**
 * Saves `edits`; `focus` says where focus goes once they are rendered (null: nowhere yet, an
 * editor stays open); `replace` when the save should replace the history entry (a later toggle
 * of one editing).
 */
type OnSave<K extends string> = (edits: FilterEdits<K>, focus: FocusTarget<K> | null, replace?: boolean) => void;

/** Focuses `target` (else the last save's target) once it is rendered. */
type RestoreFocus<K extends string> = (target?: FocusTarget<K>) => void;

/** After a save: a field's button (its chip, or the dashed button that replaced it), or a fixed control. */
type FocusTarget<K extends string> = { field: K } | 'time' | 'first';

/** One field's edit from its editor: the new value (null removes the filter); `close` ends the editing. */
type OnFieldChange = (value: FilterValue | null, close: boolean) => void;

/**
 * Names of user values picked in an editor (a subject the page cannot name, e.g. an actor with no
 * entries under the other filters), so its chip names them too; kept until the page reloads.
 */
const LearnLabel = createContext<(key: string, value: string, label: string) => void>(() => {});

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

/** The operator switch: a radio group (arrow keys move and pick). */
function OperatorSwitch({
  operators,
  value,
  onChange,
  label,
}: {
  operators: readonly FilterOperator[];
  value: FilterOperator;
  onChange: (operator: FilterOperator) => void;
  label: string;
}) {
  const refs = useRef<Array<HTMLButtonElement | null>>([]);
  const onKeyDown = (e: KeyboardEvent<HTMLButtonElement>, i: number) => {
    const step =
      e.key === 'ArrowRight' || e.key === 'ArrowDown' ? 1 : e.key === 'ArrowLeft' || e.key === 'ArrowUp' ? -1 : 0;
    if (!step) return;
    e.preventDefault();
    const next = (i + step + operators.length) % operators.length;
    onChange(operators[next]);
    refs.current[next]?.focus();
  };
  return (
    <div role="radiogroup" aria-label={label} className="flex gap-1 border-b p-2">
      {operators.map((op, i) => {
        const checked = op === value;
        return (
          <button
            key={op}
            ref={(el) => {
              refs.current[i] = el;
            }}
            type="button"
            role="radio"
            aria-checked={checked}
            tabIndex={checked ? 0 : -1}
            onClick={() => onChange(op)}
            onKeyDown={(e) => onKeyDown(e, i)}
            className={cn(
              chipPartClass,
              'flex-1 whitespace-nowrap rounded-md px-2 py-1 text-xs',
              checked ? 'bg-primary text-primary-foreground' : 'text-muted-foreground hover:bg-muted'
            )}
          >
            {OPERATOR_LABELS[op]}
          </button>
        );
      })}
    </div>
  );
}

/**
 * An enum or user field's editor: the operator switch, then the values to check. Toggling a value
 * or switching the operator (with values set) applies at once; the operator alone, with nothing
 * checked yet, waits for the first value.
 */
function MultiEditor<K extends string>({
  dimension,
  value,
  source,
  onChange,
}: {
  dimension: FilterDimension<K>;
  value: FilterValue | undefined;
  source: FilterSource | undefined;
  onChange: OnFieldChange;
}) {
  const values = value?.values ?? [];
  const [operator, setOperator] = useState<FilterOperator>(value?.operator ?? 'any');
  // The selection when the editor opened is listed first, and stays there while values toggle.
  const [pinned] = useState(values);
  const learn = useContext(LearnLabel);
  const toggle = (v: string, label?: string) => {
    if (label) learn(dimension.key, v, label);
    const next = toggled(values, v);
    onChange(next.length ? { operator, values: next } : null, false);
  };
  const switchOperator = (op: FilterOperator) => {
    setOperator(op);
    if (values.length) onChange({ operator: op, values }, false);
  };
  const name = dimension.label.toLowerCase();
  return (
    <>
      <OperatorSwitch
        operators={operatorsFor(dimension.kind)}
        value={operator}
        onChange={switchOperator}
        label={`${dimension.label} filter operator`}
      />
      {dimension.kind === 'user' ? (
        <UserPicker
          label={dimension.label}
          by={source?.user?.by}
          values={values}
          pinned={pinned}
          onToggle={toggle}
          labels={source?.user?.labels}
          suggestions={source?.user?.suggestions}
        />
      ) : (
        <EnumList dimension={dimension} values={values} pinned={pinned} source={source} onToggle={toggle} />
      )}
      {values.length > 0 && (
        <div className="border-t p-1">
          <Button
            type="button"
            variant="ghost"
            size="sm"
            className="h-7 w-full justify-start text-xs text-muted-foreground"
            onClick={() => onChange(null, true)}
          >
            <X className="h-3 w-3" aria-hidden />
            Clear {name} filter
          </Button>
        </div>
      )}
    </>
  );
}

/** An enum field's values: type to narrow, counts where the page gives them (zero dims a value, it stays pickable). */
function EnumList<K extends string>({
  dimension,
  values,
  pinned,
  source,
  onToggle,
}: {
  dimension: FilterDimension<K>;
  values: readonly string[];
  pinned: readonly string[];
  source: FilterSource | undefined;
  onToggle: (value: string) => void;
}) {
  const list = pickerOptions(dimension, pinned, source);
  const item = (o: FilterOption) => {
    const checked = values.includes(o.value);
    return (
      <CommandItem
        key={o.value}
        value={o.value}
        keywords={[o.label]}
        title={o.title}
        onSelect={() => onToggle(o.value)}
        aria-checked={checked}
        className={cn(o.count === 0 && !checked && 'text-muted-foreground opacity-70')}
      >
        <Checkbox checked={checked} tabIndex={-1} aria-hidden className="pointer-events-none" />
        <span className={cn('truncate', dimension.mono && 'font-mono')}>{o.label}</span>
        {o.count !== undefined && <Count n={o.count} />}
      </CommandItem>
    );
  };
  return (
    <Command loop>
      <CommandInput
        autoFocus
        placeholder={`Filter ${dimension.label.toLowerCase()}...`}
        aria-label={`Filter ${dimension.label.toLowerCase()} values`}
      />
      {source?.hint && <p className="border-b px-3 py-1.5 text-xs text-muted-foreground">{source.hint}</p>}
      <CommandList>
        <CommandEmpty>No values match</CommandEmpty>
        {list.pinned.length > 0 && <CommandGroup heading="Selected">{list.pinned.map(item)}</CommandGroup>}
        {list.pinned.length > 0 && list.rest.length > 0 && <CommandSeparator />}
        {list.rest.length > 0 && <CommandGroup>{list.rest.map(item)}</CommandGroup>}
      </CommandList>
    </Command>
  );
}

/**
 * An id field's editor: the operator switch (is / is not / contains / doesn't contain) and a monospace box. Enter applies,
 * an empty value removes the filter, Escape (the popover) cancels.
 */
function IdEditor<K extends string>({
  dimension,
  value,
  onChange,
  onCancel,
}: {
  dimension: FilterDimension<K>;
  value: FilterValue | undefined;
  onChange: OnFieldChange;
  onCancel: () => void;
}) {
  const [operator, setOperator] = useState<FilterOperator>(value?.operator ?? 'is');
  const [draft, setDraft] = useState(value?.values[0] ?? '');
  const inputId = `filter-editor-${dimension.key}`;
  const submit = (e: FormEvent) => {
    e.preventDefault();
    const v = draft.trim();
    onChange(v ? { operator, values: [v] } : null, true);
  };
  return (
    <form onSubmit={submit}>
      <OperatorSwitch
        operators={operatorsFor(dimension.kind)}
        value={operator}
        onChange={setOperator}
        label={`${dimension.label} filter operator`}
      />
      <div className="space-y-3 p-3">
        <div className="space-y-1.5">
          <label htmlFor={inputId} className="text-sm font-medium">
            {dimension.label} {OPERATOR_LABELS[operator]}
          </label>
          <Input
            id={inputId}
            autoFocus
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
            placeholder={
              operator === 'contains' || operator === 'not_contains' ? 'A part of the ID' : dimension.placeholder
            }
            className="font-mono text-sm"
            autoComplete="off"
            spellCheck={false}
            maxLength={200}
          />
        </div>
        <div className="flex items-center justify-between gap-2">
          {value ? (
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="text-muted-foreground"
              onClick={() => onChange(null, true)}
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
      </div>
    </form>
  );
}

/** The editor of one field, by its kind. */
function FieldEditor<K extends string>({
  dimension,
  value,
  source,
  onChange,
  onCancel,
}: {
  dimension: FilterDimension<K>;
  value: FilterValue | undefined;
  source: FilterSource | undefined;
  onChange: OnFieldChange;
  onCancel: () => void;
}) {
  if (dimension.kind === 'id')
    return <IdEditor dimension={dimension} value={value} onChange={onChange} onCancel={onCancel} />;
  return <MultiEditor dimension={dimension} value={value} source={source} onChange={onChange} />;
}

function editorWidth(kind: FilterDimension<string>['kind']): string {
  return kind === 'id' ? 'w-96' : 'w-80';
}

/**
 * One editing session of a popover: the first save adds a history entry, later ones replace it;
 * focus follows the field once the popover closes after a save.
 */
function useEditing<K extends string>(onSave: OnSave<K>, restoreFocus: RestoreFocus<K>) {
  const saved = useRef(false);
  const lastKey = useRef<K | null>(null);
  const begin = () => {
    saved.current = false;
  };
  const save = (key: K, value: FilterValue | null) => {
    // Focus stays in the open editor; it moves only once the editor closes.
    onSave({ [key]: value } as FilterEdits<K>, null, saved.current);
    saved.current = true;
    lastKey.current = key;
  };
  const onCloseAutoFocus = (e: Event) => {
    if (!saved.current || lastKey.current === null) return;
    saved.current = false;
    // Closed by a click into another control: focus is already where the admin put it.
    const active = document.activeElement;
    // (The editor's content is already detached here, so any focused element is outside it.)
    if (active && active !== document.body) return;
    e.preventDefault();
    restoreFocus({ field: lastKey.current });
  };
  return { begin, save, onCloseAutoFocus };
}

/**
 * One field: a dashed `+ Field` button while unset, a chip `Field · operator · values` while set
 * (its body opens the editor, × removes it). Both carry `data-filter-field`, so focus can follow
 * a save to whichever is rendered; the popover is anchored on their wrapper, which stays put
 * when the first toggle turns the dashed button into a chip.
 */
function FieldFilter<K extends string>({
  dimension,
  filters,
  source,
  onSave,
  restoreFocus,
  pin,
}: {
  dimension: FilterDimension<K>;
  filters: FilterValues<K>;
  source: FilterSource | undefined;
  onSave: OnSave<K>;
  restoreFocus: RestoreFocus<K>;
  /**
   * Keeps a set "more" field in the row while its editor works on it (`key`), or lets it go
   * (`null`, on ×): unchecking its last value must not unmount the open editor.
   */
  pin: (key: K | null) => void;
}) {
  const [open, setOpenState] = useState(false);
  const editing = useEditing(onSave, restoreFocus);
  const { key } = dimension;
  const setOpen = (next: boolean) => {
    setOpenState(next);
    if (next && dimension.priority === 'more' && filters[key]) pin(key);
  };
  const value = filters[key];
  const userLabels = useUserFilterLabels(
    source?.user?.by ?? 'id',
    dimension.kind === 'user' ? (value?.values ?? []) : [],
    source?.user?.labels
  );
  const chip = chipFor(dimension, filters, source, dimension.kind === 'user' ? userLabels : undefined);
  const onOpenChange = (next: boolean) => {
    if (next) editing.begin();
    setOpen(next);
  };
  const onChange: OnFieldChange = (next, close) => {
    if (close) setOpen(false);
    editing.save(key, next);
  };

  return (
    <Popover open={open} onOpenChange={onOpenChange}>
      <PopoverAnchor asChild>
        <span className="inline-flex max-w-full">
          {chip ? (
            <span data-slot="filter-chip" className={chipClass}>
              <PopoverTrigger asChild>
                <button
                  type="button"
                  data-filter-field={key}
                  title={chip.title}
                  aria-label={chip.editLabel}
                  className={cn(
                    chipPartClass,
                    'flex min-w-0 items-center gap-1 rounded-l-md py-0.5 pl-2 pr-1 hover:bg-secondary-foreground/10'
                  )}
                >
                  <span className="text-muted-foreground">{dimension.label}</span>
                  <span className="text-muted-foreground">·</span>
                  <span
                    className={cn('text-muted-foreground', excludes(chip.operator) && 'font-medium text-foreground')}
                  >
                    {chip.phrase}
                  </span>
                  <span className="text-muted-foreground">·</span>
                  <span className={cn('truncate font-medium', dimension.mono && 'font-mono')}>{chip.text}</span>
                </button>
              </PopoverTrigger>
              <button
                type="button"
                aria-label={chip.removeLabel}
                title={chip.removeLabel}
                className={cn(chipPartClass, 'mr-0.5 shrink-0 rounded p-1 hover:bg-secondary-foreground/10')}
                onClick={() => {
                  pin(null);
                  onSave({ [key]: null } as FilterEdits<K>, { field: key });
                }}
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
        </span>
      </PopoverAnchor>
      <PopoverContent
        align="start"
        className={cn('p-0', editorWidth(dimension.kind))}
        aria-label={`${dimension.label} filter`}
        onCloseAutoFocus={editing.onCloseAutoFocus}
      >
        <FieldEditor
          dimension={dimension}
          value={value}
          source={source}
          onChange={onChange}
          onCancel={() => setOpen(false)}
        />
      </PopoverContent>
    </Popover>
  );
}

/**
 * "More filters": a list of the fields that wait behind it; picking one turns the same popover
 * into that field's editor (no popover opened from a menu, which the closing menu would dismiss).
 * Once set, the field is a chip in the row; the editor stays open on it until closed.
 */
function MoreFilters<K extends string>({
  dimensions,
  filters,
  sources,
  onSave,
  restoreFocus,
  hidden,
}: {
  /** Every field of priority `more`, set or not (the list offers the unset ones). */
  dimensions: FilterDimension<K>[];
  filters: FilterValues<K>;
  sources: FilterSources<K>;
  onSave: OnSave<K>;
  restoreFocus: RestoreFocus<K>;
  /** An unset field the row shows anyway (pinned): not offered here as well. */
  hidden: K | null;
}) {
  const [open, setOpen] = useState(false);
  const [picked, setPicked] = useState<K | null>(null);
  const editing = useEditing(onSave, restoreFocus);
  const dimension = dimensions.find((d) => d.key === picked) ?? null;
  const unset = dimensions.filter((d) => !filters[d.key] && d.key !== hidden);
  const onOpenChange = (next: boolean) => {
    if (next) editing.begin();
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
        onCloseAutoFocus={editing.onCloseAutoFocus}
      >
        {dimension ? (
          <>
            <p className="border-b px-3 py-2 text-sm font-medium">{dimension.label}</p>
            <FieldEditor
              key={dimension.key}
              dimension={dimension}
              value={filters[dimension.key]}
              source={sources[dimension.key]}
              onChange={(next, close) => {
                if (close) onOpenChange(false);
                editing.save(dimension.key, next);
              }}
              onCancel={() => onOpenChange(false)}
            />
          </>
        ) : (
          <Command loop>
            <CommandInput autoFocus placeholder="Filter fields..." aria-label="Filter fields" />
            <CommandList>
              <CommandEmpty>{unset.length ? 'No fields match' : 'Every field is in use'}</CommandEmpty>
              {unset.length > 0 && (
                <CommandGroup>
                  {unset.map((d) => (
                    <CommandItem key={d.key} value={d.key} keywords={[d.label]} onSelect={() => setPicked(d.key)}>
                      {d.label}
                    </CommandItem>
                  ))}
                </CommandGroup>
              )}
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
  filters: FilterValues<K>;
  onSave: OnSave<K>;
  restoreFocus: RestoreFocus<K>;
}) {
  const [fromDim, toDim] = dimensions;
  const from = textOf(filters, fromDim.key);
  const to = toDim ? textOf(filters, toDim.key) : undefined;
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
              <Button
                type="button"
                variant="ghost"
                size="sm"
                className="text-muted-foreground"
                onClick={() => {
                  setCustom(false);
                  requestAnimationFrame(() => presets.current?.focus());
                }}
              >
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
  const filters = set.read(params);
  const [learned, setLearned] = useState<Record<string, Record<string, string>>>({});
  const learn = (key: string, value: string, label: string) =>
    setLearned((prev) => (prev[key]?.[value] === label ? prev : { ...prev, [key]: { ...prev[key], [value]: label } }));
  // The page's sources, with the names learned from the editors under the page's own.
  const named: FilterSources<K> = { ...sources };
  for (const key of Object.keys(learned) as K[]) {
    const source = sources[key] ?? {};
    named[key] = { ...source, user: { ...source.user, labels: { ...learned[key], ...source.user?.labels } } };
  }
  // The pinned field and the URL it was pinned at (kept up to date by its own editor's saves): the
  // first URL change the editor did not make (a search, another filter, a link, Back) drops it.
  // `from`: the URL before the editor's last save, while the router has not rendered `url` yet.
  const [pin, setPin] = useState<{ key: K; url: string; from?: string } | null>(null);
  const urlOf = (p: URLSearchParams) => {
    const sorted = new URLSearchParams(p);
    sorted.sort();
    return sorted.toString();
  };
  const current = urlOf(params);
  if (pin && current === pin.url && pin.from !== undefined) setPin({ key: pin.key, url: pin.url });
  else if (pin && current !== pin.url && current !== pin.from) setPin(null);
  const pinned = pin && (current === pin.url || current === pin.from) ? pin.key : null;
  const pinField = (key: K | null) => setPin(key === null ? null : { key, url: current });
  const layout = filterLayout(set, filters, pinned);
  const anyFilter = Object.keys(filters).length > 0;
  // A save can replace the control that had focus (a chip for a dashed button, a chip that moves
  // back behind "More filters", "Clear all"): focus goes to the target once it is rendered.
  const root = useRef<HTMLDivElement>(null);
  const focusTarget = useRef<FocusTarget<K> | null>(null);
  const restoreFocus: RestoreFocus<K> = (next) => {
    if (next) focusTarget.current = next;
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
  const save: OnSave<K> = (edits, focus, replace = false) => {
    if (focus) focusTarget.current = focus;
    const next = set.withEdits(params, edits);
    // The pinned field's own editor moves the pin's URL along; any other save drops it.
    const keys = Object.keys(edits);
    if (pin)
      setPin(keys.length === 1 && keys[0] === pin.key ? { key: pin.key, url: urlOf(next), from: current } : null);
    onParams(next, replace);
  };
  const moreFields = set.dimensions.filter((d) => d.priority === 'more' && d.kind !== 'text' && d.kind !== 'datetime');

  return (
    <LearnLabel.Provider value={learn}>
      <div ref={root} className="space-y-3">
        {(layout.search.length > 0 || layout.time.length > 0) && (
          <div className="flex flex-wrap items-center gap-3">
            {layout.search.map((d) => (
              <SearchBox
                key={d.key}
                dimension={d}
                value={textOf(filters, d.key) ?? ''}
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
              source={named[d.key]}
              onSave={save}
              restoreFocus={restoreFocus}
              pin={pinField}
            />
          ))}
          {moreFields.length > 0 && (
            <MoreFilters
              dimensions={moreFields}
              filters={filters}
              sources={named}
              onSave={save}
              restoreFocus={restoreFocus}
              hidden={pinned}
            />
          )}
          {anyFilter && (
            <Button
              variant="ghost"
              size="sm"
              className="h-7 text-xs"
              onClick={() => {
                focusTarget.current = 'first';
                setPin(null);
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
    </LearnLabel.Provider>
  );
}
