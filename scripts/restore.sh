#!/usr/bin/env bash
set -euo pipefail

# Restore script for Current Affairs Brief local PostgreSQL dumps and storage archives.
# Usage: ./scripts/restore.sh <path-to-db.dump> [--storage-tar <path>] [--yes]

if [[ $# -lt 1 ]]; then
  echo "Usage: $0 <path-to-db.dump> [--storage-tar <path-to-storage.tar.gz>] [--yes]" >&2
  exit 2
fi

DB_DUMP="$1"
shift
STORAGE_TAR=""
AUTO_YES=false

while [[ $# -gt 0 ]]; do
  case "$1" in
    --storage-tar)
      STORAGE_TAR="$2"
      shift 2
      ;;
    --yes)
      AUTO_YES=true
      shift
      ;;
    *)
      echo "Unknown argument: $1" >&2
      exit 2
      ;;
  esac
done

if [[ ! -s "$DB_DUMP" ]]; then
  echo "Error: dump file does not exist or is empty: ${DB_DUMP}" >&2
  exit 1
fi

if [[ -n "$STORAGE_TAR" && ! -s "$STORAGE_TAR" ]]; then
  echo "Error: storage archive does not exist or is empty: ${STORAGE_TAR}" >&2
  exit 1
fi

# Validate storage archive members before extraction to prevent path traversal
if [[ -n "$STORAGE_TAR" ]]; then
  if tar -tzf "$STORAGE_TAR" | grep -Eq '(^/|^\.\./|/\.\./|/\.\.$)'; then
    echo "Error: storage archive contains unsafe paths; aborting." >&2
    exit 1
  fi
fi

if [[ -f ".env" ]]; then
  set -a
  # shellcheck disable=SC1091
  source .env
  set +a
fi

ADMIN_USER="${POSTGRES_ADMIN_USER:-postgres}"
DB_NAME="${POSTGRES_DB:-current_affairs_brief}"
COMPOSE_FILE="${COMPOSE_FILE:-docker-compose.yml}"

if [[ "$AUTO_YES" != true ]]; then
  echo "WARNING: This will replace objects in database '${DB_NAME}' from '${DB_DUMP}'."
  read -r -p "Proceed? [y/N] " REPLY
  if [[ ! "$REPLY" =~ ^[Yy]$ ]]; then
    echo "Aborted."
    exit 0
  fi
fi

echo "Restoring PostgreSQL database '${DB_NAME}' from ${DB_DUMP}..."
docker compose -f "$COMPOSE_FILE" exec -T postgres pg_restore \
  -U "$ADMIN_USER" \
  -d "$DB_NAME" \
  --clean \
  --if-exists \
  --no-owner \
  < "$DB_DUMP"

if [[ -n "$STORAGE_TAR" ]]; then
  echo "Extracting storage archive ${STORAGE_TAR} into ./storage..."
  mkdir -p storage
  tar -xzf "$STORAGE_TAR" -C storage
fi

echo "Restore completed successfully."
