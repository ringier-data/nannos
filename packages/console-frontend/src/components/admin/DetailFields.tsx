import type { ReactNode } from 'react';
import { CopyButton } from '@/components/admin/mcp/CopyButton';

/** One labelled value of an expanded list row's details. */
export function Field({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="min-w-0 space-y-1">
      <div className="text-xs font-medium text-muted-foreground">{label}</div>
      <div className="flex min-w-0 flex-wrap items-center gap-2 text-sm">{children}</div>
    </div>
  );
}

/** An id in full with a copy button, and an optional action beside it ("—" when absent). */
export function IdField({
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
