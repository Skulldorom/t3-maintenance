#!/bin/sh
set -eu
BASE="${T3_MAINT_BASE:-/opt/t3-maintenance}"
BIN="${T3_MAINT_BIN:-/usr/local/bin}"
SYSTEMD_DIR="${T3_MAINT_SYSTEMD_DIR:-/etc/systemd/system}"
SYSTEMCTL="${T3_MAINT_SYSTEMCTL:-systemctl}"
PYTHON="${T3_MAINT_PYTHON:-$(command -v python3 || true)}"

[ "$(id -u)" -eq 0 ] || { echo 'run as root' >&2; exit 1; }
[ -n "$PYTHON" ] && [ -x "$PYTHON" ] || { echo 'python3 not found' >&2; exit 1; }
[ -f "$BASE/t3-maintenance.py" ] || { echo "missing $BASE/t3-maintenance.py" >&2; exit 1; }

case "$BASE$BIN$SYSTEMD_DIR$PYTHON" in
  *[!A-Za-z0-9_./-]*) echo 'unsafe character in installation path' >&2; exit 1 ;;
esac

install -d -m 0755 "$BASE" "$BIN" "$SYSTEMD_DIR"

if [ ! -f "$BASE/config.json" ]; then
  printf '%s\n' '{"cleanup_threshold":75,"critical_threshold":85,"target_threshold":60,"automatic_cleanup":false,"automatic_stages":{"docker-build-cache":false,"docker-images":false,"uv-cache":false}}' > "$BASE/config.json"
  chmod 0644 "$BASE/config.json"
fi

cat > "$BIN/t3-maintenance" <<EOF
#!/bin/sh
exec "$PYTHON" "$BASE/t3-maintenance.py" "\$@"
EOF
chmod 0755 "$BIN/t3-maintenance"

cat > "$SYSTEMD_DIR/t3-maintenance.service" <<EOF
[Unit]
Description=T3 Code disk maintenance monitor

[Service]
Type=oneshot
ExecStart=$BIN/t3-maintenance monitor
Nice=10
IOSchedulingClass=idle
TimeoutStartSec=45min
StandardOutput=journal
StandardError=journal
EOF

cat > "$SYSTEMD_DIR/t3-maintenance.timer" <<EOF
[Unit]
Description=Run T3 Code disk maintenance monitor every 5 minutes

[Timer]
OnBootSec=5min
OnUnitActiveSec=5min
Unit=t3-maintenance.service

[Install]
WantedBy=timers.target
EOF

"$SYSTEMCTL" daemon-reload
"$SYSTEMCTL" enable --now t3-maintenance.timer
