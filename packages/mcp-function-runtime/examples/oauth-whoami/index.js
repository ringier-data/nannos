// Example tool module whose tools need a real OAuth access token.
//
// The local stack serves it as the `demo-oauth` test server: the caller's
// upstream token (a Nannos-held connection to the local fake authorization
// server) is checked at that server's userinfo endpoint on every call, so a
// missing, expired or revoked token is refused the way a vendor API refuses
// it. Point OAUTH_USERINFO_URL at any OIDC provider's userinfo endpoint to use
// it elsewhere.
import z from 'zod';

class CredentialsRejectedError extends Error {
  constructor(message) {
    super(message);
    this.name = 'CredentialsRejectedError';
  }
}

const USERINFO_URL = process.env.OAUTH_USERINFO_URL || 'http://localhost:5411/nannos/userinfo';

export const schema = {
  whoami: {
    description: 'Show the subject and issuer of the caller\'s connected account, as its authorization server reports them.',
    input: z.object({}),
    annotations: { title: 'Who am I', readOnlyHint: true, destructiveHint: false, idempotentHint: true, openWorldHint: false },
  },
  count: {
    description: 'Add one to the caller\'s counter and return it. Not idempotent: a re-run counts twice.',
    input: z.object({
      label: z.string().min(1).max(40).optional().describe('Which counter (default "default").'),
    }),
    annotations: { readOnlyHint: false, destructiveHint: false, idempotentHint: false, openWorldHint: false },
  },
};

// The caller's identity at the authorization server: userinfo answers 200 for a
// token it issued and that is still valid, and 401 otherwise.
async function accountOf(credentials = {}) {
  const header = String((credentials.headers || {}).authorization || '').trim();
  if (!/^Bearer\s+\S+/i.test(header)) {
    throw new Error('No login on this call. Connect the demo account and retry.');
  }
  const res = await fetch(USERINFO_URL, { headers: { Authorization: header } });
  if (res.status === 401 || res.status === 403) {
    throw new CredentialsRejectedError('The demo login has expired or was revoked.');
  }
  if (!res.ok) throw new Error(`The authorization server answered ${res.status}.`);
  const claims = await res.json();
  return { subject: String(claims.sub ?? ''), issuer: String(claims.iss ?? '') };
}

const counters = new Map();

export async function whoami(args, credentials) {
  return accountOf(credentials);
}

export async function count(args, credentials) {
  const { subject } = await accountOf(credentials);
  const key = `${subject}:${args.label ?? 'default'}`;
  const value = (counters.get(key) ?? 0) + 1;
  counters.set(key, value);
  return { label: args.label ?? 'default', value };
}
