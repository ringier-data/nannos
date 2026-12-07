import { describe, expect, it } from 'vitest';
import type { ToolCall } from '@/api/generated';
import {
  serverLinks,
  channelLabel,
  clientLabel,
  filtersFromParams,
  formatDuration,
  isScriptCall,
  isScriptRun,
  isoToLocalInput,
  localInputToIso,
  outcomeLabel,
  outcomeTone,
  scriptFirst,
  shortId,
  withFilter,
  withoutFilters,
} from './toolCalls';

function call(id: string, extra: Partial<ToolCall> = {}): ToolCall {
  return { id, at: '2026-12-07T10:00:00Z', channel: 'front_door', outcome: 'ok', ...extra };
}

describe('clientLabel', () => {
  it('names the front-door clients', () => {
    expect(clientLabel('https://chatgpt.com/oauth/client.json')).toBe('ChatGPT');
    expect(clientLabel('https://claude.ai/oauth/mcp-oauth-client-metadata')).toBe('claude.ai');
    expect(clientLabel('https://claude.ai/oauth/claude-code-client-metadata')).toBe('Claude Code');
    expect(clientLabel('https://opencode.ai/oauth/opencode/client.json')).toBe('OpenCode');
    expect(clientLabel('https://vscode.dev/oauth/client-metadata.json')).toBe('VS Code');
  });

  it('recognises other documents of the same products', () => {
    expect(clientLabel('https://chatgpt.com/oauth/codex/client.json')).toBe('Codex');
    expect(clientLabel('https://openai.com/codex/client-metadata.json')).toBe('Codex');
    expect(clientLabel('https://claude.ai/oauth/other-metadata')).toBe('claude.ai');
    expect(clientLabel('https://chatgpt.com/oauth/other.json')).toBe('ChatGPT');
  });

  it('falls back to the host, then to the id itself', () => {
    expect(clientLabel('https://tools.example.org/client.json')).toBe('tools.example.org');
    expect(clientLabel('agent-console')).toBe('agent-console');
    expect(clientLabel(null)).toBeNull();
    expect(clientLabel('')).toBeNull();
  });
});

describe('outcomes', () => {
  it('tones', () => {
    expect(outcomeTone('ok')).toBe('ok');
    expect(outcomeTone('tool_error')).toBe('warn');
    expect(outcomeTone('script_error')).toBe('warn');
    expect(outcomeTone('failed')).toBe('error');
    expect(outcomeTone('need_credentials')).toBe('auth');
    expect(outcomeTone('refused_identity')).toBe('refused');
    expect(outcomeTone('refused_busy')).toBe('refused');
    expect(outcomeTone('something_new')).toBe('other');
  });

  it('labels, including ones not known yet', () => {
    expect(outcomeLabel('refused_unknown')).toBe('Refused: unknown tool');
    expect(outcomeLabel('refused_rate_limit')).toBe('Refused: rate limit');
    expect(outcomeLabel('something_new')).toBe('something new');
  });
});

describe('scripts', () => {
  it('tells the script row from its calls', () => {
    expect(isScriptRun({ server: 'code', tool: 'execute' })).toBe(true);
    expect(isScriptCall({ server: 'code', tool: 'execute', script_id: 's1' })).toBe(false);
    expect(isScriptCall({ server: 'jira', tool: 'search', script_id: 's1' })).toBe(true);
    expect(isScriptCall({ server: 'jira', tool: 'search', script_id: null })).toBe(false);
  });

  it('puts the script row first, keeping the order of the rest', () => {
    const rows = [call('b', { script_id: 's' }), call('x', { server: 'code', tool: 'execute', script_id: 's' }), call('a', { script_id: 's' })];
    expect(scriptFirst(rows).map((r) => r.id)).toEqual(['x', 'b', 'a']);
  });
});

describe('url filters', () => {
  it('reads only set, known filters', () => {
    const params = new URLSearchParams('q=jira+&server=&tool=+&outcome=ok&unrelated=1&since=2026-12-01T00:00:00.000Z');
    expect(filtersFromParams(params)).toEqual({ q: 'jira ', outcome: 'ok', since: '2026-12-01T00:00:00.000Z' });
  });

  it('sets, clears and resets', () => {
    const params = new URLSearchParams('q=jira&tab=1');
    expect(withFilter(params, 'server', 'gmail').toString()).toBe('q=jira&tab=1&server=gmail');
    expect(withFilter(params, 'q', '').toString()).toBe('tab=1');
    expect(withoutFilters(new URLSearchParams('q=a&script_id=s&tab=1')).toString()).toBe('tab=1');
    expect(params.toString()).toBe('q=jira&tab=1');
  });
});

describe('formatting', () => {
  it('durations', () => {
    expect(formatDuration(null)).toBe('—');
    expect(formatDuration(850)).toBe('850 ms');
    expect(formatDuration(1234)).toBe('1.2 s');
    expect(formatDuration(42_000)).toBe('42 s');
    expect(formatDuration(125_000)).toBe('2 min 5 s');
    expect(formatDuration(120_000)).toBe('2 min');
  });

  it('short ids', () => {
    expect(shortId('abcdefghijkl')).toBe('abcdefgh…');
    expect(shortId('abcdefghi')).toBe('abcdefghi');
  });

  it('round-trips datetime-local values', () => {
    const iso = localInputToIso('2026-12-07T09:30');
    expect(iso).toMatch(/Z$/);
    expect(isoToLocalInput(iso)).toBe('2026-12-07T09:30');
    expect(localInputToIso('')).toBe('');
    expect(isoToLocalInput('not a date')).toBe('');
  });

  it('channel labels', () => {
    expect(channelLabel('front_door')).toBe('Front door');
    expect(channelLabel('agent')).toBe('Agent');
  });
});


describe('serverLinks', () => {
  it('links a gateway server to its console page, and a Gatana one to Gatana', () => {
    expect(serverLinks({ server: 'github', gateway: 'gatana' }, 'https://g.example.test/')).toEqual({
      console: '/app/admin/mcp-servers/github',
      gatana: 'https://g.example.test/dashboard/servers/github',
    });
    expect(serverLinks({ server: 'deepwiki', gateway: 'litellm' }, 'https://g.example.test')).toEqual({
      console: '/app/admin/mcp-servers/deepwiki',
    });
    expect(serverLinks({ server: 'github', gateway: 'gatana' }, '')).toEqual({
      console: '/app/admin/mcp-servers/github',
    });
  });

  it('has nothing for console tools, scripts or unknown servers', () => {
    expect(serverLinks({ server: 'console', gateway: 'console' }, 'x')).toEqual({});
    expect(serverLinks({ server: 'code', gateway: null }, 'x')).toEqual({});
    expect(serverLinks({ server: null, gateway: 'gatana' }, 'x')).toEqual({});
  });
});
