/**
 * The filter bar of an admin list (Audit Logs, Tool activity): each page declares its filter
 * dimensions once, and the bar's controls, its chips, its "Add filter" menu and the URL helpers
 * all come from that declaration. Pure: the components are in `@/components/admin/FilterBar`.
 *
 * A dimension is placed either in the bar (an always-visible control, which shows its own value)
 * or as a chip (no control of its own: shown as `Label: value` while set, edited by clicking the
 * chip, set through "Add filter" or a click on a cell). A value is never shown twice.
 */
import { shortId, urlFilters, type UrlFilterHelpers, type UrlFilters } from '@/lib/urlFilters';

export type FilterKind =
  /** Free text, sent as typed (a search box). */
  | 'text'
  /** One of a list of values (the page passes them, e.g. from the list's facets). */
  | 'select'
  /** A console user, searched server-side. */
  | 'user'
  /** An exact id, pasted or typed. */
  | 'id'
  /** An instant, kept in the URL as ISO 8601; consecutive ones in the bar form a range. */
  | 'datetime';

export type FilterPlacement = 'bar' | 'chip';

export interface FilterDimension<K extends string> {
  /** The URL query parameter (and list API parameter). */
  key: K;
  /** Names the dimension: the control's aria-label, the chip, the "Add filter" entry. */
  label: string;
  kind: FilterKind;
  placement: FilterPlacement;
  /** The control's placeholder; for a select or a user, its "any value" entry ("All types"). */
  placeholder?: string;
  /** Dimensions a change of this one through a control clears: a tool belongs to its server. */
  clears?: readonly K[];
  /** A dimension edited together with this one in its chip editor: an entity id with its type. */
  editWith?: K;
  /** The chip's name when it depends on the other filters (default: `label`). */
  chipName?: (filters: UrlFilters<K>) => string;
  /** Values in a monospace font (ids, server and tool names). */
  mono?: boolean;
  /** Width class of the bar control. */
  width?: string;
  /** Accessible label of a user control's clear button (default: "Any <label>"). */
  clearLabel?: string;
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
  /** A select's values. */
  options?: FilterOption[];
  /**
   * Every value a select can take, for its chip editor when that differs from `options`: facet
   * options are narrowed by the very filter being edited (an entity id leaves one type).
   */
  choices?: FilterOption[];
  /** A select's total over every value (the "All …" entry's count). */
  total?: number;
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
    for (const k of [...(d.clears ?? []), ...(d.editWith ? [d.editWith] : [])]) {
      if (!keys.includes(k)) throw new Error(`filter "${d.key}" names undeclared filter "${k}"`);
    }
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

export interface FilterChip<K extends string> {
  dimension: FilterDimension<K>;
  value: string;
  /** "Entity type", or the dimension's `chipName` for the current filters. */
  name: string;
  /** The value as shown, cut to `CHIP_VALUE_CHARS`. */
  text: string;
  /** The whole chip uncut, for hover: `name: value` (and the raw value when it is named). */
  title: string;
}

/** The chip of one set dimension. */
export function chipFor<K extends string>(
  dimension: FilterDimension<K>,
  filters: UrlFilters<K>,
  source?: FilterSource,
): FilterChip<K> | null {
  const value = filters[dimension.key];
  if (!value) return null;
  const name = dimension.chipName?.(filters) ?? dimension.label;
  const label = valueLabel(dimension, value, source);
  return {
    dimension,
    value,
    name,
    text: shortId(label, CHIP_VALUE_CHARS),
    title: label === value ? `${name}: ${value}` : `${name}: ${label} (${value})`,
  };
}

/** Chips for the set filters that have no bar control, in declaration order. */
export function activeChips<K extends string>(
  set: Pick<FilterSet<K>, 'dimensions'>,
  filters: UrlFilters<K>,
  sources: FilterSources<K> = {},
): FilterChip<K>[] {
  return set.dimensions
    .filter((d) => d.placement === 'chip')
    .map((d) => chipFor(d, filters, sources[d.key]))
    .filter((c): c is FilterChip<K> => c !== null);
}

/** What "Add filter" offers: the chip dimensions not set yet (bar ones are always in view). */
export function addableDimensions<K extends string>(
  set: Pick<FilterSet<K>, 'dimensions'>,
  filters: UrlFilters<K>,
): FilterDimension<K>[] {
  return set.dimensions.filter((d) => d.placement === 'chip' && !filters[d.key]);
}

/**
 * Bar dimensions grouped as they are laid out: each on its own, except consecutive time
 * dimensions, which form one range ("from … to …").
 */
export function barGroups<K extends string>(set: Pick<FilterSet<K>, 'dimensions'>): FilterDimension<K>[][] {
  const groups: FilterDimension<K>[][] = [];
  for (const d of set.dimensions) {
    if (d.placement !== 'bar') continue;
    const last = groups.at(-1);
    if (d.kind === 'datetime' && last?.[0].kind === 'datetime') last.push(d);
    else groups.push([d]);
  }
  return groups;
}

