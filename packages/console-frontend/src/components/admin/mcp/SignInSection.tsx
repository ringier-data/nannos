import { useState } from 'react';
import { AlertTriangle, CheckCircle2, ChevronDown, Plus, Trash2 } from 'lucide-react';
import type { GatewayMcpServer, GatewayMcpServerDiscovery, TokenEndpointAuthMethodEnum } from '@/api/generated';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from '@/components/ui/collapsible';
import { cn } from '@/lib/utils';
import { RedirectUri } from './RedirectUri';
import { authMethodProblem, type Auth, type ServerFormState } from './serverForm';

const CHOICES: Array<{ value: Auth; title: string; body: string }> = [
  { value: 'none', title: 'No sign-in', body: 'The server is open to the gateway.' },
  { value: 'shared_key', title: 'One shared key', body: 'The gateway sends the same key on every call.' },
  { value: 'user_login', title: 'Each user signs in', body: 'Every user connects their own account.' },
];

function hostOf(url: string | null | undefined): string | null {
  try {
    return url ? new URL(url).host : null;
  } catch {
    return null;
  }
}

/** Option cards: one choice, keyboard-reachable, the detected one labelled. */
function OptionCards<T extends string>({
  label,
  value,
  options,
  detected,
  onChange,
}: {
  label: string;
  value: T | null;
  options: Array<{ value: T; title: string; body: string }>;
  detected?: T | null;
  onChange: (v: T) => void;
}) {
  return (
    <div role="radiogroup" aria-label={label} className="grid gap-2 sm:grid-cols-3">
      {options.map((o) => (
        <button
          key={o.value}
          type="button"
          role="radio"
          aria-checked={value === o.value}
          onClick={() => onChange(o.value)}
          className={cn(
            'rounded-md border p-3 text-left text-sm transition-colors hover:bg-muted/50',
            value === o.value && 'border-primary ring-1 ring-primary',
          )}
        >
          <div className="flex items-center justify-between gap-2 font-medium">
            {o.title}
            {detected === o.value && <Badge variant="secondary">Detected</Badge>}
          </div>
          <div className="text-xs text-muted-foreground">{o.body}</div>
        </button>
      ))}
    </div>
  );
}

/**
 * How users sign in to a server: No sign-in / One shared key / Each user signs in, the one
 * Check server detected preselected and labelled. For each user's own sign-in: automatic
 * registration needs nothing; an own OAuth app gets numbered steps with the one redirect URI.
 * Endpoints and client authentication sit under Advanced, which opens itself when something
 * there needs attention. Switching away from a sign-in that users hold says, before saving,
 * how many of them must connect again.
 */
export function SignInSection({
  form,
  set,
  discovery,
  editing,
  redirectUri,
  serverLabel,
}: {
  form: ServerFormState;
  set: <K extends keyof ServerFormState>(key: K, value: ServerFormState[K]) => void;
  discovery: GatewayMcpServerDiscovery | null;
  editing: GatewayMcpServer | null;
  /** The redirect URI to show: the server's own, or the one reserved for a new sign-in. */
  redirectUri: string | null;
  serverLabel: string;
}) {
  const provider = hostOf(discovery?.login?.authorize_url ?? form.authorizeUrl) ?? 'the provider';
  const methodProblem = authMethodProblem(form, editing);
  const ownApp = form.auth === 'user_login' && form.loginMode === 'preregistered';
  const endpointsMissing = ownApp && (!form.authorizeUrl.trim() || !form.tokenUrl.trim());
  const [advancedChosen, setAdvancedOpen] = useState(false);
  // Advanced opens itself while something in it needs the admin.
  const advancedOpen = advancedChosen || endpointsMissing || !!methodProblem;

  const detectedAuth = (discovery?.auth as Auth | null | undefined) ?? null;
  const detectedMode = discovery?.login
    ? discovery.login.registration_supported
      ? 'mcp_oauth'
      : 'preregistered'
    : null;
  const scopesOffered = discovery?.login?.scopes_supported ?? [];
  const connected = editing?.login?.connected_users ?? 0;
  const expired = editing?.login?.expired_users ?? 0;
  const holders = connected + expired;
  const leavingLogin = !!editing?.login && form.auth !== 'user_login';
  const switchingMode = !!editing?.login && form.auth === 'user_login' && editing.login.auth_mode !== form.loginMode;

  const toggleScope = (scope: string) =>
    set('scopes', form.scopes.includes(scope) ? form.scopes.filter((s) => s !== scope) : [...form.scopes, scope]);

  return (
    <div className="space-y-3" data-testid="sign-in-section">
      <Label>How do users sign in to {serverLabel || 'the server'}?</Label>
      <OptionCards
        label="How do users sign in"
        value={form.auth}
        options={CHOICES}
        detected={detectedAuth}
        onChange={(v) => set('auth', v)}
      />
      {form.auth === null && (
        <p className="text-xs text-amber-700">
          The server needs a login but doesn't describe it. Choose a shared key, or your own OAuth app and enter its
          endpoints under Advanced.
        </p>
      )}

      {(leavingLogin || switchingMode) && holders > 0 && (
        <div className="flex items-start gap-2 rounded-md border border-amber-500/50 bg-amber-500/10 p-2 text-xs">
          <AlertTriangle className="h-4 w-4 shrink-0 text-amber-600" />
          {leavingLogin
            ? `Leaving "Each user signs in" removes the ${holders} users' sign-ins; they'd connect again if you switch back.`
            : `Switching signs out the ${holders} connected users unless the OAuth client stays the same; they must connect again.`}
        </div>
      )}

      {form.auth === 'shared_key' && (
        <div className="space-y-2">
          <Label className="text-xs font-normal text-muted-foreground">
            Headers the gateway sends on every call
            {editing?.auth === 'shared_key' && (editing.shared_header_names ?? []).length > 0 && (
              <> · stored: {(editing.shared_header_names ?? []).join(', ')} (values hidden; add them again to replace)</>
            )}
          </Label>
          {form.sharedHeaders.map((row, i) => (
            <div key={i} className="flex items-center gap-2">
              <Input
                className="h-8 font-mono text-xs"
                placeholder="X-Api-Key"
                aria-label={`Header ${i + 1} name`}
                value={row.name}
                onChange={(e) =>
                  set(
                    'sharedHeaders',
                    form.sharedHeaders.map((r, j) => (j === i ? { ...r, name: e.target.value } : r)),
                  )
                }
              />
              <Input
                className="h-8 font-mono text-xs"
                type="password"
                autoComplete="new-password"
                placeholder="value"
                aria-label={`Header ${i + 1} value`}
                value={row.value}
                onChange={(e) =>
                  set(
                    'sharedHeaders',
                    form.sharedHeaders.map((r, j) => (j === i ? { ...r, value: e.target.value } : r)),
                  )
                }
              />
              <Button
                type="button"
                variant="ghost"
                size="icon"
                className="h-8 w-8"
                aria-label={`Remove header ${i + 1}`}
                onClick={() => set('sharedHeaders', form.sharedHeaders.filter((_, j) => j !== i))}
              >
                <Trash2 className="h-4 w-4" />
              </Button>
            </div>
          ))}
          <Button
            type="button"
            variant="outline"
            size="sm"
            className="h-7 text-xs"
            onClick={() => set('sharedHeaders', [...form.sharedHeaders, { name: '', value: '' }])}
          >
            <Plus className="h-3 w-3 mr-1" />
            Add header
          </Button>
          <p className="text-xs text-muted-foreground">Sent to the gateway only; Nannos keeps no copy and never shows it again.</p>
        </div>
      )}

      {form.auth === 'user_login' && (
        <div className="space-y-3 rounded-md border p-3">
          <OptionCards
            label="OAuth app"
            value={form.loginMode}
            options={[
              { value: 'mcp_oauth', title: 'Automatic registration', body: 'Nannos registers itself at the provider.' },
              { value: 'preregistered', title: 'Your own OAuth app', body: 'You create an app at the provider.' },
            ]}
            detected={detectedMode}
            onChange={(v) => set('loginMode', v)}
          />

          {form.loginMode === 'mcp_oauth' ? (
            <p className="flex items-center gap-2 text-xs">
              <CheckCircle2 className="h-4 w-4 text-green-600" />
              Nannos registers itself at {provider} automatically. Nothing to set up.
            </p>
          ) : (
            <ol className="list-decimal space-y-3 pl-5 text-sm">
              <li>
                Create an OAuth app at {provider}
                {discovery?.login && !discovery.login.registration_supported
                  ? " — it doesn't register apps automatically."
                  : '.'}
              </li>
              <li className="space-y-1">
                <span>Set its redirect URI to</span>
                <RedirectUri uri={redirectUri} />
              </li>
              <li className="space-y-2">
                <span>Paste its credentials:</span>
                <div className="grid grid-cols-2 gap-3">
                  <div className="space-y-1">
                    <Label htmlFor="mcp-client-id" className="text-xs">
                      Client ID
                    </Label>
                    <Input id="mcp-client-id" value={form.clientId} onChange={(e) => set('clientId', e.target.value)} />
                  </div>
                  <div className="space-y-1">
                    <Label htmlFor="mcp-client-secret" className="text-xs">
                      Client secret
                    </Label>
                    <Input
                      id="mcp-client-secret"
                      type="password"
                      autoComplete="new-password"
                      placeholder={editing?.login?.has_client_secret ? 'Stored. Leave empty to keep.' : ''}
                      value={form.clientSecret}
                      onChange={(e) => {
                        const value = e.target.value;
                        set('clientSecret', value);
                        // A secret makes "None" wrong: back to automatic.
                        if (value && form.tokenAuthMethod === 'none') set('tokenAuthMethod', 'default');
                      }}
                    />
                  </div>
                </div>
              </li>
            </ol>
          )}

          <div className="space-y-1">
            <Label className="text-xs">Permissions to ask for (scopes)</Label>
            <div className="flex flex-wrap gap-1">
              {Array.from(new Set([...scopesOffered, ...form.scopes])).map((scope) => (
                <Button
                  key={scope}
                  type="button"
                  size="sm"
                  variant={form.scopes.includes(scope) ? 'default' : 'outline'}
                  className="h-7 font-mono text-xs"
                  aria-pressed={form.scopes.includes(scope)}
                  onClick={() => toggleScope(scope)}
                >
                  {scope}
                </Button>
              ))}
              <AddScope onAdd={(scope) => !form.scopes.includes(scope) && set('scopes', [...form.scopes, scope])} />
            </div>
            <p className="text-xs text-muted-foreground">
              Ask only for what the tools need; users see this list when they connect.
            </p>
          </div>

          <Collapsible open={advancedOpen} onOpenChange={setAdvancedOpen}>
            <CollapsibleTrigger className="flex items-center gap-1 text-xs text-muted-foreground hover:text-foreground">
              <ChevronDown className={cn('h-3 w-3 transition-transform', advancedOpen && 'rotate-180')} />
              Advanced — endpoints
              {discovery?.login ? ' (found by Check server ✓)' : ''}
              {ownApp && !form.revocationUrl.trim() ? ' · no revocation URL ⚠' : ''}
            </CollapsibleTrigger>
            <CollapsibleContent className="space-y-3 pt-2">
              {form.loginMode === 'mcp_oauth' ? (
                <div className="space-y-1">
                  <Label htmlFor="mcp-resource-url" className="text-xs">
                    Resource URL
                  </Label>
                  <Input
                    id="mcp-resource-url"
                    placeholder="The server's MCP URL as its OAuth metadata names it"
                    value={form.resourceUrl}
                    onChange={(e) => set('resourceUrl', e.target.value)}
                  />
                </div>
              ) : (
                <>
                  {(
                    [
                      ['authorizeUrl', 'Authorize URL'],
                      ['tokenUrl', 'Token URL'],
                      ['revocationUrl', 'Revocation URL'],
                    ] as const
                  ).map(([key, label]) => (
                    <div key={key} className="space-y-1">
                      <Label htmlFor={`mcp-${key}`} className="text-xs">
                        {label}
                      </Label>
                      <Input id={`mcp-${key}`} value={form[key]} onChange={(e) => set(key, e.target.value)} />
                    </div>
                  ))}
                  {!form.revocationUrl.trim() && (
                    <p className="text-xs text-amber-700">
                      Without a revocation URL, Nannos can't revoke a user's access at {provider} when they disconnect
                      or when you remove the server.
                    </p>
                  )}
                  <div className="space-y-1">
                    <Label htmlFor="mcp-token-auth" className="text-xs">
                      Client authentication
                    </Label>
                    <Select
                      value={form.tokenAuthMethod}
                      onValueChange={(v) => set('tokenAuthMethod', v as TokenEndpointAuthMethodEnum | 'default')}
                    >
                      <SelectTrigger id="mcp-token-auth">
                        <SelectValue />
                      </SelectTrigger>
                      <SelectContent>
                        <SelectItem value="default">Automatic (what {provider} supports)</SelectItem>
                        <SelectItem value="client_secret_post">Secret in the body</SelectItem>
                        <SelectItem value="client_secret_basic">Secret as Basic auth</SelectItem>
                        <SelectItem value="none">None (public client)</SelectItem>
                      </SelectContent>
                    </Select>
                    {methodProblem && <p className="text-xs text-destructive">{methodProblem}</p>}
                  </div>
                </>
              )}
            </CollapsibleContent>
          </Collapsible>
        </div>
      )}
    </div>
  );
}

function AddScope({ onAdd }: { onAdd: (scope: string) => void }) {
  const [value, setValue] = useState('');
  return (
    <Input
      className="h-7 w-28 font-mono text-xs"
      placeholder="+ add"
      aria-label="Add a scope (Enter)"
      value={value}
      onChange={(e) => setValue(e.target.value)}
      onKeyDown={(e) => {
        if (e.key !== 'Enter') return;
        e.preventDefault();
        const scope = value.trim();
        if (scope) onAdd(scope);
        setValue('');
      }}
    />
  );
}
