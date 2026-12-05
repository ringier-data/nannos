import { useState } from 'react';
import { useMutation } from '@tanstack/react-query';
import { AlertTriangle, CheckCircle2, Info, Loader2, Search, XCircle } from 'lucide-react';
import type { GatewayMcpServer, GatewayMcpServerCreate, GatewayMcpServerDiscovery } from '@/api/generated';
import {
  createMcpServerApiV1AdminMcpServersPostMutation,
  discoverMcpServerApiV1AdminMcpServersDiscoverPostMutation,
  testMcpServerApiV1AdminMcpServersNameTestPostMutation,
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
import { NannosForm } from '@/components/nannos/NannosForm';
import { ConfirmDialog } from '@/components/admin/ConfirmDialog';
import { cn } from '@/lib/utils';
import { DiscoveryResult } from './DiscoveryResult';
import { groupsAndPeople, serverLabelWithSlug } from './access';
import { ServerAccessEditor } from './ServerAccessEditor';
import { SignInSection } from './SignInSection';
import { useReservedRedirectUri } from './useReservedRedirectUri';
import { takeoverNotice } from './takeover';
import {
  SERVER_NAME_PATTERN,
  applyDiscovery,
  emptyServerForm,
  loginBody,
  nannosServerFields,
  sharedHeadersOf,
  signInProblems,
  type ServerFormState,
} from './serverForm';

const STEPS = ['Connect', 'Name', 'Sign-in', 'Access', 'Review'] as const;
type Step = 0 | 1 | 2 | 3 | 4;

interface RunLine {
  ok: boolean | null;
  text: string;
}

const AUTH_TEXT = { none: 'No sign-in', shared_key: 'One shared key', user_login: 'Each user signs in' } as const;

/**
 * Adding a server, Check server first: Connect → Name → Sign-in → Access → Review. Ending
 * with nobody granted is an explicit choice. Adding then runs in a window that stays open:
 * register (with its sign-in and grants), then list the tools — "Back to form" keeps every
 * value on a failure. The redirect URI is reserved when the wizard opens (it is keyed on an
 * id, not the name). Once anything is entered, a click outside or Escape does nothing and
 * Cancel asks before discarding. A name Gatana serves is taken over here: the Name step
 * says so (information, not a block).
 */
export function AddServerWizard({
  open,
  gateways,
  existingNames,
  gatanaNames = [],
  presetName,
  onClose,
  onAdded,
}: {
  open: boolean;
  gateways: string[];
  existingNames: string[];
  /** The servers Gatana serves (for anyone): a name among them is taken over by adding it. */
  gatanaNames?: string[];
  /**
   * "Move to Nannos…" from a Gatana row: the name is that server's, locked — the same name is
   * what takes it over. Mount with `key={presetName}` so the form starts from it.
   */
  presetName?: string;
  onClose: () => void;
  onAdded: (server: GatewayMcpServer) => void;
}) {
  const [step, setStep] = useState<Step>(0);
  const startForm = (): ServerFormState => ({
    ...emptyServerForm(gateways[0] ?? 'litellm'),
    ...(presetName ? { name: presetName } : {}),
  });
  const [form, setForm] = useState<ServerFormState>(startForm);
  const [discovery, setDiscovery] = useState<GatewayMcpServerDiscovery | null>(null);
  const [discoveryError, setDiscoveryError] = useState<string | null>(null);
  const [manual, setManual] = useState(false);
  const [run, setRun] = useState<{ lines: RunLine[]; done: boolean; server?: GatewayMcpServer } | null>(null);
  const [confirmDiscard, setConfirmDiscard] = useState(false);
  const reserved = useReservedRedirectUri(open);

  const discover = useMutation(discoverMcpServerApiV1AdminMcpServersDiscoverPostMutation());
  const create = useMutation(createMcpServerApiV1AdminMcpServersPostMutation());
  const listTools = useMutation(testMcpServerApiV1AdminMcpServersNameTestPostMutation());

  const set = <K extends keyof ServerFormState>(key: K, value: ServerFormState[K]) =>
    setForm((f) => ({ ...f, [key]: value }));
  const label = form.displayName || form.name || 'the server';
  const reset = () => {
    setStep(0);
    setForm(startForm());
    setDiscovery(null);
    setDiscoveryError(null);
    setManual(false);
    setRun(null);
  };
  const close = () => {
    setConfirmDiscard(false);
    reset();
    onClose();
  };
  // Something typed that is not saved yet: an outside click or Escape must not lose it.
  const dirty =
    !run?.server &&
    (step > 0 ||
      !!form.url.trim() ||
      (!!form.name && form.name !== presetName) ||
      !!form.displayName.trim() ||
      manual ||
      !!discovery);
  const busy = create.isPending || listTools.isPending;
  const askToClose = () => {
    if (busy) return;
    if (dirty) setConfirmDiscard(true);
    else close();
  };
  const takeover = takeoverNotice(form.name, gatanaNames);

  const checkServer = async () => {
    setDiscoveryError(null);
    try {
      const found = await discover.mutateAsync({ body: { url: form.url.trim() } });
      setDiscovery(found);
      setForm((f) => applyDiscovery(f, found, false));
    } catch (error) {
      setDiscoveryError(formatApiError(error));
    }
  };

  const nameProblem = !form.name
    ? 'Name: required'
    : !SERVER_NAME_PATTERN.test(form.name)
      ? 'Name: lowercase letters, digits and "-", starting with a letter or digit'
      : existingNames.includes(form.name)
        ? 'Name: already used by another server'
        : !form.displayName.trim()
          ? 'Display name: required'
          : null;
  const signIn = signInProblems(form, null);
  const grantCount = Object.keys(form.grants).length;
  const accessProblem =
    !form.nobodyYet && grantCount === 0
      ? 'Access: grant it to groups, or choose "Nobody yet"'
      : Object.values(form.grants).find((g) => g.tools !== null && g.tools.length === 0)
        ? 'Access: a group with chosen tools needs at least one'
        : null;
  const blocked: Record<Step, string | null> = {
    0: !form.url.trim() ? 'Server URL: required' : !discovery && !manual ? 'Check the server first' : null,
    1: nameProblem,
    2: signIn[0] ?? null,
    3: accessProblem,
    4: null,
  };

  const add = async () => {
    const lines: RunLine[] = [];
    const show = (done = false, server?: GatewayMcpServer) => setRun({ lines: [...lines], done, server });
    lines.push({ ok: null, text: 'Registering at the gateway…' });
    show();
    const body: GatewayMcpServerCreate = {
      gateway: form.gateway,
      name: form.name,
      display_name: form.displayName.trim(),
      description: form.description.trim() || null,
      url: form.url.trim(),
      transport: form.transport,
      auth: form.auth ?? 'none',
      grants: form.nobodyYet ? [] : Object.entries(form.grants).map(([id, g]) => ({ group_id: Number(id), tools: g.tools })),
    };
    if (form.auth === 'shared_key') {
      const parsed = sharedHeadersOf(form.sharedHeaders);
      body.shared_headers = 'headers' in parsed ? parsed.headers : {};
    }
    if (form.auth === 'user_login') {
      body.login = loginBody(form, null);
      // The redirect URI shown in the form (and maybe registered at the provider) is this one.
      if (reserved) body.login.callback_id = reserved.callbackId;
    }
    let server: GatewayMcpServer;
    try {
      server = await create.mutateAsync({ body });
    } catch (error) {
      lines[0] = { ok: false, text: `Not added: ${formatApiError(error)}` };
      show(true);
      return;
    }
    lines[0] = { ok: true, text: 'Registered at the gateway' };
    if (form.auth === 'user_login') {
      lines.push({
        ok: true,
        text: `Sign-in set up (${form.loginMode === 'mcp_oauth' ? 'automatic registration' : 'your own OAuth app'})`,
      });
    }
    const people = (server.grants ?? []).reduce((n, g) => n + (g.member_count ?? 0), 0);
    lines.push(
      (server.grants ?? []).length > 0
        ? { ok: true, text: `Granted to ${groupsAndPeople((server.grants ?? []).length, people)}` }
        : { ok: false, text: "Nobody can use it yet — grant it to a group when you're ready" },
    );
    lines.push({ ok: null, text: 'Listing its tools…' });
    show();
    try {
      const result = await listTools.mutateAsync({ path: { name: server.name } });
      lines[lines.length - 1] = result.ok
        ? { ok: true, text: `Listed ${(result.tools ?? []).length} tools in ${result.elapsed_ms} ms` }
        : {
            ok: null,
            text: result.needs_login
              ? `Users connect their ${label} account the first time a tool needs it, or on their Connections page.`
              : `Tools not listed: ${result.error}`,
          };
    } catch (error) {
      lines[lines.length - 1] = { ok: false, text: `Tools not listed: ${formatApiError(error)}` };
    }
    show(true, server);
    onAdded(server);
  };

  return (
    <>
    <Dialog open={open} onOpenChange={(o) => !o && askToClose()}>
      <DialogContent
        className="sm:max-w-2xl max-h-[90vh] overflow-y-auto"
        onInteractOutside={(e) => {
          if (dirty || busy) e.preventDefault();
        }}
        onEscapeKeyDown={(e) => {
          if (dirty || busy) e.preventDefault();
        }}
      >
        {!run && (
          <NannosForm
            type="McpServer"
            id={undefined}
            fields={nannosServerFields(form, set, false) as never}
            dirty={!!form.url}
          />
        )}
        <DialogHeader>
          <DialogTitle>
            {run
              ? `Adding ${serverLabelWithSlug({ name: form.name, display_name: form.displayName })}`
              : presetName
                ? `Move ${presetName} to Nannos`
                : 'Add MCP server'}
          </DialogTitle>
          {!run && (
            <DialogDescription asChild>
              <ol className="flex flex-wrap gap-2 text-xs" aria-label="Steps">
                {STEPS.map((title, i) => (
                  <li
                    key={title}
                    aria-current={i === step ? 'step' : undefined}
                    className={cn(
                      'rounded-full border px-2 py-0.5',
                      i === step ? 'border-primary text-foreground' : 'text-muted-foreground',
                    )}
                  >
                    {i + 1} {title}
                  </li>
                ))}
              </ol>
            </DialogDescription>
          )}
        </DialogHeader>

        {run ? (
          <ul className="space-y-1.5 text-sm" data-testid="add-run">
            {run.lines.map((line, i) => (
              <li key={i} className="flex items-start gap-2">
                {line.ok === true ? (
                  <CheckCircle2 className="h-4 w-4 mt-0.5 text-green-600 shrink-0" />
                ) : line.ok === false ? (
                  i === 0 ? (
                    <XCircle className="h-4 w-4 mt-0.5 text-destructive shrink-0" />
                  ) : (
                    <AlertTriangle className="h-4 w-4 mt-0.5 text-amber-600 shrink-0" />
                  )
                ) : run.done ? (
                  <Info className="h-4 w-4 mt-0.5 text-muted-foreground shrink-0" />
                ) : (
                  <Loader2 className="h-4 w-4 mt-0.5 animate-spin shrink-0" />
                )}
                {line.text}
              </li>
            ))}
          </ul>
        ) : (
          <div className="space-y-4 py-2">
            {step === 0 && (
              <div className="space-y-3">
                <div className="flex items-end gap-2">
                  <div className="flex-1 space-y-2">
                    <Label htmlFor="add-url">Server URL</Label>
                    <Input
                      id="add-url"
                      placeholder="https://mcp.example.com/mcp"
                      value={form.url}
                      onChange={(e) => {
                        set('url', e.target.value);
                        setDiscovery(null);
                      }}
                      onKeyDown={(e) => {
                        if (e.key === 'Enter' && form.url.trim()) void checkServer();
                      }}
                    />
                  </div>
                  <Button onClick={() => void checkServer()} disabled={!form.url.trim() || discover.isPending}>
                    {discover.isPending ? <Loader2 className="h-4 w-4 mr-2 animate-spin" /> : <Search className="h-4 w-4 mr-2" />}
                    Check server
                  </Button>
                </div>
                {discoveryError && <p className="text-sm text-destructive">{discoveryError}</p>}
                {discovery && <DiscoveryResult discovery={discovery} redirectUri={reserved?.redirectUri ?? null} />}
                {!discovery && (
                  <Button variant="link" size="sm" className="h-auto p-0 text-xs" onClick={() => setManual(true)}>
                    {manual ? 'Entering details by hand' : 'Skip — enter details by hand'}
                  </Button>
                )}
                {(discovery || manual) && (
                  <div className="flex items-center gap-2 text-xs">
                    <Label htmlFor="add-transport" className="text-xs font-normal text-muted-foreground">
                      Transport
                    </Label>
                    <Select value={form.transport} onValueChange={(v) => set('transport', v as ServerFormState['transport'])}>
                      <SelectTrigger id="add-transport" className="h-7 w-24 text-xs">
                        <SelectValue />
                      </SelectTrigger>
                      <SelectContent>
                        <SelectItem value="http">HTTP</SelectItem>
                        <SelectItem value="sse">SSE</SelectItem>
                      </SelectContent>
                    </Select>
                  </div>
                )}
              </div>
            )}

            {step === 1 && (
              <div className="space-y-3">
                <div className="space-y-1">
                  <Label htmlFor="add-display-name">Display name</Label>
                  <Input id="add-display-name" value={form.displayName} onChange={(e) => set('displayName', e.target.value)} />
                </div>
                <div className="space-y-1">
                  <Label htmlFor="add-name">Name</Label>
                  <Input
                    id="add-name"
                    value={form.name}
                    disabled={!!presetName}
                    onChange={(e) => set('name', e.target.value.toLowerCase())}
                  />
                  {presetName && (
                    <p className="text-xs text-muted-foreground" data-testid="name-locked">
                      Locked: using the Gatana server's name is what moves it here.
                    </p>
                  )}
                  <p className="text-xs text-muted-foreground">
                    Lowercase letters, digits and “-”. Tools appear as <code>{form.name || 'name'}/create_issue</code>.
                    Agents, jobs and users' sign-ins refer to it by this name. It can't be changed later.
                  </p>
                  {takeover && (
                    <Alert className="border-amber-500/50 bg-amber-500/10" data-testid="takeover-notice">
                      <Info className="h-4 w-4 text-amber-600" />
                      <AlertDescription className="text-xs">{takeover}</AlertDescription>
                    </Alert>
                  )}
                </div>
                <div className="space-y-1">
                  <Label htmlFor="add-description">Description (optional)</Label>
                  <Input id="add-description" value={form.description} onChange={(e) => set('description', e.target.value)} />
                </div>
                {gateways.length > 1 && (
                  <div className="space-y-1">
                    <Label htmlFor="add-gateway">Gateway</Label>
                    <Select value={form.gateway} onValueChange={(v) => set('gateway', v)}>
                      <SelectTrigger id="add-gateway">
                        <SelectValue />
                      </SelectTrigger>
                      <SelectContent>
                        {gateways.map((g) => (
                          <SelectItem key={g} value={g}>
                            {g}
                          </SelectItem>
                        ))}
                      </SelectContent>
                    </Select>
                  </div>
                )}
              </div>
            )}

            {step === 2 && (
              <SignInSection
                form={form}
                set={set}
                discovery={discovery}
                editing={null}
                redirectUri={reserved?.redirectUri ?? null}
                serverLabel={label}
              />
            )}

            {step === 3 && (
              <div className="space-y-3" role="radiogroup" aria-label={`Who can use ${label}?`}>
                <Label>Who can use {label}?</Label>
                <label className="flex items-center gap-2 text-sm">
                  <input
                    type="radio"
                    name="add-access"
                    checked={!form.nobodyYet}
                    onChange={() => set('nobodyYet', false)}
                  />
                  Grant to groups now
                </label>
                {!form.nobodyYet && (
                  <div className="pl-6">
                    <ServerAccessEditor
                      value={form.grants}
                      onChange={(g) => set('grants', g)}
                      serverLabel={label}
                      knownTools={discovery?.tools ? discovery.tools.map((name) => ({ name })) : null}
                      totalTools={discovery?.tools?.length}
                    />
                  </div>
                )}
                <label className="flex items-start gap-2 text-sm">
                  <input
                    type="radio"
                    name="add-access"
                    className="mt-1"
                    checked={form.nobodyYet}
                    onChange={() => set('nobodyYet', true)}
                  />
                  <span>
                    Nobody yet — I'll grant access later
                    {form.nobodyYet && (
                      <span className="block text-xs text-amber-700">
                        Its tools won't appear for anyone, administrators included, until a group is granted.
                      </span>
                    )}
                  </span>
                </label>
              </div>
            )}

            {step === 4 && (
              <dl className="grid grid-cols-[8rem_1fr_auto] items-start gap-x-3 gap-y-2 text-sm" data-testid="add-review">
                {(
                  [
                    ['Server URL', form.url, 0],
                    ['Name', `${form.displayName} (${form.name})`, 1],
                    [
                      'Sign-in',
                      form.auth === 'user_login'
                        ? `${AUTH_TEXT.user_login} · ${form.loginMode === 'mcp_oauth' ? 'automatic registration' : 'own OAuth app'}${form.scopes.length ? ` · scopes ${form.scopes.join(' ')}` : ''}`
                        : AUTH_TEXT[form.auth ?? 'none'],
                      2,
                    ],
                    [
                      'Access',
                      form.nobodyYet || grantCount === 0
                        ? 'Nobody yet'
                        : Object.values(form.grants)
                            .map((g) => `${g.name} (${g.tools === null ? 'all tools' : `${g.tools.length} tools`})`)
                            .join(', '),
                      3,
                    ],
                  ] as Array<[string, string, Step]>
                ).map(([term, value, back]) => (
                  <div key={term} className="contents">
                    <dt className="text-muted-foreground">{term}</dt>
                    <dd className="break-all">{value}</dd>
                    <Button variant="link" size="sm" className="h-auto p-0 text-xs" onClick={() => setStep(back)}>
                      Edit
                    </Button>
                  </div>
                ))}
              </dl>
            )}

            {blocked[step] && step !== 0 && <p className="text-xs text-destructive">{blocked[step]}</p>}
          </div>
        )}

        <DialogFooter>
          {run ? (
            run.done && (
              <>
                {!run.server && (
                  <Button variant="outline" onClick={() => setRun(null)}>
                    Back to form
                  </Button>
                )}
                <Button onClick={close}>Close</Button>
              </>
            )
          ) : (
            <>
              <Button variant="outline" onClick={() => (step === 0 ? askToClose() : setStep((step - 1) as Step))}>
                {step === 0 ? 'Cancel' : 'Back'}
              </Button>
              {step < 4 ? (
                <Button onClick={() => setStep((step + 1) as Step)} disabled={!!blocked[step]} title={blocked[step] ?? undefined}>
                  Next
                </Button>
              ) : (
                <Button onClick={() => void add()}>Add server</Button>
              )}
            </>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
    <ConfirmDialog
      open={confirmDiscard}
      onOpenChange={(o) => !o && setConfirmDiscard(false)}
      title="Discard this server?"
      description="What you entered isn't saved. Closing discards it."
      confirmLabel="Discard"
      cancelLabel="Keep editing"
      variant="destructive"
      onConfirm={close}
    />
    </>
  );
}
