#!/usr/bin/env bash
set -euo pipefail

# Local PostgreSQL + storage backup script for Current Affairs Brief.
# Creates a custom-format pg_dump and a tar.gz of storage/documents + storage/normalized.
# Usage: ./scripts/backup.sh [--keep-days 14] [--output-dir ./backups]

KEEP_DAYS=14
OUTPUT_DIR="./backups"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --keep-days)
      KEEP_DAYS="$2"
      shift 2
      ;;
    --output-dir)
      OUTPUT_DIR="$2"
      shift 2
      ;;
    *)
      echo "Unknown argument: $1" >&2
      echo "Usage: $0 [--keep-days N] [--output-dir DIR]" >&2
      exit 2
      ;;
  esac
done

if ! [[ "$KEEP_DAYS" =~ ^[0-9]+$ ]]; then
  echo "Error: --keep-days must be a non-negative integer, got '$KEEP_DAYS'" >&2
  exit 2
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

mkdir -p "$OUTPUT_DIR"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
DB_DUMP="${OUTPUT_DIR}/db-${STAMP}.dump"
STORAGE_TAR="${OUTPUT_DIR}/storage-${STAMP}.tar.gz"

echo "Creating PostgreSQL dump: ${DB_DUMP}"
docker compose -f "$COMPOSE_FILE" exec -T postgres pg_dump \
  -U "$ADMIN_USER" \
  -d "$DB_NAME" \
  --format=custom \
  > "$DB_DUMP"

if [[ ! -s "$DB_DUMP" ]]; then
  echo "Error: database dump is empty; removing ${DB_DUMP}" >&2
  rm -f "$DB_DUMP"
  exit 1
fi

ARCHIVE_TARGETS=()
[[ -d "storage/documents" ]] && ARCHIVE_TARGETS+=("documents")
[[ -d "storage/normalized" ]] && ARCHIVE_TARGETS+=("normalized")

if [[ ${#ARCHIVE_TARGETS[@]} -gt 0 ]]; then
  echo "Creating storage archive: ${STORAGE_TAR}"
  tar -czf "$STORAGE_TAR" -C storage "${ARCHIVE_TARGETS[@]}"
  if [[ ! -s "$STORAGE_TAR" ]]; then
    echo "Error: storage archive is empty; removing ${STORAGE_TAR}" >&2
    rm -f "$STORAGE_TAR"
    exit 1
  fi
else
  echo "No storage/documents or storage/normalized directories found; skipping archive."
fi

if [[ "$KEEP_DAYS" -gt 0 ]]; then
  echo "Pruning backups older than ${KEEP_DAYS} day(s) in ${OUTPUT_DIR}"
  find "$OUTPUT_DIR" -maxdepth 1 -type f \( -name 'db-*.dump' -o -name 'storage-*.tar.gz' \) \
    -mtime +"$KEEP_DAYS" -print -delete
fi

echo "Backup completed successfully."
ls -lh "$DB_DUMP" $( [[ -f "$STORAGE_TAR" ]] && echo "$STORAGE_TAR" )
