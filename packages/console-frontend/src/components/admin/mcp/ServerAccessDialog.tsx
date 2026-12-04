import { useEffect, useState } from 'react';
import { useMutation } from '@tanstack/react-query';
import { CheckCircle2, Loader2, XCircle } from 'lucide-react';
import type { GatewayMcpServer, GatewayMcpServerTestResult } from '@/api/generated';
import { testMcpServerApiV1AdminMcpServersNameTestPostMutation } from '@/api/generated/@tanstack/react-query.gen';
import { Button } from '@/components/ui/button';
import { Alert, AlertDescription } from '@/components/ui/alert';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { ServerGroupsSection, type GrantDrafts } from './ServerGroupsSection';
import { applyGrantChanges, draftsOf, draftsProblem, type GrantChangeResult } from './grants';
import { serverLabel } from './access';

/**
 * Manage who may use one server, config-file servers included (grants live in Nannos).
 * Saving writes each changed grant through the per-grant routes and stays open with the
 * result of every change.
 */
export function ServerAccessDialog({
  server,
  onClose,
  onSaved,
}: {
  server: GatewayMcpServer | null;
  onClose: () => void;
  onSaved: () => void;
}) {
  const [drafts, setDrafts] = useState<GrantDrafts>({});
  const [results, setResults] = useState<GrantChangeResult[] | null>(null);
  const [saving, setSaving] = useState(false);
  const [toolList, setToolList] = useState<GatewayMcpServerTestResult | null>(null);
  const listTools = useMutation(testMcpServerApiV1AdminMcpServersNameTestPostMutation());

  useEffect(() => {
    setDrafts(draftsOf(server));
    setResults(null);
    setToolList(null);
  }, [server]);

  if (!server) return null;
  const problem = draftsProblem(drafts);
  const failed = (results ?? []).filter((r) => r.error);

  const save = async () => {
    setSaving(true);
    try {
      setResults(await applyGrantChanges(server.name, draftsOf(server), drafts));
    } finally {
      setSaving(false);
      onSaved();
    }
  };

  return (
    <Dialog open onOpenChange={(open) => !open && !saving && onClose()}>
      <DialogContent className="sm:max-w-2xl max-h-[90vh] overflow-y-auto">
        <DialogHeader>
          <DialogTitle>Who can use {serverLabel(server)}?</DialogTitle>
          <DialogDescription>
            A user gets the tools of every group they're in. Changes apply within seconds.
          </DialogDescription>
        </DialogHeader>
        {results ? (
          <div className="space-y-2" data-testid="access-results">
            {results.length === 0 && <p className="text-sm text-muted-foreground">Nothing changed.</p>}
            <ul className="space-y-1 text-sm">
              {results.map((r) => (
                <li key={`${r.action}-${r.group}`} className="flex items-start gap-2">
                  {r.error ? (
                    <XCircle className="h-4 w-4 mt-0.5 text-destructive shrink-0" />
                  ) : (
                    <CheckCircle2 className="h-4 w-4 mt-0.5 text-green-600 shrink-0" />
                  )}
                  <span>
                    {r.group}: {r.action === 'removed' ? 'access removed' : r.action === 'granted' ? 'granted' : 'tools changed'}
                    {r.error ? ` — ${r.error}` : ''}
                  </span>
                </li>
              ))}
            </ul>
            {failed.length > 0 && (
              <Alert variant="destructive">
                <AlertDescription>
                  {failed.length} change{failed.length === 1 ? '' : 's'} failed; the others were saved.
                </AlertDescription>
              </Alert>
            )}
          </div>
        ) : (
          <ServerGroupsSection
            value={drafts}
            onChange={setDrafts}
            serverName={serverLabel(server)}
            tools={toolList?.ok ? (toolList.tools ?? []) : null}
            toolsLoading={listTools.isPending}
            onWantTools={() => {
              if (!listTools.isPending && !toolList) {
                void listTools.mutateAsync({ path: { name: server.name } }).then(setToolList, () => setToolList(null));
              }
            }}
          />
        )}
        {problem && !results && <p className="text-xs text-destructive">{problem}</p>}
        <DialogFooter>
          {results ? (
            <Button onClick={onClose}>Close</Button>
          ) : (
            <>
              <Button variant="outline" onClick={onClose} disabled={saving}>
                Cancel
              </Button>
              <Button onClick={() => void save()} disabled={saving || !!problem}>
                {saving && <Loader2 className="h-4 w-4 mr-2 animate-spin" />}
                Save access
              </Button>
            </>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
