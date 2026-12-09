import { describe, expect, it } from 'vitest';
import { matchServiceAccounts } from './serviceAccounts';

const accounts = [
  { name: 'CI deploy', client_id: 'sa-ci-deploy', description: 'Applies agents from the repo' },
  { name: 'Reporter', client_id: 'sa-reporter', description: null },
];

describe('matchServiceAccounts', () => {
  it('keeps every account without a query', () => {
    expect(matchServiceAccounts(accounts, '  ')).toEqual(accounts);
  });

  it('matches a client ID exactly as the audit log links it', () => {
    expect(matchServiceAccounts(accounts, 'sa-reporter').map((a) => a.name)).toEqual(['Reporter']);
  });

  it('matches name and description, ignoring case', () => {
    expect(matchServiceAccounts(accounts, 'ci DEPLOY').map((a) => a.name)).toEqual(['CI deploy']);
    expect(matchServiceAccounts(accounts, 'from the repo').map((a) => a.name)).toEqual(['CI deploy']);
  });
});
