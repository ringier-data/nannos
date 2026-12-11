import { Fragment, useState, type MouseEvent, type ReactNode } from 'react';
import { Link, useSearchParams } from 'react-router';
import { keepPreviousData, useInfiniteQuery, useQuery } from '@tanstack/react-query';
import {
  Braces,
  Calendar,
  ChevronDown,
  ChevronRight,
  CloudOff,
  CornerDownRight,
  ExternalLink,
  Loader2,
  MessagesSquare,
  RefreshCw,
  Search,
  Unplug,
  X,
} from 'lucide-react';
import { listToolCallsApiV1AdminToolCallsGet } from '@/api/generated/sdk.gen';
import {
  getUserApiV1AdminUsersUserIdGetOptions,
  listToolCallsApiV1AdminToolCallsGetQueryKey,
  listUsersApiV1AdminUsersGetOptions,
  toolCallFacetsApiV1AdminToolCallsFacetsGetOptions,
} from '@/api/generated/@tanstack/react-query.gen';
import type { ListToolCallsApiV1AdminToolCallsGetData, ToolCall } from '@/api/generated';
import { httpStatusOf } from '@/api/setupClient';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';
import { TableRowsSkeleton } from '@/components/skeletons';
import { EmptyState, TableEmptyRow } from '@/components/EmptyState';
import { SearchableSelect } from '@/components/SearchableSelect';
import { CopyButton } from '@/components/admin/mcp/CopyButton';
import { useDebouncedValue } from '@/hooks/use-debounced-value';
import { cn, getErrorMessage } from '@/lib/utils';
import { config } from '@/config';
import {
  KNOWN_CLIENTS,
  KNOWN_OUTCOMES,
  channelLabel,
  clientLabel,
  filtersFromParams,
  formatDuration,
  isScriptCall,
  isScriptRun,
  isoToLocalInput,
  localInputToIso,
  outcomeLabel,
  outcomeTone,
  scriptFirst,
  serverLinks,
  shortId,
  withFilter,
  withoutFilters,
  type FilterKey,
  type OutcomeTone,
} from '@/lib/toolCalls';

const PAGE_SIZE = 50;
// A script makes at most 100 calls; one page then holds the script row and all of them.
const SCRIPT_PAGE_SIZE = 200;
const COLUMNS = 10;
const ALL = 'all';
const USER_STALE_MS = 5 * 60_000;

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

/** A cell value that narrows the list to rows sharing it. */
function FilterLink({
  onClick,
  title,
  className,
  children,
}: {
  onClick: () => void;
  title: string;
  className?: string;
  children: ReactNode;
}) {
  return (
    <button
      type="button"
      title={title}
      onClick={(e) => {
        e.stopPropagation();
        onClick();
      }}
      className={cn('max-w-full truncate text-left hover:underline', className)}
    >
      {children}
    </button>
  );
}

/** "First Last" of a console user, from the admin user lookup (cached; shared across rows). */
function useUserName(userId: string | null | undefined): string | null {
  const { data } = useQuery({
    ...getUserApiV1AdminUsersUserIdGetOptions({ path: { user_id: userId ?? '' } }),
    enabled: !!userId,
    staleTime: USER_STALE_MS,
    retry: false,
  });
  if (!data) return null;
  const user = data.data;
  return `${user.first_name ?? ''} ${user.last_name ?? ''}`.trim() || user.email;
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

function UserFilter({ value, onChange }: { value: string; onChange: (id: string) => void }) {
  const [search, setSearch] = useState('');
  const selectedName = useUserName(value || null);
  const { data, isFetching } = useQuery({
    ...listUsersApiV1AdminUsersGetOptions({ query: { page: 1, limit: 20, search: search || undefined } }),
    placeholderData: keepPreviousData,
  });
  const options = (data?.data ?? []).map((u) => ({
    value: u.id,
    label: `${u.first_name ?? ''} ${u.last_name ?? ''}`.trim() || u.email,
    hint: u.email,
  }));
  if (value && !options.some((o) => o.value === value)) {
    options.unshift({ value, label: selectedName ?? shortId(value), hint: value });
  }
  return (
    <SearchableSelect
      className="w-[200px]"
      value={value}
      onChange={onChange}
      options={options}
      onSearchChange={setSearch}
      total={data?.meta.total}
      isLoading={isFetching}
      placeholder="All users"
      searchPlaceholder="Search users..."
      emptyLabel="No users match"
    />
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

function Field({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="min-w-0 space-y-1">
      <div className="text-xs font-medium text-muted-foreground">{label}</div>
      <div className="flex min-w-0 flex-wrap items-center gap-2 text-sm">{children}</div>
    </div>
  );
}

function IdField({
  label,
  value,
  action,
}: {
  label: string;
  value: string | null | undefined;
  action?: ReactNode;
}) {
  return (
    <Field label={label}>
      {value ? (
        <>
          <span className="min-w-0 break-all font-mono text-xs">{value}</span>
          <CopyButton text={value} className="h-6 px-2 text-xs" />
          {action}
        </>
      ) : (
        <span className="text-muted-foreground">—</span>
      )}
    </Field>
  );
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
  const filters = filtersFromParams(searchParams);
  const [expanded, setExpanded] = useState<ReadonlySet<string>>(new Set());

  // Typed filters reach the server debounced; the rest (selects, clicks) at once.
  const q = useDebouncedValue((filters.q ?? '').trim());
  const server = useDebouncedValue((filters.server ?? '').trim());
  const tool = useDebouncedValue((filters.tool ?? '').trim());

  const byScript = !!filters.script_id;
  const query: ToolCallsQuery = {
    q: q || undefined,
    server: server || undefined,
    tool: tool || undefined,
    user_id: filters.user_id,
    channel: filters.channel,
    client: filters.client,
    outcome: filters.outcome,
    conversation: filters.conversation,
    client_request: filters.client_request,
    script_id: filters.script_id,
    since: filters.since,
    until: filters.until,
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
  const setFilter = (key: FilterKey, value: string | null | undefined, replace = false) =>
    update(withFilter(searchParams, key, value), replace);
  const onFilter = (key: FilterKey, value: string) => setFilter(key, value);

  const toggle = (id: string) =>
    setExpanded((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });

  // Options: what the log holds (its facets), what is known, what the loaded rows show, and the
  // current value.
  const clientOptions = new Map<string, string>(KNOWN_CLIENTS.map((c) => [c.id, c.label]));
  const channelOptions = new Set<string>(['front_door']);
  const serverOptions = new Set<string>(facets?.servers ?? []);
  const toolOptions = new Set<string>(
    (facets?.tools ?? []).filter((t) => !filters.server || t.server === filters.server).map((t) => t.tool),
  );
  for (const id of facets?.clients ?? []) if (!clientOptions.has(id)) clientOptions.set(id, clientLabel(id) ?? id);
  for (const c of facets?.channels ?? []) channelOptions.add(c);
  if (filters.server) serverOptions.add(filters.server);
  if (filters.tool) toolOptions.add(filters.tool);
  for (const call of loaded) {
    if (call.client && !clientOptions.has(call.client)) clientOptions.set(call.client, clientLabel(call.client) ?? call.client);
    channelOptions.add(call.channel);
  }
  if (filters.client && !clientOptions.has(filters.client)) {
    clientOptions.set(filters.client, clientLabel(filters.client) ?? filters.client);
  }
  if (filters.channel) channelOptions.add(filters.channel);
  const outcomeOptions = [...KNOWN_OUTCOMES];
  for (const o of facets?.outcomes ?? []) {
    if (!outcomeOptions.some((k) => k.value === o)) outcomeOptions.push({ value: o, label: outcomeLabel(o) });
  }
  if (filters.outcome && !outcomeOptions.some((o) => o.value === filters.outcome)) {
    outcomeOptions.push({ value: filters.outcome, label: outcomeLabel(filters.outcome) });
  }

  // Correlation filters have no control of their own: they are set from a row and shown as chips.
  const chips: Array<{ key: FilterKey; label: string; value: string }> = [];
  if (filters.conversation) chips.push({ key: 'conversation', label: 'Conversation', value: filters.conversation });
  if (filters.client_request) chips.push({ key: 'client_request', label: 'Request', value: filters.client_request });
  if (filters.script_id) chips.push({ key: 'script_id', label: 'Script', value: filters.script_id });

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
        <div className="flex flex-wrap items-center gap-3">
          <div className="relative">
            <Search className="absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" />
            <Input
              placeholder="Search server or tool..."
              value={filters.q ?? ''}
              onChange={(e) => setFilter('q', e.target.value, true)}
              className="w-[240px] pl-9"
            />
          </div>
          <Select
            value={filters.server ?? ALL}
            onValueChange={(v) =>
              // One update: a tool belongs to its server, so another server clears the tool.
              update(withFilter(withFilter(searchParams, 'server', v === ALL ? null : v), 'tool', null))
            }
          >
            <SelectTrigger className="w-[170px] font-mono text-sm" aria-label="Server">
              <SelectValue placeholder="Server" />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value={ALL}>All servers</SelectItem>
              {[...serverOptions].sort().map((name) => (
                <SelectItem key={name} value={name} className="font-mono text-sm">
                  {name}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
          <Select value={filters.tool ?? ALL} onValueChange={(v) => setFilter('tool', v === ALL ? null : v)}>
            <SelectTrigger className="w-[200px] font-mono text-sm" aria-label="Tool">
              <SelectValue placeholder="Tool" />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value={ALL}>All tools</SelectItem>
              {[...toolOptions].sort().map((name) => (
                <SelectItem key={name} value={name} className="font-mono text-sm">
                  {name}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
          <Select value={filters.outcome ?? ALL} onValueChange={(v) => setFilter('outcome', v === ALL ? null : v)}>
            <SelectTrigger className="w-[170px]" aria-label="Outcome">
              <SelectValue placeholder="Outcome" />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value={ALL}>All outcomes</SelectItem>
              {outcomeOptions.map((o) => (
                <SelectItem key={o.value} value={o.value}>
                  {o.label}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
          <Select value={filters.channel ?? ALL} onValueChange={(v) => setFilter('channel', v === ALL ? null : v)}>
            <SelectTrigger className="w-[150px]" aria-label="Channel">
              <SelectValue placeholder="Channel" />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value={ALL}>All channels</SelectItem>
              {[...channelOptions].sort().map((c) => (
                <SelectItem key={c} value={c}>
                  {channelLabel(c)}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
          <Select value={filters.client ?? ALL} onValueChange={(v) => setFilter('client', v === ALL ? null : v)}>
            <SelectTrigger className="w-[160px]" aria-label="App">
              <SelectValue placeholder="App" />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value={ALL}>All apps</SelectItem>
              {[...clientOptions].map(([id, label]) => (
                <SelectItem key={id} value={id} title={id}>
                  {label}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
          <div className="flex items-center gap-1">
            <UserFilter value={filters.user_id ?? ''} onChange={(id) => setFilter('user_id', id)} />
            {filters.user_id && (
              <Button
                variant="ghost"
                size="icon"
                className="h-8 w-8"
                aria-label="Any user"
                onClick={() => setFilter('user_id', null)}
              >
                <X className="h-4 w-4" />
              </Button>
            )}
          </div>
          <div className="flex items-center gap-2">
            <Calendar className="h-4 w-4 text-muted-foreground" />
            <Input
              type="datetime-local"
              value={isoToLocalInput(filters.since)}
              onChange={(e) => setFilter('since', localInputToIso(e.target.value), true)}
              className="w-[200px]"
              aria-label="From"
            />
            <span className="text-muted-foreground">to</span>
            <Input
              type="datetime-local"
              value={isoToLocalInput(filters.until)}
              onChange={(e) => setFilter('until', localInputToIso(e.target.value), true)}
              className="w-[200px]"
              aria-label="To"
            />
          </div>
        </div>

        {(chips.length > 0 || anyFilter) && (
          <div className="flex flex-wrap items-center gap-2">
            {chips.map((chip) => (
              <Badge key={chip.key} variant="secondary" className="gap-1 pr-1" title={chip.value}>
                {chip.label}: <span className="font-mono">{shortId(chip.value, 12)}</span>
                <button
                  type="button"
                  aria-label={`Remove ${chip.label.toLowerCase()} filter`}
                  className="rounded-full p-0.5 hover:bg-muted-foreground/20"
                  onClick={() => setFilter(chip.key, null)}
                >
                  <X className="h-3 w-3" />
                </button>
              </Badge>
            ))}
            {anyFilter && (
              <Button variant="ghost" size="sm" className="h-7 text-xs" onClick={() => update(withoutFilters(searchParams))}>
                Clear filters
              </Button>
            )}
          </div>
        )}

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
                              <FilterLink onClick={() => setFilter('server', call.server)} title={`Only server ${call.server}`}>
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
                              <FilterLink onClick={() => setFilter('tool', call.tool)} title={`Only tool ${call.tool}`}>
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
