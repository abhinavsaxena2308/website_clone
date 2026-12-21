#!/usr/bin/env bash
# Installs Cloner on this Linux server as a service: it starts at boot, comes back if it stops, and is reachable
# from the internal network. Safe to run again to update: your settings (/etc/cloner/cloner.env) and your data stay.
#
#   sudo bash deploy/install.sh               install or update
#   sudo bash deploy/install.sh --check       only look at this server and say what would be needed; changes nothing
#   sudo CLONER_PORT=80 bash deploy/install.sh     listen on port 80 instead of 8000 (applies to a first install)
#
# Not yet run on a real server by its author: read the output, and send it back if a step stops.
set -euo pipefail

APP_DIR=${CLONER_APP_DIR:-/opt/cloner}
DATA_ROOT=${CLONER_HOME_DIR:-/var/lib/cloner}
DATA_DIR="$DATA_ROOT/data"
ENV_DIR=/etc/cloner
ENV_FILE="$ENV_DIR/cloner.env"
SERVICE_USER=cloner
BROWSERS_DIR="$APP_DIR/browsers"
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PORT=${CLONER_PORT:-8000}
APP_FILES=(cloner.py compare.py carousel.py fidelity.py reveal.py payload_gen.py index.html requirements.txt)
MIN_PYTHON="3.10"
CHECK_ONLY=0
PROBLEMS=0

say()  { printf '\n==> %s\n' "$*"; }
note() { printf '    %s\n' "$*"; }
warn() { printf '    ! %s\n' "$*"; }
die()  { printf '\nERROR: %s\n' "$*" >&2; exit 1; }
problem() { warn "$*"; PROBLEMS=$((PROBLEMS + 1)); }

usage() {
  sed -n '2,9p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

# Prints the path of a Python >= 3.10, or nothing.
find_python() {
  local c
  for c in python3.13 python3.12 python3.11 python3.10 python3; do
    if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
      command -v "$c"
      return 0
    fi
  done
  return 1
}

# Reads CLONER_PORT from an env file (default 8000).
env_port() {
  local p
  p=$(grep -E '^CLONER_PORT=' "$1" 2>/dev/null | tail -1 | cut -d= -f2 | tr -d '"'"'"' \r' || true)
  echo "${p:-8000}"
}

# Sets KEY=value in an env file: replaces the line if it exists, appends it otherwise.
set_env() {
  local file=$1 key=$2 value=$3
  if grep -qE "^${key}=" "$file"; then
    sed -i "s|^${key}=.*|${key}=${value}|" "$file"
  else
    printf '%s=%s\n' "$key" "$value" >> "$file"
  fi
}

check_prereqs() {
  say "Checking this server"
  local py
  if py=$(find_python); then
    note "Python: $py ($("$py" -c 'import sys; print(sys.version.split()[0])'))"
    "$py" -c 'import venv, ensurepip' 2>/dev/null || problem "Python's venv module is missing. On Ubuntu or Debian: sudo apt-get install -y python3-venv"
  else
    problem "Python $MIN_PYTHON or newer is needed. Ubuntu 22.04 and Debian 12 have it: sudo apt-get install -y python3 python3-venv"
  fi
  command -v curl >/dev/null 2>&1 && note "curl: found" || problem "curl is needed. sudo apt-get install -y curl"
  if [ -d /run/systemd/system ]; then note "systemd: running"; else problem "systemd is not running here, and this installer uses it."; fi
  [ "$(id -u)" -eq 0 ] && note "running as root: yes" || problem "run this with sudo (it creates a service user and installs a service)"
  local f
  for f in "${APP_FILES[@]}"; do [ -f "$SRC_DIR/$f" ] || problem "missing $f next to deploy/ (is this the whole repository?)"; done
  [ -d "$SRC_DIR/templates/payload-blank" ] || problem "missing the templates folder"
  if [ -r /proc/meminfo ]; then
    local mb; mb=$(awk '/^MemTotal:/ {printf "%d", $2 / 1024}' /proc/meminfo)
    note "memory: ${mb} MB"
    [ "$mb" -ge 3500 ] || warn "under 4 GB of memory: set CLONER_MAX_CLONES=1 and CLONER_PAGE_WORKERS=1 in $ENV_FILE after installing"
  fi
  local free_mb; free_mb=$(df -Pm "$(dirname "$DATA_ROOT")" 2>/dev/null | awk 'NR==2 {print $4}')
  [ -n "${free_mb:-}" ] && { note "free disk where clones will be kept: ${free_mb} MB"; [ "$free_mb" -ge 5000 ] || warn "under 5 GB free: clones can be hundreds of MB each"; }
  if command -v ss >/dev/null 2>&1 && ss -ltn "sport = :$PORT" 2>/dev/null | grep -q LISTEN; then
    if ! systemctl is-active --quiet cloner 2>/dev/null; then problem "port $PORT is already used by something else. Pick another: sudo CLONER_PORT=8080 bash deploy/install.sh"; fi
  fi
  command -v apt-get >/dev/null 2>&1 && note "apt-get: found (the browser's system libraries are installed automatically)" \
    || warn "no apt-get: the browser's system libraries are not installed automatically. Install Google Chrome and set CLONER_CHROME_PATH in $ENV_FILE"
}

create_user() {
  if getent passwd "$SERVICE_USER" >/dev/null; then
    note "service user '$SERVICE_USER' exists"
  else
    useradd --system --home-dir "$DATA_ROOT" --create-home --shell "$(command -v nologin || echo /usr/sbin/nologin)" "$SERVICE_USER"
    note "created service user '$SERVICE_USER'"
  fi
  mkdir -p "$DATA_DIR"
  chown "$SERVICE_USER:$SERVICE_USER" "$DATA_ROOT" "$DATA_DIR"
}

copy_app() {
  mkdir -p "$APP_DIR"
  local f
  for f in "${APP_FILES[@]}"; do install -m 644 "$SRC_DIR/$f" "$APP_DIR/$f"; done
  rm -rf "$APP_DIR/templates"
  cp -a "$SRC_DIR/templates" "$APP_DIR/templates"
  install -m 755 "$SRC_DIR/deploy/cloner-health.sh" "$APP_DIR/cloner-health.sh"
  chmod -R a+rX "$APP_DIR/templates"
  note "application files are in $APP_DIR"
}

make_venv() {
  local py=$1
  [ -x "$APP_DIR/venv/bin/python" ] || "$py" -m venv "$APP_DIR/venv"
  "$APP_DIR/venv/bin/python" -m pip install --quiet --upgrade pip
  "$APP_DIR/venv/bin/python" -m pip install --quiet -r "$APP_DIR/requirements.txt"
  note "Python packages installed in $APP_DIR/venv"
}

install_browser() {
  export PLAYWRIGHT_BROWSERS_PATH="$BROWSERS_DIR"
  mkdir -p "$BROWSERS_DIR"
  if command -v apt-get >/dev/null 2>&1; then
    "$APP_DIR/venv/bin/python" -m playwright install --with-deps chromium
  else
    "$APP_DIR/venv/bin/python" -m playwright install chromium
    warn "the browser's system libraries were not installed (no apt-get). If it fails to start, install them or use Google Chrome."
  fi
  chmod -R a+rX "$BROWSERS_DIR"
}

write_env() {
  mkdir -p "$ENV_DIR"
  if [ -f "$ENV_FILE" ]; then
    note "kept your existing settings: $ENV_FILE"
  else
    sed -e "s|^CLONER_PORT=.*|CLONER_PORT=$PORT|" -e "s|^CLONER_DATA_DIR=.*|CLONER_DATA_DIR=$DATA_DIR|" \
      "$SRC_DIR/deploy/cloner.env.example" > "$ENV_FILE"
    note "wrote the settings file: $ENV_FILE"
  fi
  chown root:"$SERVICE_USER" "$ENV_FILE"
  chmod 640 "$ENV_FILE"
}

# Starts the browser as the service user, the way the service will. $1 = "1" to try without Chromium's sandbox.
browser_works() {
  runuser -u "$SERVICE_USER" -- env HOME="$DATA_ROOT" PLAYWRIGHT_BROWSERS_PATH="$BROWSERS_DIR" CLONER_BROWSER_NO_SANDBOX="${1:-}" \
    "$APP_DIR/venv/bin/python" - "$APP_DIR" <<'PY'
import sys
sys.path.insert(0, sys.argv[1])
import compare
from playwright.sync_api import sync_playwright

with sync_playwright() as pw:
    browser = compare.launch_browser(pw)
    page = browser.new_page()
    page.set_content("<h1>ok</h1>")
    assert page.inner_text("h1") == "ok"
    browser.close()
PY
}

check_browser() {
  if browser_works "" >/dev/null 2>&1; then
    note "the headless browser starts fine"
  elif browser_works 1 >/dev/null 2>&1; then
    set_env "$ENV_FILE" CLONER_BROWSER_NO_SANDBOX 1
    note "the browser needs its sandbox off on this server; set CLONER_BROWSER_NO_SANDBOX=1 in $ENV_FILE"
  else
    warn "the headless browser could not start. Sites that draw their pages with JavaScript will not copy exactly."
    warn "To see why, run:  sudo runuser -u $SERVICE_USER -- env HOME=$DATA_ROOT PLAYWRIGHT_BROWSERS_PATH=$BROWSERS_DIR $APP_DIR/venv/bin/python -c 'from playwright.sync_api import sync_playwright as s; p=s().start(); p.chromium.launch()'"
  fi
}

render_unit() {
  sed -e "s|@APP_DIR@|$APP_DIR|g" -e "s|@DATA_ROOT@|$DATA_ROOT|g" -e "s|@ENV_FILE@|$ENV_FILE|g" -e "s|@SERVICE_USER@|$SERVICE_USER|g" "$1"
}

install_units() {
  render_unit "$SRC_DIR/deploy/cloner.service" > /etc/systemd/system/cloner.service
  render_unit "$SRC_DIR/deploy/cloner-health.service" > /etc/systemd/system/cloner-health.service
  install -m 644 "$SRC_DIR/deploy/cloner-health.timer" /etc/systemd/system/cloner-health.timer
  systemctl daemon-reload
  systemctl enable cloner.service cloner-health.timer >/dev/null
  systemctl restart cloner.service
  systemctl start cloner-health.timer
  note "service installed: starts at boot, restarts itself if it stops"
}

open_firewall() {
  local port; port=$(env_port "$ENV_FILE")
  if command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -q '^Status: active'; then
    ufw allow "${port}/tcp" >/dev/null && note "ufw: opened port $port"
  elif command -v firewall-cmd >/dev/null 2>&1 && systemctl is-active --quiet firewalld; then
    firewall-cmd --permanent --add-port="${port}/tcp" >/dev/null && firewall-cmd --reload >/dev/null && note "firewalld: opened port $port"
  else
    note "no active host firewall found, nothing to open"
  fi
  warn "if people still cannot connect, a network firewall or cloud security group must also allow TCP port $port from the office network"
}

wait_healthy() {
  local port i; port=$(env_port "$ENV_FILE")
  for i in $(seq 1 45); do
    if curl -fsS --max-time 3 "http://127.0.0.1:${port}/health" >/dev/null 2>&1; then
      note "Cloner is up and answering"
      return 0
    fi
    sleep 1
  done
  journalctl -u cloner -n 40 --no-pager || true
  die "Cloner did not start answering within 45 seconds. The log above says why (also: journalctl -u cloner -f)."
}

show_urls() {
  local port ip; port=$(env_port "$ENV_FILE")
  say "Done. Open Cloner from any computer on the network:"
  for ip in $(hostname -I 2>/dev/null); do
    case "$ip" in *:*) continue ;; esac            # skip IPv6
    if [ "$port" = "80" ]; then note "http://$ip/"; else note "http://$ip:$port/"; fi
  done
  note "settings:  $ENV_FILE   (then: sudo systemctl restart cloner)"
  note "logs:      journalctl -u cloner -f"
  note "status:    systemctl status cloner"
}

main() {
  case "${1:-}" in
    --check) CHECK_ONLY=1 ;;
    --help|-h) usage; exit 0 ;;
    "") ;;
    *) die "unknown option: $1 (try --help)" ;;
  esac
  check_prereqs
  if [ "$CHECK_ONLY" -eq 1 ]; then
    if [ "$PROBLEMS" -eq 0 ]; then say "This server is ready. Run again without --check to install."; exit 0; fi
    die "$PROBLEMS problem(s) to fix first (listed above)."
  fi
  [ "$PROBLEMS" -eq 0 ] || die "$PROBLEMS problem(s) to fix first (listed above)."
  local py; py=$(find_python)
  say "Creating the service user and folders";   create_user
  say "Copying the application";                 copy_app
  say "Installing Python packages";              make_venv "$py"
  say "Installing the headless browser (the first time this downloads a few hundred MB)"; install_browser
  say "Writing settings";                        write_env
  say "Testing the browser the way the service will start it"; check_browser
  say "Installing the service";                  install_units
  say "Opening the port in the host firewall";   open_firewall
  say "Waiting for Cloner to answer";            wait_healthy
  show_urls
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then main "$@"; fi
