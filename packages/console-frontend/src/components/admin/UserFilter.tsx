import { useState } from 'react';
import { keepPreviousData, useQuery } from '@tanstack/react-query';
import { X } from 'lucide-react';
import { listUsersApiV1AdminUsersGetOptions } from '@/api/generated/@tanstack/react-query.gen';
import { Button } from '@/components/ui/button';
import { SearchableSelect, type SearchableSelectOption } from '@/components/SearchableSelect';
import { useUserName } from '@/hooks/use-user-name';
import { shortId } from '@/lib/urlFilters';

function matches(option: SearchableSelectOption, term: string): boolean {
  const t = term.trim().toLowerCase();
  if (!t) return true;
  return [option.label, option.hint, option.value].some((s) => s?.toLowerCase().includes(t));
}

/**
 * A list filter on one console user, searched server-side, with a button to clear it.
 *
 * `by` says which of the user's keys the filter holds: their console id (`id`, the default,
 * named by the user lookup) or their subject (`sub`, e.g. an audit actor; the caller names the
 * current value through `selectedLabel`). `suggestions` are listed first, matched in the
 * browser (e.g. the actors of the current results, which also names subjects with no user row).
 */
export function UserFilter({
  value,
  onChange,
  by = 'id',
  selectedLabel,
  suggestions = [],
  placeholder = 'All users',
  clearLabel = 'Any user',
  className = 'w-[200px]',
}: {
  value: string;
  /** The new value; '' when cleared. */
  onChange: (value: string) => void;
  by?: 'id' | 'sub';
  selectedLabel?: string | null;
  suggestions?: SearchableSelectOption[];
  placeholder?: string;
  clearLabel?: string;
  className?: string;
}) {
  const [search, setSearch] = useState('');
  const [open, setOpen] = useState(false);
  const lookedUpName = useUserName(by === 'id' ? value || null : null);
  // The users page (a list and a count) only while the list is open: a closed filter on every
  // page load needs none of it.
  const { data, isFetching } = useQuery({
    ...listUsersApiV1AdminUsersGetOptions({ query: { page: 1, limit: 20, search: search || undefined } }),
    placeholderData: keepPreviousData,
    enabled: open || !!search,
  });
  const options: SearchableSelectOption[] = suggestions.filter((o) => matches(o, search));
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
  if (value && !listed.has(value)) {
    options.unshift({ value, label: selectedLabel ?? lookedUpName ?? shortId(value), hint: value });
  }
  return (
    <div className="flex items-center gap-1">
      <SearchableSelect
        className={className}
        value={value}
        onChange={onChange}
        options={options}
        onSearchChange={setSearch}
        onOpenChange={setOpen}
        total={suggestions.length ? undefined : data?.meta.total}
        isLoading={isFetching}
        placeholder={placeholder}
        searchPlaceholder="Search users..."
        emptyLabel="No users match"
      />
      {value && (
        <Button variant="ghost" size="icon" className="h-8 w-8" aria-label={clearLabel} onClick={() => onChange('')}>
          <X className="h-4 w-4" />
        </Button>
      )}
    </div>
  );
}
