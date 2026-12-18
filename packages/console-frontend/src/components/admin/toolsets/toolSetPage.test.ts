import { describe, expect, it } from 'vitest';
import type { GroupAccess } from './groupAccess';
import {
  accessSummary,
  groupsTabLabel,
  pinnedServers,
  railGroup,
  serversOf,
  toolsTabLabel,
  unsavedGroupIds,
  withTouched,
} from './toolSetPage';

describe('tab labels', () => {
  it('counts tools and whole servers apart', () => {
    expect(toolsTabLabel(9, 1)).toBe('Tools · 9 + 1 server');
    expect(toolsTabLabel(9, 0)).toBe('Tools · 9');
    expect(toolsTabLabel(0, 2)).toBe('Tools · 2 servers');
    expect(toolsTabLabel(0, 0)).toBe('Tools · 0');
    expect(groupsTabLabel(2)).toBe('Groups · 2');
  });
});

describe('accessSummary', () => {
  const group = (id: number, kinds: Array<'no_grant' | 'partial_grant' | 'not_granted_at_gateway'>): GroupAccess => ({
    id,
    name: `g${id}`,
    gaps: kinds.map((kind, i) => ({ server: `s${i}`, kind, missing: 0 })),
    unchecked: false,
  });

  it('says nothing without a gap', () => {
    expect(accessSummary([])).toBeNull();
    expect(accessSummary([group(1, [])])).toBeNull();
  });

  it('counts the groups with a certain gap', () => {
    expect(accessSummary([group(1, ['no_grant']), group(2, ['not_granted_at_gateway']), group(3, [])])).toEqual({
      text: '1 group lacks some of these tools',
      certain: true,
    });
    expect(accessSummary([group(1, ['no_grant']), group(2, ['partial_grant'])])?.text).toBe(
      '2 groups lack some of these tools',
    );
  });

  it('is a hint when every gap is at an outside gateway', () => {
    expect(accessSummary([group(1, ['not_granted_at_gateway']), group(2, ['not_granted_at_gateway'])])).toEqual({
      text: '2 groups may lack some of these tools',
      certain: false,
    });
  });
});

describe('unsavedGroupIds', () => {
  it('names the groups picked but not saved', () => {
    expect([...unsavedGroupIds([{ id: 1 }], [{ id: 1 }, { id: 2 }])]).toEqual([2]);
    expect(unsavedGroupIds([{ id: 1 }], [{ id: 1 }]).size).toBe(0);
  });
});

describe('rail stability', () => {
  const saved = ['github/*', 'crm/find', 'console_list_models'];

  it('keeps the saved set servers under "In this set" whatever the draft holds', () => {
    const pinned = pinnedServers(saved, new Set());
    expect([...pinned].sort()).toEqual(['console', 'crm', 'github']);
    // crm's last tool is unticked: the draft no longer names it, the row stays.
    expect(railGroup('crm', false, pinned)).toBe('in_set');
    expect(railGroup('slack', false, pinned)).toBe('other');
    expect(railGroup('slack', true, pinned)).toBe('in_set');
  });

  it('pins a server once it was touched, also after its tools are unticked again', () => {
    let touched: ReadonlySet<string> = new Set();
    touched = withTouched(touched, saved, [...saved, 'slack/post']);
    expect([...touched]).toEqual(['slack']);
    touched = withTouched(touched, [...saved, 'slack/post'], saved);
    expect(railGroup('slack', false, pinnedServers(saved, touched))).toBe('in_set');
  });

  it('returns the same set when nothing new was touched', () => {
    const touched: ReadonlySet<string> = new Set(['slack']);
    expect(withTouched(touched, saved, saved)).toBe(touched);
    expect(withTouched(touched, saved, [...saved, 'slack/post'])).toBe(touched);
  });

  it('counts a mode switch as a touch', () => {
    expect([...withTouched(new Set(), ['crm/find'], ['crm/*'])]).toEqual(['crm']);
  });

  it('lists the servers of entries, the console included', () => {
    expect(serversOf(saved)).toEqual(['github', 'crm', 'console']);
  });
});
