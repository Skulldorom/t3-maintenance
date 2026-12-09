#!/bin/sh
set -eu
BASE="${T3_MAINT_BASE:-/opt/t3-maintenance}"
BIN="${T3_MAINT_BIN:-/usr/local/bin}"
SYSTEMD_DIR="${T3_MAINT_SYSTEMD_DIR:-/etc/systemd/system}"
SYSTEMCTL="${T3_MAINT_SYSTEMCTL:-systemctl}"
PROJECT_ROOT="${T3_MAINT_PROJECT_ROOT:-/opt/t3code}"
SCRATCH_ROOT="${T3_MAINT_SCRATCH_ROOT:-/opt/t3code/scratch}"

[ "$(id -u)" -eq 0 ] || { echo 'run as root' >&2; exit 1; }
command -v realpath >/dev/null 2>&1 || { echo 'realpath is required' >&2; exit 1; }
command -v flock >/dev/null 2>&1 || { echo 'flock is required' >&2; exit 1; }
case "$BASE$BIN$SYSTEMD_DIR" in
  *[!A-Za-z0-9_./-]*) echo 'unsafe character in installation path' >&2; exit 1 ;;
esac

RESOLVED_BASE="$(realpath -m -- "$BASE")"
RESOLVED_BIN="$(realpath -m -- "$BIN")"
RESOLVED_SYSTEMD="$(realpath -m -- "$SYSTEMD_DIR")"
RESOLVED_PROJECT="$(realpath -m -- "$PROJECT_ROOT")"
RESOLVED_SCRATCH="$(realpath -m -- "$SCRATCH_ROOT")"

case "$RESOLVED_BASE" in
  ""|"/"|"/opt"|"/opt/t3code") echo "refusing unsafe base: $RESOLVED_BASE" >&2; exit 1 ;;
  */t3-maintenance|*/t3-maintenance/) : ;;
  *) echo "refusing unexpected base: $RESOLVED_BASE" >&2; exit 1 ;;
esac

refuse_protected() {
  case "$1" in
    ""|"/"|/var/lib/docker|/var/lib/docker/*|/var/lib/containerd|/var/lib/containerd/* \
    |"$RESOLVED_PROJECT"|"$RESOLVED_PROJECT"/*|"$RESOLVED_SCRATCH"|"$RESOLVED_SCRATCH"/*)
      echo "refusing protected path: $1" >&2; exit 1 ;;
  esac
}
refuse_protected "$RESOLVED_BASE"
refuse_protected "$RESOLVED_BIN"
refuse_protected "$RESOLVED_SYSTEMD"

if [ -d "$RESOLVED_BASE" ]; then
  exec 9>"$RESOLVED_BASE/maintenance.lock"
  flock -n 9 || { echo 'maintenance is running; refusing to uninstall' >&2; exit 1; }
fi

"$SYSTEMCTL" disable --now t3-maintenance.timer 2>/dev/null || true
"$SYSTEMCTL" stop t3-maintenance.service 2>/dev/null || true
rm -f "$RESOLVED_SYSTEMD/t3-maintenance.timer" "$RESOLVED_SYSTEMD/t3-maintenance.service" "$RESOLVED_BIN/t3-maintenance"
"$SYSTEMCTL" daemon-reload 2>/dev/null || true
"$SYSTEMCTL" reset-failed t3-maintenance.service 2>/dev/null || true
rm -rf "$RESOLVED_BASE"
