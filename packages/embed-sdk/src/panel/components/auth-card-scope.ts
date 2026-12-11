import { createContext } from 'react';

/**
 * Where an authorization card sits: its conversation, and whether it is the OPEN one — the
 * turn's last message, the turn paused on it. Only an open card resumes the turn by itself
 * once the user is connected; an older card in the history just shows that the connection
 * is there now. Null for a card rendered outside a thread (it then never resumes by itself).
 */
export interface AuthCardScope {
  conversationId: string;
  open: boolean;
}

export const AuthCardScopeContext = createContext<AuthCardScope | null>(null);

/** The server slug a connect link names (`…/api/v1/connections/<slug>/authorize`), if any. */
export function serverOfAuthUrl(authUrl: string | undefined): string | undefined {
  if (!authUrl) return undefined;
  try {
    const path = new URL(authUrl, 'http://placeholder.invalid').pathname;
    const match = /\/api\/v1\/connections\/([^/]+)\/authorize\/?$/.exec(path);
    return match ? decodeURIComponent(match[1]) : undefined;
  } catch {
    return undefined;
  }
}

/**
 * The connect link with this page as the place to come back to, when the link is on this
 * page's own origin (the console): the console accepts only its own pages there
 * (`return_to`, validated server-side), so the user lands back in this conversation.
 * Any other link — an embedding host, a gateway's own sign-in — is left as it is.
 */
export function withReturnTo(authUrl: string, location: Pick<Location, 'origin' | 'pathname' | 'search' | 'hash'>): string {
  try {
    const url = new URL(authUrl, location.origin);
    if (url.origin !== location.origin || serverOfAuthUrl(url.toString()) === undefined) return authUrl;
    if (url.searchParams.has('return_to')) return authUrl;
    const here = new URLSearchParams(location.search);
    // The marks a previous connect left on this page are not part of where it is.
    for (const key of ['connection', 'connection_status', 'connection_error']) here.delete(key);
    const query = here.toString();
    url.searchParams.set('return_to', `${location.pathname}${query ? `?${query}` : ''}${location.hash}`);
    return url.toString();
  } catch {
    return authUrl;
  }
}

/**
 * Claim the resume of one paused turn, once across this browser's windows: every window
 * showing the card learns of the connection, and only the first to claim it sends the
 * "continue". Web Locks serialise the check-and-set where the browser has them.
 */
const CLAIM_FRESH_MS = 120_000;

export async function claimOnce(key: string): Promise<boolean> {
  const mark = (): boolean => {
    try {
      const claimed = Number(localStorage.getItem(key) ?? 0);
      // A claim is fresh for two minutes: the windows that learn of one connection race
      // within seconds, while the same server pausing the same conversation again later
      // is a new pause to resume.
      if (claimed && Date.now() - claimed < CLAIM_FRESH_MS) return false;
      localStorage.setItem(key, String(Date.now()));
      return true;
    } catch {
      return true; // no storage: this window is the only one that can know
    }
  };
  const locks = typeof navigator !== 'undefined' ? navigator.locks : undefined;
  if (locks?.request) {
    try {
      return await locks.request(key, () => mark());
    } catch {
      return mark();
    }
  }
  return mark();
}
