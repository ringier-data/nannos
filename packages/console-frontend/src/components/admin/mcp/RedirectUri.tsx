import { CopyButton } from './CopyButton';

/**
 * The redirect URI a provider's OAuth app must allow for this server, as the backend gives
 * it — the browser never builds it. Keyed on an id fixed when the server's sign-in is set up,
 * never on its name: a server that already has a sign-in shows its own; a new one shows the
 * URI the console reserved for it (`useReservedRedirectUri`) and sends that id with it.
 */
export function RedirectUri({ uri }: { uri: string | null }) {
  if (!uri) return <p className="text-xs text-muted-foreground">Preparing the redirect URI…</p>;
  return (
    <div className="flex items-center gap-2">
      <code className="min-w-0 flex-1 break-all rounded bg-muted px-2 py-1 text-xs" data-testid="redirect-uri">
        {uri}
      </code>
      <CopyButton text={uri} />
    </div>
  );
}
