/**
 * The filter bar of an admin list (Audit Logs, Tool activity): each page declares its filter
 * dimensions once, and the bar, its buttons and chips, the URL helpers and the list API's query
 * all come from that declaration. Pure: the components are in `@/components/admin/FilterBar`.
 *
 * Every field (`enum`, `user`, `id`) is one button in a fixed place: a dashed `+ Field` while
 * unset, a chip `Field · operator · value(s)` (× inside) while set; both open the same editor.
 * Fields of `priority: 'more'` sit behind "More filters" until set. Free text is a plain search
 * box, and the time dimensions form one range button with presets.
 *
 * In the URL (and the list API) a field is one parameter per operator: `k` (is any of, repeated
 * for several values: `?entity_type=user&entity_type=group`), `k__not` (is none of; for an id,
 * is not) and, for an id, `k__contains` / `k__not_contains`. A field holds one operator at a time.
 */
import { shortId } from '@/lib/urlFilters';

export type FilterKind =
  /** Free text, sent as typed (a search box). */
  | 'text'
  /** Values from a list (the page passes them, e.g. from the list's facets). */
  | 'enum'
  /** Console users, searched server-side. */
  | 'user'
  /** An id, exact or a substring, pasted or typed. */
  | 'id'
  /** An instant, kept in the URL as ISO 8601; the bar's time dimensions form one range. */
  | 'datetime';

/** Where a field's button sits while unset: in the row, or behind "More filters". */
export type FilterPriority = 'inline' | 'more';

/**
 * How a field relates to its values: an enum or user field matches any of them (`any`) or none
 * (`none`); an id field is one exact id (`is`), is not it (`not`), contains a substring
 * (`contains`) or does not (`not_contains`). Text and time are `is`.
 */
export type FilterOperator = 'any' | 'none' | 'is' | 'not' | 'contains' | 'not_contains';

/** The operators a kind offers, the default first. */
export function operatorsFor(kind: FilterKind): readonly FilterOperator[] {
  if (kind === 'enum' || kind === 'user') return ['any', 'none'];
  if (kind === 'id') return ['is', 'not', 'contains', 'not_contains'];
  return ['is'];
}

/** The URL parameter of a dimension under an operator. */
export function paramName(key: string, operator: FilterOperator): string {
  if (operator === 'none' || operator === 'not') return `${key}__not`;
  if (operator === 'contains') return `${key}__contains`;
  if (operator === 'not_contains') return `${key}__not_contains`;
  return key;
}

/** An operator as the editor's switch names it. */
export const OPERATOR_LABELS: Record<FilterOperator, string> = {
  any: 'is any of',
  none: 'is none of',
  is: 'is',
  not: 'is not',
  contains: 'contains',
  not_contains: "doesn't contain",
};

/** Whether an operator leaves out what it names (the chip stresses it). */
export function excludes(operator: FilterOperator): boolean {
  return operator === 'none' || operator === 'not' || operator === 'not_contains';
}

/** An operator as a chip reads it, for `count` values: "is" / "is not" for one, else the list form. */
export function operatorPhrase(operator: FilterOperator, count: number): string {
  if (operator === 'any') return count === 1 ? 'is' : 'is any of';
  if (operator === 'none') return count === 1 ? 'is not' : 'is none of';
  return OPERATOR_LABELS[operator];
}

export interface FilterDimension<K extends string> {
  /** The URL query parameter (and list API parameter); `__not`/`__contains`/`__not_contains` twins derive from it. */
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
  /** A user filter: which key of the user it holds, extra suggestions, names the page knows. */
  user?: {
    by?: 'id' | 'sub';
    suggestions?: Array<{ value: string; label: string; hint?: string }>;
    /** Names of values, e.g. of the selected actors (the rest are looked up or shortened). */
    labels?: Record<string, string>;
  };
  /** A value's display name for a chip, when the options do not name it. */
  describe?: (value: string) => string | null | undefined;
}

export type FilterSources<K extends string> = Partial<Record<K, FilterSource>>;

/** A set dimension: its operator and values (one for text, time and an id). */
export interface FilterValue {
  operator: FilterOperator;
  values: string[];
}

/** The set dimensions of a URL, by key; an unset one is absent. */
export type FilterValues<K extends string> = Partial<Record<K, FilterValue>>;

/**
 * A dimension's edit: a value (its default operator), a whole operator + values, or null / '' /
 * no values to remove the filter.
 */
export type FilterEdits<K extends string> = Partial<Record<K, string | FilterValue | null | undefined>>;

export interface FilterSet<K extends string> {
  keys: readonly K[];
  dimensions: readonly FilterDimension<K>[];
  dimension(key: K): FilterDimension<K>;
  /**
   * The dimensions set in a URL. Text keeps its value as typed (a search box must be able to
   * hold a trailing space); trim it where it becomes a request. When a field has values under
   * two operators (a hand-made URL), the first in `operatorsFor` wins.
   */
  read(params: URLSearchParams): FilterValues<K>;
  /** `params` with `edits` applied as one step (one history entry); other params kept. */
  withEdits(params: URLSearchParams, edits: FilterEdits<K>): URLSearchParams;
  /** `params` without any of the filters (other params kept). */
  withoutFilters(params: URLSearchParams): URLSearchParams;
}

function sameValue(a: FilterValue | undefined, b: FilterValue | undefined): boolean {
  if (!a || !b) return !a && !b;
  return (
    a.operator === b.operator && a.values.length === b.values.length && a.values.every((v) => b.values.includes(v))
  );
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
  const byKey = new Map(dimensions.map((d) => [d.key, d]));

  const readOne = (params: URLSearchParams, d: FilterDimension<K>): FilterValue | undefined => {
    for (const operator of operatorsFor(d.kind)) {
      const name = paramName(d.key, operator);
      if (d.kind === 'text' || d.kind === 'datetime' || d.kind === 'id') {
        const value = params.get(name);
        if (value && value.trim()) return { operator, values: [value] };
      } else {
        const values = [...new Set(params.getAll(name).filter((v) => v.trim()))];
        if (values.length) return { operator, values };
      }
    }
    return undefined;
  };

  const normalize = (d: FilterDimension<K>, edit: FilterEdits<K>[K]): FilterValue | undefined => {
    if (edit == null) return undefined;
    const value: FilterValue = typeof edit === 'string' ? { operator: operatorsFor(d.kind)[0], values: [edit] } : edit;
    const values = value.values.map((v) => (d.kind === 'text' ? v : v.trim())).filter((v) => v.trim());
    return values.length ? { operator: value.operator, values: [...new Set(values)] } : undefined;
  };

  const clear = (next: URLSearchParams, d: FilterDimension<K>) => {
    for (const operator of operatorsFor(d.kind)) next.delete(paramName(d.key, operator));
  };

  return {
    keys,
    dimensions,
    dimension: (key) => byKey.get(key)!,
    read(params) {
      const values: FilterValues<K> = {};
      for (const d of dimensions) {
        const value = readOne(params, d);
        if (value) values[d.key] = value;
      }
      return values;
    },
    withEdits(params, edits) {
      const next = new URLSearchParams(params);
      const edited = (Object.keys(edits) as K[]).filter((k) => byKey.has(k));
      const wanted = new Map(edited.map((k) => [k, normalize(byKey.get(k)!, edits[k])]));
      const changed = edited.filter((key) => !sameValue(readOne(params, byKey.get(key)!), wanted.get(key)));
      for (const key of changed) {
        for (const cleared of byKey.get(key)!.clears ?? []) {
          if (!edited.includes(cleared)) clear(next, byKey.get(cleared)!);
        }
      }
      // An unchanged dimension is left as it is (its parameters keep their place).
      for (const key of changed) {
        const d = byKey.get(key)!;
        clear(next, d);
        const value = wanted.get(key);
        for (const v of value?.values ?? []) next.append(paramName(key, value!.operator), v);
      }
      return next;
    },
    withoutFilters(params) {
      const next = new URLSearchParams(params);
      for (const d of dimensions) clear(next, d);
      return next;
    },
  };
}

/** The keys of a filter set. */
export type FilterKeyOf<S> = S extends FilterSet<infer K> ? K : never;

/** A text or time dimension's value (the first value of any dimension), or undefined. */
export function textOf<K extends string>(filters: FilterValues<K>, key: K): string | undefined {
  return filters[key]?.values[0];
}

/**
 * The list API's query for the set fields: `k` / `k__not` as arrays (an id's `k`, `k__not`,
 * `k__contains` and `k__not_contains` as one string). Text and time are left to the page (it debounces them).
 */
export function fieldQuery<K extends string>(
  set: Pick<FilterSet<K>, 'dimensions'>,
  filters: FilterValues<K>
): Record<string, string | string[]> {
  const query: Record<string, string | string[]> = {};
  for (const d of set.dimensions) {
    const value = filters[d.key];
    if (!value || d.kind === 'text' || d.kind === 'datetime') continue;
    const name = paramName(d.key, value.operator);
    query[name] = d.kind === 'id' ? value.values[0] : value.values.map((v) => v.trim());
  }
  return query;
}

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

/**
 * How the bar lays out a set of dimensions under the current filters. `pinned` is a "more" field
 * opened from its chip: it stays in the row even once its last value is unchecked, so its open
 * editor is not unmounted mid-edit and nothing shifts when it closes. The bar releases it on any
 * other change (another filter, a search, a link, Back) and on ×.
 */
export function filterLayout<K extends string>(
  set: Pick<FilterSet<K>, 'dimensions'>,
  filters: FilterValues<K>,
  pinned: K | null = null
): FilterLayout<K> {
  const layout: FilterLayout<K> = { search: [], time: [], fields: [], more: [] };
  for (const d of set.dimensions) {
    if (d.kind === 'text') layout.search.push(d);
    else if (d.kind === 'datetime') layout.time.push(d);
    else if (d.priority === 'more' && !filters[d.key] && d.key !== pinned) layout.more.push(d);
    else layout.fields.push(d);
  }
  return layout;
}

/** Longest chip value text shown before it is cut (the full values are on hover). */
export const CHIP_VALUE_CHARS = 40;
/** Values a chip names before it says "+N more". */
export const CHIP_VALUES = 2;

/** A value as a person reads it: the source's name for it, its option's label, else the value. */
export function valueLabel<K extends string>(
  dimension: FilterDimension<K>,
  value: string,
  source: FilterSource | undefined
): string {
  const described = source?.describe?.(value);
  if (described) return described;
  const option = source?.options?.find((o) => o.value === value);
  if (option) return option.label;
  if (dimension.kind === 'user') return source?.user?.labels?.[value] || value;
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
  /** "is", "is not", "is any of", "is none of", "contains", "doesn't contain". */
  phrase: string;
  values: string[];
  /** The values as shown: the first `CHIP_VALUES` names, "+N more", cut to `CHIP_VALUE_CHARS`. */
  text: string;
  /** The whole chip uncut, for hover: `Field is any of A, B` (raw values when they are named). */
  title: string;
  /** The chip body's accessible name: "Edit filter: Entity type is any of User, Group". */
  editLabel: string;
  /** The ×'s accessible name: "Remove entity type filter". */
  removeLabel: string;
}

/**
 * The chip of one set field. `labels` override values' display names (a component that knows
 * them better, e.g. looked-up user names).
 */
export function chipFor<K extends string>(
  dimension: FilterDimension<K>,
  filters: FilterValues<K>,
  source?: FilterSource,
  labels?: Record<string, string>
): FilterChip<K> | null {
  const value = filters[dimension.key];
  if (!value?.values.length) return null;
  const { operator, values } = value;
  const names = values.map((v) => labels?.[v] || valueLabel(dimension, v, source));
  const phrase = operatorPhrase(operator, values.length);
  const all = names.join(', ');
  const shown = names.slice(0, CHIP_VALUES).join(', ');
  const more = values.length > CHIP_VALUES ? ` +${values.length - CHIP_VALUES} more` : '';
  const sentence = `${dimension.label} ${phrase} ${all}`;
  const raw = values.join(', ');
  return {
    dimension,
    operator,
    phrase,
    values,
    text: shortId(shown, CHIP_VALUE_CHARS) + more,
    title: raw === all ? sentence : `${sentence} (${raw})`,
    editLabel: `Edit filter: ${sentence}`,
    removeLabel: `Remove ${dimension.label.toLowerCase()} filter`,
  };
}

/**
 * An enum picker's list: the `pinned` values first (the selection when the picker opened, so the
 * list does not jump while values are toggled; kept, and named, when the options lack them),
 * then the rest in the page's order.
 */
export function pickerOptions<K extends string>(
  dimension: FilterDimension<K>,
  pinned: readonly string[],
  source: FilterSource | undefined
): { pinned: FilterOption[]; rest: FilterOption[] } {
  const options = source?.options ?? [];
  const first = pinned.map(
    (value) => options.find((o) => o.value === value) ?? { value, label: valueLabel(dimension, value, source) }
  );
  return { pinned: first, rest: options.filter((o) => !pinned.includes(o.value)) };
}

/** `values` with `value` added, or removed when it is there. */
export function toggled(values: readonly string[], value: string): string[] {
  return values.includes(value) ? values.filter((v) => v !== value) : [...values, value];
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
export function matchPreset(
  from: string | undefined,
  to: string | undefined,
  now: number = Date.now()
): TimePreset | null {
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
