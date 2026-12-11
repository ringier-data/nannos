/**
 * Pure helpers for the admin "Audit Logs" page, read through `GET /api/v1/admin/audit-logs`
 * and its `/facets`.
 */
import type { AuditAction, AuditEntityType, AuditLog } from '@/api/generated';
import { defineFilters, type FilterKeyOf } from '@/lib/filterBar';
import { shortId } from '@/lib/urlFilters';

/**
 * The filters the page keeps in its URL; each is a query parameter of the list API. The entity
 * id has no control of its own (it is set from a row or through "Add filter" and shown as a
 * chip); it belongs to its type, so it is edited with it, and another type clears it.
 */
export const AUDIT_FILTERS = defineFilters([
  { key: 'search', label: 'Search', kind: 'text', placement: 'bar', placeholder: 'Search actor or entity ID...', width: 'w-[240px]' },
  { key: 'entity_type', label: 'Entity type', kind: 'select', placement: 'bar', placeholder: 'All types', clears: ['entity_id'], width: 'w-[220px]' },
  { key: 'action', label: 'Action', kind: 'select', placement: 'bar', placeholder: 'All actions', width: 'w-[200px]' },
  { key: 'actor', label: 'Actor', kind: 'user', placement: 'bar', placeholder: 'All actors', width: 'w-[220px]' },
  { key: 'from_date', label: 'From', kind: 'datetime', placement: 'bar' },
  { key: 'to_date', label: 'To', kind: 'datetime', placement: 'bar' },
  {
    key: 'entity_id',
    label: 'Entity ID',
    kind: 'id',
    placement: 'chip',
    mono: true,
    placeholder: 'An entity ID, or "GET /api/v1/…"',
    editWith: 'entity_type',
    chipName: (filters) => (filters.entity_type ? entityTypeLabel(filters.entity_type) : 'Entity'),
  },
]);

export type AuditFilterKey = FilterKeyOf<typeof AUDIT_FILTERS>;

export const { filtersFromParams, withFilter, withoutFilters, withEdits } = AUDIT_FILTERS;

export type BadgeVariant = 'default' | 'secondary' | 'destructive' | 'outline';

export const actionColors: Record<AuditAction, BadgeVariant> = {
  create: 'default',
  update: 'secondary',
  delete: 'destructive',
  approve: 'default',
  reject: 'destructive',
  assign: 'secondary',
  unassign: 'outline',
  admin_mode_activated: 'default',
  submit_for_approval: 'secondary',
  activate: 'default',
  deactivate: 'outline',
  set_default: 'secondary',
  revert: 'outline',
  permission_update: 'secondary',
  impersonation_start: 'default',
  impersonation_end: 'outline',
  revoke: 'destructive',
  suspend: 'destructive',
  unsuspend: 'default',
  subscribe: 'default',
  unsubscribe: 'outline',
  reset_overrides: 'secondary',
  connect: 'default',
  disconnect: 'outline',
  token_read: 'secondary',
  token_issue: 'secondary',
  rotate: 'secondary',
  tool_call: 'secondary',
  read: 'outline',
};

export const entityTypeLabels: Record<AuditEntityType, string> = {
  user: 'User',
  group: 'Group',
  sub_agent: 'Sub-Agent',
  session: 'Session',
  secret: 'Secret',
  rate_card: 'Rate Card',
  scheduled_job: 'Scheduled Job',
  scheduled_job_subscription: 'Scheduled Job Subscription',
  delivery_channel: 'Delivery Channel',
  catalog: 'Catalog',
  bug_report: 'Bug Report',
  scim_token: 'SCIM Token',
  outbound_scim_endpoint: 'Outbound SCIM Endpoint',
  skill: 'Skill',
  tool_risk_score: 'Tool Risk Score',
  model_default: 'Model Default',
  budget_setting: 'Budget Setting',
  voice_session: 'Voice Session',
  broker_client: 'Broker Client',
  connection_server: 'Connection Server',
  user_connection: 'User Connection',
  tool_server_grant: 'Tool Server Grant',
  gateway_key: 'Tool Gateway Key',
  mcp_content_logging: 'MCP Content Logging',
  front_door_profile: 'Front Door Profile (retired)',
  front_door_client: 'Front Door Client',
  service_account: 'Service Account',
  resource_grant: 'Resource Grant',
  api_request: 'API Request',
};

/** Actions whose value does not read as a label once spaced out. */
const ACTION_LABELS: Partial<Record<AuditAction, string>> = {
  token_issue: 'Token issued',
};

/** "submit_for_approval" → "Submit for approval". */
export function actionLabel(action: string): string {
  return ACTION_LABELS[action as AuditAction] ?? action.charAt(0).toUpperCase() + action.slice(1).replace(/_/g, ' ');
}

/** Whether an entry records a change (before and/or after), not just the facts of an event. */
export function recordsChange(changes: Record<string, unknown> | undefined): boolean {
  return !!changes && ('before' in changes || 'after' in changes);
}

/** The display name an entry carries for its entity, when its id alone does not say: a front-door client's name. */
export function entityDisplayName(log: Pick<AuditLog, 'entity_type' | 'changes'>): string | null {
  if (log.entity_type !== 'front_door_client') return null;
  const name = log.changes?.client_name;
  return typeof name === 'string' && name.trim() ? name : null;
}

/** A type's label; the raw value for one this build does not know. */
export function entityTypeLabel(type: string): string {
  return entityTypeLabels[type as AuditEntityType] ?? type;
}

// Every value the API knows, from the maps above (typed against the generated enums, so a new
// type or action is a compile error until it has a label), sorted by label: the filter lists
// when the facets are unavailable.
// A retired type keeps its label (old rows still read) but is not offered: the database enum
// no longer has it, so a filter on it could only come back empty.
const RETIRED_ENTITY_TYPES: ReadonlySet<string> = new Set(['front_door_profile']);
export const ENTITY_TYPE_OPTIONS: ReadonlyArray<readonly [AuditEntityType, string]> = (
  Object.entries(entityTypeLabels) as [AuditEntityType, string][]
)
  .filter(([type]) => !RETIRED_ENTITY_TYPES.has(type))
  .sort((a, b) => a[1].localeCompare(b[1]));
export const ACTION_OPTIONS: ReadonlyArray<readonly [AuditAction, string]> = (Object.keys(actionColors) as AuditAction[])
  .map((a) => [a, actionLabel(a)] as const)
  .sort((a, b) => a[1].localeCompare(b[1]));

/** Who acted, for a cell: their name, else e-mail, else the start of their subject. */
export function actorLabel(log: Pick<AuditLog, 'actor_sub' | 'actor_name' | 'actor_email'>): string {
  return log.actor_name || log.actor_email || shortId(log.actor_sub, 20);
}

/** An `api_request` entry's entity id, `"DELETE /api/v1/admin/service-accounts/7"`, split; null otherwise. */
export function parseApiRequest(entityId: string): { method: string; path: string } | null {
  const match = /^([A-Z]+) (\/\S*)$/.exec(entityId);
  return match ? { method: match[1], path: match[2] } : null;
}

/** The service account (its client id) an `api_request` entry records, if any. */
export function apiRequestServiceAccount(changes: Record<string, unknown> | undefined): string | null {
  const value = changes?.service_account;
  return typeof value === 'string' && value ? value : null;
}

export interface EntityLink {
  to: string;
  label: string;
}

/** Console pages that list (and administer) every entity of a type; no page per entity. */
const LIST_PAGES: Partial<Record<AuditEntityType, EntityLink>> = {
  service_account: { to: '/app/admin/service-accounts', label: 'Open service accounts' },
  scim_token: { to: '/app/admin/scim-tokens', label: 'Open SCIM tokens' },
  outbound_scim_endpoint: { to: '/app/admin/outbound-scim', label: 'Open outbound SCIM' },
  broker_client: { to: '/app/admin/broker-clients', label: 'Open broker clients' },
  rate_card: { to: '/app/admin/rate-cards', label: 'Open rate cards' },
  tool_risk_score: { to: '/app/admin/tool-risk-scores', label: 'Open tool risk scores' },
  budget_setting: { to: '/app/admin/budget-guard', label: 'Open Budget Guard' },
  bug_report: { to: '/app/admin/bug-reports', label: 'Open bug reports' },
  model_default: { to: '/app/admin/model-gateway', label: 'Open model gateway' },
};

/** Where the console shows an entry's entity: its own page when it has one, else its type's list page. */
export function entityLink(type: AuditEntityType, id: string): EntityLink | null {
  if (!id) return null;
  const encoded = encodeURIComponent(id);
  switch (type) {
    case 'user':
      return { to: `/app/admin/users/${encoded}`, label: 'Open user' };
    case 'group':
      return { to: `/app/admin/groups/${encoded}`, label: 'Open group' };
    case 'sub_agent':
      return { to: `/app/subagents/${encoded}`, label: 'Open sub-agent' };
    case 'mcp_content_logging':
      // Its entity id is the server's name.
      return { to: `/app/admin/mcp-servers/${encoded}`, label: 'Open MCP server' };
    default:
      return LIST_PAGES[type] ?? null;
  }
}

export function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

/**
 * What an entry changed, for a compact cell: the fields of a before/after diff (both sides,
 * so a deletion counts its fields), a scalar before/after as its new value, else the
 * recorded keys.
 */
export function changeSummary(changes: Record<string, unknown> | undefined): { count: number; labels: string[] } {
  if (!changes || Object.keys(changes).length === 0) return { count: 0, labels: [] };
  if ('before' in changes || 'after' in changes) {
    const { before, after } = changes;
    if (!isPlainObject(before) && !isPlainObject(after)) {
      const value = after ?? before;
      return { count: 1, labels: [typeof value === 'object' ? JSON.stringify(value) : String(value)] };
    }
    const keys = new Set([
      ...Object.keys(isPlainObject(before) ? before : {}),
      ...Object.keys(isPlainObject(after) ? after : {}),
    ]);
    return { count: keys.size, labels: [...keys] };
  }
  const keys = Object.keys(changes);
  return { count: keys.length, labels: keys };
}

/**
 * A before/after diff's fields, split: `shown` changed (or exist on one side only), `unchanged`
 * hold the same value on both sides. An update that changed nothing has no `shown` fields.
 */
export function splitDiffFields(
  before: Record<string, unknown>,
  after: Record<string, unknown>
): { shown: string[]; unchanged: string[] } {
  const keys = Array.from(new Set([...Object.keys(before), ...Object.keys(after)]));
  const same = (key: string) =>
    key in before && key in after && JSON.stringify(before[key]) === JSON.stringify(after[key]);
  return { shown: keys.filter((key) => !same(key)), unchanged: keys.filter(same) };
}
