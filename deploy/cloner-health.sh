#!/usr/bin/env bash
# Restarts Cloner if it stops answering (a hang that systemd cannot see). Run once a minute by cloner-health.timer.
# Three failed checks in a row are needed, so one slow moment never restarts it.
set -u
ENV_FILE=${CLONER_ENV_FILE:-/etc/cloner/cloner.env}
FAILS_FILE=${CLONER_FAILS_FILE:-/run/cloner-health.fails}
PORT=$(grep -E '^CLONER_PORT=' "$ENV_FILE" 2>/dev/null | tail -1 | cut -d= -f2 | tr -d '"'"'"' \r')
PORT=${PORT:-8000}

# If somebody stopped the service on purpose, leave it alone.
systemctl is-active --quiet cloner || { rm -f "$FAILS_FILE"; exit 0; }

if curl -fsS --max-time 8 "http://127.0.0.1:${PORT}/health" >/dev/null 2>&1; then
  rm -f "$FAILS_FILE"
  exit 0
fi

n=$(( $(cat "$FAILS_FILE" 2>/dev/null || echo 0) + 1 ))
echo "$n" > "$FAILS_FILE"
if [ "$n" -ge 3 ]; then
  logger -t cloner-health "no answer from port ${PORT} ${n} times in a row, restarting cloner"
  rm -f "$FAILS_FILE"
  systemctl restart cloner
fi
exit 0
