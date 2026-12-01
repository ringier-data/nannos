// How a tool function's outcome becomes an MCP tool result.
//
// The caller-facing contract (documented in README.md, "Error contract"):
// a call the runtime refuses for credential reasons is a tool error
// (`isError: true`) whose single text content is a JSON object
//
//   {"errorCode": "credentials-rejected", "message": "..."}
//   {"errorCode": "credentials-missing", "message": "..."}
//
// The shape mirrors the `{"errorCode": "need-credentials", ...}` payload a
// hosted-function gateway returns, so a client adapter can parse both the same
// way. The codes are deliberately different from `need-credentials`: this
// runtime holds no connections and has no authorize URL to offer, so the
// caller decides what to do (refresh and retry once, or ask the user to
// connect).

export const CREDENTIALS_REJECTED = 'credentials-rejected';
export const CREDENTIALS_MISSING = 'credentials-missing';

const MAX_MESSAGE_LENGTH = 1000;
const GENERIC_FAILURE = 'The tool failed.';

// Matched by name, as the hosted-function contract does: each tool module
// defines its own class, so `instanceof` against a class of ours can never
// match. Gatana's docs show `class CredentialsRejectedError extends Error {}`
// without setting `name`, so the constructor's name counts too.
export function isCredentialsRejectedError(err) {
  if (!err || typeof err !== 'object') return false;
  return err.name === 'CredentialsRejectedError' || err.constructor?.name === 'CredentialsRejectedError';
}

// The HTTP status an HTTP client library attaches to its error, if any
// (fetch-style `status`, Node-style `statusCode`, axios-style `response.status`).
export function httpStatusOf(err) {
  if (!err || typeof err !== 'object') return undefined;
  const candidates = [err.status, err.statusCode, err.response?.status, err.response?.statusCode];
  return candidates.find((v) => Number.isInteger(v));
}

// A 401 from an HTTP library counts as a rejected credential only when running
// the tool again is harmless: the tool is declared read-only or idempotent.
// Anything else may already have changed data before the 401.
function isRetryableUnauthorized(err, annotations) {
  if (httpStatusOf(err) !== 401) return false;
  return annotations?.readOnlyHint === true || annotations?.idempotentHint === true;
}

function safeMessage(err) {
  const raw = typeof err === 'string' ? err : err instanceof Error ? err.message : undefined;
  if (typeof raw !== 'string' || raw.trim() === '') return undefined;
  return raw.length > MAX_MESSAGE_LENGTH ? raw.slice(0, MAX_MESSAGE_LENGTH) + '…' : raw;
}

function credentialsError(errorCode, message) {
  const payload = { errorCode };
  if (message) payload.message = message;
  return { isError: true, content: [{ type: 'text', text: JSON.stringify(payload) }] };
}

export function credentialsMissingResult(headerName) {
  return credentialsError(
    CREDENTIALS_MISSING,
    `This tool needs the caller's upstream credentials (header "${headerName}"), and the call carried none.`
  );
}

// Turn a thrown value into { result, outcome, errorName }. `result` is the MCP
// CallToolResult; `outcome` and `errorName` are for the log line. No stack
// trace ever reaches the result.
export function classifyError(err, annotations) {
  const errorName = (err && typeof err === 'object' && (err.constructor?.name || err.name)) || typeof err;
  if (isCredentialsRejectedError(err) || isRetryableUnauthorized(err, annotations)) {
    return {
      outcome: 'credentials_rejected',
      errorName,
      result: credentialsError(CREDENTIALS_REJECTED, safeMessage(err)),
    };
  }
  return {
    outcome: 'error',
    errorName,
    result: { isError: true, content: [{ type: 'text', text: safeMessage(err) ?? GENERIC_FAILURE }] },
  };
}

// A non-string return value is serialized to JSON, as on hosted functions.
export function toToolResult(value) {
  const text = typeof value === 'string' ? value : JSON.stringify(value ?? null);
  return { content: [{ type: 'text', text: text ?? 'null' }] };
}
