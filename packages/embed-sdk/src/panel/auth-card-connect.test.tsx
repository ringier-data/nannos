// @vitest-environment happy-dom
/**
 * The authorization card closes the loop on a Nannos-held connection by itself: the
 * connect link brings the user back to this conversation, console-backend tells the
 * user's sockets when the connection is made, and the card waiting on that server flips
 * to "Connected" and resumes the paused turn — once across windows.
 */
import { act, cleanup, render, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { Socket } from 'socket.io-client';
import { createNannos } from '../core';
import { NannosProvider, type NannosHostAdapter } from '../react';
import type { NannosUIMessage } from '../transport';
import { Thread } from './components/thread';
import { claimOnce, serverOfAuthUrl, withReturnTo } from './components/auth-card-scope';
import { NannosChatScope } from './engine';
import type { UseNannosChatValue } from './hooks/use-nannos-chat';

class FakeResizeObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
}

/** A socket whose server-sent events the test fires. */
class EmittingSocket {
  connected = false;
  handlers = new Map<string, Array<(data: unknown) => void>>();
  on(event: string, cb: (data: unknown) => void) {
    this.handlers.set(event, [...(this.handlers.get(event) ?? []), cb]);
    return this;
  }
  fire(event: string, data: unknown) {
    for (const cb of this.handlers.get(event) ?? []) cb(data);
  }
  emit() {}
  connect() {}
  disconnect() {}
}

const ADAPTER: NannosHostAdapter = {
  defaults: { agentUrl: 'http://agent', model: 'm1' },
  api: { getUserSettings: async () => null },
};

const CONNECT = '/api/v1/connections/demo-oauth/authorize';

const authTurn = (id = 'msg-1'): NannosUIMessage => ({
  id,
  role: 'assistant',
  parts: [
    {
      type: 'data-auth-required',
      id: `auth-${id}`,
      data: { authUrl: `${window.location.origin}${CONNECT}`, tool: 'whoami', service: 'demo-oauth' },
    } as NannosUIMessage['parts'][number],
  ],
});

let socket: EmittingSocket;

function mount(messages: NannosUIMessage[], send: UseNannosChatValue['send'], connections: unknown[] = []) {
  vi.stubGlobal(
    'fetch',
    vi.fn(async () => new Response(JSON.stringify(connections), { status: 200, headers: { 'content-type': 'application/json' } })),
  );
  const chat = {
    messages,
    send,
    isBusy: false,
    hasOlderMessages: false,
    loadOlderMessages: async () => {},
    conversationId: 'conv-1',
    interrupt: { pending: [], reason: undefined, reviewConfigs: [], respond: async () => {} },
  } as unknown as UseNannosChatValue;
  socket = new EmittingSocket();
  const core = createNannos({}, () => socket as unknown as Socket);
  void core.connect();
  render(
    <NannosProvider core={core}>
      <NannosChatScope adapter={ADAPTER}>
        <Thread chat={chat} showContinue={false} />
      </NannosChatScope>
    </NannosProvider>,
  );
}

const card = () => document.querySelector('[data-slot="nannos-auth-required"]');
const connectedNote = () => document.querySelector('[data-slot="nannos-auth-connected"]');
const authorize = () => document.querySelector('[data-slot="nannos-auth-action"]') as HTMLAnchorElement | null;

describe('the connect link', () => {
  it('names its server', () => {
    expect(serverOfAuthUrl('http://c/api/v1/connections/github/authorize')).toBe('github');
    expect(serverOfAuthUrl('http://provider/consent')).toBeUndefined();
  });

  it('brings the user back to this page, on the console only', () => {
    const here = { origin: 'http://console', pathname: '/app/chat', search: '?c=1&connection=x&connection_status=connected', hash: '' };
    const back = new URL(withReturnTo('http://console/api/v1/connections/github/authorize', here));
    expect(back.searchParams.get('return_to')).toBe('/app/chat?c=1');
    // Another origin (an embedding host, a gateway's own sign-in) is left alone.
    expect(withReturnTo('http://elsewhere/api/v1/connections/github/authorize', here)).toBe(
      'http://elsewhere/api/v1/connections/github/authorize',
    );
    expect(withReturnTo('http://console/oauth/consent', here)).toBe('http://console/oauth/consent');
  });

  it('is claimed once across windows', async () => {
    localStorage.clear();
    expect(await claimOnce('k')).toBe(true);
    expect(await claimOnce('k')).toBe(false);
  });
});

describe('a card waiting on a Nannos-held connection', () => {
  beforeEach(() => {
    vi.stubGlobal('ResizeObserver', FakeResizeObserver);
    localStorage.clear();
  });
  afterEach(cleanup);

  it('carries the way back in its link', () => {
    mount([authTurn()], vi.fn());
    expect(new URL(authorize()!.href).searchParams.get('return_to')).toBe(window.location.pathname);
  });

  it('flips and resumes the paused turn when the connection is made', async () => {
    const send = vi.fn();
    mount([authTurn()], send);
    act(() => socket.fire('connection_updated', { server: 'demo-oauth', state: 'connected' }));
    await waitFor(() => expect(send).toHaveBeenCalledTimes(1));
    expect(send.mock.calls[0][1].authorization).toEqual({ decision: 'approved' });
    expect(card()).toBeNull();
  });

  it('ignores another server', async () => {
    const send = vi.fn();
    mount([authTurn()], send);
    act(() => socket.fire('connection_updated', { server: 'github', state: 'connected' }));
    await new Promise((r) => setTimeout(r, 20));
    expect(send).not.toHaveBeenCalled();
    expect(authorize()).toBeTruthy();
  });

  it('finds a connection made elsewhere when it is shown', async () => {
    const send = vi.fn();
    mount([authTurn()], send, [{ server: 'demo-oauth', state: 'connected' }]);
    await waitFor(() => expect(send).toHaveBeenCalledTimes(1));
  });

  it('resumes once even when two windows learn of the connection', async () => {
    const send = vi.fn();
    mount([authTurn()], send);
    // The other window already claimed this pause.
    await claimOnce('nannos-auth-resume:conv-1:demo-oauth');
    act(() => socket.fire('connection_updated', { server: 'demo-oauth', state: 'connected' }));
    await waitFor(() => expect(connectedNote()).toBeTruthy());
    expect(send).not.toHaveBeenCalled();
  });

  it('an older card only says so, and never resumes', async () => {
    const send = vi.fn();
    const later: NannosUIMessage = { id: 'msg-2', role: 'user', parts: [{ type: 'text', text: 'never mind' }] };
    mount([authTurn(), later], send, [{ server: 'demo-oauth', state: 'connected' }]);
    act(() => socket.fire('connection_updated', { server: 'demo-oauth', state: 'connected' }));
    await waitFor(() => expect(connectedNote()).toBeTruthy());
    expect(send).not.toHaveBeenCalled();
  });
});

describe('a connect stand-in card', () => {
  beforeEach(() => {
    vi.stubGlobal('ResizeObserver', FakeResizeObserver);
    localStorage.clear();
  });
  afterEach(cleanup);

  it('names the service, not the stand-in tool', () => {
    const turn: NannosUIMessage = {
      id: 'msg-1',
      role: 'assistant',
      parts: [
        {
          type: 'data-auth-required',
          id: 'auth-x',
          data: { authUrl: `${window.location.origin}${CONNECT}`, tool: '', service: 'Demo OAuth (local)' },
        } as NannosUIMessage['parts'][number],
      ],
    };
    mount([turn], vi.fn());
    expect(document.body.textContent).toContain('Nannos needs your permission to use Demo OAuth (local).');
  });
});
