import { describe, expect, it } from 'vitest';
import type { McpTool } from '@/api/generated/types.gen';
import { groupEntriesByServer, isWholeServer, wholeServerEntry } from '@/lib/mcpTools';
import {
  coverage,
  describeToolChanges,
  draftOf,
  isWhole,
  pickedOf,
  removeEntries,
  sameEntries,
  setPicked,
  staleReferences,
  switchToChosen,
  switchToWhole,
  type Catalogue,
} from './toolSetDraft';

const gateway = (server: string, tool: string): McpTool => ({ name: `${server}/${tool}`, server, tool });
const consoleTool = (name: string): McpTool => ({ name, server: 'console', tool: name });

const CATALOGUE: Catalogue = {
  tools: [
    gateway('github', 'search_code'),
    gateway('github', 'delete_file'),
    gateway('github', 'get_issue'),
    gateway('crm', 'find_accounts'),
    consoleTool('console_catalog_search'),
    consoleTool('console_list_catalogs'),
  ],
  needsConnection: ['jira'],
};
const LABELS: Record<string, string> = { github: 'GitHub', crm: 'CRM', console: 'Console' };
const label = (server: string) => LABELS[server] ?? server;

describe('whole-server entries', () => {
  it('recognises <server>/* and nothing else', () => {
    expect(isWholeServer('github/*')).toBe(true);
    expect(wholeServerEntry('github')).toBe('github/*');
    for (const entry of ['github/search_code', 'console_catalog_search', '*', '/*', 'github/', 'github/*x']) {
      expect(isWholeServer(entry), entry).toBe(false);
    }
  });

  it('groups entries by server, console tools under console, a whole server apart from picks', () => {
    expect(
      groupEntriesByServer(['crm/find_accounts', 'console_catalog_search', 'github/*', 'crm/find_accounts', 'crm/x']),
    ).toEqual([
      { server: 'crm', whole: false, tools: ['crm/find_accounts', 'crm/x'] },
      { server: 'console', whole: false, tools: ['console_catalog_search'] },
      { server: 'github', whole: true, tools: [] },
    ]);
  });
});

describe('coverage', () => {
  it('counts a whole server as one entry and lists it first', () => {
    const covered = coverage(['crm/find_accounts', 'github/*', 'console_catalog_search', 'console_list_catalogs'], CATALOGUE, label);
    expect(covered.servers.map((s) => [s.label, s.whole, s.count])).toEqual([
      ['GitHub', true, 0],
      ['Console', false, 2],
      ['CRM', false, 1],
    ]);
    expect([covered.toolCount, covered.wholeServers, covered.entryCount]).toEqual([3, 1, 4]);
    expect(covered.summary).toBe('3 tools + 1 whole server');
    expect(covered.staleCount).toBe(0);
  });

  it('says nothing about stale references until the tool list is known', () => {
    const covered = coverage(['github/renamed_tool'], null);
    expect(covered.staleCount).toBeNull();
    expect(covered.servers).toEqual([{ server: 'github', label: 'github', whole: false, count: 1, stale: 0 }]);
    expect(coverage([], null).summary).toBe('No tools yet');
    expect(coverage(['github/*', 'crm/*'], null).summary).toBe('2 whole servers');
    expect(coverage(['a/b'], null).summary).toBe('1 tool');
  });

  it('counts stale references per server', () => {
    const covered = coverage(['github/search_code', 'github/gone', 'legacy/find', 'legacy/*'], CATALOGUE, label);
    expect(covered.staleCount).toBe(3);
    expect(Object.fromEntries(covered.servers.map((s) => [s.server, s.stale]))).toEqual({ github: 1, legacy: 2 });
  });
});

describe('stale references', () => {
  it('tells a tool the server no longer lists from a server the administrator lacks', () => {
    expect(
      staleReferences(
        ['github/search_code', 'github/gone', 'legacy/find', 'legacy/*', 'console_removed', 'github/*'],
        CATALOGUE,
      ),
    ).toEqual([
      { entry: 'github/gone', server: 'github', kind: 'not_listed' },
      { entry: 'legacy/find', server: 'legacy', kind: 'no_server' },
      { entry: 'legacy/*', server: 'legacy', kind: 'no_server' },
      { entry: 'console_removed', server: 'console', kind: 'not_listed' },
    ]);
  });

  it('flags nothing for a server to connect first, nor without a tool list', () => {
    expect(staleReferences(['jira/create_issue', 'jira/*'], CATALOGUE)).toEqual([]);
    expect(staleReferences(['github/gone'], null)).toEqual([]);
  });

  it('does not flag an entry stored under its legacy gateway name', () => {
    expect(staleReferences(['github_search_code'], CATALOGUE)).toEqual([]);
  });
});

describe('the tool draft', () => {
  const start = draftOf(['github/search_code', 'github/get_issue', 'crm/find_accounts', 'console_catalog_search']);
  const listed = CATALOGUE.tools.filter((t) => t.server === 'github').map((t) => t.name);

  it('switching a server to all tools replaces its picks with one entry', () => {
    const whole = switchToWhole(start, 'github');
    expect(whole.entries).toEqual(['crm/find_accounts', 'console_catalog_search', 'github/*']);
    expect(isWhole(whole, 'github')).toBe(true);
    expect(pickedOf(whole, 'github')).toEqual([]);
    expect(switchToWhole(whole, 'github')).toBe(whole);
  });

  it('switching back in the same session restores the earlier picks exactly, including none', () => {
    const back = switchToChosen(switchToWhole(start, 'github'), 'github', listed);
    expect(back.startedFromAll).toBe(false);
    expect(sameEntries(back.draft.entries, start.entries)).toBe(true);

    const none = switchToChosen(switchToWhole(draftOf(['crm/find_accounts']), 'github'), 'github', listed);
    expect(none.startedFromAll).toBe(false);
    expect(none.draft.entries).toEqual(['crm/find_accounts']);
  });

  it('a set loaded with the whole server starts from every tool listed now', () => {
    const loaded = draftOf(['github/*', 'crm/find_accounts']);
    const back = switchToChosen(loaded, 'github', listed);
    expect(back.startedFromAll).toBe(true);
    expect(back.draft.entries).toEqual(['crm/find_accounts', ...listed]);
    expect(isWhole(back.draft, 'github')).toBe(false);
    // Nothing to switch: unchanged.
    expect(switchToChosen(start, 'github', listed)).toEqual({ draft: start, startedFromAll: false });
  });

  it('console tools have no whole-server form', () => {
    expect(switchToWhole(start, 'console')).toBe(start);
  });

  it('picks change one server only, and not a whole server', () => {
    const picked = setPicked(start, 'github', ['github/delete_file', 'github/delete_file']);
    expect(picked.entries).toEqual(['crm/find_accounts', 'console_catalog_search', 'github/delete_file']);
    const whole = switchToWhole(start, 'github');
    expect(setPicked(whole, 'github', ['github/delete_file'])).toBe(whole);
    expect(setPicked(start, 'console', []).entries).toEqual(['github/search_code', 'github/get_issue', 'crm/find_accounts']);
  });

  it('removes entries from the draft only', () => {
    expect(removeEntries(start, ['crm/find_accounts', 'not/there']).entries).toEqual([
      'github/search_code',
      'github/get_issue',
      'console_catalog_search',
    ]);
    expect(start.entries).toHaveLength(4);
  });

  it('compares tool lists as sets', () => {
    expect(sameEntries(['a/b', 'c'], ['c', 'a/b'])).toBe(true);
    expect(sameEntries(['a/b'], ['a/b', 'c'])).toBe(false);
    expect(sameEntries(['a/b', 'c'], ['a/b', 'd'])).toBe(false);
  });
});

describe('the save bar summary', () => {
  it('names a server that changes mode once and counts the other changes', () => {
    const saved = ['github/search_code', 'crm/find_accounts', 'console_catalog_search', 'slack/*'];
    const next = ['github/*', 'crm/find_accounts', 'crm/a', 'crm/b', 'slack/post'];
    expect(describeToolChanges(saved, next, label)).toEqual([
      '2 tools added',
      '1 tool removed',
      'GitHub set to all tools',
      'slack set to chosen tools',
    ]);
  });

  it('says a whole server was removed, and nothing when nothing changed', () => {
    expect(describeToolChanges(['github/*'], [], label)).toEqual(['GitHub removed']);
    expect(describeToolChanges(['a/b', 'c'], ['c', 'a/b'], label)).toEqual([]);
  });
});
