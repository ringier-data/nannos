import { describe, expect, it } from 'vitest';
import { groupAccess, type GroupGatewayAccess, type ManagedServer } from './groupAccess';

const sales: GroupGatewayAccess = { id: 1, name: 'sales', gatewayServers: ['github'] };
const managed: ManagedServer[] = [
  { name: 'crm', grants: [{ group_id: 1, tools: null }, { group_id: 2, tools: ['search', 'accounts.list'] }] },
  { name: 'billing', grants: [] },
];

describe('groupAccess', () => {
  it('reports nothing until the server registry has answered', () => {
    expect(groupAccess(['crm/search'], [sales], null)).toEqual([]);
  });

  it('finds no gap where the group is granted what the set names', () => {
    const [group] = groupAccess(['crm/search', 'crm/*', 'github/get_issue', 'console_list_models'], [sales], managed);
    expect(group).toEqual({ id: 1, name: 'sales', gaps: [], unchecked: false });
  });

  it('names a console-managed server the group has no grant for', () => {
    const [group] = groupAccess(['billing/list_invoices'], [sales], managed);
    expect(group.gaps).toEqual([{ server: 'billing', kind: 'no_grant', missing: 0 }]);
  });

  it('counts the tools a partial grant leaves out, with names compared in exposed form', () => {
    const ops: GroupGatewayAccess = { id: 2, name: 'ops', gatewayServers: [] };
    const [group] = groupAccess(['crm/search', 'crm/accounts_list', 'crm/delete'], [ops], managed);
    expect(group.gaps).toEqual([{ server: 'crm', kind: 'partial_grant', missing: 1 }]);
  });

  it('a whole server needs a grant of every tool', () => {
    const ops: GroupGatewayAccess = { id: 2, name: 'ops', gatewayServers: [] };
    const [group] = groupAccess(['crm/*'], [ops], managed);
    expect(group.gaps).toEqual([{ server: 'crm', kind: 'partial_grant', missing: 0 }]);
  });

  it('a server of the outside gateway that is not granted to the group is a hint', () => {
    const [group] = groupAccess(['github/get_issue', 'slack/post'], [sales], managed);
    expect(group.gaps).toEqual([{ server: 'slack', kind: 'not_granted_at_gateway', missing: 0 }]);
  });

  it('leaves the outside gateway unchecked when its grants could not be read', () => {
    const unknown: GroupGatewayAccess = { id: 3, name: 'kam', gatewayServers: null };
    const [group] = groupAccess(['slack/post', 'billing/x'], [unknown], managed);
    expect(group.unchecked).toBe(true);
    expect(group.gaps).toEqual([{ server: 'billing', kind: 'no_grant', missing: 0 }]);
  });

  it('says nothing about the outside gateway while its grants are still being read', () => {
    const loading: GroupGatewayAccess = { id: 5, name: 'new', gatewayServers: 'loading' };
    const [group] = groupAccess(['slack/post', 'billing/x'], [loading], managed);
    expect(group.unchecked).toBe(false);
    expect(group.gaps).toEqual([{ server: 'billing', kind: 'no_grant', missing: 0 }]);
  });

  it('compares tool names as the backend exposes them, leading digits included', () => {
    const ops: GroupGatewayAccess = { id: 2, name: 'ops', gatewayServers: [] };
    const twoFa: ManagedServer[] = [{ name: 'auth', grants: [{ group_id: 2, tools: ['2fa'] }] }];
    expect(groupAccess(['auth/_2fa'], [ops], twoFa)[0].gaps).toEqual([]);
  });

  it('never checks the console: every signed-in user has its tools', () => {
    const none: GroupGatewayAccess = { id: 4, name: 'x', gatewayServers: [] };
    expect(groupAccess(['console_catalog_search'], [none], managed)[0].gaps).toEqual([]);
  });
});
