import { useState } from 'react';
import { keepPreviousData, useQuery } from '@tanstack/react-query';
import { Check, Loader2 } from 'lucide-react';
import { listUsersApiV1AdminUsersGetOptions } from '@/api/generated/@tanstack/react-query.gen';
import { Command, CommandEmpty, CommandGroup, CommandInput, CommandItem, CommandList } from '@/components/ui/command';
import { useDebouncedValue } from '@/hooks/use-debounced-value';
import { useUserFilterLabel } from '@/hooks/use-user-name';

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
 * A list filter on one console user, for a popover: a search box over the console's users
 * (searched server-side) and the `suggestions` (matched in the browser, listed first: e.g. the
 * actors of the current results, which also names subjects with no user row). Picking a user
 * applies it; picking the current one again removes the filter.
 *
 * `by` says which of the user's keys the filter holds: their console id (`id`, the default) or
 * their subject (`sub`, e.g. an audit actor).
 */
export function UserPicker({
  value,
  onChange,
  by = 'id',
  selectedLabel,
  suggestions = [],
  label,
}: {
  value: string;
  /** The new value; '' to remove the filter. */
  onChange: (value: string) => void;
  by?: 'id' | 'sub';
  selectedLabel?: string | null;
  suggestions?: UserOption[];
  /** The field's name, for the search box's accessible name. */
  label: string;
}) {
  const [search, setSearch] = useState('');
  const term = useDebouncedValue(search.trim());
  const currentLabel = useUserFilterLabel(by, value, selectedLabel);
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
  const rest = options.filter((o) => o.value !== value);
  const selected = value ? (options.find((o) => o.value === value) ?? { value, label: currentLabel, hint: value }) : null;

  const item = (o: UserOption, isSelected: boolean) => (
    <CommandItem
      key={o.value}
      value={o.value}
      onSelect={() => onChange(isSelected ? '' : o.value)}
      aria-selected={isSelected || undefined}
      title={o.value}
    >
      <Check className={isSelected ? 'opacity-100' : 'opacity-0'} aria-hidden />
      <span className="flex min-w-0 flex-col">
        <span className="truncate">{o.label}</span>
        {o.hint && <span className="truncate text-xs text-muted-foreground">{o.hint}</span>}
      </span>
    </CommandItem>
  );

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
        {selected && (
          <CommandGroup heading="Selected">
            {item(selected, true)}
          </CommandGroup>
        )}
        {rest.length > 0 && <CommandGroup>{rest.map((o) => item(o, false))}</CommandGroup>}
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
