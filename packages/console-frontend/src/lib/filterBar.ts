/**
 * The filter bar of an admin list (Audit Logs, Tool activity): each page declares its filter
 * dimensions once, and the bar, its buttons and chips and the URL helpers all come from that
 * declaration. Pure: the components are in `@/components/admin/FilterBar`.
 *
 * Every field (`enum`, `user`, `id`) is one button in a fixed place: a dashed `+ Field` while
 * unset, a chip `Field · is · value` (× inside) while set; both open the same editor. Fields of
 * `priority: 'more'` sit behind "More filters" until set. Free text is a plain search box, and
 * the time dimensions form one range button with presets.
 */
import { shortId, urlFilters, type UrlFilterHelpers, type UrlFilters } from '@/lib/urlFilters';

export type FilterKind =
  /** Free text, sent as typed (a search box). */
  | 'text'
  /** One of a list of values (the page passes them, e.g. from the list's facets). */
  | 'enum'
  /** A console user, searched server-side. */
  | 'user'
  /** An exact id, pasted or typed. */
  | 'id'
  /** An instant, kept in the URL as ISO 8601; the bar's time dimensions form one range. */
  | 'datetime';

/** Where a field's button sits while unset: in the row, or behind "More filters". */
export type FilterPriority = 'inline' | 'more';

/**
 * How a chip relates its field to its value(s). Only `is` exists while every filter is a single
 * exact value; exclusion and partial matches come with the list APIs that support them.
 */
export type FilterOperator = 'is';

export const OPERATOR_LABELS: Record<FilterOperator, string> = { is: 'is' };

export interface FilterDimension<K extends string> {
  /** The URL query parameter (and list API parameter). */
  key: K;
  /** Names the dimension: its button, chip, aria-labels. */
  label: string;
  kind: FilterKind;
  /** A field's place while unset (default `inline`); a set field is always in the row. */
  priority?: FilterPriority;
  /** The search box's or id editor's placeholder. */
  placeholder?: string;
  /** Dimensions a change of this one clears: a tool belongs to its server. */
  clears?: readonly K[];
  /** Values in a monospace font (ids, server and tool names). */
  mono?: boolean;
  /** Width class of a search box. */
  width?: string;
}

export interface FilterOption {
  value: string;
  label: string;
  /** Rows with this value under the other filters, when the page knows it (facets). */
  count?: number;
  /** Shown on hover, e.g. the full id behind a short label. */
  title?: string;
}

/** What a dimension can take right now, supplied by the page on each render. */
export interface FilterSource {
  /** An enum's values. */
  options?: FilterOption[];
  /** A line above the values saying what narrows them ("Tools of jira"). */
  hint?: string;
  /** A user filter: which key of the user it holds, extra suggestions, the current one's name. */
  user?: {
    by?: 'id' | 'sub';
    suggestions?: Array<{ value: string; label: string; hint?: string }>;
    selectedLabel?: string | null;
  };
  /** A value's display name for a chip, when the options do not name it. */
  describe?: (value: string) => string | null | undefined;
}

export type FilterSources<K extends string> = Partial<Record<K, FilterSource>>;

/** A dimension's edit: the new value, or null / '' to remove the filter. */
export type FilterEdits<K extends string> = Partial<Record<K, string | null | undefined>>;

export interface FilterSet<K extends string> extends UrlFilterHelpers<K> {
  keys: readonly K[];
  dimensions: readonly FilterDimension<K>[];
  dimension(key: K): FilterDimension<K>;
  /**
   * `params` with `edits` applied as one step (one history entry): every edited dimension whose
   * value changes first clears its `clears` (unless they are edited too), then each edited
   * dimension is set, or removed when empty.
   */
  withEdits(params: URLSearchParams, edits: FilterEdits<K>): URLSearchParams;
}

/** A page's filters, from its dimension declarations (one per URL key, in display order). */
export function defineFilters<const K extends string>(dimensions: readonly FilterDimension<K>[]): FilterSet<K> {
  const keys = dimensions.map((d) => d.key);
  const duplicate = keys.find((k, i) => keys.indexOf(k) !== i);
  if (duplicate) throw new Error(`filter "${duplicate}" is declared twice`);
  for (const d of dimensions) {
    for (const k of d.clears ?? []) {
      if (!keys.includes(k)) throw new Error(`filter "${d.key}" names undeclared filter "${k}"`);
    }
  }
  if (dimensions.filter((d) => d.kind === 'datetime').length > 2) {
    throw new Error('at most two time filters (a range) are supported');
  }
  const helpers = urlFilters(keys);
  const byKey = new Map(dimensions.map((d) => [d.key, d]));
  return {
    ...helpers,
    keys,
    dimensions,
    dimension: (key) => byKey.get(key)!,
    withEdits(params, edits) {
      const current = helpers.filtersFromParams(params);
      const edited = Object.keys(edits) as K[];
      let next = new URLSearchParams(params);
      for (const key of edited) {
        if ((edits[key]?.trim() || undefined) === (current[key]?.trim() || undefined)) continue;
        for (const cleared of byKey.get(key)?.clears ?? []) {
          if (!edited.includes(cleared)) next = helpers.withFilter(next, cleared, null);
        }
      }
      for (const key of edited) next = helpers.withFilter(next, key, edits[key]);
      return next;
    },
  };
}

/** The keys of a filter set. */
export type FilterKeyOf<S> = S extends FilterSet<infer K> ? K : never;

export interface FilterLayout<K extends string> {
  /** Free-text boxes. */
  search: FilterDimension<K>[];
  /** The time range (`[from, to]`, or one bound), empty when the page has none. */
  time: FilterDimension<K>[];
  /** Fields in the row, in declaration order: every inline one, and every set one. */
  fields: FilterDimension<K>[];
  /** Unset fields behind "More filters". */
  more: FilterDimension<K>[];
}

/** How the bar lays out a set of dimensions under the current filters. */
export function filterLayout<K extends string>(
  set: Pick<FilterSet<K>, 'dimensions'>,
  filters: UrlFilters<K>,
): FilterLayout<K> {
  const layout: FilterLayout<K> = { search: [], time: [], fields: [], more: [] };
  for (const d of set.dimensions) {
    if (d.kind === 'text') layout.search.push(d);
    else if (d.kind === 'datetime') layout.time.push(d);
    else if (d.priority === 'more' && !filters[d.key]) layout.more.push(d);
    else layout.fields.push(d);
  }
  return layout;
}

/** Longest chip value shown before it is cut (the full value is on hover). */
export const CHIP_VALUE_CHARS = 40;

/** A value as a person reads it: the source's name for it, its option's label, else the value. */
export function valueLabel<K extends string>(
  dimension: FilterDimension<K>,
  value: string,
  source: FilterSource | undefined,
): string {
  const described = source?.describe?.(value);
  if (described) return described;
  const option = source?.options?.find((o) => o.value === value);
  if (option) return option.label;
  if (dimension.kind === 'user') return source?.user?.selectedLabel || value;
  if (dimension.kind === 'datetime') {
    const d = new Date(value);
    return Number.isNaN(d.getTime()) ? value : d.toLocaleString();
  }
  return value;
}

/** "Add entity type filter": the dashed button's accessible name. */
export function addFilterLabel<K extends string>(dimension: FilterDimension<K>): string {
  return `Add ${dimension.label.toLowerCase()} filter`;
}

export interface FilterChip<K extends string> {
  dimension: FilterDimension<K>;
  operator: FilterOperator;
  /** The values the field holds (one, until a field can hold several). */
  values: string[];
  /** The values as shown, cut to `CHIP_VALUE_CHARS`. */
  text: string;
  /** The whole chip uncut, for hover: `Field is value` (and the raw value when it is named). */
  title: string;
  /** The chip body's accessible name: "Edit filter: Entity type is User". */
  editLabel: string;
  /** The ×'s accessible name: "Remove entity type filter". */
  removeLabel: string;
}

/**
 * The chip of one set field. `label` overrides the value's display name (a page or component
 * that knows it better, e.g. a looked-up user name).
 */
export function chipFor<K extends string>(
  dimension: FilterDimension<K>,
  filters: UrlFilters<K>,
  source?: FilterSource,
  label?: string | null,
): FilterChip<K> | null {
  const value = filters[dimension.key];
  if (!value) return null;
  const operator: FilterOperator = 'is';
  const shown = label || valueLabel(dimension, value, source);
  const phrase = `${dimension.label} ${OPERATOR_LABELS[operator]} ${shown}`;
  return {
    dimension,
    operator,
    values: [value],
    text: shortId(shown, CHIP_VALUE_CHARS),
    title: shown === value ? phrase : `${phrase} (${value})`,
    editLabel: `Edit filter: ${phrase}`,
    removeLabel: `Remove ${dimension.label.toLowerCase()} filter`,
  };
}

/**
 * An enum picker's list: the selected value first (kept, and named, when the options lack it),
 * then the rest in the page's order.
 */
export function pickerOptions<K extends string>(
  dimension: FilterDimension<K>,
  value: string | undefined,
  source: FilterSource | undefined,
): { selected: FilterOption | null; rest: FilterOption[] } {
  const options = source?.options ?? [];
  if (!value) return { selected: null, rest: options };
  const selected = options.find((o) => o.value === value) ?? { value, label: valueLabel(dimension, value, source) };
  return { selected, rest: options.filter((o) => o.value !== value) };
}

// --- Time ---------------------------------------------------------------------------------

export interface TimePreset {
  id: string;
  /** "Last 24 h". */
  label: string;
  ms: number;
}

const HOUR = 3_600_000;

export const TIME_PRESETS: readonly TimePreset[] = [
  { id: '1h', label: 'Last 1 h', ms: HOUR },
  { id: '24h', label: 'Last 24 h', ms: 24 * HOUR },
  { id: '7d', label: 'Last 7 d', ms: 7 * 24 * HOUR },
  { id: '30d', label: 'Last 30 d', ms: 30 * 24 * HOUR },
];

/** A preset as the range it stands for when picked: an absolute start, no end (up to now). */
export function presetRange(preset: TimePreset, now: number = Date.now()): { from: string; to: null } {
  return { from: new Date(now - preset.ms).toISOString(), to: null };
}

/**
 * The preset a range still reads as: open-ended, starting within 5% of a preset's span before
 * now. A preset is stored as an absolute start, so it drifts: "Last 1 h" picked an hour ago is
 * the last two hours now, and reads as its start instead.
 */
export function matchPreset(from: string | undefined, to: string | undefined, now: number = Date.now()): TimePreset | null {
  if (!from || to) return null;
  const start = new Date(from).getTime();
  if (Number.isNaN(start)) return null;
  return TIME_PRESETS.find((p) => Math.abs(now - start - p.ms) <= p.ms * 0.05) ?? null;
}

function formatInstant(iso: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString(undefined, { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });
}

/** A time range as the time button reads it: "Last 24 h", "3 Dec, 10:00 → 5 Dec, 18:00", "Any time". */
export function timeLabel(from: string | undefined, to: string | undefined, now: number = Date.now()): string {
  const preset = matchPreset(from, to, now);
  if (preset) return preset.label;
  if (from && to) return `${formatInstant(from)} → ${formatInstant(to)}`;
  if (from) return `Since ${formatInstant(from)}`;
  if (to) return `Until ${formatInstant(to)}`;
  return 'Any time';
}
