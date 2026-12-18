import { useMemo, useRef, useState, type KeyboardEvent } from 'react';
import { AlertCircle, AlertTriangle, ExternalLink, Search } from 'lucide-react';
import type { McpServerNeedsConnection, McpTool } from '@/api/generated/types.gen';
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Checkbox } from '@/components/ui/checkbox';
import { Input } from '@/components/ui/input';
import { ScrollArea } from '@/components/ui/scroll-area';
import { ToolChecklist } from '@/components/admin/mcp/ToolChecklist';
import { CONSOLE_SERVER, groupEntriesByServer, splitToolKey, toolShortName } from '@/lib/mcpTools';
import { cn, getErrorMessage } from '@/lib/utils';
import {
  MAX_ENTRIES,
  WARN_ENTRIES,
  coverageSummary,
  isWhole,
  pickedOf,
  removeEntries,
  setPicked,
  staleReferences,
  switchToChosen,
  switchToWhole,
  toolsByServer,
  type Catalogue,
  type ServerLabeller,
  type StaleReference,
  type ToolDraft,
} from './toolSetDraft';
import { railGroup } from './toolSetPage';

/**
 * The picker's height on a wide screen, shared by the rail, the checklist and the search
 * results: the window minus what the set page puts above it (header, summary rows, tabs,
 * the search row) and the save bar below, so the picker ends just above the bar. Never
 * shorter than a usable list.
 */
const PICKER_HEIGHT = 'md:h-[max(22rem,calc(100dvh-31rem))]';

/** Rail filter appears from this many servers on (the threshold the grant editor uses). */
const RAIL_FILTER_FROM = 10;
/** Matches shown per server in a search across servers; the rest is one click away. */
const RESULTS_PER_SERVER = 20;

export type PickerShow = 'all' | 'in_set';

const WHOLE_LABEL = 'All tools, including ones added later';

function wholeWarning(label: string, total: number): string {
  return (
    `Every tool ${label} has now (${total}) and every tool it adds later is in this set, ` +
    'including tools that change or delete data. Members still see only tools they have.'
  );
}

/** The note a stale reference carries: what was checked, never "deleted". */
function staleNote(ref: StaleReference, label: string): string {
  return ref.kind === 'no_server' ? "You don't have this server" : `Not listed by ${label} now`;
}

function paneHeadingId(server: string): string {
  return `tool-set-server-${server}`;
}

function entryText(entry: string): string {
  return splitToolKey(entry)?.tool ?? entry;
}

type RailKind = 'in_set' | 'other' | 'unknown' | 'connect';

interface RailRow {
  server: string;
  kind: RailKind;
  /** "12 / 46", "All tools", "4 refs", "7 matches". */
  state: string;
  whole: boolean;
  stale: number;
  connectUrl?: string | null;
}

/**
 * The tools of a tool set, picked per server: a rail of servers and one server's tools.
 * Each server is either "chosen tools" or "all tools, including ones added later" (one
 * `<server>/*` entry). Entries not found in the administrator's own tool list are shown
 * where they belong and can be removed; nothing here saves.
 *
 * `pinned` are the servers that stay under "In this set" whatever the draft holds now (the
 * saved set's, and those touched while editing), so a row never jumps or vanishes when its
 * last tool is unticked.
 */
export function ToolSetToolPicker({
  draft,
  onChange,
  catalogue,
  loading,
  error,
  needs,
  label,
  server,
  onServerChange,
  show,
  onShowChange,
  pinned,
  disabled = false,
}: {
  draft: ToolDraft;
  onChange: (next: ToolDraft) => void;
  /** The administrator's own tool list; `null` while loading or when it failed. */
  catalogue: Catalogue | null;
  loading: boolean;
  error: unknown;
  needs: readonly McpServerNeedsConnection[];
  label: ServerLabeller;
  /** The server whose tools the pane shows; `null` picks the first one. */
  server: string | null;
  onServerChange: (server: string) => void;
  show: PickerShow;
  onShowChange: (show: PickerShow) => void;
  pinned: ReadonlySet<string>;
  disabled?: boolean;
}) {
  const [query, setQuery] = useState('');
  const [railFilter, setRailFilter] = useState('');
  // Servers switched back from a whole server that was loaded with the set: their
  // checklist started from everything listed now, which the pane says once.
  const [startedFromAll, setStartedFromAll] = useState<ReadonlySet<string>>(new Set());
  // Carried into the pane's own search by "Show all N in <server>".
  const [paneQuery, setPaneQuery] = useState('');
  const searchRef = useRef<HTMLInputElement>(null);
  const railRef = useRef<HTMLElement>(null);

  const byServer = useMemo(() => toolsByServer(catalogue?.tools ?? []), [catalogue]);
  const groups = useMemo(() => new Map(groupEntriesByServer(draft.entries).map((g) => [g.server, g])), [draft.entries]);
  const stale = useMemo(() => staleReferences(draft.entries, catalogue), [draft.entries, catalogue]);
  const staleByServer = useMemo(() => {
    const map = new Map<string, StaleReference[]>();
    for (const ref of stale) map.set(ref.server, [...(map.get(ref.server) ?? []), ref]);
    return map;
  }, [stale]);
  const needsByServer = useMemo(() => new Map(needs.map((n) => [n.server, n])), [needs]);

  const q = query.trim().toLowerCase();
  const matches = useMemo(() => {
    const found = new Map<string, McpTool[]>();
    if (!q) return found;
    for (const [name, tools] of byServer) {
      const serverHit = name.toLowerCase().includes(q) || label(name).toLowerCase().includes(q);
      const hits = serverHit
        ? tools
        : tools.filter(
            (tool) =>
              toolShortName(tool).toLowerCase().includes(q) || (tool.description ?? '').toLowerCase().includes(q),
          );
      if (hits.length) found.set(name, hits);
    }
    return found;
  }, [q, byServer, label]);
  const matchCount = useMemo(() => [...matches.values()].reduce((sum, tools) => sum + tools.length, 0), [matches]);

  const rail = useMemo(() => {
    const rows: RailRow[] = [];
    const sorted = [...byServer.keys()].sort((a, b) => label(a).localeCompare(label(b)));
    for (const name of sorted) {
      const group = groups.get(name);
      const whole = group?.whole ?? false;
      const picked = group?.tools.length ?? 0;
      const total = byServer.get(name)?.length ?? 0;
      const staleCount = staleByServer.get(name)?.length ?? 0;
      rows.push({
        server: name,
        kind: railGroup(name, whole || picked > 0, pinned),
        state: whole ? 'All tools' : `${picked - staleCount} / ${total}`,
        whole,
        stale: staleCount,
      });
    }
    for (const [name, group] of groups) {
      if (byServer.has(name) || needsByServer.has(name)) continue;
      const refs = group.tools.length + Number(group.whole);
      rows.push({ server: name, kind: 'unknown', state: `${refs} ${refs === 1 ? 'ref' : 'refs'}`, whole: group.whole, stale: refs });
    }
    for (const need of needs) {
      if (byServer.has(need.server)) continue;
      const group = groups.get(need.server);
      const refs = (group?.tools.length ?? 0) + Number(group?.whole ?? false);
      rows.push({
        server: need.server,
        kind: 'connect',
        state: refs ? `${refs} ${refs === 1 ? 'ref' : 'refs'}` : '',
        whole: group?.whole ?? false,
        stale: 0,
        connectUrl: need.connect_url,
      });
    }
    return rows;
  }, [byServer, groups, staleByServer, needs, needsByServer, label, pinned]);

  const railShown = useMemo(() => {
    const filter = railFilter.trim().toLowerCase();
    return rail.filter((row) => {
      if (q) return matches.has(row.server);
      if (show === 'in_set' && row.kind === 'other') return false;
      return !filter || row.server.toLowerCase().includes(filter) || label(row.server).toLowerCase().includes(filter);
    });
  }, [rail, railFilter, q, matches, show, label]);

  const current =
    server && rail.some((row) => row.server === server)
      ? server
      : (rail.find((row) => row.kind === 'in_set') ?? rail[0])?.server ?? null;
  const currentRow = rail.find((row) => row.server === current) ?? null;

  const select = (name: string, withQuery = '') => {
    setPaneQuery(withQuery);
    setQuery('');
    onServerChange(name);
    // Choosing a server moves on to its tools: focus goes to the pane's heading once it is there.
    window.setTimeout(() => document.getElementById(paneHeadingId(name))?.focus(), 0);
  };

  const toggleEntry = (entry: string) => {
    const serverName = splitToolKey(entry)?.server ?? CONSOLE_SERVER;
    const picked = pickedOf(draft, serverName);
    onChange(
      setPicked(draft, serverName, picked.includes(entry) ? picked.filter((e) => e !== entry) : [...picked, entry]),
    );
  };

  const setMode = (name: string, whole: boolean) => {
    if (whole) {
      onChange(switchToWhole(draft, name));
      return;
    }
    const listedNow = (byServer.get(name) ?? []).map((tool) => tool.name);
    const result = switchToChosen(draft, name, listedNow);
    if (result.startedFromAll) setStartedFromAll((prev) => new Set(prev).add(name));
    onChange(result.draft);
  };

  const moveInRail = (event: KeyboardEvent<HTMLElement>) => {
    if (event.key !== 'ArrowDown' && event.key !== 'ArrowUp') return;
    const buttons = [...(railRef.current?.querySelectorAll<HTMLButtonElement>('button[data-rail-row]') ?? [])];
    const at = buttons.indexOf(document.activeElement as HTMLButtonElement);
    if (at === -1) return;
    event.preventDefault();
    buttons[Math.min(buttons.length - 1, Math.max(0, at + (event.key === 'ArrowDown' ? 1 : -1)))]?.focus();
  };

  const focusSearchOnSlash = (event: KeyboardEvent<HTMLDivElement>) => {
    const target = event.target as HTMLElement;
    if (event.key !== '/' || ['INPUT', 'TEXTAREA', 'SELECT'].includes(target.tagName)) return;
    event.preventDefault();
    searchRef.current?.focus();
  };

  if (loading) {
    return (
      <div className="py-12 text-center text-sm text-muted-foreground">
        <div className="mb-2 inline-block h-8 w-8 animate-spin rounded-full border-4 border-primary border-t-transparent" />
        <p>Loading your tools…</p>
      </div>
    );
  }
  if (error) {
    return (
      <Alert variant="destructive">
        <AlertCircle className="h-4 w-4" />
        <AlertTitle>Your tool list could not be loaded</AlertTitle>
        <AlertDescription>
          {getErrorMessage(error)} The set's tools are unchanged; reload the page to edit them.
        </AlertDescription>
      </Alert>
    );
  }

  const entryCount = draft.entries.length;
  const wholeCount = [...groups.values()].filter((g) => g.whole).length;
  const overCap = entryCount > MAX_ENTRIES;

  const RAIL_GROUPS: Array<[RailKind, string]> = [
    ['in_set', 'In this set'],
    ['other', 'Other servers'],
    ['unknown', 'Not in your tool list'],
    ['connect', 'Connect to see tools'],
  ];

  return (
    <div className="space-y-3" onKeyDown={focusSearchOnSlash} data-testid="tool-set-tool-picker">
      <div className="flex flex-wrap items-center gap-2">
        <div className="relative min-w-56 flex-1">
          <Search className="absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-muted-foreground" />
          <Input
            ref={searchRef}
            className="h-8 pl-8 text-sm"
            placeholder="Search tools in all servers…"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            aria-label="Search tools in all servers"
          />
        </div>
        <div className="flex items-center gap-1" role="group" aria-label="Show">
          <span className="text-xs text-muted-foreground">Show:</span>
          {(['all', 'in_set'] as const).map((value) => (
            <Button
              key={value}
              type="button"
              size="sm"
              className="h-8 text-xs"
              variant={show === value ? 'default' : 'outline'}
              aria-pressed={show === value}
              onClick={() => onShowChange(value)}
            >
              {value === 'all' ? 'All' : 'In this set'}
            </Button>
          ))}
        </div>
        <span
          className={cn('text-xs', overCap ? 'font-medium text-destructive' : entryCount >= WARN_ENTRIES ? 'text-amber-700' : 'text-muted-foreground')}
          data-testid="entry-meter"
        >
          {coverageSummary(entryCount - wholeCount, wholeCount)} · {entryCount} of {MAX_ENTRIES} entries
          {overCap && ' — too many to save'}
        </span>
      </div>
      <p className="sr-only" aria-live="polite">
        {q ? `${matchCount} ${matchCount === 1 ? 'tool' : 'tools'} in ${matches.size} ${matches.size === 1 ? 'server' : 'servers'}` : ''}
      </p>

      <div className={cn('grid gap-3 md:grid-cols-[16rem_minmax(0,1fr)] md:grid-rows-[minmax(0,1fr)]', PICKER_HEIGHT)}>
        <nav ref={railRef} aria-label="Servers" className="flex min-h-0 flex-col gap-2" onKeyDown={moveInRail}>
          {!q && rail.length > RAIL_FILTER_FROM && (
            <Input
              className="h-8 text-sm"
              placeholder="Filter servers…"
              value={railFilter}
              onChange={(e) => setRailFilter(e.target.value)}
              aria-label="Filter servers"
            />
          )}
          <ScrollArea className="h-64 min-h-0 rounded-md border md:h-auto md:flex-1 [&_[data-slot=scroll-area-viewport]>div]:!block">
            {railShown.length === 0 && (
              <p className="p-3 text-xs text-muted-foreground">{q ? 'No tool matches.' : 'No server to show.'}</p>
            )}
            {RAIL_GROUPS.map(([kind, title]) => {
              const rows = railShown.filter((row) => row.kind === kind);
              if (rows.length === 0) return null;
              return (
                <div key={kind} className="py-1">
                  <p className="px-3 py-1 text-[11px] font-medium uppercase tracking-wide text-muted-foreground">{title}</p>
                  <ul>
                    {rows.map((row) => (
                      <li key={row.server}>
                        <button
                          type="button"
                          data-rail-row
                          aria-current={row.server === current && !q ? 'true' : undefined}
                          className={cn(
                            'flex w-full items-center justify-between gap-2 px-3 py-1.5 text-left text-sm hover:bg-muted',
                            row.server === current && !q && 'bg-muted font-medium',
                          )}
                          onClick={() => select(row.server, q && matches.has(row.server) ? query.trim() : '')}
                        >
                          <span className="min-w-0 truncate" title={row.server}>
                            {label(row.server)}
                          </span>
                          <span className="flex shrink-0 items-center gap-1 text-xs text-muted-foreground">
                            {row.stale > 0 && kind !== 'unknown' && (
                              <span className="inline-flex items-center gap-0.5 text-amber-700" title={`${row.stale} not found`}>
                                <AlertTriangle className="h-3 w-3" />
                                {row.stale} not found
                              </span>
                            )}
                            {q ? (
                              `${matches.get(row.server)?.length ?? 0} ${matches.get(row.server)?.length === 1 ? 'match' : 'matches'}`
                            ) : row.whole && kind !== 'unknown' ? (
                              <Badge variant="outline" className="border-amber-500 text-amber-700">
                                All tools
                              </Badge>
                            ) : kind === 'unknown' ? (
                              <span className="inline-flex items-center gap-0.5 text-amber-700">
                                <AlertTriangle className="h-3 w-3" />
                                {row.state}
                              </span>
                            ) : kind === 'connect' ? (
                              row.state || 'Connect'
                            ) : (
                              row.state
                            )}
                          </span>
                        </button>
                      </li>
                    ))}
                  </ul>
                </div>
              );
            })}
          </ScrollArea>
        </nav>

        <div className="flex h-[32rem] min-h-0 min-w-0 flex-col md:h-auto" data-testid="tool-set-pane">
          {q ? (
            <SearchResults
              matches={matches}
              draft={draft}
              label={label}
              disabled={disabled}
              onToggle={toggleEntry}
              onShowAll={(name) => select(name, query.trim())}
            />
          ) : !currentRow ? (
            <p className="rounded-md border p-6 text-center text-sm text-muted-foreground">
              You have no tools yet, so there is nothing to pick.
            </p>
          ) : currentRow.kind === 'unknown' ? (
            <UnknownServerPane
              server={currentRow.server}
              entries={[...(groups.get(currentRow.server)?.tools ?? []), ...(currentRow.whole ? [`${currentRow.server}/*`] : [])]}
              disabled={disabled}
              onRemove={(entries) => onChange(removeEntries(draft, entries))}
            />
          ) : currentRow.kind === 'connect' ? (
            <ConnectPane
              need={needsByServer.get(currentRow.server)}
              label={label(currentRow.server)}
              entries={[...(groups.get(currentRow.server)?.tools ?? []), ...(currentRow.whole ? [`${currentRow.server}/*`] : [])]}
            />
          ) : (
            <ServerPane
              // Remount per server (and per carried search) so the checklist's own search and filter start afresh.
              key={`${currentRow.server}|${paneQuery}|${show}`}
              server={currentRow.server}
              label={label(currentRow.server)}
              tools={byServer.get(currentRow.server) ?? []}
              draft={draft}
              stale={staleByServer.get(currentRow.server) ?? []}
              startedFromAll={startedFromAll.has(currentRow.server)}
              defaultQuery={paneQuery}
              onlySelected={show === 'in_set'}
              disabled={disabled}
              onChange={onChange}
              onMode={(whole) => setMode(currentRow.server, whole)}
            />
          )}
        </div>
      </div>
    </div>
  );
}

function ServerPane({
  server,
  label,
  tools,
  draft,
  stale,
  startedFromAll,
  defaultQuery,
  onlySelected,
  disabled,
  onChange,
  onMode,
}: {
  server: string;
  label: string;
  tools: McpTool[];
  draft: ToolDraft;
  stale: StaleReference[];
  startedFromAll: boolean;
  defaultQuery: string;
  onlySelected: boolean;
  disabled: boolean;
  onChange: (next: ToolDraft) => void;
  onMode: (whole: boolean) => void;
}) {
  const whole = isWhole(draft, server);
  const isConsole = server === CONSOLE_SERVER;
  const staleEntries = stale.map((ref) => ref.entry);
  const keyOf = useMemo(() => new Map(tools.map((tool) => [toolShortName(tool), tool.name])), [tools]);
  const shortOf = useMemo(() => new Map(tools.map((tool) => [tool.name, toolShortName(tool)])), [tools]);
  const picked = pickedOf(draft, server);
  const selected = new Set(picked.flatMap((entry) => (shortOf.has(entry) ? [shortOf.get(entry)!] : [])));

  const switchMode = (event: KeyboardEvent<HTMLDivElement>) => {
    if (!['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown'].includes(event.key)) return;
    event.preventDefault();
    onMode(!whole);
    // The checked radio is the one that takes focus, as in a native radio group.
    const radios = event.currentTarget.querySelectorAll<HTMLButtonElement>('[role="radio"]');
    radios[whole ? 0 : 1]?.focus();
  };

  return (
    <section className="flex min-h-0 flex-1 flex-col gap-3" aria-labelledby={paneHeadingId(server)}>
      <div className="flex flex-wrap items-baseline gap-2">
        <h3 id={paneHeadingId(server)} tabIndex={-1} className="text-base font-semibold outline-none">
          {label}
        </h3>
        <span className="text-xs text-muted-foreground">
          {label !== server && <code>{server}</code>}
          {label !== server && ' · '}
          {tools.length} {tools.length === 1 ? 'tool' : 'tools'}
          {whole ? ` · all ${tools.length}, and any added later` : ` · ${selected.size} chosen`}
        </span>
      </div>

      {!isConsole && (
        <div className="flex flex-wrap gap-2" role="radiogroup" aria-label={`Tools of ${label}`} onKeyDown={switchMode}>
          <Button
            type="button"
            size="sm"
            role="radio"
            aria-checked={!whole}
            tabIndex={whole ? -1 : 0}
            variant={whole ? 'outline' : 'default'}
            disabled={disabled}
            onClick={() => whole && onMode(false)}
          >
            Chosen tools
          </Button>
          <Button
            type="button"
            size="sm"
            role="radio"
            aria-checked={whole}
            tabIndex={whole ? 0 : -1}
            variant={whole ? 'default' : 'outline'}
            disabled={disabled}
            onClick={() => !whole && onMode(true)}
          >
            {WHOLE_LABEL}
          </Button>
        </div>
      )}

      {whole && (
        <Alert className="border-amber-500/50 bg-amber-500/10" data-testid="whole-server-warning">
          <AlertTriangle className="h-4 w-4 text-amber-600" />
          <AlertDescription>{wholeWarning(label, tools.length)}</AlertDescription>
        </Alert>
      )}
      {!whole && startedFromAll && (
        <p className="text-xs text-muted-foreground" data-testid="started-from-all">
          Started from the {tools.length} tools listed now. Untick what you don't want. Tools added later stay out.
        </p>
      )}

      {!whole && stale.length > 0 && (
        <div className="max-h-40 shrink-0 overflow-y-auto rounded-md border border-amber-500/50" data-testid="stale-rows">
          <div className="flex items-center justify-between gap-2 px-3 py-1.5">
            <p className="text-[11px] font-medium uppercase tracking-wide text-amber-700">Not found ({stale.length})</p>
            <Button
              type="button"
              size="sm"
              variant="ghost"
              className="h-7 text-xs"
              disabled={disabled}
              onClick={() => onChange(removeEntries(draft, staleEntries))}
            >
              Remove {stale.length === 1 ? 'it' : `these ${stale.length}`}
            </Button>
          </div>
          <ul className="divide-y border-t">
            {stale.map((ref) => {
              const id = `stale-${ref.entry}`;
              return (
                <li key={ref.entry} className="flex items-start gap-2 px-3 py-1.5">
                  <Checkbox
                    id={id}
                    className="mt-0.5"
                    checked
                    disabled={disabled}
                    onCheckedChange={() => onChange(removeEntries(draft, [ref.entry]))}
                  />
                  <label htmlFor={id} className="min-w-0 flex-1 cursor-pointer">
                    <code className="break-all text-xs">{entryText(ref.entry)}</code>
                    <span className="ml-2 text-xs text-amber-700">{staleNote(ref, label)}</span>
                  </label>
                </li>
              );
            })}
          </ul>
        </div>
      )}

      <ToolChecklist
        tools={tools.map((tool) => ({ name: toolShortName(tool), description: tool.description }))}
        selected={selected}
        locked={whole}
        disabled={disabled}
        defaultQuery={defaultQuery}
        defaultFilter={onlySelected ? 'selected' : 'all'}
        fill
        oneLine
        onChange={(next) =>
          onChange(
            // The server's stale entries are kept: only unticking them above removes them.
            setPicked(draft, server, [...staleEntries, ...[...next].flatMap((short) => (keyOf.has(short) ? [keyOf.get(short)!] : []))]),
          )
        }
      />
    </section>
  );
}

function UnknownServerPane({
  server,
  entries,
  disabled,
  onRemove,
}: {
  server: string;
  entries: string[];
  disabled: boolean;
  onRemove: (entries: string[]) => void;
}) {
  return (
    <section className="min-h-0 space-y-3 overflow-y-auto" data-testid="unknown-server-pane">
      <div className="flex flex-wrap items-baseline gap-2">
        <h3 id={paneHeadingId(server)} tabIndex={-1} className="text-base font-semibold outline-none">
          <code>{server}</code>
        </h3>
        <span className="text-xs text-muted-foreground">not in your tool list</span>
      </div>
      <div className="flex flex-wrap items-start justify-between gap-2">
        <p className="max-w-prose text-sm text-muted-foreground">
          You don't have this server, so its tools can't be checked. Members who have it still see these tools.
        </p>
        <Button type="button" size="sm" variant="outline" disabled={disabled} onClick={() => onRemove(entries)}>
          Remove {entries.length === 1 ? 'it' : `these ${entries.length}`}
        </Button>
      </div>
      <ul className="divide-y rounded-md border">
        {entries.map((entry) => {
          const id = `unknown-${entry}`;
          return (
            <li key={entry} className="flex items-start gap-2 px-3 py-1.5">
              <Checkbox id={id} className="mt-0.5" checked disabled={disabled} onCheckedChange={() => onRemove([entry])} />
              <label htmlFor={id} className="min-w-0 flex-1 cursor-pointer">
                <code className="break-all text-xs">{entry}</code>
                {entry.endsWith('/*') && <span className="ml-2 text-xs text-muted-foreground">every tool of the server</span>}
              </label>
            </li>
          );
        })}
      </ul>
    </section>
  );
}

function ConnectPane({
  need,
  label,
  entries,
}: {
  need: McpServerNeedsConnection | undefined;
  label: string;
  entries: string[];
}) {
  return (
    <section className="min-h-0 space-y-3 overflow-y-auto" data-testid="connect-pane">
      <h3 className="text-base font-semibold">{label}</h3>
      <p className="max-w-prose text-sm text-muted-foreground">
        Connect {label} to see its tools here{need?.message ? `: ${need.message}` : '.'}{' '}
        {need?.connect_url && (
          <a href={need.connect_url} className="inline-flex items-center gap-1 underline">
            Connect <ExternalLink className="h-3 w-3" />
          </a>
        )}
      </p>
      {entries.length > 0 && (
        <>
          <p className="text-xs text-muted-foreground">
            In this set already ({entries.length}); connect {label} to check or change them.
          </p>
          <ul className="divide-y rounded-md border">
            {entries.map((entry) => (
              <li key={entry} className="px-3 py-1.5">
                <code className="break-all text-xs">{entry}</code>
              </li>
            ))}
          </ul>
        </>
      )}
    </section>
  );
}

function SearchResults({
  matches,
  draft,
  label,
  disabled,
  onToggle,
  onShowAll,
}: {
  matches: Map<string, McpTool[]>;
  draft: ToolDraft;
  label: ServerLabeller;
  disabled: boolean;
  onToggle: (entry: string) => void;
  onShowAll: (server: string) => void;
}) {
  if (matches.size === 0) {
    return <p className="rounded-md border p-6 text-center text-sm text-muted-foreground">No tool matches.</p>;
  }
  const servers = [...matches.keys()].sort((a, b) => label(a).localeCompare(label(b)));
  return (
    <ScrollArea
      className="min-h-0 flex-1 rounded-md border [&_[data-slot=scroll-area-viewport]>div]:!block"
      data-testid="tool-set-search-results"
    >
      {servers.map((server) => {
        const tools = matches.get(server) ?? [];
        const whole = isWhole(draft, server);
        const picked = new Set(pickedOf(draft, server));
        return (
          <section key={server} aria-label={label(server)}>
            <div className="sticky top-0 flex items-center justify-between gap-2 border-b bg-muted px-3 py-1.5">
              <p className="text-sm font-medium">
                {label(server)}
                {whole && <span className="ml-2 text-xs font-normal text-amber-700">all tools</span>}
              </p>
              <Button type="button" size="sm" variant="ghost" className="h-7 text-xs" onClick={() => onShowAll(server)}>
                {tools.length > RESULTS_PER_SERVER ? `Show all ${tools.length} in ${label(server)}` : `Open ${label(server)}`}
              </Button>
            </div>
            <ul className="divide-y">
              {tools.slice(0, RESULTS_PER_SERVER).map((tool) => {
                const id = `result-${tool.name}`;
                return (
                  <li key={tool.name} className="flex items-start gap-2 px-3 py-1.5">
                    <Checkbox
                      id={id}
                      className="mt-0.5"
                      checked={whole || picked.has(tool.name)}
                      disabled={disabled || whole}
                      onCheckedChange={() => onToggle(tool.name)}
                    />
                    <label htmlFor={id} className={cn('min-w-0 flex-1', !whole && 'cursor-pointer')}>
                      <code className="break-all text-xs">{toolShortName(tool)}</code>
                      {whole && <span className="ml-2 text-xs text-muted-foreground">(locked)</span>}
                      {tool.description && (
                        <span className="block truncate text-xs text-muted-foreground" title={tool.description}>
                          {tool.description}
                        </span>
                      )}
                    </label>
                  </li>
                );
              })}
            </ul>
          </section>
        );
      })}
    </ScrollArea>
  );
}
