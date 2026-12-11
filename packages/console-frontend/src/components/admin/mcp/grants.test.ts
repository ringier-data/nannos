import { beforeEach, describe, expect, it, vi } from 'vitest';

const put = vi.fn();
const del = vi.fn();
vi.mock('@/api/generated', () => ({
  putToolGrantApiV1AdminGroupsGroupIdToolGrantsServerPut: (opts: unknown) => put(opts),
  deleteToolGrantApiV1AdminGroupsGroupIdToolGrantsServerDelete: (opts: unknown) => del(opts),
}));
vi.mock('@/api/scheduler', () => ({ formatApiError: (e: unknown) => String((e as Error).message ?? e) }));

const { applyGrantChanges, draftsOf, draftsProblem } = await import('./grants');
const { accessSummary, groupsAndPeople, hasNoAccess, serverLabelWithSlug } = await import('./access');

beforeEach(() => {
  put.mockReset().mockResolvedValue({});
  del.mockReset().mockResolvedValue({});
});

describe('access changes', () => {
  it('writes only what changed, one grant at a time', async () => {
    const before = { 1: { name: 'eng', tools: null }, 2: { name: 'sales', tools: ['a', 'b'] }, 3: { name: 'ops', tools: null } };
    const after = { 1: { name: 'eng', tools: null }, 2: { name: 'sales', tools: ['b', 'c'] }, 4: { name: 'support', tools: null } };
    const results = await applyGrantChanges('github', before, after);
    expect(put.mock.calls.map(([o]) => o.path.group_id).sort()).toEqual([2, 4]);
    expect(del.mock.calls.map(([o]) => o.path.group_id)).toEqual([3]);
    expect(results.map((r) => `${r.group}:${r.action}`).sort()).toEqual(['ops:removed', 'sales:changed', 'support:granted']);
  });

  it('tries every change and reports each failure', async () => {
    put.mockRejectedValueOnce(new Error('group 4: not found'));
    const results = await applyGrantChanges('github', { 3: { name: 'ops', tools: null } }, { 4: { name: 'support', tools: null } });
    expect(results).toEqual([
      { group: 'support', action: 'granted', error: 'group 4: not found' },
      { group: 'ops', action: 'removed' },
    ]);
  });

  it('keeps every grant of a server, however many groups exist', () => {
    const grants = Array.from({ length: 150 }, (_, i) => ({ group_id: i + 1, group_name: `g${i + 1}`, tools: null }));
    expect(Object.keys(draftsOf({ grants })).length).toBe(150);
  });

  it('refuses chosen tools with none chosen', () => {
    expect(draftsProblem({ 1: { name: 'eng', tools: [] } })).toMatch(/^eng: /);
    expect(draftsProblem({ 1: { name: 'eng', tools: null } })).toBeNull();
  });
});

describe('access summary', () => {
  const server = (grants: Array<{ group_id: number; tools?: string[] | null }>) =>
    ({ name: 's', grants }) as unknown as Parameters<typeof accessSummary>[0];

  it('says when nobody can use a server', () => {
    expect(hasNoAccess(server([]))).toBe(true);
    expect(accessSummary(server([]))).toBe('No access');
  });

  it('summarises the grants', () => {
    expect(accessSummary(server([{ group_id: 1 }, { group_id: 2 }]))).toBe('2 groups · All tools');
    expect(accessSummary(server([{ group_id: 1, tools: ['a', 'b'] }]))).toBe('1 group · 2 tools');
    expect(accessSummary(server([{ group_id: 1 }, { group_id: 2, tools: ['a'] }]))).toBe('2 groups · mixed');
  });
});

describe('names and counts in titles and copy', () => {
  it('pluralises groups and people', () => {
    expect(groupsAndPeople(1, 1)).toBe('1 group (1 person)');
    expect(groupsAndPeople(2, 5)).toBe('2 groups (5 people)');
    expect(groupsAndPeople(1, 0)).toBe('1 group (0 people)');
  });

  it('adds the slug when the display name differs', () => {
    expect(serverLabelWithSlug({ name: 'hello-qa', display_name: 'hello' })).toBe('hello (hello-qa)');
    expect(serverLabelWithSlug({ name: 'hello', display_name: 'hello' })).toBe('hello');
    expect(serverLabelWithSlug({ name: 'hello', display_name: null })).toBe('hello');
  });
});
