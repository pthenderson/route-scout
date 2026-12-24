#!/usr/bin/env bash
# Install user-level systemd units for Route Scout background monitoring
# and (optionally) the standalone Telegram Live Location listener.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON_BIN="$(command -v python3)"
SYSTEMD_USER_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
INSTALL_LISTENER=false

for arg in "$@"; do
  case "$arg" in
    --with-telegram-listener) INSTALL_LISTENER=true ;;
    -h|--help)
      echo "Usage: $0 [--with-telegram-listener]"
      echo "Installs route-scout.service and route-scout.timer into $SYSTEMD_USER_DIR."
      exit 0
      ;;
    *)
      echo "Unknown option: $arg" >&2
      exit 2
      ;;
  esac
done

mkdir -p "$SYSTEMD_USER_DIR"

cat > "$SYSTEMD_USER_DIR/route-scout.service" <<EOF
[Unit]
Description=Route Scout Road-Trip Traffic, Incident & Weather Tick
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
WorkingDirectory=${SCRIPT_DIR}
ExecStart=${PYTHON_BIN} ${SCRIPT_DIR}/route_scout.py tick
EOF

cat > "$SYSTEMD_USER_DIR/route-scout.timer" <<'EOF'
[Unit]
Description=Route Scout Periodic Check Timer

[Timer]
OnBootSec=2min
OnUnitActiveSec=10min
AccuracySec=30s
Unit=route-scout.service

[Install]
WantedBy=timers.target
EOF

if [[ "$INSTALL_LISTENER" == "true" ]]; then
  cat > "$SYSTEMD_USER_DIR/route-scout-telegram.service" <<EOF
[Unit]
Description=Route Scout Telegram Live Location & /trip Listener
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=${SCRIPT_DIR}
ExecStart=${PYTHON_BIN} ${SCRIPT_DIR}/telegram_listener.py
Restart=on-failure
RestartSec=10

[Install]
WantedBy=default.target
EOF
fi

systemctl --user daemon-reload

echo "Installed systemd user units into ${SYSTEMD_USER_DIR}:"
echo "  - route-scout.service"
echo "  - route-scout.timer (auto-enabled when you run 'route_scout.py start')"

if [[ "$INSTALL_LISTENER" == "true" ]]; then
  systemctl --user enable --now route-scout-telegram.service
  echo "  - route-scout-telegram.service (enabled and started)"
fi
