import { Fragment, useState, type MouseEvent } from 'react';
import { Link, useSearchParams } from 'react-router';
import { keepPreviousData, useInfiniteQuery, useQuery } from '@tanstack/react-query';
import { Calendar, ChevronDown, ChevronRight, CloudOff, ExternalLink, Loader2, RefreshCw, Search, X } from 'lucide-react';
import { listAuditLogsApiV1AdminAuditLogsGet } from '@/api/generated/sdk.gen';
import {
  auditLogFacetsApiV1AdminAuditLogsFacetsGetOptions,
  listAuditLogsApiV1AdminAuditLogsGetQueryKey,
} from '@/api/generated/@tanstack/react-query.gen';
import type { AuditAction, AuditEntityType, AuditLog, ListAuditLogsApiV1AdminAuditLogsGetData } from '@/api/generated';
import { httpStatusOf } from '@/api/setupClient';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';
import { TableRowsSkeleton } from '@/components/skeletons';
import { EmptyState, TableEmptyRow } from '@/components/EmptyState';
import { AuditDiffViewer } from '@/components/admin/AuditDiffViewer';
import { CopyButton } from '@/components/admin/mcp/CopyButton';
import { Field, IdField } from '@/components/admin/DetailFields';
import { FilterLink } from '@/components/admin/FilterLink';
import { UserFilter } from '@/components/admin/UserFilter';
import { useDebouncedValue } from '@/hooks/use-debounced-value';
import { cn, getErrorMessage } from '@/lib/utils';
import {
  ACTION_OPTIONS,
  ENTITY_TYPE_OPTIONS,
  actionColors,
  actionLabel,
  actorLabel,
  apiRequestServiceAccount,
  changeSummary,
  entityLink,
  entityTypeLabel,
  entityTypeLabels,
  filtersFromParams,
  parseApiRequest,
  withFilter,
  withoutFilters,
  type AuditFilterKey,
} from '@/lib/auditLog';
import { isoToLocalInput, localInputToIso, shortId } from '@/lib/urlFilters';

const PAGE_SIZE = 50;
const COLUMNS = 7;
const ALL = 'all';
const SERVICE_ACCOUNTS_PAGE = '/app/admin/service-accounts';

type AuditQuery = NonNullable<ListAuditLogsApiV1AdminAuditLogsGetData['query']>;
type OnFilter = (key: AuditFilterKey, value: string) => void;

function isEntityType(value: string | undefined): value is AuditEntityType {
  return !!value && Object.hasOwn(entityTypeLabels, value);
}

function isAction(value: string | undefined): value is AuditAction {
  return !!value && Object.hasOwn(actionColors, value);
}

function plural(n: number, one: string, many: string): string {
  return `${n.toLocaleString()} ${n === 1 ? one : many}`;
}

function ServiceAccountBadge() {
  return (
    <Badge variant="outline" className="shrink-0 px-1.5 py-0 text-[10px]">
      service account
    </Badge>
  );
}

/** The icon beside an entity id that opens its console page. */
function EntityCellLink({ log }: { log: AuditLog }) {
  const link = entityLink(log.entity_type, log.entity_id);
  if (!link) return null;
  return (
    <Link
      to={link.to}
      className="shrink-0 text-muted-foreground hover:text-foreground"
      title={link.label}
      aria-label={link.label}
      onClick={(e: MouseEvent) => e.stopPropagation()}
    >
      <ExternalLink className="h-3 w-3" />
    </Link>
  );
}

/** The entity id: an API request as its method and route, anything else as is. */
function EntityId({ log }: { log: AuditLog }) {
  const request = log.entity_type === 'api_request' ? parseApiRequest(log.entity_id) : null;
  if (!request) return <span className="font-mono text-sm">{log.entity_id}</span>;
  return (
    <span className="inline-flex min-w-0 items-center gap-1.5">
      <Badge variant="outline" className="shrink-0 px-1.5 py-0 font-mono text-[10px]">
        {request.method}
      </Badge>
      <span className="truncate font-mono text-xs">{request.path}</span>
    </span>
  );
}

function ChangesCell({ log }: { log: AuditLog }) {
  if (log.entity_type === 'api_request') {
    const status = log.changes?.status;
    const serviceAccount = apiRequestServiceAccount(log.changes);
    return (
      <div className="flex min-w-0 items-center gap-2 text-xs">
        {typeof status === 'number' && (
          <Badge variant={status >= 400 ? 'destructive' : 'secondary'} className="text-xs">
            {status}
          </Badge>
        )}
        {serviceAccount && (
          <span className="truncate font-mono text-muted-foreground" title={`Service account ${serviceAccount}`}>
            {serviceAccount}
          </span>
        )}
      </div>
    );
  }
  const { count, labels } = changeSummary(log.changes);
  if (count === 0) return <span className="text-muted-foreground">—</span>;
  return (
    <div className="flex min-w-0 flex-wrap items-center gap-1">
      {labels.slice(0, 3).map((label) => (
        <Badge key={label} variant="secondary" className="max-w-[160px] truncate text-xs">
          {label}
        </Badge>
      ))}
      {count > 3 && <span className="text-xs text-muted-foreground">+{count - 3} more</span>}
    </div>
  );
}

function EntryDetails({
  log,
  onFilter,
  onEntity,
}: {
  log: AuditLog;
  onFilter: OnFilter;
  onEntity: (log: AuditLog) => void;
}) {
  const link = entityLink(log.entity_type, log.entity_id);
  const request = log.entity_type === 'api_request' ? parseApiRequest(log.entity_id) : null;
  const serviceAccount = log.entity_type === 'api_request' ? apiRequestServiceAccount(log.changes) : null;
  const filterButton = (label: string, onClick: () => void) => (
    <Button type="button" variant="ghost" size="sm" className="h-6 px-2 text-xs" onClick={onClick}>
      {label}
    </Button>
  );
  const linkButton = (to: string, label: string) => (
    <Button asChild variant="ghost" size="sm" className="h-6 px-2 text-xs">
      <Link to={to}>{label}</Link>
    </Button>
  );

  return (
    <div className="space-y-4 py-2">
      <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
        <Field label="Actor">
          <span>{log.actor_name || log.actor_email || <span className="text-muted-foreground">No user record</span>}</span>
          {log.actor_name && log.actor_email && <span className="text-xs text-muted-foreground">{log.actor_email}</span>}
          {log.actor_is_service_account && <ServiceAccountBadge />}
          {filterButton('Only this actor', () => onFilter('actor', log.actor_sub))}
          {log.actor_id && linkButton(`/app/admin/users/${encodeURIComponent(log.actor_id)}`, 'Open user')}
        </Field>
        <IdField label="Actor subject" value={log.actor_sub} />
        <Field label="Time">
          <span>{new Date(log.created_at ?? '').toLocaleString()}</span>
          <span className="font-mono text-xs text-muted-foreground">{log.created_at}</span>
        </Field>
        <Field label="Entity type">
          <span>{entityTypeLabel(log.entity_type)}</span>
          <span className="font-mono text-xs text-muted-foreground">{log.entity_type}</span>
          {filterButton('Only this type', () => onFilter('entity_type', log.entity_type))}
        </Field>
        <IdField
          label="Entity ID"
          value={log.entity_id}
          action={
            <>
              {filterButton('Only this entity', () => onEntity(log))}
              {link && linkButton(link.to, link.label)}
            </>
          }
        />
        <Field label="Action">
          <Badge variant={actionColors[log.action] ?? 'outline'}>{actionLabel(log.action)}</Badge>
          <span className="font-mono text-xs text-muted-foreground">{log.action}</span>
          {filterButton('Only this action', () => onFilter('action', log.action))}
        </Field>
        {request && (
          <Field label="Request">
            <Badge variant="outline" className="font-mono">
              {request.method}
            </Badge>
            <span className="min-w-0 break-all font-mono text-xs">{request.path}</span>
            <CopyButton text={request.path} className="h-6 px-2 text-xs" />
          </Field>
        )}
        {serviceAccount && (
          <IdField
            label="Service account (client ID)"
            value={serviceAccount}
            action={linkButton(SERVICE_ACCOUNTS_PAGE, 'Open service accounts')}
          />
        )}
        <IdField label="Entry ID" value={String(log.id)} />
      </div>
      <Field label="Changes">
        <div className="w-full">
          <AuditDiffViewer changes={log.changes ?? {}} defaultOpen />
        </div>
      </Field>
    </div>
  );
}

export function AuditPage() {
  const [searchParams, setSearchParams] = useSearchParams();
  const filters = filtersFromParams(searchParams);
  const [expanded, setExpanded] = useState<ReadonlySet<number>>(new Set());

  // Typed filters reach the server debounced; the rest (selects, clicks) at once.
  const search = useDebouncedValue((filters.search ?? '').trim());
  const entityType = isEntityType(filters.entity_type) ? filters.entity_type : undefined;
  const action = isAction(filters.action) ? filters.action : undefined;

  const filterQuery = {
    search: search || undefined,
    entity_type: entityType,
    entity_id: filters.entity_id,
    action,
    actor: filters.actor,
    from_date: filters.from_date,
    to_date: filters.to_date,
  };
  const query: AuditQuery = { ...filterQuery, limit: PAGE_SIZE };

  // What the filters can switch to, with counts, and the total; the page works without them.
  const { data: facets } = useQuery({
    ...auditLogFacetsApiV1AdminAuditLogsFacetsGetOptions({ query: filterQuery }),
    placeholderData: keepPreviousData,
    staleTime: 30_000,
    retry: false,
  });

  const {
    data,
    error,
    isError,
    isLoading,
    isFetching,
    isFetchingNextPage,
    isFetchNextPageError,
    isPlaceholderData,
    hasNextPage,
    fetchNextPage,
    refetch,
  } = useInfiniteQuery({
    queryKey: [...listAuditLogsApiV1AdminAuditLogsGetQueryKey({ query }), 'infinite'] as const,
    queryFn: async ({ pageParam, signal }) => {
      const { data: page } = await listAuditLogsApiV1AdminAuditLogsGet({
        query: { ...query, cursor: pageParam ?? undefined },
        signal,
        throwOnError: true,
      });
      return page;
    },
    initialPageParam: null as string | null,
    getNextPageParam: (last) => last.next_cursor ?? undefined,
    placeholderData: keepPreviousData,
    // A refused filter or cursor (4xx) does not change on a retry.
    retry: (failures, err) => {
      const status = httpStatusOf(err);
      return (status === undefined || status >= 500) && failures < 2;
    },
  });

  const items = data?.pages.flatMap((p) => p.items) ?? [];
  const anyFilter = Object.keys(filters).length > 0;

  const update = (next: URLSearchParams, replace = false) => setSearchParams(next, { replace });
  const setFilter = (key: AuditFilterKey, value: string | null | undefined, replace = false) =>
    update(withFilter(searchParams, key, value), replace);
  const onFilter: OnFilter = (key, value) => setFilter(key, value);
  // An entity id belongs to its type: both are set together.
  const onEntity = (log: AuditLog) =>
    update(withFilter(withFilter(searchParams, 'entity_type', log.entity_type), 'entity_id', log.entity_id));

  const toggle = (id: number) =>
    setExpanded((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });

  // Options: the facets (with counts) when loaded, else every known value; always the current one.
  const typeCounts = new Map<string, number>(facets?.entity_types.map((f) => [f.value, f.count]) ?? []);
  const typeOptions: Array<readonly [string, string]> = facets
    ? facets.entity_types.map((f) => [f.value, entityTypeLabel(f.value)] as const)
    : [...ENTITY_TYPE_OPTIONS];
  if (entityType && !typeOptions.some(([v]) => v === entityType)) typeOptions.push([entityType, entityTypeLabel(entityType)]);
  typeOptions.sort((a, b) => a[1].localeCompare(b[1]));

  const actionCounts = new Map<string, number>(facets?.actions.map((f) => [f.value, f.count]) ?? []);
  const actionOptions: Array<readonly [string, string]> = facets
    ? facets.actions.map((f) => [f.value, actionLabel(f.value)] as const)
    : [...ACTION_OPTIONS];
  if (action && !actionOptions.some(([v]) => v === action)) actionOptions.push([action, actionLabel(action)]);
  actionOptions.sort((a, b) => a[1].localeCompare(b[1]));

  const sum = (counts: Map<string, number>) => [...counts.values()].reduce((a, b) => a + b, 0);

  const actorSuggestions = (facets?.actors ?? []).map((a) => ({
    value: a.sub,
    label: a.name || a.email || shortId(a.sub, 20),
    hint: [a.email || a.sub, plural(a.count, 'entry', 'entries'), a.is_service_account ? 'service account' : null]
      .filter(Boolean)
      .join(' · '),
  }));
  const actorRow = filters.actor ? items.find((log) => log.actor_sub === filters.actor) : undefined;
  const actorName =
    actorSuggestions.find((a) => a.value === filters.actor)?.label ?? (actorRow ? actorLabel(actorRow) : null);

  const showSkeleton = isLoading || (isPlaceholderData && items.length === 0);
  const countBadge = (n: number | undefined) =>
    n === undefined ? null : <span className="ml-1 tabular-nums text-muted-foreground">({n.toLocaleString()})</span>;

  return (
    <div className="space-y-6 p-4">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <h1 className="text-2xl font-bold tracking-tight">Audit Logs</h1>
          <p className="text-muted-foreground">Changes and actions across the console, newest first.</p>
        </div>
        <Button variant="outline" size="sm" onClick={() => void refetch()} disabled={isFetching}>
          <RefreshCw className={cn('mr-2 h-4 w-4', isFetching && 'animate-spin')} />
          Refresh
        </Button>
      </div>

      <div className="space-y-3">
        <div className="flex flex-wrap items-center gap-3">
          <div className="relative">
            <Search className="absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" />
            <Input
              placeholder="Search actor or entity ID..."
              value={filters.search ?? ''}
              onChange={(e) => setFilter('search', e.target.value, true)}
              className="w-[240px] pl-9"
            />
          </div>
          <Select
            value={entityType ?? ALL}
            onValueChange={(v) =>
              // One update: an entity id belongs to its type, so another type clears it.
              update(withFilter(withFilter(searchParams, 'entity_type', v === ALL ? null : v), 'entity_id', null))
            }
          >
            <SelectTrigger className="w-[220px]" aria-label="Entity type">
              <SelectValue placeholder="Entity type" />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value={ALL}>
                All types{facets && countBadge(sum(typeCounts))}
              </SelectItem>
              {typeOptions.map(([value, label]) => (
                <SelectItem key={value} value={value}>
                  {label}
                  {facets && countBadge(typeCounts.get(value) ?? 0)}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
          <Select value={action ?? ALL} onValueChange={(v) => setFilter('action', v === ALL ? null : v)}>
            <SelectTrigger className="w-[200px]" aria-label="Action">
              <SelectValue placeholder="Action" />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value={ALL}>
                All actions{facets && countBadge(sum(actionCounts))}
              </SelectItem>
              {actionOptions.map(([value, label]) => (
                <SelectItem key={value} value={value}>
                  {label}
                  {facets && countBadge(actionCounts.get(value) ?? 0)}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
          <UserFilter
            by="sub"
            value={filters.actor ?? ''}
            onChange={(sub) => setFilter('actor', sub)}
            selectedLabel={actorName}
            suggestions={actorSuggestions}
            placeholder="All actors"
            clearLabel="Any actor"
            className="w-[220px]"
          />
          <div className="flex items-center gap-2">
            <Calendar className="h-4 w-4 text-muted-foreground" />
            <Input
              type="datetime-local"
              value={isoToLocalInput(filters.from_date)}
              onChange={(e) => setFilter('from_date', localInputToIso(e.target.value), true)}
              className="w-[200px]"
              aria-label="From"
            />
            <span className="text-muted-foreground">to</span>
            <Input
              type="datetime-local"
              value={isoToLocalInput(filters.to_date)}
              onChange={(e) => setFilter('to_date', localInputToIso(e.target.value), true)}
              className="w-[200px]"
              aria-label="To"
            />
          </div>
        </div>

        <div className="flex min-h-7 flex-wrap items-center gap-2">
          {facets && (
            <span className="text-sm text-muted-foreground">
              {plural(facets.total, 'entry', 'entries')} {anyFilter ? 'match' : 'in total'}
            </span>
          )}
          {filters.entity_id && (
            // The entity id has no control of its own: it is set from a row and shown as a chip.
            <Badge variant="secondary" className="gap-1 pr-1" title={filters.entity_id}>
              {entityType ? entityTypeLabel(entityType) : 'Entity'}:{' '}
              <span className="font-mono">{shortId(filters.entity_id, 32)}</span>
              <button
                type="button"
                aria-label="Remove entity filter"
                className="rounded-full p-0.5 hover:bg-muted-foreground/20"
                onClick={() => setFilter('entity_id', null)}
              >
                <X className="h-3 w-3" />
              </button>
            </Badge>
          )}
          {anyFilter && (
            <Button variant="ghost" size="sm" className="h-7 text-xs" onClick={() => update(withoutFilters(searchParams))}>
              Clear filters
            </Button>
          )}
        </div>
      </div>

      {isError && !data ? (
        <div className="rounded-lg border">
          <EmptyState
            icon={CloudOff}
            title="Could not load the audit log"
            description={getErrorMessage(error)}
            action={
              <Button variant="outline" size="sm" onClick={() => void refetch()}>
                <RefreshCw className="mr-2 h-4 w-4" />
                Try again
              </Button>
            }
          />
        </div>
      ) : (
        <div className={cn('rounded-lg border transition-opacity', isFetching && !isLoading && !isFetchingNextPage && 'opacity-60')}>
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead className="w-8" />
                <TableHead>Time</TableHead>
                <TableHead>Actor</TableHead>
                <TableHead>Type</TableHead>
                <TableHead>Entity</TableHead>
                <TableHead>Action</TableHead>
                <TableHead>Changes</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {showSkeleton ? (
                <TableRowsSkeleton columns={COLUMNS} />
              ) : items.length === 0 ? (
                <TableEmptyRow
                  colSpan={COLUMNS}
                  title={anyFilter ? 'No audit log entries match these filters' : 'No audit log entries yet'}
                  action={
                    anyFilter ? (
                      <Button variant="outline" size="sm" onClick={() => update(withoutFilters(searchParams))}>
                        Clear filters
                      </Button>
                    ) : undefined
                  }
                />
              ) : (
                items.map((log) => {
                  const open = expanded.has(log.id);
                  return (
                    <Fragment key={log.id}>
                      <TableRow className="cursor-pointer" onClick={() => toggle(log.id)}>
                        <TableCell className="w-8 pr-0">
                          <button
                            type="button"
                            aria-label={open ? 'Hide details' : 'Show details'}
                            aria-expanded={open}
                            className="rounded p-0.5 text-muted-foreground hover:bg-muted"
                            onClick={(e) => {
                              e.stopPropagation();
                              toggle(log.id);
                            }}
                          >
                            {open ? <ChevronDown className="h-4 w-4" /> : <ChevronRight className="h-4 w-4" />}
                          </button>
                        </TableCell>
                        <TableCell className="whitespace-nowrap" title={log.created_at}>
                          {log.created_at ? new Date(log.created_at).toLocaleString() : '—'}
                        </TableCell>
                        <TableCell className="max-w-[220px]">
                          <div className="flex min-w-0 items-center gap-1.5">
                            <FilterLink
                              onClick={() => onFilter('actor', log.actor_sub)}
                              title={`Only this actor's entries (${log.actor_sub})`}
                              className={cn(!(log.actor_name || log.actor_email) && 'font-mono text-xs text-muted-foreground')}
                            >
                              {actorLabel(log)}
                            </FilterLink>
                            {log.actor_is_service_account && <ServiceAccountBadge />}
                          </div>
                        </TableCell>
                        <TableCell>
                          <FilterLink onClick={() => onFilter('entity_type', log.entity_type)} title={`Only ${log.entity_type} entries`}>
                            <Badge variant="outline">{entityTypeLabel(log.entity_type)}</Badge>
                          </FilterLink>
                        </TableCell>
                        <TableCell className="max-w-[320px]">
                          <span className="flex min-w-0 items-center gap-1">
                            <FilterLink onClick={() => onEntity(log)} title={`Only this entity (${log.entity_id})`}>
                              <EntityId log={log} />
                            </FilterLink>
                            <EntityCellLink log={log} />
                          </span>
                        </TableCell>
                        <TableCell>
                          <FilterLink onClick={() => onFilter('action', log.action)} title={`Only ${log.action} entries`}>
                            <Badge variant={actionColors[log.action] ?? 'outline'}>{actionLabel(log.action)}</Badge>
                          </FilterLink>
                        </TableCell>
                        <TableCell className="max-w-[320px]">
                          <ChangesCell log={log} />
                        </TableCell>
                      </TableRow>
                      {open && (
                        <TableRow className="bg-muted/30 hover:bg-muted/30">
                          <TableCell colSpan={COLUMNS} className="whitespace-normal">
                            <EntryDetails log={log} onFilter={onFilter} onEntity={onEntity} />
                          </TableCell>
                        </TableRow>
                      )}
                    </Fragment>
                  );
                })
              )}
            </TableBody>
          </Table>
        </div>
      )}

      {items.length > 0 && (
        <div className="flex flex-wrap items-center justify-between gap-3 text-sm text-muted-foreground">
          <span>
            {facets
              ? `${items.length.toLocaleString()} of ${plural(facets.total, 'entry', 'entries')} shown`
              : `${plural(items.length, 'entry', 'entries')} shown${hasNextPage ? ', more are older' : ''}`}
          </span>
          <div className="flex items-center gap-3">
            {isFetchNextPageError && <span className="text-destructive">Could not load more.</span>}
            {hasNextPage && (
              <Button variant="outline" size="sm" onClick={() => void fetchNextPage()} disabled={isFetchingNextPage}>
                {isFetchingNextPage && <Loader2 className="mr-2 h-4 w-4 animate-spin" />}
                Load older entries
              </Button>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
