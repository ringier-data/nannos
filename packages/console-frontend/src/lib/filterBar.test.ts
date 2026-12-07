import { describe, expect, it } from 'vitest';
import { AUDIT_FILTERS } from './auditLog';
import { TOOL_CALL_FILTERS } from './toolCalls';
import {
  CHIP_VALUE_CHARS,
  activeChips,
  addableDimensions,
  barGroups,
  chipFor,
  defineFilters,
  valueLabel,
  type FilterDimension,
} from './filterBar';

const set = defineFilters([
  { key: 'q', label: 'Search', kind: 'text', placement: 'bar' },
  { key: 'server', label: 'Server', kind: 'select', placement: 'bar', clears: ['tool'] },
  { key: 'tool', label: 'Tool', kind: 'select', placement: 'bar' },
  { key: 'since', label: 'From', kind: 'datetime', placement: 'bar' },
  { key: 'until', label: 'To', kind: 'datetime', placement: 'bar' },
  { key: 'kind', label: 'Kind', kind: 'select', placement: 'bar', clears: ['ref'] },
  {
    key: 'ref',
    label: 'Ref',
    kind: 'id',
    placement: 'chip',
    editWith: 'kind',
    chipName: (f) => (f.kind ? `Ref (${f.kind})` : 'Ref'),
  },
  { key: 'script', label: 'Script', kind: 'id', placement: 'chip' },
]);

const params = (query: string) => new URLSearchParams(query);

describe('defineFilters', () => {
  it('derives the URL keys from the declarations', () => {
    expect(set.keys).toEqual(['q', 'server', 'tool', 'since', 'until', 'kind', 'ref', 'script']);
    expect(set.filtersFromParams(params('q=a&script=s&page=2'))).toEqual({ q: 'a', script: 's' });
    expect(set.withoutFilters(params('q=a&script=s&page=2')).toString()).toBe('page=2');
    expect(set.dimension('tool').label).toBe('Tool');
  });

  it('refuses a key declared twice or a link to an undeclared one', () => {
    const dim = (key: string, extra: Partial<FilterDimension<string>> = {}): FilterDimension<string> => ({
      key,
      label: key,
      kind: 'id',
      placement: 'chip',
      ...extra,
    });
    expect(() => defineFilters([dim('a'), dim('a')])).toThrow(/declared twice/);
    expect(() => defineFilters([dim('a', { clears: ['b'] })])).toThrow(/undeclared filter "b"/);
    expect(() => defineFilters([dim('a', { editWith: 'b' })])).toThrow(/undeclared filter "b"/);
  });
});

describe('withEdits', () => {
  it('clears what a changed dimension owns', () => {
    expect(set.withEdits(params('server=jira&tool=search&page=2'), { server: 'gmail' }).toString()).toBe(
      'server=gmail&page=2',
    );
    expect(set.withEdits(params('server=jira&tool=search'), { server: null }).toString()).toBe('');
  });

  it('keeps what an unchanged dimension owns', () => {
    expect(set.withEdits(params('server=jira&tool=search'), { server: 'jira' }).toString()).toBe(
      'server=jira&tool=search',
    );
  });

  it('keeps a cleared dimension that is edited in the same step', () => {
    expect(set.withEdits(params('kind=user&ref=u1'), { kind: 'group', ref: 'g1' }).toString()).toBe(
      'kind=group&ref=g1',
    );
    expect(set.withEdits(params('kind=user&ref=u1'), { ref: 'u2', kind: '' }).toString()).toBe('ref=u2');
  });

  it('removes a filter edited to empty, and leaves the input alone', () => {
    const before = params('script=s1&q=a');
    expect(set.withEdits(before, { script: '' }).toString()).toBe('q=a');
    expect(set.withEdits(before, { script: '   ' }).toString()).toBe('q=a');
    expect(before.toString()).toBe('script=s1&q=a');
  });
});

describe('chips', () => {
  it('shows only set chip dimensions, in declaration order', () => {
    const filters = set.filtersFromParams(params('script=s1&server=jira&ref=r1&kind=user'));
    expect(activeChips(set, filters).map((c) => [c.name, c.text])).toEqual([
      ['Ref (user)', 'r1'],
      ['Script', 's1'],
    ]);
  });

  it('offers the chip dimensions not set yet', () => {
    expect(addableDimensions(set, { script: 's1', server: 'jira' }).map((d) => d.key)).toEqual(['ref']);
    expect(addableDimensions(set, { ref: 'r', script: 's' })).toEqual([]);
  });

  it('cuts a long value and keeps it whole on hover', () => {
    const route = `GET /api/v1/admin/service-accounts/${'x'.repeat(40)}`;
    const chip = chipFor(set.dimension('ref'), { ref: route })!;
    expect(chip.text).toBe(`${route.slice(0, CHIP_VALUE_CHARS)}…`);
    expect(chip.title).toBe(`Ref: ${route}`);
    expect(chipFor(set.dimension('ref'), {})).toBeNull();
  });

  it('names a value by its source and shows the raw value on hover', () => {
    const chip = chipFor(set.dimension('script'), { script: 's1' }, { describe: () => 'Nightly export' })!;
    expect(chip.text).toBe('Nightly export');
    expect(chip.title).toBe('Script: Nightly export (s1)');
  });
});

describe('valueLabel', () => {
  it('prefers the description, then the option, then the value', () => {
    const tool = set.dimension('tool');
    const options = [{ value: 'search', label: 'Search issues' }];
    expect(valueLabel(tool, 'search', { options })).toBe('Search issues');
    expect(valueLabel(tool, 'other', { options })).toBe('other');
    expect(valueLabel(tool, 'search', { options, describe: () => 'Described' })).toBe('Described');
  });

  it('names a user and a time', () => {
    const user: FilterDimension<string> = { key: 'u', label: 'User', kind: 'user', placement: 'bar' };
    expect(valueLabel(user, 'sub-1', { user: { selectedLabel: 'Ada' } })).toBe('Ada');
    expect(valueLabel(user, 'sub-1', undefined)).toBe('sub-1');
    const since = set.dimension('since');
    expect(valueLabel(since, '2026-12-07T09:30:00.000Z', undefined)).toBe(
      new Date('2026-12-07T09:30:00.000Z').toLocaleString(),
    );
    expect(valueLabel(since, 'garbage', undefined)).toBe('garbage');
  });
});

describe('barGroups', () => {
  it('lays out bar dimensions, a time range as one group', () => {
    expect(barGroups(set).map((g) => g.map((d) => d.key))).toEqual([['q'], ['server'], ['tool'], ['since', 'until'], ['kind']]);
  });
});

describe('page declarations', () => {
  it('audit log: the entity id is a chip edited with its type, which a new type clears', () => {
    const entity = AUDIT_FILTERS.dimension('entity_id');
    expect(entity.placement).toBe('chip');
    expect(entity.editWith).toBe('entity_type');
    expect(addableDimensions(AUDIT_FILTERS, {}).map((d) => d.key)).toEqual(['entity_id']);
    expect(
      AUDIT_FILTERS.withEdits(params('entity_type=user&entity_id=u1'), { entity_type: 'group' }).toString(),
    ).toBe('entity_type=group');
    expect(
      AUDIT_FILTERS.withEdits(params('entity_type=user&entity_id=u1'), {
        entity_type: 'api_request',
        entity_id: 'GET /api/v1/admin/users',
      }).toString(),
    ).toBe('entity_type=api_request&entity_id=GET+%2Fapi%2Fv1%2Fadmin%2Fusers');
  });

  it('audit log: the entity chip is named by its type', () => {
    const filters = { entity_type: 'api_request', entity_id: 'GET /api/v1/admin/service-accounts' } as const;
    expect(activeChips(AUDIT_FILTERS, filters).map((c) => `${c.name}: ${c.text}`)).toEqual([
      'API Request: GET /api/v1/admin/service-accounts',
    ]);
    expect(activeChips(AUDIT_FILTERS, { entity_id: 'abc' }).map((c) => c.name)).toEqual(['Entity']);
  });

  it('tool activity: the correlation ids are chips, everything else is in the bar', () => {
    expect(addableDimensions(TOOL_CALL_FILTERS, {}).map((d) => d.key)).toEqual([
      'conversation',
      'client_request',
      'script_id',
    ]);
    expect(barGroups(TOOL_CALL_FILTERS).flat()).toHaveLength(TOOL_CALL_FILTERS.keys.length - 3);
    expect(TOOL_CALL_FILTERS.withEdits(params('server=jira&tool=search'), { server: 'gmail' }).toString()).toBe(
      'server=gmail',
    );
  });
});
