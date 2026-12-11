#!/bin/bash
set -e

# The tool gateway's migrations (rambler), in its own schema of the shared database.
# Environment variables (POSTGRES_*, RAMBLER_* or PG* prefixes):
#   host, port, user, password, database; TOOL_GATEWAY_DB_SCHEMA (default tool_gateway).
# Rambler runs with search_path = its schema and needs the schema to exist: it is created here
# first, so the database role needs CREATE on the database (or the schema made for it).

PGHOST="${PGHOST:-${POSTGRES_HOST:-${RAMBLER_HOST:-127.0.0.1}}}"
PGPORT="${PGPORT:-${POSTGRES_PORT:-${RAMBLER_PORT:-5432}}}"
PGUSER="${PGUSER:-${POSTGRES_USER:-${RAMBLER_USER:-tool_gateway}}}"
PGPASSWORD="${PGPASSWORD:-${POSTGRES_PASSWORD:-${RAMBLER_PASSWORD:-}}}"
PGDATABASE="${PGDATABASE:-${POSTGRES_DB:-${RAMBLER_DATABASE:-nannos}}}"
SCHEMA="${TOOL_GATEWAY_DB_SCHEMA:-${RAMBLER_SCHEMA:-tool_gateway}}"
export PGPASSWORD
export PGSSLMODE="${PGSSLMODE:-${RAMBLER_SSLMODE:-require}}"

if [[ ! "$SCHEMA" =~ ^[a-z_][a-z0-9_]*$ ]]; then
  echo "TOOL_GATEWAY_DB_SCHEMA must be a plain lower-case identifier" >&2
  exit 1
fi

echo "Waiting for database at $PGHOST:$PGPORT to be ready..."
MAX_RETRIES=20
RETRY_COUNT=0
while ! psql -h "$PGHOST" -p "$PGPORT" -U "$PGUSER" -d "$PGDATABASE" -qtAc "SELECT 1" > /dev/null; do
  RETRY_COUNT=$((RETRY_COUNT + 1))
  if [ $RETRY_COUNT -ge $MAX_RETRIES ]; then
    echo "Database not ready after $MAX_RETRIES attempts. Exiting."
    exit 1
  fi
  echo "Database not ready, sleeping... (attempt $RETRY_COUNT/$MAX_RETRIES)"
  sleep 2
done

export RAMBLER_HOST=$PGHOST
export RAMBLER_PORT=$PGPORT
export RAMBLER_DRIVER=postgresql
export RAMBLER_USER=$PGUSER
export RAMBLER_PASSWORD=$PGPASSWORD
export RAMBLER_DATABASE=$PGDATABASE
export RAMBLER_SCHEMA=$SCHEMA
export RAMBLER_TABLE="${RAMBLER_TABLE:-migrations}"
export RAMBLER_SSLMODE="$PGSSLMODE"
export RAMBLER_DIRECTORY="${RAMBLER_DIRECTORY:-/migrations}"

# More than one replica starts at once (a first deploy, a scale-up): rambler takes no lock of its
# own, so two pods would create the schema and apply the same migration side by side. A session
# advisory lock, held by this psql while rambler runs (\!), lets one pod migrate and the others
# wait, then find nothing left to apply. The lock ends with the session, even when rambler fails.
# The schema is created only when it is missing: a deployed database role usually may not create
# schemas (the infrastructure creates it for the role), and PostgreSQL checks that privilege even
# for CREATE SCHEMA IF NOT EXISTS on an existing schema.
# Debian's psql is pg_wrapper, which sets PGSYSCONFDIR and PGLOCALEDIR; the shell escape passes them
# on and rambler's Postgres driver (lib/pq) panics on either ("setting PGSYSCONFDIR not supported"),
# so rambler runs without them.
MIGRATE_STATUS=$(mktemp)
export MIGRATE_STATUS
echo "Database is ready. Migrating schema $SCHEMA (one replica at a time)..."
psql -h "$PGHOST" -p "$PGPORT" -U "$PGUSER" -d "$PGDATABASE" -v ON_ERROR_STOP=1 -v schema="$SCHEMA" -qtA <<'SQL'
SELECT pg_advisory_lock(hashtext('nannos:tool_gateway:migrations')) \g /dev/null
SELECT format('CREATE SCHEMA %I', :'schema') WHERE NOT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = :'schema') \gexec
\! unset PGSYSCONFDIR PGLOCALEDIR; rambler apply -a; echo $? > "$MIGRATE_STATUS"
SQL
STATUS=$(cat "$MIGRATE_STATUS" 2>/dev/null)
rm -f "$MIGRATE_STATUS"
if [ "$STATUS" != "0" ]; then
  echo "Migration failed (rambler exit ${STATUS:-not run})" >&2
  exit 1
fi
