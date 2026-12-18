import { Fragment, useState, type MouseEvent, type ReactNode } from 'react';
import { Link, useSearchParams } from 'react-router';
import { keepPreviousData, useInfiniteQuery, useQuery } from '@tanstack/react-query';
import {
  Braces,
  ChevronDown,
  ChevronRight,
  CloudOff,
  CornerDownRight,
  ExternalLink,
  Loader2,
  MessagesSquare,
  RefreshCw,
  Unplug,
} from 'lucide-react';
import { listToolCallsApiV1AdminToolCallsGet } from '@/api/generated/sdk.gen';
import {
  listToolCallsApiV1AdminToolCallsGetQueryKey,
  toolCallFacetsApiV1AdminToolCallsFacetsGetOptions,
} from '@/api/generated/@tanstack/react-query.gen';
import type { ListToolCallsApiV1AdminToolCallsGetData, ToolCall } from '@/api/generated';
import { httpStatusOf } from '@/api/setupClient';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table';
import { TableRowsSkeleton } from '@/components/skeletons';
import { EmptyState, TableEmptyRow } from '@/components/EmptyState';
import { Field, IdField } from '@/components/admin/DetailFields';
import { FilterLink } from '@/components/admin/FilterLink';
import { FilterBar } from '@/components/admin/FilterBar';
import { useDebouncedValue } from '@/hooks/use-debounced-value';
import { useUserName } from '@/hooks/use-user-name';
import { cn, getErrorMessage } from '@/lib/utils';
import { config } from '@/config';
import {
  KNOWN_CLIENTS,
  KNOWN_OUTCOMES,
  TOOL_CALL_FILTERS,
  channelLabel,
  clientLabel,
  readFilters,
  formatDuration,
  isScriptCall,
  isScriptRun,
  outcomeLabel,
  outcomeTone,
  scriptFirst,
  serverLinks,
  withEdits,
  withoutFilters,
  type FilterKey,
  type OutcomeTone,
} from '@/lib/toolCalls';
import { fieldQuery, textOf, type FilterOption, type FilterSources } from '@/lib/filterBar';
import { shortId } from '@/lib/urlFilters';

const PAGE_SIZE = 50;
// A script makes at most 100 calls; one page then holds the script row and all of them.
const SCRIPT_PAGE_SIZE = 200;
const COLUMNS = 10;

type ToolCallsQuery = NonNullable<ListToolCallsApiV1AdminToolCallsGetData['query']>;

const toneClasses: Record<OutcomeTone, string> = {
  ok: 'bg-green-100 text-green-700 dark:bg-green-900/30 dark:text-green-400',
  warn: 'bg-amber-100 text-amber-700 dark:bg-amber-900/30 dark:text-amber-400',
  error: 'bg-red-100 text-red-700 dark:bg-red-900/30 dark:text-red-400',
  auth: 'bg-blue-100 text-blue-700 dark:bg-blue-900/30 dark:text-blue-400',
  refused: 'bg-red-100 text-red-700 dark:bg-red-900/30 dark:text-red-400',
  other: '',
};

function OutcomeBadge({ outcome }: { outcome: string }) {
  const tone = outcomeTone(outcome);
  return (
    <Badge variant={tone === 'other' ? 'outline' : 'secondary'} className={toneClasses[tone]} title={outcome}>
      {outcomeLabel(outcome)}
    </Badge>
  );
}

function UserCell({ userId, onFilter }: { userId: string | null | undefined; onFilter: (id: string) => void }) {
  const name = useUserName(userId);
  if (!userId) return <span className="text-muted-foreground">—</span>;
  return (
    <FilterLink onClick={() => onFilter(userId)} title={`Only this user's calls (${userId})`}>
      {name ?? <span className="font-mono text-xs">{shortId(userId)}</span>}
    </FilterLink>
  );
}

/** The call's server in the console and, when Gatana served it, in Gatana's UI. */
function ServerLinks({ call }: { call: ToolCall }) {
  const links = serverLinks(call, config.gatanaUiUrl);
  if (!links.console && !links.gatana) return null;
  return (
    <span className="flex items-center gap-3 text-xs">
      {links.console && (
        <Link to={links.console} className="text-primary underline-offset-4 hover:underline">
          Server in Nannos
        </Link>
      )}
      {links.gatana && (
        <a
          href={links.gatana}
          target="_blank"
          rel="noopener noreferrer"
          className="inline-flex items-center gap-1 text-primary underline-offset-4 hover:underline"
        >
          Open in Gatana
          <ExternalLink className="h-3 w-3" aria-hidden />
        </a>
      )}
    </span>
  );
}

/** The icon beside the server name: the console page when there is one, else Gatana's. */
function ServerCellLink({ call }: { call: ToolCall }) {
  const links = serverLinks(call, config.gatanaUiUrl);
  const className = 'shrink-0 text-muted-foreground hover:text-foreground';
  const stop = (e: MouseEvent) => e.stopPropagation();
  if (links.console) {
    const label = `Open ${call.server} in Nannos`;
    return (
      <Link to={links.console} className={className} title={label} aria-label={label} onClick={stop}>
        <ExternalLink className="h-3 w-3" />
      </Link>
    );
  }
  if (links.gatana) {
    const label = `Open ${call.server} in Gatana`;
    return (
      <a
        href={links.gatana}
        target="_blank"
        rel="noopener noreferrer"
        className={className}
        title={label}
        aria-label={label}
        onClick={stop}
      >
        <ExternalLink className="h-3 w-3" />
      </a>
    );
  }
  return null;
}

function CallDetails({ call, onFilter }: { call: ToolCall; onFilter: (key: FilterKey, value: string) => void }) {
  const userName = useUserName(call.user_id);
  const filterButton = (key: FilterKey, value: string | null | undefined, label: string) =>
    value ? (
      <Button type="button" variant="ghost" size="sm" className="h-6 px-2 text-xs" onClick={() => onFilter(key, value)}>
        {label}
      </Button>
    ) : undefined;

  return (
    <div className="grid gap-4 py-2 sm:grid-cols-2 lg:grid-cols-3">
      <IdField label="Call ID" value={call.id} />
      <Field label="Time">
        <span>{new Date(call.at).toLocaleString()}</span>
        <span className="font-mono text-xs text-muted-foreground">{call.at}</span>
      </Field>
      <IdField
        label={userName ? `User · ${userName}` : 'User'}
        value={call.user_id}
        action={
          call.user_id ? (
            <Button asChild variant="ghost" size="sm" className="h-6 px-2 text-xs">
              <Link to={`/app/admin/users/${encodeURIComponent(call.user_id)}`}>Open user</Link>
            </Button>
          ) : undefined
        }
      />
      <IdField
        label={call.client ? `App · ${clientLabel(call.client)}` : 'App'}
        value={call.client}
        action={filterButton('client', call.client, 'Only this app')}
      />
      <Field label="Channel">
        <span>{channelLabel(call.channel)}</span>
        <span className="font-mono text-xs text-muted-foreground">{call.channel}</span>
      </Field>
      <Field label="Gateway">
        {call.gateway ? <span className="font-mono text-xs">{call.gateway}</span> : <span className="text-muted-foreground">—</span>}
      </Field>
      <Field label="Server / tool">
        <span className="font-mono text-xs">
          {call.server ?? '—'} / {call.tool ?? '—'}
        </span>
        <ServerLinks call={call} />
      </Field>
      <Field label="Outcome">
        <OutcomeBadge outcome={call.outcome} />
        <span className="font-mono text-xs text-muted-foreground">{call.outcome}</span>
      </Field>
      <Field label="Duration">
        <span className="tabular-nums">
          {call.elapsed_ms != null ? `${call.elapsed_ms.toLocaleString()} ms` : '—'}
        </span>
      </Field>
      <Field label="Argument names">
        {call.arg_keys == null ? (
          <span className="text-muted-foreground">—</span>
        ) : call.arg_keys.length === 0 ? (
          <span className="text-muted-foreground">none</span>
        ) : (
          call.arg_keys.map((key) => (
            <Badge key={key} variant="outline" className="font-mono">
              {key}
            </Badge>
          ))
        )}
      </Field>
      {call.calls_started != null && (
        <Field label="Calls started">
          <span className="tabular-nums">{call.calls_started}</span>
        </Field>
      )}
      {call.code_chars != null && (
        <Field label="Script size">
          <span className="tabular-nums">{call.code_chars.toLocaleString()} characters</span>
        </Field>
      )}
      <IdField
        label="Conversation"
        value={call.conversation}
        action={filterButton('conversation', call.conversation, 'Show conversation')}
      />
      <IdField
        label="Client request"
        value={call.client_request}
        action={filterButton('client_request', call.client_request, 'Show request')}
      />
      <IdField
        label="Script"
        value={call.script_id}
        action={filterButton('script_id', call.script_id, 'Show script')}
      />
      <IdField
        label="Tool set"
        value={call.tool_set}
        action={filterButton('tool_set', call.tool_set, 'Only this set')}
      />
    </div>
  );
}

function Correlation({
  call,
  onFilter,
}: {
  call: ToolCall;
  onFilter: (key: FilterKey, value: string) => void;
}) {
  const parts: ReactNode[] = [];
  if (call.conversation) {
    parts.push(
      <FilterLink
        key="conversation"
        onClick={() => onFilter('conversation', call.conversation!)}
        title={`Only this conversation (${call.conversation})`}
        className="inline-flex items-center gap-1"
      >
        <MessagesSquare className="h-3 w-3 shrink-0" />
        <span className="font-mono">{shortId(call.conversation)}</span>
      </FilterLink>,
    );
  }
  if (call.script_id) {
    parts.push(
      <FilterLink
        key="script"
        onClick={() => onFilter('script_id', call.script_id!)}
        title={`Only this script and its calls (${call.script_id})`}
        className="inline-flex items-center gap-1"
      >
        <Braces className="h-3 w-3 shrink-0" />
        <span className="font-mono">{shortId(call.script_id)}</span>
      </FilterLink>,
    );
  }
  if (parts.length === 0) return <span className="text-muted-foreground">—</span>;
  return <div className="flex items-center gap-3 text-xs text-muted-foreground">{parts}</div>;
}

function ErrorState({ error, onRetry }: { error: unknown; onRetry: () => void }) {
  const status = httpStatusOf(error);
  if (status === 404) {
    return (
      <EmptyState
        icon={Unplug}
        title="The tool gateway is not configured on this deployment"
        description="Tool activity is the tool gateway's call log. It shows here once console-backend is given the gateway's address (TOOL_GATEWAY_URL)."
      />
    );
  }
  const retry = (
    <Button variant="outline" size="sm" onClick={onRetry}>
      <RefreshCw className="mr-2 h-4 w-4" />
      Try again
    </Button>
  );
  if (status === 502) {
    return (
      <EmptyState
        icon={CloudOff}
        title="The tool gateway could not be reached"
        // The detail tells a refused token ("answered 403") from a gateway that is down.
        description={`Its call log is unavailable right now. Try again in a moment. (${getErrorMessage(error)})`}
        action={retry}
      />
    );
  }
  return (
    <EmptyState icon={CloudOff} title="Could not load tool activity" description={getErrorMessage(error)} action={retry} />
  );
}

export function ToolActivityPage() {
  const [searchParams, setSearchParams] = useSearchParams();
  const filters = readFilters(searchParams);
  const [expanded, setExpanded] = useState<ReadonlySet<string>>(new Set());

  // The search box reaches the server debounced; the rest (picks, clicks) at once.
  const q = useDebouncedValue((textOf(filters, 'q') ?? '').trim());

  // One code-mode script (its exact id): its own row first, then its calls.
  const byScript = filters.script_id?.operator === 'is';
  const query: ToolCallsQuery = {
    // The fields as the API takes them (`server`, `server__not`, `script_id__contains`, …).
    ...(fieldQuery(TOOL_CALL_FILTERS, filters) as Partial<ToolCallsQuery>),
    q: q || undefined,
    since: textOf(filters, 'since'),
    until: textOf(filters, 'until'),
    limit: byScript ? SCRIPT_PAGE_SIZE : PAGE_SIZE,
  };

  // The values the filters can take (the log's facets); the page works without them.
  const { data: facets } = useQuery({
    ...toolCallFacetsApiV1AdminToolCallsFacetsGetOptions(),
    staleTime: 60_000,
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
    queryKey: [...listToolCallsApiV1AdminToolCallsGetQueryKey({ query }), 'infinite'] as const,
    queryFn: async ({ pageParam, signal }) => {
      const { data: page } = await listToolCallsApiV1AdminToolCallsGet({
        query: { ...query, cursor: pageParam ?? undefined },
        signal,
        throwOnError: true,
      });
      return page;
    },
    initialPageParam: null as string | null,
    getNextPageParam: (last) => last.next_cursor ?? undefined,
    placeholderData: keepPreviousData,
    // Not configured (404), unreachable (502) or a refused filter: retrying changes nothing.
    retry: (failures, err) => {
      const status = httpStatusOf(err);
      return (status === undefined || (status >= 500 && status !== 502)) && failures < 2;
    },
  });

  const loaded = data?.pages.flatMap((p) => p.items) ?? [];
  const items = byScript ? scriptFirst(loaded) : loaded;
  const anyFilter = Object.keys(filters).length > 0;

  const update = (next: URLSearchParams, replace = false) => setSearchParams(next, { replace });
  // "Only this …" in a row: that one value, replacing the field's filter.
  const onFilter = (key: FilterKey, value: string) => update(withEdits(searchParams, { [key]: value }));

  const toggle = (id: string) =>
    setExpanded((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });

  // Options: what the log holds (its facets), what is known, what the loaded rows show, and the
  // current values.
  const picked = (key: FilterKey) => filters[key]?.values ?? [];
  const clientOptions = new Map<string, string>(KNOWN_CLIENTS.map((c) => [c.id, c.label]));
  const channelOptions = new Set<string>(['front_door']);
  const serverOptions = new Set<string>(facets?.servers ?? []);
  // A tool belongs to its server: the tools of the picked servers (or of the servers not excluded).
  const serverFilter = filters.server;
  const ofServer = (s: string) =>
    !serverFilter || (serverFilter.operator === 'none') !== serverFilter.values.includes(s);
  const toolOptions = new Set<string>((facets?.tools ?? []).filter((t) => ofServer(t.server)).map((t) => t.tool));
  for (const id of facets?.clients ?? []) if (!clientOptions.has(id)) clientOptions.set(id, clientLabel(id) ?? id);
  for (const c of facets?.channels ?? []) channelOptions.add(c);
  for (const v of picked('server')) serverOptions.add(v);
  for (const v of picked('tool')) toolOptions.add(v);
  for (const call of loaded) {
    if (call.client && !clientOptions.has(call.client)) clientOptions.set(call.client, clientLabel(call.client) ?? call.client);
    channelOptions.add(call.channel);
  }
  for (const v of picked('client')) if (!clientOptions.has(v)) clientOptions.set(v, clientLabel(v) ?? v);
  for (const v of picked('channel')) channelOptions.add(v);
  const outcomeOptions = [...KNOWN_OUTCOMES];
  for (const o of [...(facets?.outcomes ?? []), ...picked('outcome')]) {
    if (!outcomeOptions.some((k) => k.value === o)) outcomeOptions.push({ value: o, label: outcomeLabel(o) });
  }
  const toolHint = serverFilter
    ? `Tools of ${serverFilter.operator === 'none' ? 'servers other than ' : ''}${serverFilter.values.join(', ')}`
    : undefined;

  const mono = (values: Iterable<string>): FilterOption[] => [...values].sort().map((v) => ({ value: v, label: v }));
  const filterSources: FilterSources<FilterKey> = {
    server: { options: mono(serverOptions) },
    tool: { options: mono(toolOptions), hint: toolHint },
    outcome: { options: outcomeOptions },
    channel: { options: [...channelOptions].sort().map((c) => ({ value: c, label: channelLabel(c) })) },
    client: { options: [...clientOptions].map(([id, label]) => ({ value: id, label, title: id })) },
    user_id: { user: { by: 'id' } },
  };

  const showSkeleton = isLoading || (isPlaceholderData && items.length === 0);

  return (
    <div className="space-y-6 p-4">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <h1 className="text-2xl font-bold tracking-tight">Tool activity</h1>
          <p className="text-muted-foreground">
            Tool calls served by the tool gateway, newest first. Argument names are recorded, never their values.
          </p>
        </div>
        <Button variant="outline" size="sm" onClick={() => void refetch()} disabled={isFetching}>
          <RefreshCw className={cn('mr-2 h-4 w-4', isFetching && 'animate-spin')} />
          Refresh
        </Button>
      </div>

      <div className="space-y-3">
        <FilterBar set={TOOL_CALL_FILTERS} params={searchParams} onParams={update} sources={filterSources} />

        {byScript && (
          <p className="text-sm text-muted-foreground">
            One code-mode script: its own row first, then every tool call it made.
          </p>
        )}
      </div>

      {isError && !data ? (
        <div className="rounded-lg border">
          <ErrorState error={error} onRetry={() => void refetch()} />
        </div>
      ) : (
        <div className={cn('rounded-lg border transition-opacity', isFetching && !isLoading && !isFetchingNextPage && 'opacity-60')}>
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead className="w-8" />
                <TableHead>Time</TableHead>
                <TableHead>User</TableHead>
                <TableHead>App</TableHead>
                <TableHead>Channel</TableHead>
                <TableHead>Server</TableHead>
                <TableHead>Tool</TableHead>
                <TableHead>Outcome</TableHead>
                <TableHead className="text-right">Duration</TableHead>
                <TableHead>Correlation</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {showSkeleton ? (
                <TableRowsSkeleton columns={COLUMNS} />
              ) : items.length === 0 ? (
                <TableEmptyRow
                  colSpan={COLUMNS}
                  title={anyFilter ? 'No tool calls match these filters' : 'No tool calls yet'}
                  description={
                    anyFilter
                      ? undefined
                      : 'Calls appear here once an outside app (ChatGPT, claude.ai, Claude Code, …) uses the tool gateway.'
                  }
                  action={
                    anyFilter ? (
                      <Button variant="outline" size="sm" onClick={() => update(withoutFilters(searchParams))}>
                        Clear filters
                      </Button>
                    ) : undefined
                  }
                />
              ) : (
                items.map((call) => {
                  const open = expanded.has(call.id);
                  const scriptRun = isScriptRun(call);
                  const underScript = byScript && isScriptCall(call);
                  return (
                    <Fragment key={call.id}>
                      <TableRow
                        className={cn('cursor-pointer', scriptRun && 'bg-violet-50/60 dark:bg-violet-950/20')}
                        onClick={() => toggle(call.id)}
                      >
                        <TableCell className="w-8 pr-0">
                          <button
                            type="button"
                            aria-label={open ? 'Hide details' : 'Show details'}
                            aria-expanded={open}
                            className="rounded p-0.5 text-muted-foreground hover:bg-muted"
                            onClick={(e) => {
                              e.stopPropagation();
                              toggle(call.id);
                            }}
                          >
                            {open ? <ChevronDown className="h-4 w-4" /> : <ChevronRight className="h-4 w-4" />}
                          </button>
                        </TableCell>
                        <TableCell className="whitespace-nowrap" title={call.at}>
                          {new Date(call.at).toLocaleString()}
                        </TableCell>
                        <TableCell className="max-w-[180px]">
                          <UserCell userId={call.user_id} onFilter={(id) => onFilter('user_id', id)} />
                        </TableCell>
                        <TableCell className="max-w-[140px]">
                          {call.client ? (
                            <FilterLink onClick={() => onFilter('client', call.client!)} title={call.client}>
                              {clientLabel(call.client)}
                            </FilterLink>
                          ) : (
                            <span className="text-muted-foreground">—</span>
                          )}
                        </TableCell>
                        <TableCell>
                          <FilterLink onClick={() => onFilter('channel', call.channel)} title={call.channel}>
                            {channelLabel(call.channel)}
                          </FilterLink>
                        </TableCell>
                        <TableCell className="max-w-[160px] font-mono text-sm">
                          {call.server ? (
                            <span className="flex min-w-0 items-center gap-1">
                              <FilterLink onClick={() => onFilter('server', call.server!)} title={`Only server ${call.server}`}>
                                {call.server}
                              </FilterLink>
                              <ServerCellLink call={call} />
                            </span>
                          ) : (
                            <span className="text-muted-foreground">—</span>
                          )}
                        </TableCell>
                        <TableCell className="max-w-[240px] font-mono text-sm">
                          <div className={cn('flex min-w-0 items-center gap-2', underScript && 'pl-4')}>
                            {underScript && <CornerDownRight className="h-3 w-3 shrink-0 text-muted-foreground" />}
                            {call.tool ? (
                              <FilterLink onClick={() => onFilter('tool', call.tool!)} title={`Only tool ${call.tool}`}>
                                {call.tool}
                              </FilterLink>
                            ) : (
                              <span className="text-muted-foreground">—</span>
                            )}
                            {scriptRun && (
                              <Badge
                                variant="secondary"
                                className="gap-1 bg-violet-100 font-sans text-violet-700 dark:bg-violet-900/30 dark:text-violet-300"
                              >
                                <Braces />
                                Script
                                {call.calls_started != null &&
                                  ` · ${call.calls_started} call${call.calls_started === 1 ? '' : 's'}`}
                              </Badge>
                            )}
                            {!byScript && isScriptCall(call) && (
                              <Badge variant="outline" className="font-sans text-muted-foreground">
                                in script
                              </Badge>
                            )}
                          </div>
                        </TableCell>
                        <TableCell>
                          <OutcomeBadge outcome={call.outcome} />
                        </TableCell>
                        <TableCell className="text-right tabular-nums" title={call.elapsed_ms != null ? `${call.elapsed_ms} ms` : undefined}>
                          {formatDuration(call.elapsed_ms)}
                        </TableCell>
                        <TableCell>
                          <Correlation call={call} onFilter={onFilter} />
                        </TableCell>
                      </TableRow>
                      {open && (
                        <TableRow className="bg-muted/30 hover:bg-muted/30">
                          <TableCell colSpan={COLUMNS} className="whitespace-normal">
                            <CallDetails call={call} onFilter={onFilter} />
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
            {items.length} call{items.length === 1 ? '' : 's'} shown
            {hasNextPage ? ', more are older' : ''}
          </span>
          <div className="flex items-center gap-3">
            {isFetchNextPageError && <span className="text-destructive">Could not load more.</span>}
            {hasNextPage && (
              <Button variant="outline" size="sm" onClick={() => void fetchNextPage()} disabled={isFetchingNextPage}>
                {isFetchingNextPage && <Loader2 className="mr-2 h-4 w-4 animate-spin" />}
                Load older calls
              </Button>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
