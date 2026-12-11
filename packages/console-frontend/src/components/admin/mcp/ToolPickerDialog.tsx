import { useEffect, useState } from 'react';
import { useMutation } from '@tanstack/react-query';
import { ExternalLink, Loader2, RefreshCw } from 'lucide-react';
import type { GatewayMcpServerTestResult } from '@/api/generated';
import { getMcpServerToolsApiV1AdminMcpServersNameToolsGet } from '@/api/generated';
import { testMcpServerApiV1AdminMcpServersNameTestPostMutation } from '@/api/generated/@tanstack/react-query.gen';
import { formatApiError } from '@/api/scheduler';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { ToolChecklist, type ChecklistTool } from './ToolChecklist';

function splitTools(value: string): string[] {
  return Array.from(new Set(value.split(/[\s,]+/).map((t) => t.trim()).filter(Boolean)));
}

/**
 * "Choose {server} tools for {group}": the server's tools, searchable, with filters and
 * select-all-shown. The list is the server's last listed one (no live call, so no own
 * sign-in needed); ↻ lists it live, and a server never listed is listed live at once. A
 * server not registered yet passes the tools Check server found. When nothing can be listed, tool
 * names can be typed — said plainly that they are not checked.
 */
export function ToolPickerDialog({
  open,
  serverName,
  serverLabel,
  forWhom,
  initial,
  knownTools,
  onCancel,
  onSave,
}: {
  open: boolean;
  /** The registered server to list (omit for one not registered yet). */
  serverName?: string;
  serverLabel: string;
  /** "sales-ops", "2 groups". */
  forWhom: string;
  initial: string[];
  /** Tools already known (Check server's list) — used when there is no server to list. */
  knownTools?: ChecklistTool[] | null;
  onCancel: () => void;
  onSave: (tools: string[]) => void;
}) {
  const [selected, setSelected] = useState<Set<string>>(new Set(initial));
  const [typed, setTyped] = useState('');
  const [list, setList] = useState<GatewayMcpServerTestResult | null>(null);
  const [listedAt, setListedAt] = useState<Date | null>(null);
  const [error, setError] = useState<string | null>(null);
  const listTools = useMutation(testMcpServerApiV1AdminMcpServersNameTestPostMutation());

  const load = async () => {
    if (!serverName) return;
    setError(null);
    try {
      const result = await listTools.mutateAsync({ path: { name: serverName } });
      setList(result);
      setListedAt(new Date());
    } catch (e) {
      setError(formatApiError(e));
    }
  };

  useEffect(() => {
    if (!open) return;
    setSelected(new Set(initial));
    setTyped('');
    setError(null);
    setList(null);
    setListedAt(null);
    if (serverName) {
      void getMcpServerToolsApiV1AdminMcpServersNameToolsGet({ path: { name: serverName } }).then(({ data }) => {
        if (data?.listed_at) {
          setList({ ok: true, tools: data.tools ?? [] } as GatewayMcpServerTestResult);
          setListedAt(new Date(data.listed_at));
        } else {
          void load();
        }
      }, () => void load());
    }
    // `initial` is read when the dialog opens, not on every parent render.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, serverName]);

  const tools: ChecklistTool[] | null = list?.ok ? (list.tools ?? []) : !serverName ? (knownTools ?? null) : null;
  const picked = tools ? Array.from(selected) : Array.from(new Set([...selected, ...splitTools(typed)]));

  return (
    <Dialog open={open} onOpenChange={(o) => !o && onCancel()}>
      <DialogContent className="sm:max-w-2xl max-h-[90vh] overflow-y-auto">
        <DialogHeader>
          <DialogTitle>
            Choose {serverLabel} tools for {forWhom}
          </DialogTitle>
          <DialogDescription className="flex items-center gap-2">
            {tools ? `${tools.length} tools` : 'Tools'}
            {listedAt && ` · listed ${listedAt.toLocaleTimeString()}`}
            {serverName && (
              <Button
                type="button"
                variant="ghost"
                size="sm"
                className="h-6 px-2"
                onClick={() => void load()}
                disabled={listTools.isPending}
                aria-label="List again"
              >
                <RefreshCw className="h-3 w-3" />
              </Button>
            )}
          </DialogDescription>
        </DialogHeader>
        {listTools.isPending && (
          <div className="flex items-center gap-2 text-sm text-muted-foreground">
            <Loader2 className="h-4 w-4 animate-spin" />
            Listing the server's tools…
          </div>
        )}
        {error && <p className="text-sm text-destructive">{error}</p>}
        {list && !list.ok && (
          <div className="space-y-2 text-sm">
            <p className="text-muted-foreground">
              {list.needs_login
                ? `Connect your own ${serverLabel} account to list its tools — then press ↻.`
                : list.error}
            </p>
            {list.needs_login && list.connect_url && (
              <Button asChild variant="outline" size="sm">
                <a href={list.connect_url} target="_blank" rel="noreferrer">
                  Connect your account
                  <ExternalLink className="h-3 w-3 ml-2" />
                </a>
              </Button>
            )}
          </div>
        )}
        {tools ? (
          <ToolChecklist tools={tools} selected={selected} onChange={setSelected} />
        ) : (
          !listTools.isPending && (
            <div className="space-y-1">
              {selected.size > 0 && <ToolChecklist tools={[]} selected={selected} onChange={setSelected} />}
              <Label htmlFor="picker-typed" className="text-xs font-normal text-muted-foreground">
                Type tool names (names aren't checked against the server)
              </Label>
              <Input
                id="picker-typed"
                className="h-8 font-mono text-xs"
                placeholder="search, read"
                value={typed}
                onChange={(e) => setTyped(e.target.value)}
              />
            </div>
          )
        )}
        <p className="text-xs text-muted-foreground">
          {picked.length} selected. New tools the server adds later stay off for {forWhom}.
        </p>
        <DialogFooter>
          <Button variant="outline" onClick={onCancel}>
            Cancel
          </Button>
          <Button onClick={() => onSave(picked)} disabled={picked.length === 0}>
            Save {picked.length} tool{picked.length === 1 ? '' : 's'}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
