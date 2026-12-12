import { describe, expect, it } from 'vitest';
import { AUDIT_FILTERS } from './auditLog';
import { TOOL_CALL_FILTERS } from './toolCalls';
import {
  CHIP_VALUE_CHARS,
  TIME_PRESETS,
  addFilterLabel,
  chipFor,
  defineFilters,
  fieldQuery,
  filterLayout,
  matchPreset,
  operatorPhrase,
  operatorsFor,
  paramName,
  pickerOptions,
  presetRange,
  textOf,
  timeLabel,
  toggled,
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
const decoded = (p: URLSearchParams) => decodeURIComponent(p.toString());

describe('defineFilters', () => {
  it('reads every operator of a field from its URL parameters', () => {
    expect(set.keys).toEqual(['q', 'since', 'until', 'server', 'tool', 'kind', 'ref', 'owner', 'script']);
    expect(set.read(params('q=a&server=x&server=y&tool__not=t&ref__contains=7f&script=s&page=2'))).toEqual({
      q: { operator: 'is', values: ['a'] },
      server: { operator: 'any', values: ['x', 'y'] },
      tool: { operator: 'none', values: ['t'] },
      ref: { operator: 'contains', values: ['7f'] },
      script: { operator: 'is', values: ['s'] },
    });
    expect(set.dimension('tool').label).toBe('Tool');
  });

  it('keeps old single-value links working', () => {
    expect(set.read(params('kind=user&ref=u1'))).toEqual({
      kind: { operator: 'any', values: ['user'] },
      ref: { operator: 'is', values: ['u1'] },
    });
  });

  it('ignores blank and repeated values, and prefers the default operator on a hand-made URL', () => {
    expect(set.read(params('server=&server=x&server=x&tool=+'))).toEqual({
      server: { operator: 'any', values: ['x'] },
    });
    expect(set.read(params('kind=a&kind__not=b')).kind).toEqual({ operator: 'any', values: ['a'] });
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

  it('derives the parameter of each operator', () => {
    expect(operatorsFor('enum')).toEqual(['any', 'none']);
    expect(operatorsFor('user')).toEqual(['any', 'none']);
    expect(operatorsFor('id')).toEqual(['is', 'not', 'contains', 'not_contains']);
    expect(operatorsFor('text')).toEqual(['is']);
    expect(['any', 'none', 'is', 'not', 'contains', 'not_contains'].map((op) => paramName('k', op as never))).toEqual([
      'k',
      'k__not',
      'k',
      'k__not',
      'k__contains',
      'k__not_contains',
    ]);
  });
});

describe('withEdits', () => {
  it('writes several values as a repeated key, other params kept', () => {
    const next = set.withEdits(params('page=2'), { kind: { operator: 'any', values: ['user', 'group'] } });
    expect(decoded(next)).toBe('page=2&kind=user&kind=group');
  });

  it('moves the values to the twin when the operator switches', () => {
    const next = set.withEdits(params('kind=user&kind=group'), {
      kind: { operator: 'none', values: ['user', 'group'] },
    });
    expect(decoded(next)).toBe('kind__not=user&kind__not=group');
    expect(decoded(set.withEdits(params('ref=abc'), { ref: { operator: 'contains', values: ['ab'] } }))).toBe(
      'ref__contains=ab'
    );
    expect(decoded(set.withEdits(params('ref=abc'), { ref: { operator: 'not', values: ['abc'] } }))).toBe(
      'ref__not=abc'
    );
    expect(decoded(set.withEdits(params('ref__not=abc'), { ref: { operator: 'not_contains', values: ['ab'] } }))).toBe(
      'ref__not_contains=ab'
    );
  });

  it('takes a plain value as the default operator, replacing what the field held', () => {
    expect(decoded(set.withEdits(params('kind__not=a&kind__not=b'), { kind: 'c' }))).toBe('kind=c');
  });

  it('clears what a changed dimension owns, keeps it for an unchanged one', () => {
    expect(decoded(set.withEdits(params('server=jira&tool=search&page=2'), { server: 'gmail' }))).toBe(
      'page=2&server=gmail'
    );
    // Adding a server is a change too.
    expect(
      decoded(
        set.withEdits(params('server=jira&tool=search'), { server: { operator: 'any', values: ['jira', 'gmail'] } })
      )
    ).toBe('server=jira&server=gmail');
    expect(decoded(set.withEdits(params('server=jira&tool=search'), { server: 'jira' }))).toBe(
      'server=jira&tool=search'
    );
    expect(set.withEdits(params('server=jira&tool=search'), { server: null }).toString()).toBe('');
  });

  it('keeps a cleared dimension that is edited in the same step', () => {
    expect(decoded(set.withEdits(params('server=jira&tool=a'), { server: 'gmail', tool: 'b' }))).toBe(
      'server=gmail&tool=b'
    );
  });

  it('removes a filter edited to empty, and leaves the input alone', () => {
    const before = params('script=s1&q=a&kind=x');
    expect(set.withEdits(before, { script: '' }).toString()).toBe('q=a&kind=x');
    expect(set.withEdits(before, { script: '   ' }).toString()).toBe('q=a&kind=x');
    expect(set.withEdits(before, { kind: { operator: 'any', values: [] } }).toString()).toBe('script=s1&q=a');
    expect(before.toString()).toBe('script=s1&q=a&kind=x');
  });

  it('keeps text as typed and sets a time range in one step', () => {
    expect(set.withEdits(params(''), { q: 'a ' }).get('q')).toBe('a ');
    expect(set.withEdits(params('since=a&until=b'), { since: 'c', until: null }).toString()).toBe('since=c');
  });

  it('removes every operator of every filter', () => {
    expect(set.withoutFilters(params('q=a&kind__not=b&ref__contains=c&owner=o&page=2')).toString()).toBe('page=2');
  });
});

describe('reading values', () => {
  const filters = set.read(params('q=hi&server__not=a&tool=t&ref__contains=7f'));

  it('gives text and the API query', () => {
    expect(textOf(filters, 'q')).toBe('hi');
    expect(fieldQuery(set, filters)).toEqual({ server__not: ['a'], tool: ['t'], ref__contains: '7f' });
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
    const layout = filterLayout(set, set.read(params('script__contains=s')));
    expect(keys(layout.fields)).toEqual(['server', 'tool', 'kind', 'ref', 'script']);
    expect(keys(layout.more)).toEqual(['owner']);
  });

  it('keeps the field whose editor is open in the row, set or not', () => {
    const layout = filterLayout(set, {}, 'script');
    expect(keys(layout.fields)).toEqual(['server', 'tool', 'kind', 'ref', 'script']);
    expect(keys(layout.more)).toEqual(['owner']);
  });
});

describe('chips', () => {
  const options = [
    { value: 'user', label: 'User' },
    { value: 'group', label: 'Group' },
    { value: 'session', label: 'Session' },
  ];

  it('reads "is" / "is not" for one value and the list form for several', () => {
    expect(operatorPhrase('any', 1)).toBe('is');
    expect(operatorPhrase('none', 1)).toBe('is not');
    expect(operatorPhrase('any', 2)).toBe('is any of');
    expect(operatorPhrase('none', 3)).toBe('is none of');
    expect(operatorPhrase('contains', 1)).toBe('contains');
    expect(operatorPhrase('not', 1)).toBe('is not');
    expect(operatorPhrase('not_contains', 1)).toBe("doesn't contain");
  });

  it('names its values, with accessible names for its two buttons', () => {
    const chip = chipFor(set.dimension('kind'), set.read(params('kind=user&kind=group')), { options })!;
    expect(chip.phrase).toBe('is any of');
    expect(chip.text).toBe('User, Group');
    expect(chip.title).toBe('Kind is any of User, Group (user, group)');
    expect(chip.editLabel).toBe('Edit filter: Kind is any of User, Group');
    expect(chip.removeLabel).toBe('Remove kind filter');
    expect(addFilterLabel(set.dimension('kind'))).toBe('Add kind filter');
  });

  it('says how many more values it holds than it names', () => {
    const chip = chipFor(set.dimension('kind'), set.read(params('kind__not=user&kind__not=group&kind__not=session')), {
      options,
    })!;
    expect(chip.text).toBe('User, Group +1 more');
    expect(chip.editLabel).toBe('Edit filter: Kind is none of User, Group, Session');
  });

  it('is absent while the field is unset', () => {
    expect(chipFor(set.dimension('ref'), {})).toBeNull();
  });

  it('cuts a long value and keeps it whole on hover', () => {
    const route = `GET /api/v1/admin/service-accounts/${'x'.repeat(40)}`;
    const chip = chipFor(set.dimension('ref'), { ref: { operator: 'is', values: [route] } })!;
    expect(chip.text).toBe(`${route.slice(0, CHIP_VALUE_CHARS)}…`);
    expect(chip.title).toBe(`Ref is ${route}`);
    expect(chipFor(set.dimension('ref'), { ref: { operator: 'contains', values: ['7f'] } })!.editLabel).toBe(
      'Edit filter: Ref contains 7f'
    );
  });

  it('names a value by its source, or by labels the caller knows better', () => {
    const chip = chipFor(
      set.dimension('script'),
      { script: { operator: 'is', values: ['s1'] } },
      { describe: () => 'Nightly' }
    )!;
    expect(chip.title).toBe('Script is Nightly (s1)');
    const owner = chipFor(set.dimension('owner'), { owner: { operator: 'any', values: ['u-1'] } }, undefined, {
      'u-1': 'Ada',
    });
    expect(owner!.editLabel).toBe('Edit filter: Owner is Ada');
  });
});

describe('pickerOptions', () => {
  const options = [
    { value: 'a', label: 'A', count: 3 },
    { value: 'b', label: 'B', count: 0 },
    { value: 'c', label: 'C', count: 1 },
  ];

  it('lists the pinned values first and the rest in order', () => {
    expect(pickerOptions(set.dimension('kind'), ['c', 'b'], { options })).toEqual({
      pinned: [options[2], options[1]],
      rest: [options[0]],
    });
    expect(pickerOptions(set.dimension('kind'), [], { options })).toEqual({ pinned: [], rest: options });
  });

  it('keeps a pinned value the options lack', () => {
    expect(pickerOptions(set.dimension('kind'), ['zzz'], { options }).pinned).toEqual([{ value: 'zzz', label: 'zzz' }]);
  });

  it('toggles a value', () => {
    expect(toggled(['a'], 'b')).toEqual(['a', 'b']);
    expect(toggled(['a', 'b'], 'a')).toEqual(['b']);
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
    expect(valueLabel(user, 'sub-1', { user: { labels: { 'sub-1': 'Ada' } } })).toBe('Ada');
    expect(valueLabel(user, 'sub-1', undefined)).toBe('sub-1');
    const since = set.dimension('since');
    expect(valueLabel(since, '2026-12-07T09:30:00.000Z', undefined)).toBe(
      new Date('2026-12-07T09:30:00.000Z').toLocaleString()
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
    expect(decoded(AUDIT_FILTERS.withEdits(params('entity_type=user&entity_id=u1'), { entity_type: 'group' }))).toBe(
      'entity_id=u1&entity_type=group'
    );
    expect(
      AUDIT_FILTERS.withEdits(params('entity_type=user&entity_id=u1'), {
        entity_type: 'api_request',
        entity_id: 'GET /api/v1/admin/users',
      }).toString()
    ).toBe('entity_type=api_request&entity_id=GET+%2Fapi%2Fv1%2Fadmin%2Fusers');
  });

  it('audit log: an entity id exclusion reads back and reaches the API as one string', () => {
    for (const [query, operator, name] of [
      ['entity_id__not=7f', 'not', 'entity_id__not'],
      ['entity_id__not_contains=7f', 'not_contains', 'entity_id__not_contains'],
    ] as const) {
      const filters = AUDIT_FILTERS.read(params(query));
      expect(filters.entity_id).toEqual({ operator, values: ['7f'] });
      expect(fieldQuery(AUDIT_FILTERS, filters)).toEqual({ [name]: '7f' });
    }
  });

  it('audit log: the query matches the list API parameters', () => {
    const filters = AUDIT_FILTERS.read(
      params('entity_type=user&entity_type=group&actor__not=s1&entity_id__contains=7f&search=x')
    );
    expect(fieldQuery(AUDIT_FILTERS, filters)).toEqual({
      entity_type: ['user', 'group'],
      actor__not: ['s1'],
      entity_id__contains: '7f',
    });
  });

  it('tool activity: four fields in the row, the rest behind "More filters"; a server change clears the tool', () => {
    const layout = filterLayout(TOOL_CALL_FILTERS, {});
    expect(layout.fields.map((d) => d.key)).toEqual(['server', 'tool', 'outcome', 'user_id']);
    expect(layout.more.map((d) => d.key)).toEqual(['channel', 'client', 'conversation', 'client_request', 'script_id']);
    expect(TOOL_CALL_FILTERS.withEdits(params('server=jira&tool=search'), { server: 'gmail' }).toString()).toBe(
      'server=gmail'
    );
  });
});
