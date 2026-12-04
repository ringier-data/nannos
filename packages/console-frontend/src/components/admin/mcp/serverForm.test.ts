import { describe, expect, it } from 'vitest';
import type { GatewayMcpServerDiscovery } from '@/api/generated';
import { applyDiscovery, emptyServerForm, sharedHeadersOf, signInProblems } from './serverForm';

describe('shared key headers', () => {
  it('name the row and field, never the value', () => {
    expect(sharedHeadersOf([{ name: '', value: 's3cret' }])).toEqual({ problem: 'Header 1: name is required' });
    expect(sharedHeadersOf([{ name: 'X-Key', value: 'a' }, { name: 'X Bad', value: 's3cret' }])).toEqual({
      problem: 'Header 2: letters, digits and "-" only',
    });
    expect(JSON.stringify(sharedHeadersOf([{ name: 'X-Key', value: '' }]))).not.toContain('s3cret');
    expect(sharedHeadersOf([{ name: 'X-Key', value: 'v' }, { name: '', value: '' }])).toEqual({ headers: { 'X-Key': 'v' } });
  });
});

describe('the sign-in choice', () => {
  it('asks for what an own OAuth app needs', () => {
    const form = { ...emptyServerForm('litellm'), auth: 'user_login' as const, loginMode: 'preregistered' as const };
    expect(signInProblems(form, null)).toEqual([
      'Client ID: required for your own OAuth app',
      'Authorize URL: required',
      'Token URL: required',
    ]);
  });

  it('needs a choice when the server needs a login it does not describe', () => {
    const found = {
      url: 'http://s/mcp',
      auth: null,
      redirect_uri_template: '',
      steps: [{ step: 'initialize', ok: true, detail: '401: the server needs a login' }],
    } as unknown as GatewayMcpServerDiscovery;
    const form = applyDiscovery(emptyServerForm('litellm'), found, false);
    expect(form.auth).toBeNull();
    expect(signInProblems(form, null)).toContain('Sign-in: choose how users sign in');
  });

  it('takes what Check server found without overwriting a typed name', () => {
    const found = {
      url: 'http://s/mcp',
      auth: 'user_login',
      suggested_name: 'github',
      suggested_display_name: 'GitHub',
      redirect_uri_template: '',
      login: { auth_mode: 'mcp_oauth', registration_supported: true, token_url: 'https://gh/token' },
    } as unknown as GatewayMcpServerDiscovery;
    const typed = { ...emptyServerForm('litellm'), name: 'gh-work' };
    const form = applyDiscovery(typed, found, false);
    expect(form.name).toBe('gh-work');
    expect(form.displayName).toBe('GitHub');
    expect(form.auth).toBe('user_login');
    expect(form.loginMode).toBe('mcp_oauth');
  });
});
