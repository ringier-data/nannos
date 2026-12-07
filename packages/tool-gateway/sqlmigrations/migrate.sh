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

# Create the schema only when it is missing: a deployed database role usually may not create
# schemas (the infrastructure creates it for the role), and PostgreSQL checks that privilege
# even for CREATE SCHEMA IF NOT EXISTS on an existing schema.
EXISTS=$(psql -h "$PGHOST" -p "$PGPORT" -U "$PGUSER" -d "$PGDATABASE" -v ON_ERROR_STOP=1 -qtAc \
  "SELECT 1 FROM pg_namespace WHERE nspname = '$SCHEMA'")
if [ "$EXISTS" != "1" ]; then
  psql -h "$PGHOST" -p "$PGPORT" -U "$PGUSER" -d "$PGDATABASE" -v ON_ERROR_STOP=1 -qtAc \
    "CREATE SCHEMA \"$SCHEMA\""
fi
echo "Database is ready, schema $SCHEMA exists. Starting migration..."

RAMBLER_HOST=$PGHOST \
RAMBLER_PORT=$PGPORT \
RAMBLER_DRIVER=postgresql \
RAMBLER_USER=$PGUSER \
RAMBLER_PASSWORD=$PGPASSWORD \
RAMBLER_DATABASE=$PGDATABASE \
RAMBLER_SCHEMA=$SCHEMA \
RAMBLER_TABLE="${RAMBLER_TABLE:-migrations}" \
RAMBLER_SSLMODE="$PGSSLMODE" \
RAMBLER_DIRECTORY="${RAMBLER_DIRECTORY:-/migrations}" \
rambler apply -a
