/**
 * List filters kept in the page URL (`?server=jira&outcome=ok`), so a filtered view can be
 * linked, reloaded and stepped back through. Each admin list declares its filter keys once and
 * gets helpers bound to them; anything else in the query string is left alone.
 */

export type UrlFilters<K extends string> = Partial<Record<K, string>>;

export interface UrlFilterHelpers<K extends string> {
  /**
   * The filters set in a URL query string; blank values are absent. Values are kept as typed
   * (a search box bound to one must be able to hold a trailing space); trim them where they
   * become a request.
   */
  filtersFromParams(params: URLSearchParams): UrlFilters<K>;
  /** `params` with `key` set to `value`, or removed when the value is empty; other params kept. */
  withFilter(params: URLSearchParams, key: K, value: string | null | undefined): URLSearchParams;
  /** `params` without any of the filters (other params kept). */
  withoutFilters(params: URLSearchParams): URLSearchParams;
}

export function urlFilters<K extends string>(keys: readonly K[]): UrlFilterHelpers<K> {
  return {
    filtersFromParams(params) {
      const filters: UrlFilters<K> = {};
      for (const key of keys) {
        const value = params.get(key);
        if (value && value.trim()) filters[key] = value;
      }
      return filters;
    },
    withFilter(params, key, value) {
      const next = new URLSearchParams(params);
      if (value && value.trim()) next.set(key, value);
      else next.delete(key);
      return next;
    },
    withoutFilters(params) {
      const next = new URLSearchParams(params);
      for (const key of keys) next.delete(key);
      return next;
    },
  };
}

function pad(n: number): string {
  return String(n).padStart(2, '0');
}

/** An ISO 8601 instant (a time filter's URL value) as a `datetime-local` input value, in the browser's time zone. */
export function isoToLocalInput(iso: string | undefined): string {
  if (!iso) return '';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return '';
  // The year padded to four digits: while a year is being typed (Chrome reports "0002"), an
  // unpadded "2-12-01" is no `datetime-local` value and the input would go blank.
  return `${String(d.getFullYear()).padStart(4, '0')}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

/** A `datetime-local` input value (browser time zone) as an ISO 8601 instant; '' when empty or invalid. */
export function localInputToIso(value: string): string {
  if (!value) return '';
  const d = new Date(value);
  return Number.isNaN(d.getTime()) ? '' : d.toISOString();
}

/** The first characters of an id, for a compact cell or chip (the full id is in the row details). */
export function shortId(id: string, length = 8): string {
  return id.length > length + 1 ? `${id.slice(0, length)}…` : id;
}
