#!/bin/sh
# Remove only the maintenance utility and its units. T3 Code data, worktrees,
# scratch folders and Docker resources are never touched.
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
exec "$PYTHON" "$SCRIPT_DIR/installer.py" uninstall "$@"
