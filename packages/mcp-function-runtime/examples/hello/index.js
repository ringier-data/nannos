// Example tool module for the Nannos MCP function runtime.
//
// It follows the hosted-function contract: a `schema` export that names each
// tool (description, zod input, MCP annotations) and one exported
// `async function <tool>(args, credentials)` per tool. The same file runs on
// any host that implements that contract.
//
// The "upstream" here is a tiny in-memory notes service, so the example runs
// without network access. A real tool server calls an external API with the
// caller's token instead.
import { createHash } from 'node:crypto';
import z from 'zod';

// The contract: throw an error with exactly this class name when the upstream
// refuses the caller's token. Report it before the tool changes anything: the
// caller may refresh the token and run the whole tool again.
class CredentialsRejectedError extends Error {
  constructor(message) {
    super(message);
    this.name = 'CredentialsRejectedError';
  }
}

export const schema = {
  greet: {
    description: 'Say hello. Needs no upstream login.',
    input: z.object({
      name: z.string().min(1).max(100).describe('Who to greet.'),
    }),
    annotations: { title: 'Greet', readOnlyHint: true, destructiveHint: false, idempotentHint: true, openWorldHint: false },
  },
  whoami: {
    description: 'Show which notes account the call runs as (a fingerprint of the caller\'s token, never the token).',
    input: z.object({}),
    annotations: { readOnlyHint: true, destructiveHint: false, idempotentHint: true, openWorldHint: false },
  },
  add_note: {
    description: 'Add a note to the caller\'s own notes.',
    input: z.object({
      text: z.string().min(1).max(2000).describe('The note.'),
      tags: z.array(z.string().max(40)).max(10).optional().describe('Optional tags.'),
    }),
    annotations: { readOnlyHint: false, destructiveHint: false, idempotentHint: false, openWorldHint: false },
  },
  list_notes: {
    description: 'List the caller\'s own notes, newest first.',
    input: z.object({
      tag: z.string().max(40).optional().describe('Only notes with this tag.'),
    }),
    annotations: { readOnlyHint: true, destructiveHint: false, idempotentHint: true, openWorldHint: false },
  },
};

// ---------------------------------------------------------------------------
// The caller's upstream token, as the host forwards it.
// ---------------------------------------------------------------------------

function getConnection(credentials = {}) {
  const headers = credentials.headers || {};
  const token = String(headers.authorization || headers.Authorization || '')
    .replace(/^Bearer\s+/i, '')
    .trim();
  if (!token) throw new Error('No notes login on this call. Connect your notes account and retry.');
  // The demo upstream refuses one token, so the rejection path can be tried.
  if (token === 'revoked') throw new CredentialsRejectedError('Your notes login has expired or was revoked.');
  const account = createHash('sha256').update(token).digest('hex').slice(0, 12);
  return { account };
}

const notesByAccount = new Map();

// ---------------------------------------------------------------------------
// Tools
// ---------------------------------------------------------------------------

export async function greet(args) {
  return `Hello, ${args.name}!`;
}

export async function whoami(args, credentials) {
  const { account } = getConnection(credentials);
  return { account };
}

export async function add_note(args, credentials) {
  const { account } = getConnection(credentials);
  const notes = notesByAccount.get(account) ?? [];
  const note = { id: notes.length + 1, text: args.text, tags: args.tags ?? [], createdAt: new Date().toISOString() };
  notes.push(note);
  notesByAccount.set(account, notes);
  return note;
}

export async function list_notes(args, credentials) {
  const { account } = getConnection(credentials);
  const notes = (notesByAccount.get(account) ?? []).filter((n) => !args.tag || n.tags.includes(args.tag));
  return JSON.stringify({ notes: [...notes].reverse() });
}
