import { useState } from 'react';
import { useMutation } from '@tanstack/react-query';
import { Loader2, Search } from 'lucide-react';
import type { GatewayMcpServer, GatewayMcpServerDiscovery, GatewayMcpServerUpdate } from '@/api/generated';
import {
  discoverMcpServerApiV1AdminMcpServersDiscoverPostMutation,
  updateMcpServerApiV1AdminMcpServersNamePatchMutation,
} from '@/api/generated/@tanstack/react-query.gen';
import { formatApiError } from '@/api/scheduler';
import { Alert, AlertDescription } from '@/components/ui/alert';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { ConfirmDialog } from '@/components/admin/ConfirmDialog';
import { NannosForm } from '@/components/nannos/NannosForm';
import { DiscoveryResult } from './DiscoveryResult';
import { SignInSection } from './SignInSection';
import { useReservedRedirectUri } from './useReservedRedirectUri';
import { serverLabel, serverLabelWithSlug } from './access';
import {
  applyDiscovery,
  loginBody,
  nannosServerFields,
  serverFormFrom,
  sharedHeadersOf,
  signInProblems,
  type ServerFormState,
} from './serverForm';

/** What a new Check server would change in the form, field by field. */
const DIFF_FIELDS: Array<[keyof ServerFormState, string]> = [
  ['transport', 'Transport'],
  ['auth', 'Sign-in'],
  ['loginMode', 'OAuth app'],
  ['resourceUrl', 'Resource URL'],
  ['authorizeUrl', 'Authorize URL'],
  ['tokenUrl', 'Token URL'],
  ['revocationUrl', 'Revocation URL'],
  ['tokenAuthMethod', 'Client authentication'],
];

/**
 * Edit a server's details and how users sign in. Access is not here (Manage access), so
 * saving never rewrites who may use it. Check server again shows what it would change and
 * lets the admin apply it or keep the current values. A switch that signs users out is
 * confirmed, with their number, before the save.
 */
export function EditServerDialog({
  server,
  onClose,
  onSaved,
}: {
  /** Mount with `key={server.name}`: the form starts from it. */
  server: GatewayMcpServer;
  onClose: () => void;
  onSaved: () => void;
}) {
  const [form, setForm] = useState<ServerFormState>(() => serverFormFrom(server));
  const [discovery, setDiscovery] = useState<GatewayMcpServerDiscovery | null>(null);
  const [pending, setPending] = useState<ServerFormState | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [confirming, setConfirming] = useState(false);
  // A server that has a sign-in keeps its redirect URI for good; one that gets a sign-in
  // now is given a URI reserved for it, sent with the login.
  const reserved = useReservedRedirectUri(!server.login);
  const redirectUri = server.login?.redirect_uri ?? reserved?.redirectUri ?? null;
  const discover = useMutation(discoverMcpServerApiV1AdminMcpServersDiscoverPostMutation());
  const update = useMutation(updateMcpServerApiV1AdminMcpServersNamePatchMutation());

  const set = <K extends keyof ServerFormState>(key: K, value: ServerFormState[K]) =>
    setForm((f) => ({ ...f, [key]: value }));
  const problems = [
    ...(!form.displayName.trim() ? ['Display name: required'] : []),
    ...(!form.url.trim() ? ['URL: required'] : []),
    ...signInProblems(form, server),
  ];
  const holders = (server.login?.connected_users ?? 0) + (server.login?.expired_users ?? 0);
  const signsOut =
    !!server.login && holders > 0 && (form.auth !== 'user_login' || server.login.auth_mode !== form.loginMode);
  const diff = pending
    ? DIFF_FIELDS.filter(([key]) => String(pending[key] ?? '') !== String(form[key] ?? ''))
    : [];

  const checkAgain = async () => {
    setError(null);
    try {
      const found = await discover.mutateAsync({ body: { url: form.url.trim() } });
      setDiscovery(found);
      setPending(applyDiscovery(form, found, true));
    } catch (e) {
      setError(formatApiError(e));
    }
  };

  const save = async (confirmReconnect: boolean): Promise<boolean> => {
    setError(null);
    const body: GatewayMcpServerUpdate = {
      display_name: form.displayName.trim(),
      description: form.description.trim() || null,
      url: form.url.trim(),
      transport: form.transport,
      auth: form.auth ?? 'none',
    };
    if (form.auth === 'shared_key') {
      const parsed = sharedHeadersOf(form.sharedHeaders);
      if ('headers' in parsed && Object.keys(parsed.headers).length > 0) body.shared_headers = parsed.headers;
    }
    if (form.auth === 'user_login') {
      body.login = loginBody(form, server);
      if (!server.login && reserved) body.login.callback_id = reserved.callbackId;
    }
    if (confirmReconnect) body.confirm_reconnect = true;
    try {
      await update.mutateAsync({ path: { name: server.name }, body });
      onSaved();
      onClose();
      return true;
    } catch (e) {
      const message = formatApiError(e);
      // The backend knows best when a switch signs users out: ask, then save again.
      if (message.includes('Confirm to switch')) setConfirming(true);
      else setError(message);
      return false;
    }
  };

  return (
    <>
      <Dialog open onOpenChange={(o) => !o && !update.isPending && onClose()}>
        <DialogContent className="sm:max-w-2xl max-h-[90vh] overflow-y-auto">
          <NannosForm
            type="McpServer"
            id={server.name}
            fields={nannosServerFields(form, set, true) as never}
            save={() => save(false)}
          />
          <DialogHeader>
            <DialogTitle>Edit {serverLabelWithSlug(server)}</DialogTitle>
            <DialogDescription>
              Its details and how users sign in. Who may use it is under Manage access.
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-4 py-2">
            <div className="flex items-end gap-2">
              <div className="flex-1 space-y-1">
                <Label htmlFor="edit-url">Server URL</Label>
                <Input id="edit-url" value={form.url} onChange={(e) => set('url', e.target.value)} />
              </div>
              <Button variant="outline" onClick={() => void checkAgain()} disabled={!form.url.trim() || discover.isPending}>
                {discover.isPending ? <Loader2 className="h-4 w-4 mr-2 animate-spin" /> : <Search className="h-4 w-4 mr-2" />}
                Check server
              </Button>
              <div className="space-y-1">
                <Label htmlFor="edit-transport">Transport</Label>
                <Select value={form.transport} onValueChange={(v) => set('transport', v as ServerFormState['transport'])}>
                  <SelectTrigger id="edit-transport" className="w-24">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="http">HTTP</SelectItem>
                    <SelectItem value="sse">SSE</SelectItem>
                  </SelectContent>
                </Select>
              </div>
            </div>
            {discovery && <DiscoveryResult discovery={discovery} redirectUri={redirectUri} />}
            {pending && (
              <div className="space-y-2 rounded-md border p-3 text-sm" data-testid="discovery-diff">
                {diff.length === 0 ? (
                  <p className="text-xs text-muted-foreground">Check server found nothing to change.</p>
                ) : (
                  <>
                    <p className="text-xs font-medium">Check server would change:</p>
                    <ul className="space-y-0.5 text-xs">
                      {diff.map(([key, text]) => (
                        <li key={key}>
                          {text}: <span className="text-muted-foreground">{String(form[key] || '—')}</span> →{' '}
                          {String(pending[key] || '—')}
                        </li>
                      ))}
                    </ul>
                  </>
                )}
                <div className="flex gap-2">
                  {diff.length > 0 && (
                    <Button
                      size="sm"
                      onClick={() => {
                        setForm(pending);
                        setPending(null);
                      }}
                    >
                      Apply
                    </Button>
                  )}
                  <Button size="sm" variant="outline" onClick={() => setPending(null)}>
                    {diff.length > 0 ? 'Keep current' : 'OK'}
                  </Button>
                </div>
              </div>
            )}
            <div className="space-y-1">
              <Label htmlFor="edit-display-name">Display name</Label>
              <Input id="edit-display-name" value={form.displayName} onChange={(e) => set('displayName', e.target.value)} />
            </div>
            <div className="space-y-1">
              <Label htmlFor="edit-description">Description (optional)</Label>
              <Input id="edit-description" value={form.description} onChange={(e) => set('description', e.target.value)} />
            </div>
            <SignInSection
              form={form}
              set={set}
              discovery={discovery}
              editing={server}
              redirectUri={redirectUri}
              serverLabel={serverLabel(server)}
            />
            {problems.length > 0 && <p className="text-xs text-destructive">{problems[0]}</p>}
            {error && (
              <Alert variant="destructive">
                <AlertDescription>{error}</AlertDescription>
              </Alert>
            )}
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={onClose} disabled={update.isPending}>
              Cancel
            </Button>
            <Button
              onClick={() => (signsOut ? setConfirming(true) : void save(false))}
              disabled={problems.length > 0 || update.isPending || !!pending}
            >
              {update.isPending && <Loader2 className="h-4 w-4 mr-2 animate-spin" />}
              Save
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
      {confirming && (
        <ConfirmDialog
          open
          onOpenChange={(o) => !o && !update.isPending && setConfirming(false)}
          title="Sign users out?"
          description={
            holders > 0
              ? `This change signs out the ${holders} connected user${holders === 1 ? '' : 's'}; they must connect again.`
              : 'This change signs out the users connected to it; they must connect again.'
          }
          confirmLabel="Switch and sign them out"
          variant="destructive"
          isLoading={update.isPending}
          onConfirm={() => {
            setConfirming(false);
            void save(true);
          }}
        />
      )}
    </>
  );
}
