import { AlertTriangle, CheckCircle2, ChevronDown, XCircle } from 'lucide-react';
import type { GatewayMcpServerDiscovery, GatewayMcpServerDiscoveryStep } from '@/api/generated';
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from '@/components/ui/collapsible';
import { RedirectUri } from './RedirectUri';

function hostOf(detail: string | null | undefined): string | null {
  const match = /https?:\/\/([^/\s]+)/.exec(detail ?? '');
  return match ? match[1] : null;
}

/** One discovery step as a sentence an admin reads; the raw detail stays under Technical details. */
function sentence(step: GatewayMcpServerDiscoveryStep, discovery: GatewayMcpServerDiscovery): string {
  const detail = step.detail ?? '';
  switch (step.step) {
    case 'initialize':
      if (!step.ok) return 'Not reachable as an MCP server';
      if (detail.startsWith('401')) return 'Reachable — it needs a sign-in';
      return `Reachable — MCP over HTTP${discovery.server_name ? `, server "${discovery.server_name}"` : ''}`;
    case 'tools':
      if (!step.ok) return 'Its tools could not be listed without a sign-in';
      return `Lists ${discovery.tools?.length ?? 0} tool${discovery.tools?.length === 1 ? '' : 's'}`;
    case 'sse':
      if (!step.ok) return 'No SSE stream';
      return detail.startsWith('401') ? 'Uses SSE — it needs a sign-in' : 'Uses SSE';
    case 'resource_metadata':
      return step.ok ? 'Says how users sign in' : "Doesn't say how users sign in";
    case 'authorization_server': {
      if (!step.ok) return 'No sign-in service found';
      const host = hostOf(detail);
      return `Sign-in service found${host ? ` at ${host}` : ''}`;
    }
    case 'registration':
      return step.ok
        ? 'Nannos can register itself automatically'
        : "No automatic registration — you'll create an OAuth app at the provider";
    default:
      return detail || step.step;
  }
}

/**
 * What "Check server" found, in sentences, with the raw details collapsed. When the
 * provider registers nothing automatically, the one redirect URI to give its OAuth app,
 * from the backend's template (the only source), with a copy button.
 */
export function DiscoveryResult({
  discovery,
  redirectUri,
}: {
  discovery: GatewayMcpServerDiscovery;
  /** The redirect URI reserved for this server's sign-in (see `useReservedRedirectUri`). */
  redirectUri: string | null;
}) {
  const steps = (discovery.steps ?? []).filter((s) => s.step !== 'total');
  const needsLoginUndescribed = discovery.auth == null && steps.some((s) => s.step === 'initialize' && s.ok);
  return (
    <div className="rounded-md border p-3 space-y-2 text-sm" data-testid="discovery-result">
      <div className="font-medium">
        {discovery.server_title || discovery.server_name || 'Server checked'}
        {discovery.login?.resource_name ? ` (${discovery.login.resource_name})` : ''}
      </div>
      <ul className="space-y-0.5 text-xs">
        {steps.map((step) => (
          <li key={step.step} className="flex items-start gap-1.5">
            {step.ok ? (
              <CheckCircle2 className="h-3.5 w-3.5 mt-0.5 text-green-600 shrink-0" />
            ) : step.step === 'registration' ? (
              <AlertTriangle className="h-3.5 w-3.5 mt-0.5 text-amber-600 shrink-0" />
            ) : (
              <XCircle className="h-3.5 w-3.5 mt-0.5 text-muted-foreground shrink-0" />
            )}
            <span>{sentence(step, discovery)}</span>
          </li>
        ))}
      </ul>
      {needsLoginUndescribed && (
        <p className="text-xs text-amber-700">
          The server needs a login but doesn't describe it. Choose a shared key, or your own OAuth app and enter its
          endpoints.
        </p>
      )}
      {discovery.note && !needsLoginUndescribed && <p className="text-xs">{discovery.note}</p>}
      {discovery.tools && discovery.tools.length > 0 && (
        <p className="text-xs text-muted-foreground">
          {discovery.tools.slice(0, 12).join(', ')}
          {discovery.tools.length > 12 ? ', …' : ''}
        </p>
      )}
      {discovery.login && !discovery.login.registration_supported && (
        <div className="space-y-1">
          <p className="text-xs">Create an OAuth app at the provider with this redirect URI, then enter its client ID and secret:</p>
          <RedirectUri uri={redirectUri} />
        </div>
      )}
      <Collapsible>
        <CollapsibleTrigger className="flex items-center gap-1 text-xs text-muted-foreground hover:text-foreground">
          <ChevronDown className="h-3 w-3" />
          Technical details
        </CollapsibleTrigger>
        <CollapsibleContent>
          <ul className="mt-1 space-y-0.5 text-xs text-muted-foreground">
            {(discovery.steps ?? []).map((step) => (
              <li key={step.step}>
                <span className="font-mono">{step.step}</span>: {step.detail}
              </li>
            ))}
          </ul>
        </CollapsibleContent>
      </Collapsible>
    </div>
  );
}
