import type { GatewayMcpServer } from '@/api/generated';
import {
  deleteToolGrantApiV1AdminGroupsGroupIdToolGrantsServerDelete,
  putToolGrantApiV1AdminGroupsGroupIdToolGrantsServerPut,
} from '@/api/generated';
import { formatApiError } from '@/api/scheduler';

export interface GrantDraft {
  name: string;
  /** null: all tools, including ones added later. */
  tools: string[] | null;
  memberCount?: number;
}

/** Grants by group id. */
export type GrantDrafts = Record<number, GrantDraft>;

/** The server's current grants as drafts. */
export function draftsOf(server: Pick<GatewayMcpServer, 'grants'> | null | undefined): GrantDrafts {
  const drafts: GrantDrafts = {};
  for (const g of server?.grants ?? []) {
    drafts[g.group_id] = { name: g.group_name ?? `#${g.group_id}`, tools: g.tools ?? null, memberCount: g.member_count };
  }
  return drafts;
}

function sameTools(a: string[] | null, b: string[] | null): boolean {
  if (a === null || b === null) return a === b;
  return a.length === b.length && [...a].sort().join('\n') === [...b].sort().join('\n');
}

export interface GrantChangeResult {
  group: string;
  action: 'granted' | 'changed' | 'removed';
  error?: string;
}

/**
 * Write the difference between two sets of grants, one grant at a time through the
 * per-grant routes (never a replace-all): what was added or changed is PUT, what was
 * dropped is DELETEd. Every change is attempted; the results say which failed.
 */
export async function applyGrantChanges(
  server: string,
  before: GrantDrafts,
  after: GrantDrafts,
): Promise<GrantChangeResult[]> {
  const results: GrantChangeResult[] = [];
  for (const [id, draft] of Object.entries(after)) {
    const old = before[Number(id)];
    if (old && sameTools(old.tools, draft.tools)) continue;
    try {
      await putToolGrantApiV1AdminGroupsGroupIdToolGrantsServerPut({
        path: { group_id: Number(id), server },
        body: { tools: draft.tools },
        throwOnError: true,
      });
      results.push({ group: draft.name, action: old ? 'changed' : 'granted' });
    } catch (error) {
      results.push({ group: draft.name, action: old ? 'changed' : 'granted', error: formatApiError(error) });
    }
  }
  for (const [id, draft] of Object.entries(before)) {
    if (after[Number(id)]) continue;
    try {
      await deleteToolGrantApiV1AdminGroupsGroupIdToolGrantsServerDelete({
        path: { group_id: Number(id), server },
        throwOnError: true,
      });
      results.push({ group: draft.name, action: 'removed' });
    } catch (error) {
      results.push({ group: draft.name, action: 'removed', error: formatApiError(error) });
    }
  }
  return results;
}

/** A draft that grants chosen tools must choose at least one. */
export function draftsProblem(drafts: GrantDrafts): string | null {
  const empty = Object.values(drafts).find((d) => d.tools !== null && d.tools.length === 0);
  return empty ? `${empty.name}: choose at least one tool, or give it all tools` : null;
}
