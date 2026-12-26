#!/usr/bin/env bash
# Daily LabCloud backup: database via SQLite's online backup API, plus config.toml.
# VM disks are not covered; see README.
set -euo pipefail
umask 077

CONFIG_PATH="${LABCLOUD_CONFIG:-/etc/labcloud/config.toml}"
BACKUP_DIR="${LABCLOUD_BACKUP_DIR:-/var/lib/labcloud/backups}"
RETENTION_DAYS="${LABCLOUD_BACKUP_RETENTION_DAYS:-7}"
PYTHON="${LABCLOUD_PYTHON:-python3}"

if [ -n "${LABCLOUD_DB_PATH:-}" ]; then
    DB_PATH="$LABCLOUD_DB_PATH"
elif [ -f "$CONFIG_PATH" ]; then
    DB_PATH="$("$PYTHON" - "$CONFIG_PATH" <<'PY'
import sys
import tomllib
from pathlib import Path

data = tomllib.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
print(data.get("db", {}).get("path") or "/var/lib/labcloud/labcloud.db")
PY
)"
else
    DB_PATH=/var/lib/labcloud/labcloud.db
fi

if [ ! -f "$DB_PATH" ]; then
    echo "database not found: $DB_PATH" >&2
    exit 1
fi

mkdir -p "$BACKUP_DIR"
STAGE_DIR="$(mktemp -d)"
trap 'rm -rf "$STAGE_DIR"' EXIT

# A plain file copy of a WAL database can be torn or stale, so use the API.
"$PYTHON" - "$DB_PATH" "$STAGE_DIR/labcloud.db" <<'PY'
import sqlite3
import sys

src = sqlite3.connect(sys.argv[1])
dst = sqlite3.connect(sys.argv[2])
try:
    src.backup(dst)
finally:
    dst.close()
    src.close()
PY

if [ -f "$CONFIG_PATH" ]; then
    cp "$CONFIG_PATH" "$STAGE_DIR/config.toml"
fi

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
ARCHIVE="$BACKUP_DIR/labcloud-backup-$STAMP.tar.gz"
tar -C "$STAGE_DIR" -czf "$ARCHIVE" .
chmod 600 "$ARCHIVE"

find "$BACKUP_DIR" -maxdepth 1 -name 'labcloud-backup-*.tar.gz' -type f \
    -mtime +"$RETENTION_DAYS" -delete

echo "backup written: $ARCHIVE"
