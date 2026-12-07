/**
 * Pure helpers for the admin "Tool activity" page: the tool-gateway's tool-call log
 * (ADR-0018 Amendment 10), read through `GET /api/v1/admin/tool-calls`.
 *
 * The log holds argument *names* only, never values; nothing here adds to that.
 */
import type { ToolCall } from '@/api/generated';
import { defineFilters, type FilterKeyOf } from '@/lib/filterBar';
import type { UrlFilters } from '@/lib/urlFilters';

/**
 * The filters the page keeps in its URL; each is a query parameter of the list API. The
 * correlation ids have no control of their own: they are set from a row or through "Add filter"
 * and shown as chips.
 */
export const TOOL_CALL_FILTERS = defineFilters([
  { key: 'q', label: 'Search', kind: 'text', placement: 'bar', placeholder: 'Search server or tool...', width: 'w-[240px]' },
  { key: 'server', label: 'Server', kind: 'select', placement: 'bar', placeholder: 'All servers', clears: ['tool'], mono: true, width: 'w-[170px]' },
  { key: 'tool', label: 'Tool', kind: 'select', placement: 'bar', placeholder: 'All tools', mono: true, width: 'w-[200px]' },
  { key: 'outcome', label: 'Outcome', kind: 'select', placement: 'bar', placeholder: 'All outcomes', width: 'w-[170px]' },
  { key: 'channel', label: 'Channel', kind: 'select', placement: 'bar', placeholder: 'All channels', width: 'w-[150px]' },
  { key: 'client', label: 'App', kind: 'select', placement: 'bar', placeholder: 'All apps', width: 'w-[160px]' },
  { key: 'user_id', label: 'User', kind: 'user', placement: 'bar', placeholder: 'All users', width: 'w-[200px]' },
  { key: 'since', label: 'From', kind: 'datetime', placement: 'bar' },
  { key: 'until', label: 'To', kind: 'datetime', placement: 'bar' },
  { key: 'conversation', label: 'Conversation', kind: 'id', placement: 'chip', mono: true, placeholder: 'A conversation (context) ID' },
  { key: 'client_request', label: 'Client request', kind: 'id', placement: 'chip', mono: true, placeholder: "The app's request ID" },
  { key: 'script_id', label: 'Script', kind: 'id', placement: 'chip', mono: true, placeholder: 'A code-mode script ID' },
]);

export const FILTER_KEYS = TOOL_CALL_FILTERS.keys;
export type FilterKey = FilterKeyOf<typeof TOOL_CALL_FILTERS>;
export type ToolCallFilters = UrlFilters<FilterKey>;

export const { filtersFromParams, withFilter, withoutFilters, withEdits } = TOOL_CALL_FILTERS;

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
