#!/usr/bin/env bash
# Installs Cloner on this Linux server as a service: it starts at boot, comes back if it stops, and is reachable
# from the internal network. Safe to run again to update: your settings (/etc/cloner/cloner.env) and your data stay.
#
#   sudo bash deploy/install.sh               install or update
#   sudo bash deploy/install.sh --check       only look at this server and say what would be needed; changes nothing
#   sudo bash deploy/install.sh --no-nginx    skip nginx: Cloner itself listens on every interface on its own port
#   sudo CLONER_NGINX_PORT=80 bash deploy/install.sh     nginx on another port than 8000 (people then use http://IP/)
#
# Not yet run on a real server by its author: read the output, and send it back if a step stops.
set -euo pipefail
# Files made here must be readable by the service user, whatever umask the administrator's shell has (077 and 027
# are common on hardened servers, and make /opt/cloner unreadable for everyone but root).
umask 022

APP_DIR=${CLONER_APP_DIR:-/opt/cloner}
DATA_ROOT=${CLONER_HOME_DIR:-/var/lib/cloner}
DATA_DIR="$DATA_ROOT/data"
ENV_DIR=/etc/cloner
ENV_FILE="$ENV_DIR/cloner.env"
SERVICE_USER=cloner
BROWSERS_DIR="$APP_DIR/browsers"
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# With nginx, people use NGINX_PORT (8000: http://IP:8000/) and Cloner itself listens only on this machine, on PORT.
PORT=${CLONER_PORT:-}
USE_NGINX=1
NGINX_PORT=${CLONER_NGINX_PORT:-8000}
NGINX_CONF=/etc/nginx/conf.d/cloner.conf
APP_FILES=(cloner.py compare.py carousel.py fidelity.py reveal.py payload_gen.py index.html requirements.txt)
MIN_PYTHON="3.10"
# A Python that lives under these (pyenv, conda, a user's own install) cannot be used by a system service: the
# service user has no access to someone's home folder. Space separated; the tests change it.
UNSAFE_PREFIXES=${CLONER_UNSAFE_PREFIXES:-"/home/ /root/ /mnt/"}
CHECK_ONLY=0
PROBLEMS=0

say()  { printf '\n==> %s\n' "$*"; }
note() { printf '    %s\n' "$*"; }
warn() { printf '    ! %s\n' "$*"; }
die()  { printf '\nERROR: %s\n' "$*" >&2; exit 1; }
problem() { warn "$*"; PROBLEMS=$((PROBLEMS + 1)); }

usage() {
  sed -n '2,10p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

# True if the real location of a file is somewhere a service user cannot reach (someone's home folder).
in_unsafe_place() {
  local real p
  real=$(readlink -f "$1" 2>/dev/null || echo "$1")
  for p in $UNSAFE_PREFIXES; do
    case "$real" in "$p"*) return 0 ;; esac
  done
  return 1
}

# Prints the path of a system Python >= 3.10, or nothing. Pythons inside a home folder are skipped.
find_python() {
  local c path
  for c in python3.13 python3.12 python3.11 python3.10 python3; do
    path=$(command -v "$c" 2>/dev/null) || continue
    in_unsafe_place "$path" && continue
    if "$path" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
      echo "$path"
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
    problem "a system Python $MIN_PYTHON or newer is needed (one inside a home folder, such as pyenv or conda, cannot be used by a service). Ubuntu 22.04 and Debian 12 have it: sudo apt-get install -y python3 python3-venv"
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
  if [ "$USE_NGINX" -eq 1 ]; then
    if command -v nginx >/dev/null 2>&1; then note "nginx: found"
    elif command -v apt-get >/dev/null 2>&1; then note "nginx: not installed yet, it will be installed with apt-get"
    else problem "nginx is needed (or use --no-nginx). Install it with your package manager first."; fi
    if command -v ss >/dev/null 2>&1 && ss -ltnp "sport = :$NGINX_PORT" 2>/dev/null | grep LISTEN | grep -qv nginx; then
      # an older Cloner that is not this service (for example one started by hand) would block nginx
      ss -ltnp "sport = :$NGINX_PORT" 2>/dev/null | grep LISTEN | sed 's/^/        /'
      problem "port $NGINX_PORT is already used by something that is not nginx (shown above). Stop it, or use another port: sudo CLONER_NGINX_PORT=8080 bash deploy/install.sh"
    fi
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
  if [ -x "$APP_DIR/venv/bin/python" ] && in_unsafe_place "$APP_DIR/venv/bin/python"; then
    warn "the existing virtual environment uses a Python inside a home folder ($(readlink -f "$APP_DIR/venv/bin/python")), which the service cannot run. Rebuilding it."
    rm -rf "$APP_DIR/venv"
  fi
  [ -x "$APP_DIR/venv/bin/python" ] || "$py" -m venv "$APP_DIR/venv"
  "$APP_DIR/venv/bin/python" -m pip install --quiet --upgrade pip
  "$APP_DIR/venv/bin/python" -m pip install --quiet -r "$APP_DIR/requirements.txt"
  note "Python packages installed in $APP_DIR/venv (Python: $(readlink -f "$APP_DIR/venv/bin/python"))"
}

# The service runs as a different user, so everything it needs must be readable and runnable by that user.
fix_permissions() {
  chmod 755 "$APP_DIR"
  chmod -R a+rX "$APP_DIR"
}

# Prints why the service user cannot run the program: the permissions of every folder on the way to it.
diagnose_exec() {
  warn "permissions on the path to the program (a missing 'x' for 'other' on any line blocks the service):"
  namei -l "$APP_DIR/venv/bin/python" 2>&1 | sed 's/^/        /' || true
  warn "the virtual environment's Python resolves to: $(readlink -f "$APP_DIR/venv/bin/python" 2>&1 || true)"
  warn "trying to run it as '$SERVICE_USER':"
  runuser -u "$SERVICE_USER" -- "$APP_DIR/venv/bin/python" -c 'print("works")' 2>&1 | sed 's/^/        /' || true
  warn "what systemd says about starting it:"
  journalctl -u cloner -n 80 --no-pager -o cat 2>/dev/null | grep -iE 'step EXEC|spawning|Failed to|No such file|Permission denied' | tail -6 | sed 's/^/        /' || true
  systemd-analyze verify /etc/systemd/system/cloner.service 2>&1 | head -8 | sed 's/^/        /' || true
  warn "other files that change this service (a leftover from an older setup would show here):"
  { systemctl cat cloner --no-pager 2>/dev/null | grep -E '^# /' || true; } | sed 's/^/        /'
  warn "to run it by hand as '$SERVICE_USER' and see the real error, in the foreground:"
  warn "  sudo -u $SERVICE_USER bash -c 'set -a; . $ENV_FILE; set +a; cd $APP_DIR && $APP_DIR/venv/bin/python cloner.py'"
}

# Fail early, with the reason, instead of after a long download and a service that crashes in a loop.
verify_service_can_run() {
  if runuser -u "$SERVICE_USER" -- "$APP_DIR/venv/bin/python" -c 'import sys; open(sys.argv[1]).read(1)' "$APP_DIR/cloner.py" >/dev/null 2>&1; then
    note "the '$SERVICE_USER' user can run the application"
  else
    diagnose_exec
    die "the '$SERVICE_USER' user cannot run $APP_DIR/venv/bin/python or read $APP_DIR/cloner.py. The details above show where it is blocked."
  fi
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
    local host=0.0.0.0
    [ "$USE_NGINX" -eq 1 ] && host=127.0.0.1                   # only nginx is reachable from the network
    sed -e "s|^CLONER_PORT=.*|CLONER_PORT=$PORT|" -e "s|^CLONER_DATA_DIR=.*|CLONER_DATA_DIR=$DATA_DIR|" \
      -e "s|^CLONER_HOST=.*|CLONER_HOST=$host|" "$SRC_DIR/deploy/cloner.env.example" > "$ENV_FILE"
    note "wrote the settings file: $ENV_FILE (Cloner listens on $host:$PORT)"
  fi
  # An older install may have Cloner on the port nginx is about to take: move Cloner inside the machine.
  if [ "$USE_NGINX" -eq 1 ] && [ "$(env_port "$ENV_FILE")" = "$NGINX_PORT" ]; then
    set_env "$ENV_FILE" CLONER_PORT "$PORT"
    set_env "$ENV_FILE" CLONER_HOST 127.0.0.1
    note "Cloner moved to 127.0.0.1:$PORT, because nginx now answers on port $NGINX_PORT"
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

render_nginx() {
  sed -e "s|@NGINX_PORT@|$NGINX_PORT|g" -e "s|@UPSTREAM@|127.0.0.1:$(env_port "$ENV_FILE")|g" -e "s|@DEFAULT@|$1|g" "$SRC_DIR/deploy/nginx-cloner.conf"
}

install_nginx() {
  if ! command -v nginx >/dev/null 2>&1; then
    DEBIAN_FRONTEND=noninteractive apt-get install -y nginx
  fi
  # Debian and Ubuntu ship a welcome-page site that owns "default" on port 80. If it is the untouched stock page,
  # switch it off so Cloner answers on the bare IP. Only the link is removed; the file stays in sites-available.
  if [ "$NGINX_PORT" = "80" ] && [ -L /etc/nginx/sites-enabled/default ] && grep -q 'index.nginx-debian.html' /etc/nginx/sites-available/default 2>/dev/null; then
    rm -f /etc/nginx/sites-enabled/default
    note "switched off nginx's stock welcome-page site (it stays in /etc/nginx/sites-available/default)"
  fi
  render_nginx " default_server" > "$NGINX_CONF"
  if ! nginx -t >/dev/null 2>&1; then
    # most likely another site already claims default_server on this port: answer only for requests that name us
    render_nginx "" > "$NGINX_CONF"
    if ! nginx -t >/dev/null 2>&1; then
      nginx -t || true
      rm -f "$NGINX_CONF"
      die "nginx rejected the configuration (see above). Nothing was changed in nginx."
    fi
    warn "another nginx site already is the default for port $NGINX_PORT, so people who open the bare IP will see that site. Use a port of its own: sudo CLONER_NGINX_PORT=8080 bash deploy/install.sh"
  fi
  systemctl enable nginx >/dev/null 2>&1 || true
  systemctl restart nginx
  note "nginx is set up: port $NGINX_PORT -> Cloner on 127.0.0.1:$(env_port "$ENV_FILE")"
}

open_firewall() {
  local port=${1:-$(env_port "$ENV_FILE")}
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
      if [ "$USE_NGINX" -eq 1 ]; then
        curl -fsS --max-time 5 "http://127.0.0.1:${NGINX_PORT}/health" >/dev/null 2>&1 \
          && note "and it answers through nginx on port $NGINX_PORT" \
          || warn "Cloner answers, but not through nginx on port $NGINX_PORT. Check: sudo nginx -t   and   sudo journalctl -u nginx -n 30"
      fi
      return 0
    fi
    sleep 1
  done
  journalctl -u cloner -n 25 --no-pager || true
  if journalctl -u cloner -n 25 --no-pager 2>/dev/null | grep -q '203/EXEC'; then diagnose_exec; fi
  die "Cloner did not start answering within 45 seconds. The log above says why (also: journalctl -u cloner -f)."
}

show_urls() {
  local port ip; port=$(env_port "$ENV_FILE")
  [ "$USE_NGINX" -eq 1 ] && port=$NGINX_PORT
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
    --no-nginx) USE_NGINX=0 ;;
    --help|-h) usage; exit 0 ;;
    "") ;;
    *) die "unknown option: $1 (try --help)" ;;
  esac
  if [ -z "$PORT" ]; then
    if [ "$USE_NGINX" -eq 1 ]; then PORT=8001; else PORT=8000; fi
  fi
  [ "$USE_NGINX" -eq 1 ] && [ "$PORT" = "$NGINX_PORT" ] && die "nginx and Cloner cannot both use port $PORT. Set CLONER_PORT to another number (it is only used inside this machine)."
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
  say "Checking that the service user can run it"; fix_permissions; verify_service_can_run
  say "Installing the headless browser (the first time this downloads a few hundred MB)"; install_browser
  say "Writing settings";                        write_env
  say "Testing the browser the way the service will start it"; check_browser
  say "Installing the service";                  install_units
  if [ "$USE_NGINX" -eq 1 ]; then say "Setting up nginx"; install_nginx; fi
  say "Opening the port in the host firewall"
  if [ "$USE_NGINX" -eq 1 ]; then open_firewall "$NGINX_PORT"; else open_firewall; fi
  say "Waiting for Cloner to answer";            wait_healthy
  show_urls
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then main "$@"; fi
