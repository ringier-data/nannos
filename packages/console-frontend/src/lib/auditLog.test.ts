import { describe, expect, it } from 'vitest';
import {
  ACTION_OPTIONS,
  ENTITY_TYPE_OPTIONS,
  actionLabel,
  actorLabel,
  apiRequestServiceAccount,
  changeSummary,
  entityDisplayName,
  entityLink,
  entityTypeLabel,
  filtersFromParams,
  parseApiRequest,
  recordsChange,
  splitDiffFields,
  withFilter,
  withoutFilters,
} from './auditLog';

describe('url filters', () => {
  it('reads the audit filters only', () => {
    const params = new URLSearchParams('actor=sub-1&entity_type=user&entity_id=u1&server=x&search=+');
    expect(filtersFromParams(params)).toEqual({ actor: 'sub-1', entity_type: 'user', entity_id: 'u1' });
  });

  it('sets and clears', () => {
    const params = new URLSearchParams('actor=sub-1&tab=2');
    expect(withFilter(params, 'action', 'delete').toString()).toBe('actor=sub-1&tab=2&action=delete');
    expect(withoutFilters(new URLSearchParams('actor=a&from_date=x&tab=2')).toString()).toBe('tab=2');
  });
});

describe('labels', () => {
  it('actions and types', () => {
    expect(actionLabel('submit_for_approval')).toBe('Submit for approval');
    expect(entityTypeLabel('api_request')).toBe('API Request');
    expect(entityTypeLabel('from_the_future')).toBe('from_the_future');
    expect(ENTITY_TYPE_OPTIONS[0][1] <= ENTITY_TYPE_OPTIONS[1][1]).toBe(true);
    expect(ACTION_OPTIONS.some(([a]) => a === 'read')).toBe(true);
  });

  it('actors: name, e-mail, then the start of the subject', () => {
    expect(actorLabel({ actor_sub: 's', actor_name: 'Ada Lovelace', actor_email: 'ada@x' })).toBe('Ada Lovelace');
    expect(actorLabel({ actor_sub: 's', actor_name: null, actor_email: 'ada@x' })).toBe('ada@x');
    expect(actorLabel({ actor_sub: 'service-account-0123456789abcdef', actor_name: null })).toBe('service-account-0123…');
  });
});

describe('api requests', () => {
  it('splits method and route', () => {
    expect(parseApiRequest('DELETE /api/v1/admin/service-accounts/7')).toEqual({
      method: 'DELETE',
      path: '/api/v1/admin/service-accounts/7',
    });
    expect(parseApiRequest('user-42')).toBeNull();
    expect(parseApiRequest('get /x')).toBeNull();
  });

  it('names the service account', () => {
    expect(apiRequestServiceAccount({ status: 204, service_account: 'svc-reports' })).toBe('svc-reports');
    expect(apiRequestServiceAccount({ status: 200, channel: 'cli', client: 'nannos-cli' })).toBeNull();
    expect(apiRequestServiceAccount(undefined)).toBeNull();
  });
});

describe('entityLink', () => {
  it('links entities with a page of their own', () => {
    expect(entityLink('user', 'u 1')).toEqual({ to: '/app/admin/users/u%201', label: 'Open user' });
    expect(entityLink('group', '3')?.to).toBe('/app/admin/groups/3');
    expect(entityLink('sub_agent', '42')?.to).toBe('/app/subagents/42');
    expect(entityLink('mcp_content_logging', 'deepwiki')?.to).toBe('/app/admin/mcp-servers/deepwiki');
  });

  it('falls back to the list page of the type, else nothing', () => {
    expect(entityLink('service_account', '7')?.to).toBe('/app/admin/service-accounts');
    expect(entityLink('scim_token', '1')?.to).toBe('/app/admin/scim-tokens');
    expect(entityLink('session', 'x')).toBeNull();
    expect(entityLink('api_request', 'GET /x')).toBeNull();
    expect(entityLink('user', '')).toBeNull();
  });
});

describe('changeSummary', () => {
  it('counts both sides of a diff', () => {
    expect(changeSummary({ before: { a: 1, b: 2 }, after: { b: 3, c: 4 } })).toEqual({ count: 3, labels: ['a', 'b', 'c'] });
    expect(changeSummary({ before: { a: 1 } })).toEqual({ count: 1, labels: ['a'] });
  });

  it('shows a scalar change as its new value', () => {
    expect(changeSummary({ before: 'gpt-4o', after: 'gpt-5' })).toEqual({ count: 1, labels: ['gpt-5'] });
    expect(changeSummary({ before: 'x', after: null })).toEqual({ count: 1, labels: ['x'] });
  });

  it('lists plain keys, and nothing for no changes', () => {
    expect(changeSummary({ email: 'x', role: 'admin' })).toEqual({ count: 2, labels: ['email', 'role'] });
    expect(changeSummary({})).toEqual({ count: 0, labels: [] });
    expect(changeSummary(undefined)).toEqual({ count: 0, labels: [] });
  });
});

describe('splitDiffFields', () => {
  it('names an update that changed nothing as all unchanged', () => {
    const row = { name: 'Slack Nannos', secret: '***REDACTED***', webhook_url: 'https://x' };
    expect(splitDiffFields(row, { ...row })).toEqual({ shown: [], unchanged: ['name', 'secret', 'webhook_url'] });
  });

  it('shows changed, added and removed fields', () => {
    const { shown, unchanged } = splitDiffFields(
      { name: 'a', kept: 1, gone: true, tags: ['x'] },
      { name: 'b', kept: 1, added: 'y', tags: ['x'] }
    );
    expect(shown.sort()).toEqual(['added', 'gone', 'name']);
    expect(unchanged.sort()).toEqual(['kept', 'tags']);
  });
});

describe('front-door token entries', () => {
  it('labels a mint as issued, and other actions spaced out', () => {
    expect(actionLabel('token_issue')).toBe('Token issued');
    expect(actionLabel('token_read')).toBe('Token read');
  });

  it("names a front-door client by its document's name, else not at all", () => {
    const url = 'https://chatgpt.com/oauth/client.json';
    expect(entityDisplayName({ entity_type: 'front_door_client', changes: { oauth_client: url, client_name: 'ChatGPT' } })).toBe('ChatGPT');
    expect(entityDisplayName({ entity_type: 'front_door_client', changes: { oauth_client: url } })).toBeNull();
    expect(entityDisplayName({ entity_type: 'user', changes: { client_name: 'ChatGPT' } })).toBeNull();
  });

  it('tells a change from the facts of an event', () => {
    expect(recordsChange({ before: { a: 1 }, after: { a: 2 } })).toBe(true);
    expect(recordsChange({ after: 'gpt-4o' })).toBe(true);
    expect(recordsChange({ oauth_client: 'x', audience: 'tool-gateway' })).toBe(false);
    expect(recordsChange(undefined)).toBe(false);
  });
});
