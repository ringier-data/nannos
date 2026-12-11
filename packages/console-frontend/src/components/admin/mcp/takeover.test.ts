import { describe, expect, it } from 'vitest';
import type { GatewayMcpServer } from '@/api/generated';
import { accessDetail, accessSummary, hasNoAccess } from './access';
import {
  GATANA_COPY_STAYS,
  removeServerDescription,
  grantMovingNotice,
  isMoving,
  movingConfirmation,
  movingState,
  removeItemLabel,
  revokeMovingNotice,
  takeoverNotice,
} from './takeover';
import type { GrantDrafts } from './grants';

function server(grants: Array<{ group_id: number; group_name: string; tools?: string[] | null }>, auth = 'none') {
  return {
    name: 'github',
    display_name: 'GitHub',
    gateway: 'litellm',
    source: 'console',
    editable: true,
    auth,
    grants: grants.map((g) => ({ member_count: 0, ...g })),
  } as unknown as GatewayMcpServer;
}

describe('the takeover by name (Gatana serves the name too)', () => {
  it('warns in the wizard only for a name Gatana serves, and says it is local and never touches Gatana', () => {
    expect(takeoverNotice('github', ['jira'])).toBeNull();
    expect(takeoverNotice('', ['github'])).toBeNull();
    const notice = takeoverNotice('github', ['github', 'jira']) ?? '';
    expect(notice).toContain('this environment only');
    expect(notice).toContain('never changes Gatana');
    expect(notice).toContain('github/…');
    expect(notice).toContain(GATANA_COPY_STAYS);
  });

  it('marks a server as moving when Gatana serves its name', () => {
    expect(isMoving({ name: 'github' }, ['github'])).toBe(true);
    expect(isMoving({ name: 'github' }, [])).toBe(false);
  });

  it('describes progress in this environment only, never a removal step', () => {
    expect(movingState(server([]))).toBe("Granted to no group here yet: everyone here still uses Gatana's copy.");
    expect(
      movingState(
        server([
          { group_id: 1, group_name: 'a' },
          { group_id: 2, group_name: 'b' },
        ])
      )
    ).toBe("Serves 2 groups here; the others here still use Gatana's copy.");
    for (const text of [movingState(server([])), GATANA_COPY_STAYS, takeoverNotice('github', ['github']) ?? '']) {
      expect(text).not.toMatch(/ready to remove|remove it from gatana|remove it there/i);
    }
    // The only removal on a moving row is of THIS copy.
    expect(removeItemLabel(true)).toBe('Remove this copy…');
    expect(removeItemLabel(false)).toBe('Remove…');
  });
});

describe('access of a moving server', () => {
  it('is never "No access": Gatana still serves the name', () => {
    expect(hasNoAccess(server([]))).toBe(true);
    expect(hasNoAccess(server([]), true)).toBe(false);
    expect(accessSummary(server([]), true)).toBe("Gatana's copy (not granted here yet)");
    expect(accessSummary(server([]))).toBe('No access');
    expect(accessSummary(server([{ group_id: 1, group_name: 'a' }]), true)).toBe(
      "1 group · All tools here · others: Gatana's copy"
    );
    expect(accessDetail(server([]), true)).toContain("Gatana's copy");
  });
});

describe('confirmations while a server moves', () => {
  const current: GrantDrafts = { 1: { name: 'sales', tools: null, memberCount: 4 } };

  it('asks before removing a grant: members fall back to Gatana, they do not lose access', () => {
    const ask = movingConfirmation(server([]), true, current, {});
    expect(ask?.confirmLabel).toBe('Remove access');
    // Gatana's copy goes by the shared server name, never this copy's display name ("GitHub").
    expect(ask?.description).toBe(revokeMovingNotice('sales', 'github'));
    expect(ask?.description).toContain("goes back to Gatana's copy of github");
    expect(ask?.description).not.toContain('GitHub');
  });

  it('says that members of a granted per-user-sign-in server sign in again, with their number', () => {
    const next: GrantDrafts = { ...current, 2: { name: 'ops', tools: null, memberCount: 3 } };
    const ask = movingConfirmation(server([], 'user_login'), true, current, next);
    expect(ask?.description).toBe(grantMovingNotice('github', 3));
    expect(ask?.description).toContain("Gatana's copy of github");
    expect(ask?.description).toContain('3 people in these groups');
    expect(ask?.description).toContain('sign in to it again');
    // Unknown counts: no number.
    expect(grantMovingNotice('GitHub', null)).toMatch(/^Members switch/);
  });

  it('asks nothing for a server that is not moving, or a grant without per-user sign-in', () => {
    expect(movingConfirmation(server([]), false, current, {})).toBeNull();
    const next: GrantDrafts = { ...current, 2: { name: 'ops', tools: null, memberCount: 3 } };
    expect(movingConfirmation(server([], 'none'), true, current, next)).toBeNull();
    expect(movingConfirmation(server([], 'user_login'), true, current, current)).toBeNull();
  });
});

describe('removing a server', () => {
  const granted = server([{ group_id: 1, group_name: 'sales' }], 'none');

  it('says a moving copy sends its groups back to Gatana and agents keep working', () => {
    const text = removeServerDescription(granted, true);
    expect(text).toContain("granted here goes back to Gatana's copy of github in this environment");
    expect(text).toContain('keep working through Gatana');
    expect(text).not.toContain('stop working');
    expect(text).not.toContain('No group has access');
    expect(removeServerDescription(server([]), true)).toContain("already uses Gatana's copy of github");
  });

  it('does not claim either outcome when Gatana could not be read', () => {
    const text = removeServerDescription(granted, false, 'unreadable');
    expect(text).toContain("Gatana's servers could not be read");
    expect(text).toContain('not known whether Gatana serves github too');
    expect(removeServerDescription(granted, false, 'loading')).toContain("Gatana's servers are still being read");
    expect(text).not.toContain('loses access at once');
    expect(text).not.toContain("goes back to Gatana's copy of github in this environment");
  });

  it('keeps the generic text for a server that is not moving', () => {
    expect(removeServerDescription(server([]), false)).toBe(
      'No group has access. Agents and scheduled jobs that use its tools stop working.'
    );
    expect(removeServerDescription(granted, false)).toContain('loses access at once');
  });
});


describe('a grant change while Gatana is not read', () => {
  it('asks first instead of writing without a word', () => {
    const srv = server([{ group_id: 1, group_name: 'sales' }], 'user_login');
    const current = { 1: { name: 'sales', tools: null, memberCount: 3 } };
    const removed = movingConfirmation(srv, false, current, {}, 'loading');
    expect(removed?.description).toContain('still being read');
    expect(movingConfirmation(srv, false, current, {}, 'known')).toBeNull();
    const added = movingConfirmation(srv, false, {}, current, 'unreadable');
    expect(added?.description).toContain('sign in again');
  });
});
