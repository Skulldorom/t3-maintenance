#!/bin/sh
# Restore the most recent pre-install backup (or pass a backup id with --backup).
set -eu
SCRIPT_DIR=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
PYTHON="${T3_MAINT_PYTHON:-}"
if [ -z "$PYTHON" ]; then
  PYTHON=$(command -v python3 || true)
fi
if [ -z "$PYTHON" ] || [ ! -x "$PYTHON" ]; then
  echo 'python3 not found' >&2
  exit 1
fi
exec "$PYTHON" "$SCRIPT_DIR/installer.py" rollback "$@"
