import { useState } from 'react';
import { CheckCircle2, Loader2, XCircle } from 'lucide-react';
import type { GatewayMcpServer } from '@/api/generated';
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
import { ServerAccessEditor } from './ServerAccessEditor';
import { applyGrantChanges, draftsOf, type GrantChangeResult, type GrantDrafts } from './grants';
import { serverLabel, serverLabelWithSlug } from './access';
import { ConfirmDialog } from '@/components/admin/ConfirmDialog';
import { movingConfirmation, type MovingConfirmation } from './takeover';
import type { GatanaState } from './gatanaServers';

/**
 * Manage who may use one server, config-file servers included (grants live in Nannos).
 * Saving writes each changed grant through the per-grant routes and stays open with the
 * result of every change.
 */
export function ServerAccessDialog({
  server,
  moving = false,
  gatana = 'known',
  onClose,
  onSaved,
}: {
  /** Mount with `key={server.name}`: the drafts start from its grants. */
  server: GatewayMcpServer;
  /** Gatana serves the name too (the takeover rule): removing and granting are confirmed. */
  moving?: boolean;
  /** What is known about Gatana's servers: until settled, changes are confirmed with a hedge. */
  gatana?: GatanaState;
  onClose: () => void;
  onSaved: () => void;
}) {
  const [drafts, setDrafts] = useState<GrantDrafts>(() => draftsOf(server));
  const [results, setResults] = useState<GrantChangeResult[] | null>(null);
  const [saving, setSaving] = useState(false);
  const [confirm, setConfirm] = useState<MovingConfirmation | null>(null);

  const failed = (results ?? []).filter((r) => r.error);

  const save = async (confirmed = false) => {
    const ask = confirmed ? null : movingConfirmation(server, moving, draftsOf(server), drafts, gatana);
    if (ask) {
      setConfirm(ask);
      return;
    }
    setConfirm(null);
    setSaving(true);
    try {
      setResults(await applyGrantChanges(server.name, draftsOf(server), drafts));
    } finally {
      setSaving(false);
      onSaved();
    }
  };

  return (
    <>
    <Dialog open onOpenChange={(open) => !open && !saving && onClose()}>
      <DialogContent className="sm:max-w-3xl max-h-[90vh] overflow-y-auto">
        <DialogHeader>
          <DialogTitle>Who can use {serverLabelWithSlug(server)}?</DialogTitle>
          <DialogDescription>Changes apply within seconds of saving.</DialogDescription>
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
          <ServerAccessEditor
            value={drafts}
            onChange={setDrafts}
            serverName={server.name}
            serverLabel={serverLabel(server)}
          />
        )}
        <DialogFooter>
          {results ? (
            <Button onClick={onClose}>Close</Button>
          ) : (
            <>
              <Button variant="outline" onClick={onClose} disabled={saving}>
                Cancel
              </Button>
              <Button onClick={() => void save()} disabled={saving}>
                {saving && <Loader2 className="h-4 w-4 mr-2 animate-spin" />}
                Save access
              </Button>
            </>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
    {confirm && (
      <ConfirmDialog
        open
        onOpenChange={(o) => !o && setConfirm(null)}
        title={confirm.title}
        description={confirm.description}
        confirmLabel={confirm.confirmLabel}
        onConfirm={() => void save(true)}
      />
    )}
    </>
  );
}
