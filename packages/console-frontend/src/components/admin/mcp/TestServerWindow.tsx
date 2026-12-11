import { useMemo, useState } from 'react';
import { AlertTriangle, CheckCircle2, ExternalLink, Loader2, Search, XCircle } from 'lucide-react';
import type { GatewayMcpServer, GatewayMcpServerTestResult } from '@/api/generated';
import { Alert, AlertDescription } from '@/components/ui/alert';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { ScrollArea } from '@/components/ui/scroll-area';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { CopyButton } from './CopyButton';
import { hasNoAccess, serverLabel, serverLabelWithSlug } from './access';

/**
 * Test a server: list its tools through the gateway. A persistent window — only the admin
 * closes it. It says plainly that listing is not access: a server no group is granted lists
 * fine here and still appears for nobody.
 */
export function TestServerWindow({
  server,
  result,
  error,
  running,
  onRunAgain,
  onClose,
  onGrantAccess,
  moving = false,
}: {
  server: GatewayMcpServer | null;
  /** Gatana serves the name too: no grant here still leaves Gatana's copy in use. */
  moving?: boolean;
  result: GatewayMcpServerTestResult | null;
  error: string | null;
  running: boolean;
  onRunAgain: () => void;
  onClose: () => void;
  /** Where "Grant access" goes; omitted, the banner names the fix without a button. */
  onGrantAccess?: () => void;
}) {
  const [query, setQuery] = useState('');
  const tools = useMemo(() => result?.tools ?? [], [result]);
  const shown = useMemo(() => {
    const q = query.trim().toLowerCase();
    return q
      ? tools.filter((t) => t.name.toLowerCase().includes(q) || (t.description ?? '').toLowerCase().includes(q))
      : tools;
  }, [tools, query]);
  const name = server ? serverLabel(server) : '';
  const grants = server?.grants ?? [];

  return (
    <Dialog open={!!server} onOpenChange={(open) => !open && !running && onClose()}>
      <DialogContent className="sm:max-w-2xl">
        <DialogHeader>
          <DialogTitle>Test {server ? serverLabelWithSlug(server) : ''}</DialogTitle>
          <DialogDescription>
            Lists the server's tools through the gateway. It doesn't check who has access.
          </DialogDescription>
        </DialogHeader>
        <div className="space-y-3 py-2 min-h-24">
          {running && (
            <div className="flex items-center gap-2 text-sm text-muted-foreground">
              <Loader2 className="h-4 w-4 animate-spin" />
              Listing tools…
            </div>
          )}
          {error && (
            <Alert variant="destructive">
              <AlertDescription>{error}</AlertDescription>
            </Alert>
          )}
          {result && !result.ok && (
            <div className="space-y-2">
              <div className="flex items-center gap-2 text-sm">
                <XCircle className="h-4 w-4 text-destructive" />
                {result.needs_login
                  ? `Connect your own ${name} account to test it. It opens in a new tab; come back and press Run again.`
                  : result.error}
              </div>
              {result.needs_login && result.connect_url && (
                <Button asChild variant="outline" size="sm">
                  <a href={result.connect_url} target="_blank" rel="noreferrer">
                    Connect your account
                    <ExternalLink className="h-3 w-3 ml-2" />
                  </a>
                </Button>
              )}
            </div>
          )}
          {result?.ok && server && (
            <div className="space-y-3">
              <div className="flex items-center gap-2 text-sm">
                <CheckCircle2 className="h-4 w-4 text-green-600" />
                {tools.length} tool{tools.length === 1 ? '' : 's'} in {result.elapsed_ms} ms
                {server.auth === 'user_login' ? ` — listed with your own ${name} sign-in` : ''}
              </div>
              {hasNoAccess(server, moving) ? (
                <Alert className="border-amber-500/50 bg-amber-500/10" data-testid="test-no-access">
                  <AlertTriangle className="h-4 w-4 text-amber-600" />
                  <AlertDescription className="flex flex-wrap items-center justify-between gap-2">
                    <span>
                      No group is granted {name}, so nobody sees these tools in chat or jobs — administrators
                      included.
                    </span>
                    {onGrantAccess && (
                      <Button size="sm" variant="outline" onClick={onGrantAccess}>
                        Grant access
                      </Button>
                    )}
                  </AlertDescription>
                </Alert>
              ) : (
                <p className="text-xs text-muted-foreground">
                  Used by {grants.length} group{grants.length === 1 ? '' : 's'}:{' '}
                  {grants
                    .map((g) => `${g.group_name ?? `#${g.group_id}`}${g.tools ? ` (${g.tools.length} tools)` : ''}`)
                    .join(', ')}
                </p>
              )}
              <div className="flex items-center gap-2">
                <div className="relative flex-1">
                  <Search className="absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-muted-foreground" />
                  <Input
                    className="h-8 pl-8 text-sm"
                    placeholder="Filter tools…"
                    value={query}
                    onChange={(e) => setQuery(e.target.value)}
                    aria-label="Filter tools"
                  />
                </div>
                <CopyButton text={tools.map((t) => t.name).join('\n')} label="Copy names" className="h-8 text-xs" />
              </div>
              <ScrollArea className="h-80 rounded-md border [&_[data-slot=scroll-area-viewport]>div]:!block">
                <ul className="divide-y">
                  {shown.map((tool) => (
                    <li key={tool.name} className="px-3 py-1.5">
                      <code className="text-xs">{tool.name}</code>
                      {tool.description && (
                        <span className="block line-clamp-2 break-words text-xs text-muted-foreground" title={tool.description}>
                          {tool.description}
                        </span>
                      )}
                    </li>
                  ))}
                  {shown.length === 0 && (
                    <li className="p-3 text-xs text-muted-foreground">
                      {tools.length === 0 ? 'The server lists no tools.' : 'No tool matches.'}
                    </li>
                  )}
                </ul>
              </ScrollArea>
            </div>
          )}
        </div>
        <DialogFooter>
          {server && !running && (
            <Button variant="outline" onClick={onRunAgain}>
              Run again
            </Button>
          )}
          <Button onClick={onClose} disabled={running}>
            Close
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
