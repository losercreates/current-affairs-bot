#!/usr/bin/env bash
set -euo pipefail

# Ensure storage subdirectories exist under STORAGE_DIR (works on empty bind mounts)
STORAGE_ROOT="${STORAGE_DIR:-/app/storage}"
mkdir -p \
  "${STORAGE_ROOT}/raw" \
  "${STORAGE_ROOT}/normalized" \
  "${STORAGE_ROOT}/documents" \
  "${STORAGE_ROOT}/logs"

if [[ "${RUN_MIGRATIONS:-false}" == "true" ]]; then
  echo "Running Alembic database migrations..."
  alembic upgrade head
fi

exec "$@"
