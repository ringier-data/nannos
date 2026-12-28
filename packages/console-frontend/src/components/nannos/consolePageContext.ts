import type { NannosPageContext } from '@nannos/embed-sdk';

/** The console's main chat: the orchestrator's own surface, not a page the assistant sits beside. */
export const CHAT_PATH = '/app/chat';

/**
 * What the console tells the assistant about the page the user is on, or null on the
 * main chat page. There the "page" is the chat itself: telling the model so says nothing,
 * and its `Page` object would offer a refresh of the chat. Page context is for an
 * assistant beside something (the dock over a job, a tool set, a form).
 *
 * Admin pages need admin mode on; without it in view the agent navigated to one,
 * the route guard bounced the user to Settings, and only then did it explain.
 */
export function consolePageContext(
  pathname: string,
  hash: string,
  title: string | undefined,
  admin: { isAdmin: boolean; adminMode: boolean }
): NannosPageContext | null {
  if (pathname === CHAT_PATH) return null;
  return {
    key: `${pathname}${hash}`,
    ...(title ? { title } : {}),
    ...(admin.isAdmin ? { view: { admin_mode: admin.adminMode ? 'on' : 'off' } } : {}),
  };
}
