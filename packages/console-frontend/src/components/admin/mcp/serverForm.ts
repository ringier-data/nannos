import type {
  AuthModeEnum,
  GatewayMcpServer,
  GatewayMcpServerDiscovery,
  GatewayMcpServerLogin,
  TokenEndpointAuthMethodEnum,
} from '@/api/generated';
import type { GrantDrafts } from './grants';
import { draftsOf } from './grants';

export type Auth = 'none' | 'shared_key' | 'user_login';
export type Transport = 'http' | 'sse';

export const SERVER_NAME_PATTERN = /^[a-z0-9][a-z0-9-]{0,62}$/;

export interface HeaderRow {
  name: string;
  /** Write-only: never shown again once stored. */
  value: string;
}

export interface ServerFormState {
  gateway: string;
  name: string;
  displayName: string;
  description: string;
  url: string;
  transport: Transport;
  /** null: not chosen yet (a server that needs a login but doesn't say how). */
  auth: Auth | null;
  /** Write-only; empty on edit keeps the stored headers. */
  sharedHeaders: HeaderRow[];
  loginMode: AuthModeEnum;
  resourceUrl: string;
  clientId: string;
  /** Write-only; empty on edit keeps the stored secret. */
  clientSecret: string;
  authorizeUrl: string;
  tokenUrl: string;
  revocationUrl: string;
  tokenAuthMethod: TokenEndpointAuthMethodEnum | 'default';
  scopes: string[];
  grants: GrantDrafts;
  /** Adding: the admin chose "Nobody yet — I'll grant access later". */
  nobodyYet: boolean;
}

export function emptyServerForm(gateway: string): ServerFormState {
  return {
    gateway,
    name: '',
    displayName: '',
    description: '',
    url: '',
    transport: 'http',
    auth: 'none',
    sharedHeaders: [{ name: '', value: '' }],
    loginMode: 'preregistered',
    resourceUrl: '',
    clientId: '',
    clientSecret: '',
    authorizeUrl: '',
    tokenUrl: '',
    revocationUrl: '',
    tokenAuthMethod: 'default',
    scopes: [],
    grants: {},
    nobodyYet: false,
  };
}

export function serverFormFrom(server: GatewayMcpServer): ServerFormState {
  const login = server.login;
  return {
    ...emptyServerForm(server.gateway),
    name: server.name,
    displayName: server.display_name ?? '',
    description: server.description ?? '',
    url: server.url ?? '',
    transport: server.transport === 'sse' ? 'sse' : 'http',
    auth: server.auth,
    sharedHeaders: [],
    loginMode: login?.auth_mode ?? 'preregistered',
    resourceUrl: login?.resource_url ?? '',
    clientId: login?.client_id ?? '',
    authorizeUrl: login?.authorize_url ?? '',
    tokenUrl: login?.token_url ?? '',
    revocationUrl: login?.revocation_url ?? '',
    // An automatic registration's stored method belongs to it: switching to an own app
    // should not inherit "None".
    tokenAuthMethod:
      login && login.auth_mode === 'preregistered' ? (login.token_endpoint_auth_method ?? 'default') : 'default',
    scopes: login?.scopes ?? [],
    grants: draftsOf(server),
  };
}

/** What Check server tells the form (only fields the admin has not filled differently). */
export function applyDiscovery(form: ServerFormState, found: GatewayMcpServerDiscovery, editing: boolean): ServerFormState {
  const next = { ...form };
  if (!editing && !form.name && found.suggested_name) next.name = found.suggested_name;
  if (!form.displayName && found.suggested_display_name) next.displayName = found.suggested_display_name;
  if (found.transport) next.transport = found.transport;
  const needsLogin = (found.steps ?? []).some((s) => s.step === 'initialize' && s.ok && (s.detail ?? '').startsWith('401'));
  // A server that needs a login but doesn't describe it: no choice is preselected.
  if (found.auth) next.auth = found.auth;
  else if (needsLogin) next.auth = null;
  const login = found.login;
  if (login) {
    next.loginMode = login.auth_mode;
    next.resourceUrl = login.resource_url ?? form.resourceUrl;
    next.authorizeUrl = login.authorize_url ?? form.authorizeUrl;
    next.tokenUrl = login.token_url ?? form.tokenUrl;
    next.revocationUrl = login.revocation_url ?? form.revocationUrl;
    if (login.suggested_token_endpoint_auth_method) next.tokenAuthMethod = login.suggested_token_endpoint_auth_method;
  }
  return next;
}

/** The headers as a map, or the first problem — naming the row and field, never a value. */
export function sharedHeadersOf(rows: HeaderRow[]): { headers: Record<string, string> } | { problem: string } {
  const headers: Record<string, string> = {};
  for (const [i, row] of rows.entries()) {
    const name = row.name.trim();
    if (!name && !row.value) continue;
    if (!name) return { problem: `Header ${i + 1}: name is required` };
    if (!/^[A-Za-z0-9-]+$/.test(name)) return { problem: `Header ${i + 1}: letters, digits and "-" only` };
    if (!row.value) return { problem: `Header ${i + 1}: value is required` };
    headers[name] = row.value;
  }
  return { headers };
}

export function loginBody(form: ServerFormState, editing: GatewayMcpServer | null): GatewayMcpServerLogin {
  const body: GatewayMcpServerLogin = {
    auth_mode: form.loginMode,
    resource_url: form.resourceUrl.trim() || null,
    client_id: form.clientId.trim() || null,
    authorize_url: form.authorizeUrl.trim() || null,
    token_url: form.tokenUrl.trim() || null,
    revocation_url: form.revocationUrl.trim() || null,
    token_endpoint_auth_method: form.tokenAuthMethod === 'default' ? null : form.tokenAuthMethod,
    scopes: form.scopes,
  };
  // Write-only: left empty while editing keeps the stored secret.
  if (form.clientSecret || !editing?.login) body.client_secret = form.clientSecret || null;
  return body;
}

/** The client-authentication check the save makes, said before saving. */
export function authMethodProblem(form: ServerFormState, editing: GatewayMcpServer | null): string | null {
  if (form.auth !== 'user_login' || form.loginMode !== 'preregistered') return null;
  const hasSecret = !!form.clientSecret || !!editing?.login?.has_client_secret;
  if (form.tokenAuthMethod === 'none' && hasSecret) {
    return 'Client authentication: "None" is for a public client without a secret — choose another method or remove the secret.';
  }
  if ((form.tokenAuthMethod === 'client_secret_post' || form.tokenAuthMethod === 'client_secret_basic') && !hasSecret) {
    return 'Client secret: required by this client authentication.';
  }
  return null;
}

/** Everything the sign-in choice still needs, naming fields. */
export function signInProblems(form: ServerFormState, editing: GatewayMcpServer | null): string[] {
  const problems: string[] = [];
  if (form.auth === null) problems.push('Sign-in: choose how users sign in');
  if (form.auth === 'shared_key') {
    const parsed = sharedHeadersOf(form.sharedHeaders);
    if ('problem' in parsed) problems.push(parsed.problem);
    else if (Object.keys(parsed.headers).length === 0 && !(editing && editing.auth === 'shared_key')) {
      problems.push('Headers: add at least one');
    }
  }
  if (form.auth === 'user_login' && form.loginMode === 'preregistered') {
    if (!form.clientId.trim()) problems.push('Client ID: required for your own OAuth app');
    if (!form.authorizeUrl.trim()) problems.push('Authorize URL: required');
    if (!form.tokenUrl.trim()) problems.push('Token URL: required');
  }
  const method = authMethodProblem(form, editing);
  if (method) problems.push(method);
  return problems;
}

/** The form's agent-settable fields for <NannosForm type="McpServer"> (never a secret). */
export function nannosServerFields(
  form: ServerFormState,
  set: <K extends keyof ServerFormState>(key: K, value: ServerFormState[K]) => void,
  editing: boolean,
): Record<string, readonly [unknown, (next: never) => void]> {
  const text = (key: 'url' | 'displayName' | 'description' | 'clientId' | 'authorizeUrl' | 'tokenUrl' | 'revocationUrl' | 'resourceUrl') =>
    [form[key], (v: string) => set(key, v)] as const;
  return {
    url: text('url'),
    ...(editing ? {} : { name: [form.name, (v: string) => set('name', v.toLowerCase())] as const }),
    displayName: text('displayName'),
    description: text('description'),
    transport: [form.transport, (v: ServerFormState['transport']) => set('transport', v)] as const,
    auth: [form.auth ?? 'none', (v: Auth) => set('auth', v)] as const,
    loginMode: [form.loginMode, (v: ServerFormState['loginMode']) => set('loginMode', v)] as const,
    clientId: text('clientId'),
    authorizeUrl: text('authorizeUrl'),
    tokenUrl: text('tokenUrl'),
    revocationUrl: text('revocationUrl'),
    resourceUrl: text('resourceUrl'),
    scopes: [form.scopes.join(' '), (v: string) => set('scopes', v.split(/\s+/).filter(Boolean))] as const,
  };
}
