import { CopyButton } from './CopyButton';

/**
 * The redirect URI a provider's OAuth app must allow for this server, from the backend's
 * template — the one source; the browser never builds it. Shown once the name is set.
 */
export function RedirectUri({ template, name }: { template: string; name: string }) {
  if (!template) return null;
  if (!name) return <p className="text-xs text-muted-foreground">Set the server's name first: the redirect URI uses it.</p>;
  const uri = template.replace('{name}', name);
  return (
    <div className="flex items-center gap-2">
      <code className="min-w-0 flex-1 break-all rounded bg-muted px-2 py-1 text-xs" data-testid="redirect-uri">
        {uri}
      </code>
      <CopyButton text={uri} />
    </div>
  );
}
