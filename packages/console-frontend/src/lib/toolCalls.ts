/**
 * Pure helpers for the admin "Tool activity" page: the tool-gateway's tool-call log
 * (ADR-0018 Amendment 10), read through `GET /api/v1/admin/tool-calls`.
 *
 * The log holds argument *names* only, never values; nothing here adds to that.
 */
import type { ToolCall } from '@/api/generated';

/** The filters the page keeps in its URL; each is a query parameter of the list API. */
export const FILTER_KEYS = [
  'q',
  'user_id',
  'channel',
  'client',
  'server',
  'tool',
  'outcome',
  'conversation',
  'client_request',
  'script_id',
  'since',
  'until',
] as const;

export type FilterKey = (typeof FILTER_KEYS)[number];
export type ToolCallFilters = Partial<Record<FilterKey, string>>;

/**
 * The filters set in a URL query string; blank values are absent. Values are kept as
 * typed (a search box bound to one must be able to hold a trailing space); trim them
 * where they become a request.
 */
export function filtersFromParams(params: URLSearchParams): ToolCallFilters {
  const filters: ToolCallFilters = {};
  for (const key of FILTER_KEYS) {
    const value = params.get(key);
    if (value && value.trim()) filters[key] = value;
  }
  return filters;
}

/** `params` with `key` set to `value`, or removed when the value is empty; other params kept. */
export function withFilter(params: URLSearchParams, key: FilterKey, value: string | null | undefined): URLSearchParams {
  const next = new URLSearchParams(params);
  if (value && value.trim()) next.set(key, value);
  else next.delete(key);
  return next;
}

/** `params` without any filter (non-filter params kept). */
export function withoutFilters(params: URLSearchParams): URLSearchParams {
  const next = new URLSearchParams(params);
  for (const key of FILTER_KEYS) next.delete(key);
  return next;
}

/** The code-mode script itself: one row per `execute`, its calls carry the same `script_id`. */
export function isScriptRun(call: Pick<ToolCall, 'server' | 'tool'>): boolean {
  return call.server === 'code' && call.tool === 'execute';
}

/** A call a code-mode script made (it carries a `script_id` but is not the script's own row). */
export function isScriptCall(call: Pick<ToolCall, 'server' | 'tool' | 'script_id'>): boolean {
  return !!call.script_id && !isScriptRun(call);
}

/**
 * Rows for one script, the script's own row first and its calls after it (newest first
 * among themselves). The script row is written when the script ends, so newest-first
 * order would otherwise put it above or between its calls depending on timing.
 */
export function scriptFirst(items: ToolCall[]): ToolCall[] {
  return [...items.filter(isScriptRun), ...items.filter((c) => !isScriptRun(c))];
}

/** Front-door clients by their (URL-named) OAuth client id, for the filter list. */
export const KNOWN_CLIENTS: ReadonlyArray<{ id: string; label: string }> = [
  { id: 'https://chatgpt.com/oauth/client.json', label: 'ChatGPT' },
  { id: 'https://claude.ai/oauth/mcp-oauth-client-metadata', label: 'claude.ai' },
  { id: 'https://claude.ai/oauth/claude-code-client-metadata', label: 'Claude Code' },
  { id: 'https://chatgpt.com/oauth/codex/client.json', label: 'Codex' },
  { id: 'https://opencode.ai/oauth/opencode/client.json', label: 'OpenCode' },
  { id: 'https://vscode.dev/oauth/client-metadata.json', label: 'VS Code' },
];

function hostOf(value: string): string | null {
  try {
    return new URL(value).hostname.toLowerCase();
  } catch {
    return null;
  }
}

/**
 * A short name for an outside app's OAuth client id. Front-door clients are named by
 * their metadata-document URL (ADR-0018 Amendments 6–7); anything unknown shows its host,
 * and a client id that is not a URL shows as is.
 */
export function clientLabel(client: string | null | undefined): string | null {
  if (!client) return null;
  const known = KNOWN_CLIENTS.find((c) => c.id === client);
  if (known) return known.label;
  const lower = client.toLowerCase();
  const host = hostOf(client);
  if (lower.includes('claude-code')) return 'Claude Code';
  if (lower.includes('codex')) return 'Codex';
  if (host === 'claude.ai' || host?.endsWith('.claude.ai')) return 'claude.ai';
  if (host === 'chatgpt.com' || host?.endsWith('.chatgpt.com')) return 'ChatGPT';
  if (host === 'opencode.ai') return 'OpenCode';
  if (host === 'vscode.dev') return 'VS Code';
  return host ?? client;
}

/** "front_door" → "Front door". */
export function channelLabel(channel: string): string {
  const words = channel.replace(/[_-]+/g, ' ').trim();
  return words ? words[0].toUpperCase() + words.slice(1) : channel;
}

export type OutcomeTone = 'ok' | 'warn' | 'error' | 'auth' | 'refused' | 'other';

/** Outcomes the tool-gateway records, in the order the filter offers them. */
export const KNOWN_OUTCOMES: ReadonlyArray<{ value: string; label: string }> = [
  { value: 'ok', label: 'OK' },
  { value: 'tool_error', label: 'Tool error' },
  { value: 'failed', label: 'Failed' },
  { value: 'script_error', label: 'Script error' },
  { value: 'need_credentials', label: 'Needs credentials' },
  { value: 'refused_identity', label: 'Refused: identity' },
  { value: 'refused_unknown', label: 'Refused: unknown tool' },
];

export function outcomeTone(outcome: string): OutcomeTone {
  if (outcome === 'ok') return 'ok';
  if (outcome === 'tool_error' || outcome === 'script_error') return 'warn';
  if (outcome === 'failed') return 'error';
  if (outcome === 'need_credentials') return 'auth';
  if (outcome.startsWith('refused')) return 'refused';
  return 'other';
}

export function outcomeLabel(outcome: string): string {
  const known = KNOWN_OUTCOMES.find((o) => o.value === outcome);
  if (known) return known.label;
  if (outcome.startsWith('refused_')) return `Refused: ${outcome.slice('refused_'.length).replace(/_/g, ' ')}`;
  return outcome.replace(/_/g, ' ');
}

/** "850 ms", "1.2 s", "2 min 5 s". */
export function formatDuration(ms: number | null | undefined): string {
  if (ms == null || !Number.isFinite(ms)) return '—';
  if (ms < 1000) return `${Math.round(ms)} ms`;
  if (ms < 60_000) {
    const s = ms / 1000;
    return `${s < 10 ? s.toFixed(1) : Math.round(s)} s`;
  }
  const totalSeconds = Math.round(ms / 1000);
  const minutes = Math.floor(totalSeconds / 60);
  const seconds = totalSeconds % 60;
  return seconds ? `${minutes} min ${seconds} s` : `${minutes} min`;
}

/** The first characters of an id, for a compact cell (the full id is in the row details). */
export function shortId(id: string, length = 8): string {
  return id.length > length + 1 ? `${id.slice(0, length)}…` : id;
}

function pad(n: number): string {
  return String(n).padStart(2, '0');
}

/** An ISO 8601 instant as a `datetime-local` input value, in the browser's time zone. */
export function isoToLocalInput(iso: string | undefined): string {
  if (!iso) return '';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return '';
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

/** A `datetime-local` input value (browser time zone) as an ISO 8601 instant; '' when empty or invalid. */
export function localInputToIso(value: string): string {
  if (!value) return '';
  const d = new Date(value);
  return Number.isNaN(d.getTime()) ? '' : d.toISOString();
}


/**
 * Where a call's server can be looked at: a LiteLLM-served server has its page in the console
 * (the console administers LiteLLM's servers only), a Gatana-served one its page in Gatana's UI.
 * The console's own tools and code-mode scripts have none; LiteLLM's own UI is not reachable
 * from outside the cluster.
 */
export function serverLinks(
  call: { server?: string | null; gateway?: string | null },
  gatanaUiUrl: string,
): { console?: string; gatana?: string } {
  const server = call.server ?? '';
  if (!server || !call.gateway || server === 'console' || server === 'code') return {};
  const name = encodeURIComponent(server);
  const links: { console?: string; gatana?: string } = {};
  if (call.gateway === 'litellm') links.console = `/app/admin/mcp-servers/${name}`;
  if (call.gateway === 'gatana' && gatanaUiUrl) {
    links.gatana = `${gatanaUiUrl.replace(/\/+$/, '')}/dashboard/servers/${name}`;
  }
  return links;
}
