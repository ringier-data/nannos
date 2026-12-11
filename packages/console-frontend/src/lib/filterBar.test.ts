import { describe, expect, it } from 'vitest';
import { AUDIT_FILTERS } from './auditLog';
import { TOOL_CALL_FILTERS } from './toolCalls';
import {
  CHIP_VALUE_CHARS,
  TIME_PRESETS,
  addFilterLabel,
  chipFor,
  defineFilters,
  filterLayout,
  matchPreset,
  pickerOptions,
  presetRange,
  timeLabel,
  valueLabel,
  type FilterDimension,
} from './filterBar';

const set = defineFilters([
  { key: 'q', label: 'Search', kind: 'text' },
  { key: 'since', label: 'From', kind: 'datetime' },
  { key: 'until', label: 'To', kind: 'datetime' },
  { key: 'server', label: 'Server', kind: 'enum', clears: ['tool'] },
  { key: 'tool', label: 'Tool', kind: 'enum' },
  { key: 'kind', label: 'Kind', kind: 'enum' },
  { key: 'ref', label: 'Ref', kind: 'id' },
  { key: 'owner', label: 'Owner', kind: 'user', priority: 'more' },
  { key: 'script', label: 'Script', kind: 'id', priority: 'more' },
]);

const params = (query: string) => new URLSearchParams(query);

describe('defineFilters', () => {
  it('derives the URL keys from the declarations', () => {
    expect(set.keys).toEqual(['q', 'since', 'until', 'server', 'tool', 'kind', 'ref', 'owner', 'script']);
    expect(set.filtersFromParams(params('q=a&script=s&page=2'))).toEqual({ q: 'a', script: 's' });
    expect(set.withoutFilters(params('q=a&script=s&page=2')).toString()).toBe('page=2');
    expect(set.dimension('tool').label).toBe('Tool');
  });

  it('refuses a key declared twice, a link to an undeclared one, or more than a time range', () => {
    const dim = (key: string, extra: Partial<FilterDimension<string>> = {}): FilterDimension<string> => ({
      key,
      label: key,
      kind: 'id',
      ...extra,
    });
    expect(() => defineFilters([dim('a'), dim('a')])).toThrow(/declared twice/);
    expect(() => defineFilters([dim('a', { clears: ['b'] })])).toThrow(/undeclared filter "b"/);
    const time = { kind: 'datetime' } as const;
    expect(() => defineFilters([dim('a', time), dim('b', time), dim('c', time)])).toThrow(/time filters/);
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
    expect(set.withEdits(params('server=jira&tool=a'), { server: 'gmail', tool: 'b' }).toString()).toBe(
      'server=gmail&tool=b',
    );
  });

  it('sets several fields in one step', () => {
    expect(set.withEdits(params('kind=user&ref=u1'), { kind: 'group', ref: 'g1' }).toString()).toBe('kind=group&ref=g1');
  });

  it('removes a filter edited to empty, and leaves the input alone', () => {
    const before = params('script=s1&q=a');
    expect(set.withEdits(before, { script: '' }).toString()).toBe('q=a');
    expect(set.withEdits(before, { script: '   ' }).toString()).toBe('q=a');
    expect(before.toString()).toBe('script=s1&q=a');
  });

  it('sets a time range in one step, an open end removed', () => {
    expect(set.withEdits(params('since=a&until=b'), { since: 'c', until: null }).toString()).toBe('since=c');
  });
});

describe('filterLayout', () => {
  const keys = (dims: FilterDimension<string>[]) => dims.map((d) => d.key);

  it('splits search, time, fields in the row and fields behind "More filters"', () => {
    const layout = filterLayout(set, {});
    expect(keys(layout.search)).toEqual(['q']);
    expect(keys(layout.time)).toEqual(['since', 'until']);
    expect(keys(layout.fields)).toEqual(['server', 'tool', 'kind', 'ref']);
    expect(keys(layout.more)).toEqual(['owner', 'script']);
  });

  it('brings a set field from "More filters" into the row, in declaration order', () => {
    const layout = filterLayout(set, { script: 's1' });
    expect(keys(layout.fields)).toEqual(['server', 'tool', 'kind', 'ref', 'script']);
    expect(keys(layout.more)).toEqual(['owner']);
  });

  it('keeps an inline field in its place whether set or not', () => {
    expect(keys(filterLayout(set, { tool: 't' }).fields)).toEqual(keys(filterLayout(set, {}).fields));
  });
});

describe('chips', () => {
  it('reads Field is value, with accessible names for its two buttons', () => {
    const chip = chipFor(set.dimension('kind'), { kind: 'user' }, { options: [{ value: 'user', label: 'User' }] })!;
    expect(chip.operator).toBe('is');
    expect(chip.values).toEqual(['user']);
    expect(chip.text).toBe('User');
    expect(chip.title).toBe('Kind is User (user)');
    expect(chip.editLabel).toBe('Edit filter: Kind is User');
    expect(chip.removeLabel).toBe('Remove kind filter');
    expect(addFilterLabel(set.dimension('kind'))).toBe('Add kind filter');
  });

  it('is absent while the field is unset', () => {
    expect(chipFor(set.dimension('ref'), {})).toBeNull();
  });

  it('cuts a long value and keeps it whole on hover', () => {
    const route = `GET /api/v1/admin/service-accounts/${'x'.repeat(40)}`;
    const chip = chipFor(set.dimension('ref'), { ref: route })!;
    expect(chip.text).toBe(`${route.slice(0, CHIP_VALUE_CHARS)}…`);
    expect(chip.title).toBe(`Ref is ${route}`);
  });

  it('names a value by its source, or by a label the caller knows better', () => {
    const chip = chipFor(set.dimension('script'), { script: 's1' }, { describe: () => 'Nightly export' })!;
    expect(chip.text).toBe('Nightly export');
    expect(chip.title).toBe('Script is Nightly export (s1)');
    expect(chipFor(set.dimension('owner'), { owner: 'u-1' }, undefined, 'Ada')!.editLabel).toBe('Edit filter: Owner is Ada');
  });
});

describe('pickerOptions', () => {
  const options = [
    { value: 'a', label: 'A', count: 3 },
    { value: 'b', label: 'B', count: 0 },
  ];

  it('lists the selected value first and the rest in order', () => {
    expect(pickerOptions(set.dimension('kind'), 'b', { options })).toEqual({
      selected: options[1],
      rest: [options[0]],
    });
    expect(pickerOptions(set.dimension('kind'), undefined, { options })).toEqual({ selected: null, rest: options });
  });

  it('keeps a selected value the options lack', () => {
    expect(pickerOptions(set.dimension('kind'), 'zzz', { options }).selected).toEqual({ value: 'zzz', label: 'zzz' });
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
    const user = set.dimension('owner');
    expect(valueLabel(user, 'sub-1', { user: { selectedLabel: 'Ada' } })).toBe('Ada');
    expect(valueLabel(user, 'sub-1', undefined)).toBe('sub-1');
    const since = set.dimension('since');
    expect(valueLabel(since, '2026-12-07T09:30:00.000Z', undefined)).toBe(
      new Date('2026-12-07T09:30:00.000Z').toLocaleString(),
    );
    expect(valueLabel(since, 'garbage', undefined)).toBe('garbage');
  });
});

describe('time range', () => {
  const now = Date.parse('2026-12-11T12:00:00.000Z');
  const day = TIME_PRESETS.find((p) => p.id === '24h')!;

  it('stores a preset as an absolute, open-ended start', () => {
    expect(presetRange(day, now)).toEqual({ from: '2026-12-10T12:00:00.000Z', to: null });
  });

  it('reads as its preset while it has not drifted', () => {
    const { from } = presetRange(day, now);
    expect(matchPreset(from, undefined, now)).toBe(day);
    expect(timeLabel(from, undefined, now)).toBe('Last 24 h');
    // An hour later it is still "Last 24 h" (within 5%); two hours later it reads as its start.
    expect(timeLabel(from, undefined, now + 3_600_000)).toBe('Last 24 h');
    expect(matchPreset(from, undefined, now + 2 * 3_600_000)).toBeNull();
    expect(timeLabel(from, undefined, now + 2 * 3_600_000)).toMatch(/^Since /);
  });

  it('reads a closed range as its bounds, and nothing as any time', () => {
    const { from } = presetRange(day, now);
    expect(matchPreset(from, '2026-12-11T11:00:00.000Z', now)).toBeNull();
    expect(timeLabel(from, '2026-12-11T11:00:00.000Z', now)).toContain('→');
    expect(timeLabel(undefined, '2026-12-11T11:00:00.000Z', now)).toMatch(/^Until /);
    expect(timeLabel(undefined, undefined, now)).toBe('Any time');
    expect(matchPreset('garbage', undefined, now)).toBeNull();
  });
});

describe('page declarations', () => {
  it('audit log: entity type and entity id are independent fields, set together from a row', () => {
    const layout = filterLayout(AUDIT_FILTERS, {});
    expect(layout.fields.map((d) => d.key)).toEqual(['entity_type', 'action', 'actor', 'entity_id']);
    expect(layout.more).toEqual([]);
    expect(layout.time.map((d) => d.key)).toEqual(['from_date', 'to_date']);
    // Another type keeps the id.
    expect(
      AUDIT_FILTERS.withEdits(params('entity_type=user&entity_id=u1'), { entity_type: 'group' }).toString(),
    ).toBe('entity_type=group&entity_id=u1');
    expect(
      AUDIT_FILTERS.withEdits(params('entity_type=user&entity_id=u1'), {
        entity_type: 'api_request',
        entity_id: 'GET /api/v1/admin/users',
      }).toString(),
    ).toBe('entity_type=api_request&entity_id=GET+%2Fapi%2Fv1%2Fadmin%2Fusers');
  });

  it('audit log: the entity id chip says which field it filters', () => {
    const chip = chipFor(AUDIT_FILTERS.dimension('entity_id'), { entity_type: 'api_request', entity_id: 'GET /x' })!;
    expect(chip.editLabel).toBe('Edit filter: Entity ID is GET /x');
  });

  it('tool activity: four fields in the row, the rest behind "More filters"', () => {
    const layout = filterLayout(TOOL_CALL_FILTERS, {});
    expect(layout.fields.map((d) => d.key)).toEqual(['server', 'tool', 'outcome', 'user_id']);
    expect(layout.more.map((d) => d.key)).toEqual(['channel', 'client', 'conversation', 'client_request', 'script_id']);
    expect(TOOL_CALL_FILTERS.withEdits(params('server=jira&tool=search'), { server: 'gmail' }).toString()).toBe(
      'server=gmail',
    );
  });
});
