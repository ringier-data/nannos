// Fixture: every way a tool can end, for the runtime's error mapping tests.
import z from 'zod';

// Declared the way the hosted-function docs show it: no `name` set, so only
// the constructor's name says what it is.
class CredentialsRejectedError extends Error {}

class HttpError extends Error {
  constructor(status, message) {
    super(message);
    this.response = { status };
  }
}

export const calls = { guarded: 0 };

const READ = { readOnlyHint: true, destructiveHint: false, idempotentHint: true };
const WRITE = { readOnlyHint: false, destructiveHint: false, idempotentHint: false };

export const schema = {
  rejected_plain_class: { description: 'Throws a name-less CredentialsRejectedError.', annotations: WRITE },
  http_401_read: { description: 'An HTTP library 401 in a read-only tool.', annotations: READ },
  http_401_write: { description: 'An HTTP library 401 in a write tool.', annotations: WRITE },
  boom: { description: 'Throws an ordinary error.', input: z.object({ secret: z.string() }), annotations: READ },
  throws_string: { description: 'Throws a string.' },
  throws_nothing_useful: { description: 'Throws an object without a message.' },
  returns_object: { description: 'Returns an object.' },
  returns_undefined: { description: 'Returns nothing.' },
  guarded: { description: 'Counts its calls.', annotations: READ },
  echo_credentials_shape: { description: 'Reports which credential fields it received (never values).' },
};

export async function rejected_plain_class() {
  throw new CredentialsRejectedError('The service rejected the token');
}

export async function http_401_read() {
  throw new HttpError(401, 'Request failed with status code 401');
}

export async function http_401_write() {
  throw new HttpError(401, 'Request failed with status code 401');
}

export async function boom(args) {
  const err = new Error(`Upstream said no to ${args.secret.length} characters`);
  throw err;
}

export async function throws_string() {
  throw 'plain string failure';
}

export async function throws_nothing_useful() {
  throw { code: 42 };
}

export async function returns_object() {
  return { ok: true, items: [1, 2] };
}

export async function returns_undefined() {}

export async function guarded() {
  calls.guarded += 1;
  return 'ran';
}

export async function echo_credentials_shape(args, credentials) {
  return {
    keys: Object.keys(credentials).sort(),
    headerKeys: Object.keys(credentials.headers).sort(),
    apikeys: credentials.apikeys,
    bearer: /^Bearer /.test(credentials.headers.authorization ?? ''),
  };
}

// A helper export without a schema entry is not a tool.
export function helperNotATool() {}
