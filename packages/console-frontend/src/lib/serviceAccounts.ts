interface Searchable {
  name: string;
  client_id: string;
  description?: string | null;
}

/** The accounts whose name, client ID or description contains `query` (case-insensitive). */
export function matchServiceAccounts<T extends Searchable>(accounts: T[], query: string): T[] {
  const needle = query.trim().toLowerCase();
  if (!needle) return accounts;
  return accounts.filter((a) =>
    [a.name, a.client_id, a.description ?? ''].some((v) => v.toLowerCase().includes(needle))
  );
}
