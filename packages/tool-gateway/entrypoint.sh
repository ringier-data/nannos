#!/bin/bash
set -e

echo "Running database migrations..."
./migrate.sh

echo "Starting tool-gateway..."
exec ./.venv/bin/uvicorn app:app --host 0.0.0.0 --port "${API_PORT:-8080}" --log-config log_conf.yml --no-access-log --no-use-colors
