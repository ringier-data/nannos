import { Link } from 'react-router';
import { AlertTriangle, Info } from 'lucide-react';
import type { AccessGap, GroupAccess } from './groupAccess';
import type { ServerLabeller } from './toolSetDraft';

function describe(gap: AccessGap, label: ServerLabeller): string {
  const server = label(gap.server);
  if (gap.kind === 'no_grant') return `${server}: no access granted`;
  if (gap.kind === 'partial_grant') {
    return gap.missing > 0
      ? `${server}: ${gap.missing} of the set's tools are not in its grant`
      : `${server}: granted for some tools only, the set takes all`;
  }
  return `${server}: not granted to this group`;
}

/**
 * For each assigned group, the servers of the set that the group was not granted: the one
 * thing an administrator can get wrong here without noticing. `access` comes from
 * `useGroupAccess` (the page reads it once, for the header too). Shows nothing while there
 * is nothing to say (no group, nothing readable yet, or no gap).
 */
export function GroupAccessCheck({ access, label }: { access: readonly GroupAccess[]; label: ServerLabeller }) {
  const withGaps = access.filter((group) => group.gaps.length > 0);
  const unchecked = access.filter((group) => group.unchecked);
  if (withGaps.length === 0 && unchecked.length === 0) return null;

  return (
    <div className="space-y-2" data-testid="group-access-check">
      {withGaps.map((group) => {
        const certain = group.gaps.some((gap) => gap.kind !== 'not_granted_at_gateway');
        return (
          <div
            key={group.id}
            className={
              certain
                ? 'rounded-md border border-amber-500/50 bg-amber-500/10 p-3 text-sm'
                : 'rounded-md border p-3 text-sm'
            }
          >
            <div className="flex items-start gap-2">
              {certain ? (
                <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-amber-600" />
              ) : (
                <Info className="mt-0.5 h-4 w-4 shrink-0 text-muted-foreground" />
              )}
              <div className="min-w-0 space-y-1">
                <p className="font-medium">
                  {group.name} was not granted everything this set names
                </p>
                <ul className="list-disc pl-5 text-muted-foreground">
                  {group.gaps.map((gap) => (
                    <li key={gap.server}>{describe(gap, label)}</li>
                  ))}
                </ul>
                <p className="text-xs text-muted-foreground">
                  {certain
                    ? 'Its members will not see those tools in this set.'
                    : 'Its members see those tools only if they have them another way (another group, or a server open to everyone).'}{' '}
                  <Link to={`/app/admin/groups/${group.id}`} className="underline">
                    Open the group's access
                  </Link>
                </p>
              </div>
            </div>
          </div>
        );
      })}
      {unchecked.length > 0 && (
        <p className="text-xs text-muted-foreground">
          Could not read the gateway's grants for {unchecked.map((group) => group.name).join(', ')}; their
          access to its servers is not checked here.
        </p>
      )}
    </div>
  );
}
