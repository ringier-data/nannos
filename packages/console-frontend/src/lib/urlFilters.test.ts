import { describe, expect, it } from 'vitest';
import { isoToLocalInput, localInputToIso, shortId, urlFilters } from './urlFilters';

const { filtersFromParams, withFilter, withoutFilters } = urlFilters(['q', 'actor', 'since'] as const);

describe('urlFilters', () => {
  it('reads only set, known filters, keeping values as typed', () => {
    const params = new URLSearchParams('q=ada+&actor=+&since=2026-12-01T00:00:00.000Z&page=3');
    expect(filtersFromParams(params)).toEqual({ q: 'ada ', since: '2026-12-01T00:00:00.000Z' });
  });

  it('sets and clears one filter without touching the input or other params', () => {
    const params = new URLSearchParams('q=ada&tab=1');
    expect(withFilter(params, 'actor', 'sub-1').toString()).toBe('q=ada&tab=1&actor=sub-1');
    expect(withFilter(params, 'q', 'bob').toString()).toBe('q=bob&tab=1');
    expect(withFilter(params, 'q', '').toString()).toBe('tab=1');
    expect(withFilter(params, 'q', null).toString()).toBe('tab=1');
    expect(withFilter(params, 'q', '  ').toString()).toBe('tab=1');
    expect(params.toString()).toBe('q=ada&tab=1');
  });

  it('clears every filter of its own key set only', () => {
    expect(withoutFilters(new URLSearchParams('q=a&actor=s&tab=1&server=x')).toString()).toBe('tab=1&server=x');
  });

  it('binds each page to its own keys', () => {
    const other = urlFilters(['server'] as const);
    expect(other.filtersFromParams(new URLSearchParams('q=a&server=x'))).toEqual({ server: 'x' });
  });
});

describe('time and id formatting', () => {
  it('round-trips datetime-local values', () => {
    const iso = localInputToIso('2026-12-07T09:30');
    expect(iso).toMatch(/Z$/);
    expect(isoToLocalInput(iso)).toBe('2026-12-07T09:30');
    expect(localInputToIso('')).toBe('');
    expect(localInputToIso('not a date')).toBe('');
    expect(isoToLocalInput('not a date')).toBe('');
    expect(isoToLocalInput(undefined)).toBe('');
  });

  it('pads the year while one is being typed, so the input keeps its value', () => {
    // Chrome reports the year "2" typed into a set date as 0002; "2-12-01" would blank the input.
    const iso = localInputToIso('0002-12-01T10:00');
    expect(isoToLocalInput(iso)).toBe('0002-12-01T10:00');
  });

  it('short ids', () => {
    expect(shortId('abcdefghijkl')).toBe('abcdefgh…');
    expect(shortId('abcdefghi')).toBe('abcdefghi');
    expect(shortId('abcdefghijkl', 4)).toBe('abcd…');
  });
});
