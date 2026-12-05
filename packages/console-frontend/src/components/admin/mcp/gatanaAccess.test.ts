import { describe, expect, it } from 'vitest';
import type { GatanaServerList } from '@/api/generated';
import {
  GATANA_ACCESS_ELSEWHERE,
  GATANA_ROLE_TEXT,
  effectiveAccessEmptyText,
  gatanaGrantableServers,
} from './gatanaAccess';

const LIST: GatanaServerList = {
  available: true,
  servers: [
    { name: 'slack-riad', visibility: 'organization' },
    { name: 'jira', visibility: 'private' },
    { name: 'github', visibility: 'private' },
  ],
};

describe('the Gatana grant picker', () => {
  it("offers Gatana's own private servers the group does not have, and lists the organization ones apart", () => {
    const { orgServers, grantable } = gatanaGrantableServers(LIST, ['github']);
    expect(orgServers.map((s) => s.name)).toEqual(['slack-riad']);
    expect(grantable.map((s) => s.name)).toEqual(['jira']);
  });

  it('never offers a server Gatana did not list (a Nannos-only server), nor anything when Gatana failed', () => {
    const { grantable } = gatanaGrantableServers(LIST, []);
    expect(grantable.map((s) => s.name)).not.toContain('deepwiki');
    expect(gatanaGrantableServers({ available: false, servers: [], detail: 'x' }, []).grantable).toEqual([]);
    expect(gatanaGrantableServers(undefined, []).grantable).toEqual([]);
  });

  it('words the default role as using the tools', () => {
    expect(GATANA_ROLE_TEXT.member).toBe('Can use its tools');
  });
});

describe("a user's effective tool access", () => {
  it('never claims no tool server when Gatana is configured', () => {
    expect(effectiveAccessEmptyText(false, true)).toBe("None of this user's groups grants a tool server.");
    expect(effectiveAccessEmptyText(true, false)).toBe(GATANA_ACCESS_ELSEWHERE);
    expect(effectiveAccessEmptyText(true, true)).toContain('managed here');
    expect(effectiveAccessEmptyText(true, true)).not.toContain('grants a tool server.');
  });
});
