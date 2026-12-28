import { describe, expect, it } from 'vitest';
import { CHAT_PATH, consolePageContext } from './consolePageContext';

const user = { isAdmin: false, adminMode: false };

describe('consolePageContext', () => {
  it('names the page the assistant sits beside', () => {
    expect(consolePageContext('/app/scheduler/7', '#runs', 'Scheduler', user)).toEqual({
      key: '/app/scheduler/7#runs',
      title: 'Scheduler',
    });
  });

  it('tells an admin whether admin mode is on', () => {
    expect(consolePageContext('/app/admin/users', '', 'Users', { isAdmin: true, adminMode: false })).toEqual({
      key: '/app/admin/users',
      title: 'Users',
      view: { admin_mode: 'off' },
    });
  });

  it('sends nothing from the main chat, where the page is the chat itself', () => {
    expect(consolePageContext(CHAT_PATH, '', 'Chat', { isAdmin: true, adminMode: true })).toBeNull();
  });

  it('still describes pages under the chat path prefix that are not the chat', () => {
    expect(consolePageContext('/app/chatbots', '', undefined, user)).toEqual({ key: '/app/chatbots' });
  });
});
