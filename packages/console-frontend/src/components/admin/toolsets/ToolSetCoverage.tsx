import { Link } from 'react-router';
import { AlertTriangle } from 'lucide-react';
import { Badge } from '@/components/ui/badge';
import type { Coverage } from './toolSetDraft';

const AMBER_OUTLINE = 'border-amber-500 text-amber-700';

/**
 * What a set covers, at a glance: a chip per server (a whole server in amber, "GitHub ·
 * all tools"; picked tools as "CRM · 12"), at most `max`, then "+N more". With `summary`,
 * the totals underneath; with `staleHref`, the "N not found" badge links there.
 */
export function ToolSetCoverage({
  coverage,
  max = 3,
  summary = true,
  staleHref,
}: {
  coverage: Coverage;
  max?: number;
  summary?: boolean;
  staleHref?: string;
}) {
  const shown = coverage.servers.slice(0, max);
  const rest = coverage.servers.slice(max);
  const describe = (s: Coverage['servers'][number]) => (s.whole ? `${s.label} · all tools` : `${s.label} · ${s.count}`);
  const stale =
    coverage.staleCount && coverage.staleCount > 0 ? (
      <Badge
        variant="outline"
        className={AMBER_OUTLINE}
        title="Not found in your own tool list: removed or renamed, or tools you don't have yourself"
      >
        <AlertTriangle className="mr-1 h-3 w-3" />
        {coverage.staleCount} not found
      </Badge>
    ) : null;

  return (
    <div className="space-y-1" data-testid="tool-set-coverage">
      {coverage.servers.length > 0 && (
        <div className="flex flex-wrap gap-1" title={coverage.servers.map(describe).join('\n')}>
          {shown.map((server) => (
            <Badge
              key={server.server}
              variant={server.whole ? 'outline' : 'secondary'}
              className={server.whole ? AMBER_OUTLINE : undefined}
            >
              {describe(server)}
            </Badge>
          ))}
          {rest.length > 0 && <Badge variant="outline">+{rest.length} more</Badge>}
        </div>
      )}
      {(summary || stale) && (
        <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
          {summary && <span>{coverage.summary}</span>}
          {stale && (staleHref ? <Link to={staleHref}>{stale}</Link> : stale)}
        </div>
      )}
    </div>
  );
}
