#!/usr/bin/env bash
# Removes the Cloner service. Your clones are kept unless you add --purge.
#   sudo bash deploy/uninstall.sh            stop and remove the service and the application
#   sudo bash deploy/uninstall.sh --purge    also delete every clone, the settings file and the service user
set -euo pipefail
APP_DIR=${CLONER_APP_DIR:-/opt/cloner}
DATA_ROOT=${CLONER_HOME_DIR:-/var/lib/cloner}
[ "$(id -u)" -eq 0 ] || { echo "run this with sudo" >&2; exit 1; }

systemctl disable --now cloner-health.timer cloner.service 2>/dev/null || true
rm -f /etc/systemd/system/cloner.service /etc/systemd/system/cloner-health.service /etc/systemd/system/cloner-health.timer
systemctl daemon-reload
if [ -f /etc/nginx/conf.d/cloner.conf ]; then
  rm -f /etc/nginx/conf.d/cloner.conf
  if command -v nginx >/dev/null 2>&1 && nginx -t >/dev/null 2>&1; then systemctl reload nginx 2>/dev/null || true; fi
  echo "nginx configuration for Cloner removed (nginx itself is left installed)"
fi
rm -rf "$APP_DIR"
echo "service and application removed"
if [ "${1:-}" = "--purge" ]; then
  rm -rf /etc/cloner "$DATA_ROOT"
  userdel cloner 2>/dev/null || true
  echo "clones, settings and the service user removed"
else
  echo "kept: $DATA_ROOT (your clones) and /etc/cloner (your settings). Add --purge to delete them too."
fi
