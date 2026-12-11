import { useState } from 'react';
import { keepPreviousData, useQuery } from '@tanstack/react-query';
import { Loader2 } from 'lucide-react';
import { listUsersApiV1AdminUsersGetOptions } from '@/api/generated/@tanstack/react-query.gen';
import { Checkbox } from '@/components/ui/checkbox';
import { Command, CommandEmpty, CommandGroup, CommandInput, CommandItem, CommandList } from '@/components/ui/command';
import { useDebouncedValue } from '@/hooks/use-debounced-value';
import { useUserFilterLabels } from '@/hooks/use-user-name';

export interface UserOption {
  value: string;
  label: string;
  /** Second line, e.g. an email, an entry count. */
  hint?: string;
}

function matches(option: UserOption, term: string): boolean {
  const t = term.trim().toLowerCase();
  if (!t) return true;
  return [option.label, option.hint, option.value].some((s) => s?.toLowerCase().includes(t));
}

/**
 * A list filter on console users, for a popover: a search box over the console's users (searched server-side) and the
 * `suggestions` (matched in the browser, listed first: e.g. the actors of the current results,
 * which also names subjects with no user row). Each pick toggles a user.
 *
 * `by` says which of the user's keys the filter holds: their console id (`id`, the default) or
 * their subject (`sub`, e.g. an audit actor). `pinned` are listed first (the selection when the
 * popover opened, so the list does not jump while users are toggled).
 */
export function UserPicker({
  values,
  pinned,
  onToggle,
  by = 'id',
  labels: known,
  suggestions = [],
  label,
}: {
  values: readonly string[];
  pinned: readonly string[];
  /** A user toggled, with the name the list showed for them (for the chip). */
  onToggle: (value: string, label: string) => void;
  by?: 'id' | 'sub';
  labels?: Record<string, string>;
  suggestions?: UserOption[];
  /** The field's name, for the search box's accessible name. */
  label: string;
}) {
  const [search, setSearch] = useState('');
  const term = useDebouncedValue(search.trim());
  const pinnedLabels = useUserFilterLabels(by, pinned, known);
  // Mounted only while the popover is open: a closed filter on every page load fetches nothing.
  const { data, isFetching } = useQuery({
    ...listUsersApiV1AdminUsersGetOptions({ query: { page: 1, limit: 20, search: term || undefined } }),
    placeholderData: keepPreviousData,
  });
  const options: UserOption[] = suggestions.filter((o) => matches(o, search));
  const listed = new Set(options.map((o) => o.value));
  for (const u of data?.data ?? []) {
    const optionValue = by === 'sub' ? u.sub : u.id;
    if (listed.has(optionValue)) continue;
    listed.add(optionValue);
    options.push({
      value: optionValue,
      label: `${u.first_name ?? ''} ${u.last_name ?? ''}`.trim() || u.email,
      hint: u.email,
    });
  }
  const first = pinned
    .map((value) => options.find((o) => o.value === value) ?? { value, label: pinnedLabels[value], hint: value })
    .filter((o) => !search.trim() || matches(o, search));
  const rest = options.filter((o) => !pinned.includes(o.value));

  const item = (o: UserOption) => {
    const checked = values.includes(o.value);
    return (
      <CommandItem
        key={o.value}
        value={o.value}
        onSelect={() => onToggle(o.value, o.label)}
        aria-checked={checked}
        title={o.value}
      >
        <Checkbox checked={checked} tabIndex={-1} aria-hidden className="pointer-events-none" />
        <span className="flex min-w-0 flex-col">
          <span className="truncate">{o.label}</span>
          {o.hint && <span className="truncate text-xs text-muted-foreground">{o.hint}</span>}
        </span>
      </CommandItem>
    );
  };

  return (
    <Command shouldFilter={false} loop>
      <CommandInput
        autoFocus
        value={search}
        onValueChange={setSearch}
        placeholder="Search users..."
        aria-label={`Search ${label.toLowerCase()}`}
      />
      <CommandList>
        {!isFetching && <CommandEmpty>No users match</CommandEmpty>}
        {first.length > 0 && <CommandGroup heading="Selected">{first.map(item)}</CommandGroup>}
        {rest.length > 0 && <CommandGroup>{rest.map(item)}</CommandGroup>}
        {isFetching && (
          <div className="flex items-center justify-center gap-2 py-2 text-xs text-muted-foreground">
            <Loader2 className="h-3 w-3 animate-spin" aria-hidden />
            Searching...
          </div>
        )}
        {!suggestions.length && data && data.meta.total > (data.data?.length ?? 0) && (
          <p className="px-3 py-2 text-xs text-muted-foreground">
            Showing {data.data.length} of {data.meta.total.toLocaleString()}; type to narrow.
          </p>
        )}
      </CommandList>
    </Command>
  );
}
