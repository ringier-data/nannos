import { describe, expect, it } from 'vitest';
import type { GatanaServerList, GatewayMcpServer } from '@/api/generated';
import { hasNoAccess } from './access';
import {
  buildServerRows,
  filterRows,
  gatanaAccessCell,
  gatanaAccessProblem,
  gatanaListProblem,
  managedOf,
  type RowFilters,
} from './serverRows';

function nannos(name: string, grants = 0, extra: Partial<GatewayMcpServer> = {}): GatewayMcpServer {
  return {
    name,
    gateway: 'litellm',
    source: 'console',
    editable: true,
    auth: 'none',
    grants: Array.from({ length: grants }, (_, i) => ({ group_id: i + 1, group_name: `g${i + 1}`, member_count: 1 })),
    ...extra,
  } as GatewayMcpServer;
}

const GATANA: GatanaServerList = {
  available: true,
  status: 'ok',
  access_status: 'ok',
  servers: [
    { name: 'compression', visibility: 'private', groups: [{ group_id: 1, name: 'sales' }] },
    {
      name: 'jira',
      visibility: 'private',
      auth: 'user_login',
      groups: [
        { group_id: 1, name: 'sales' },
        { group_id: 2, name: 'eng' },
      ],
    },
    { name: 'slack-riad', visibility: 'organization', groups: [] },
    { name: 'fetch', visibility: 'private', groups: [] },
  ],
};

const NONE: RowFilters = {
  query: '',
  managed: new Set(),
  noAccess: false,
  logging: false,
  config: false,
  isNoAccess: (row) => hasNoAccess(row.server, row.moving),
  isLogging: () => false,
};

describe('the MCP Servers rows', () => {
  it('lists Gatana servers after the ones managed here, and a name both serve as ONE moving row', () => {
    const rows = buildServerRows([nannos('compression', 1), nannos('deepwiki', 1)], GATANA);
    expect(rows.map((r) => `${r.kind}:${r.name}`)).toEqual([
      'nannos:compression',
      'nannos:deepwiki',
      'gatana:jira',
      'gatana:slack-riad',
      'gatana:fetch',
    ]);
    expect(rows.map(managedOf)).toEqual(['moving', 'here', 'gatana', 'gatana', 'gatana']);
  });

  it('adds no Gatana rows (and marks nothing moving) when Gatana could not be listed', () => {
    const rows = buildServerRows([nannos('compression')], { available: false, status: 'unreachable', servers: [] });
    expect(rows.map((r) => r.kind)).toEqual(['nannos']);
    expect(managedOf(rows[0])).toBe('here');
    expect(buildServerRows([nannos('a')], undefined)).toHaveLength(1);
  });
});

describe("a Gatana row's access", () => {
  const server = (name: string) => GATANA.servers!.find((s) => s.name === name)!;

  it('says who has it, as Gatana says', () => {
    expect(gatanaAccessCell(server('slack-riad'), GATANA).text).toBe('Everyone (set in Gatana)');
    const jira = gatanaAccessCell(server('jira'), GATANA);
    expect(jira).toMatchObject({ text: '2 groups', failed: false });
    expect(jira.title).toBe('sales\neng');
    expect(gatanaAccessCell(server('fetch'), GATANA).text).toBe('No Nannos group (set in Gatana)');
  });

  it('is "Couldn\'t load" with the reason when access could not be read — never "No access"', () => {
    const failed: GatanaServerList = {
      ...GATANA,
      access_status: 'unauthorized',
      access_detail: 'Gatana refused the access preview for 1 of 1 synced groups (HTTP 403).',
      servers: GATANA.servers!.map((s) => ({ ...s, groups: null })),
    };
    const cell = gatanaAccessCell(failed.servers![3], failed);
    expect(cell).toEqual({ text: "Couldn't load", title: 'Why: see the notice above the table.', failed: true });
    expect(cell.text).not.toContain('No access');
    // Organization visibility needs no group read.
    expect(gatanaAccessCell(failed.servers![2], failed).text).toBe('Everyone (set in Gatana)');
  });

  it('explains a failed server list in words', () => {
    expect(gatanaListProblem(GATANA)).toBeNull();
    expect(gatanaListProblem({ available: false, status: 'not_configured', servers: [] })).toBeNull();
    expect(gatanaListProblem({ available: false, status: 'unauthorized', detail: 'HTTP 403.', servers: [] })).toContain(
      'HTTP 403.'
    );
    expect(gatanaListProblem({ available: false, status: 'unreachable', servers: [] })).toContain('unreachable');
  });
});

describe('gatanaAccessProblem', () => {
  it('is null while access reads fine, or when the server list itself failed (that has its own notice)', () => {
    expect(gatanaAccessProblem(undefined)).toBeNull();
    expect(gatanaAccessProblem(GATANA)).toBeNull();
    expect(gatanaAccessProblem({ ...GATANA, access_status: 'ok' })).toBeNull();
    expect(gatanaAccessProblem({ available: false, status: 'unauthorized', servers: [] })).toBeNull();
  });

  it("a refusal shows the backend's reason once, as the backend words it", () => {
    const detail =
      'Gatana refused the access preview for 2 of 3 synced groups (HTTP 401, HTTP 403). A restrictive Gatana ' +
      'profile assigned to your account or one of your teams can narrow what your login may read: check the ' +
      'Assignments of each profile in Gatana.';
    expect(gatanaAccessProblem({ ...GATANA, access_status: 'unauthorized', access_detail: detail })).toBe(
      `Group access couldn't be read from Gatana: ${detail}`
    );
  });

  it('an unreachable Gatana says so', () => {
    expect(gatanaAccessProblem({ ...GATANA, access_status: 'unreachable' })).toBe(
      "Group access couldn't be read from Gatana: Gatana is unreachable."
    );
  });
});

describe('the filters', () => {
  const rows = buildServerRows([nannos('compression', 1), nannos('deepwiki', 1), nannos('crm', 0)], GATANA);
  const names = (f: Partial<RowFilters>) => filterRows(rows, { ...NONE, ...f }).map((r) => r.name);

  it('filter by where a server is managed, any of the chosen', () => {
    expect(names({ managed: new Set(['gatana']) })).toEqual(['jira', 'slack-riad', 'fetch']);
    expect(names({ managed: new Set(['moving']) })).toEqual(['compression']);
    expect(names({ managed: new Set(['here', 'moving']) })).toEqual(['compression', 'deepwiki', 'crm']);
  });

  it('"Without access" counts servers managed here only, a moving one excluded', () => {
    expect(names({ noAccess: true })).toEqual(['crm']);
  });

  it('searches Gatana rows by name and description too', () => {
    expect(names({ query: 'jir' })).toEqual(['jira']);
  });
});
