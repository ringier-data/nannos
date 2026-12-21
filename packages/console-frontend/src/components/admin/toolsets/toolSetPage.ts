import { groupEntriesByServer } from '@/lib/mcpTools';
import type { GroupAccess } from './groupAccess';

/**
 * What the tool set page says about a draft, as plain strings and sets: the tab labels,
 * the header's one-line access result, which groups are not saved yet, and which servers
 * stay under "In this set" while the set is edited.
 */

function plural(n: number, one: string, many: string): string {
  return `${n} ${n === 1 ? one : many}`;
}

/** "Tools · 9 + 1 server", "Tools · 9", "Tools · 2 servers", "Tools · 0". */
export function toolsTabLabel(toolCount: number, wholeServers: number): string {
  if (toolCount === 0 && wholeServers === 0) return 'Tools · 0';
  const parts: string[] = [];
  if (toolCount > 0) parts.push(String(toolCount));
  if (wholeServers > 0) parts.push(plural(wholeServers, 'server', 'servers'));
  return `Tools · ${parts.join(' + ')}`;
}

export function groupsTabLabel(groupCount: number): string {
  return `Groups · ${groupCount}`;
}

/**
 * The header's one line about the group access check, or `null` when there is nothing to
 * say. "lacks" where at least one gap is certain (a server whose access the console
 * manages); "may lack" where every gap is a hint (a server of an outside gateway).
 */
export function accessSummary(access: readonly GroupAccess[]): { text: string; certain: boolean } | null {
  const withGaps = access.filter((group) => group.gaps.length > 0);
  if (withGaps.length === 0) return null;
  const certain = withGaps.filter((group) => group.gaps.some((gap) => gap.kind !== 'not_granted_at_gateway'));
  if (certain.length > 0) {
    return {
      text: `${plural(certain.length, 'group lacks', 'groups lack')} some of these tools`,
      certain: true,
    };
  }
  return {
    text: `${plural(withGaps.length, 'group', 'groups')} may lack some of these tools`,
    certain: false,
  };
}

/** The ids of the draft's groups that the saved set does not have yet. */
export function unsavedGroupIds(
  saved: readonly { id: number }[],
  draft: readonly { id: number }[],
): Set<number> {
  const savedIds = new Set(saved.map((group) => group.id));
  return new Set(draft.filter((group) => !savedIds.has(group.id)).map((group) => group.id));
}

/** The servers a list of entries names anything of. */
export function serversOf(entries: readonly string[]): string[] {
  return groupEntriesByServer(entries).map((group) => group.server);
}

/**
 * The servers that stay under "In this set" while the set is edited: those the saved set
 * names, and every server touched since (`touched`). Unticking a server's last tool must
 * not make its row jump to "Other servers" or vanish under the cursor; rows regroup only
 * when the saved set is loaded again.
 */
export function pinnedServers(savedEntries: readonly string[], touched: ReadonlySet<string>): Set<string> {
  return new Set([...serversOf(savedEntries), ...touched]);
}

/**
 * `touched` with the servers whose entries differ between two drafts added. The same set
 * is returned when nothing new was touched, so state holding it does not change.
 */
export function withTouched(
  touched: ReadonlySet<string>,
  before: readonly string[],
  after: readonly string[],
): ReadonlySet<string> {
  const was = new Map(groupEntriesByServer(before).map((group) => [group.server, group]));
  const now = new Map(groupEntriesByServer(after).map((group) => [group.server, group]));
  const added: string[] = [];
  for (const server of new Set([...was.keys(), ...now.keys()])) {
    if (touched.has(server)) continue;
    const a = was.get(server);
    const b = now.get(server);
    const same =
      a !== undefined &&
      b !== undefined &&
      a.whole === b.whole &&
      a.tools.length === b.tools.length &&
      a.tools.every((tool) => b.tools.includes(tool));
    if (!same) added.push(server);
  }
  return added.length === 0 ? touched : new Set([...touched, ...added]);
}

export type RailGroup = 'in_set' | 'other';

/** Where a listed server's row goes in the rail. */
export function railGroup(server: string, inDraft: boolean, pinned: ReadonlySet<string>): RailGroup {
  return inDraft || pinned.has(server) ? 'in_set' : 'other';
}
