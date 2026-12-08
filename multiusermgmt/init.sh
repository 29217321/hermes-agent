#!/usr/bin/env bash
# shellcheck disable=SC2329  # the step functions run through fix "$@"
# Prepares and checks an Ubuntu 24.04 host for the multiusermgmt service, for the rootless user that will
# run it (e.g. zhengc). Run it as that user, never as root: it uses sudo only for the system-wide steps
# (apt, subuid/subgid, linger, cgroup delegation, sysctl, firewall, PostgreSQL role) and does everything
# else as you. Without sudo it still checks everything and prints what an administrator must run.
#
#   ./init.sh                       # install / configure what is missing, then check everything
#   ./init.sh --check               # check only; change nothing (exit 1 if anything needs fixing)
#   ./init.sh --mode image          # agents run the Hermes Agent image instead of your Hermes install
#   ./init.sh --no-service          # do not install / start the hermes-mum systemd user service
#   ./init.sh --yes                 # no questions: keep or generate the database settings
#
# The last step creates the PostgreSQL database: it asks for the database name (default multiusermgmt),
# the database user and its password. Safe to run again: every step checks first and only changes what is
# missing. Existing values in Server/.env are never overwritten (except DATABASE_URL, when you change it).
set -Eeuo pipefail

# ---------------------------------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------------------------------
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SERVER_DIR="$APP_DIR/Server"
ENV_FILE="$SERVER_DIR/.env"
VENV="$SERVER_DIR/.venv"
UNIT_NAME="hermes-mum.service"

MIN_SYSTEMD=249          # cgroup v2 controller delegation to user managers
MIN_PYTHON="3.11"
MIN_PODMAN="4.4"         # --userns=keep-id with ids, restart policies over the API, podman-restart.service
MIN_POSTGRES=13          # gen_random_uuid() without the pgcrypto extension
SUBID_COUNT=65536
DB_NAME_DEFAULT="multiusermgmt"
DB_ROLE_DEFAULT="hermes_mum"
DATA_ROOT_DEFAULT="$HOME/multiusermgmt_data"
BASE_IMAGE_DEFAULT="docker.io/library/ubuntu:24.04"
HERMES_IMAGE_DEFAULT="docker.io/nousresearch/hermes-agent:latest"

APT_PACKAGES=(
  systemd dbus-user-session                       # user systemd instance + user D-Bus (systemctl --user)
  podman uidmap slirp4netns passt catatonit       # rootless Podman, its user namespaces, networking, --init
  postgresql postgresql-contrib
  python3 python3-venv python3-pip
  git curl ca-certificates
)

CHECK_ONLY=0
INSTALL_SERVICE=1
ASSUME_YES=0
MODE=""                  # host | image; default: host when a Hermes install is found
HERMES_DIR=""

usage() { sed -n '3,16p' "$0" | sed 's/^# \{0,1\}//'; }

while [ $# -gt 0 ]; do
  case "$1" in
    --check) CHECK_ONLY=1 ;;
    --no-service) INSTALL_SERVICE=0 ;;
    --yes|-y) ASSUME_YES=1 ;;
    --mode) MODE="${2:-}"; shift ;;
    --hermes-dir) HERMES_DIR="${2:-}"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown option: $1 (see --help)" >&2; exit 2 ;;
  esac
  shift
done
case "$MODE" in ""|host|image) ;; *) echo "--mode must be host or image" >&2; exit 2 ;; esac
INTERACTIVE=0
if [ "$ASSUME_YES" = 0 ] && [ "$CHECK_ONLY" = 0 ] && [ -t 0 ] && { : </dev/tty; } 2>/dev/null; then INTERACTIVE=1; fi

# ---------------------------------------------------------------------------------------------------
# Output helpers
# ---------------------------------------------------------------------------------------------------
if [ -t 1 ]; then G=$'\e[32m'; Y=$'\e[33m'; R=$'\e[31m'; B=$'\e[1m'; N=$'\e[0m'; else G='' Y='' R='' B='' N=''; fi
PROBLEMS=0
WARNINGS=0
ADMIN_STEPS=()           # what an administrator must run when this user cannot use sudo
section() { printf '\n%s== %s ==%s\n' "$B" "$1" "$N"; }
ok()      { printf '  %s✓%s %s\n' "$G" "$N" "$1"; }
warn()    { printf '  %s!%s %s\n' "$Y" "$N" "$1"; WARNINGS=$((WARNINGS + 1)); }
bad()     { printf '  %s✗%s %s\n' "$R" "$N" "$1"; PROBLEMS=$((PROBLEMS + 1)); }
info()    { printf '    %s\n' "$1"; }
die()     { printf '\n%s✗ %s%s\n' "$R" "$1" "$N" >&2; exit 1; }
trap 'die "init.sh stopped at line $LINENO: $BASH_COMMAND"' ERR

# Runs a changing step, or reports it as needed under --check.
CURRENT_STEP=""
fix() {
  local what="$1"; shift
  if [ "$CHECK_ONLY" = 1 ]; then bad "needs: $what"; return 1; fi
  info "→ $what"
  CURRENT_STEP="$what"
  if "$@"; then return 0; fi
  bad "failed: $what"
  return 1
}

version_ge() { [ "$(printf '%s\n%s\n' "$2" "$1" | sort -V | head -n1)" = "$2" ]; }

# sudo: "yes" (works without a password now), "ask" (member of sudo/admin: will prompt), "no".
SUDO_STATE=no
if command -v sudo >/dev/null; then
  if sudo -n true 2>/dev/null; then SUDO_STATE=yes
  elif grep -qxE 'sudo|admin|wheel' <<<"$(id -nG | tr ' ' '\n')"; then SUDO_STATE=ask; fi
fi
SUDO_READY=0
# Call as ``need_sudo || return 1`` inside a step: without sudo the step is listed for an administrator.
need_sudo() {
  [ "$SUDO_READY" = 1 ] && return 0
  if [ "$SUDO_STATE" = no ]; then
    ADMIN_STEPS+=("$CURRENT_STEP")
    info "no sudo rights: an administrator must do this step (listed at the end)"
    return 1
  fi
  if [ "$SUDO_STATE" = ask ]; then info "sudo is needed for this system-wide step; you may be asked for your password."; fi
  if ! sudo -v; then
    SUDO_STATE=no
    ADMIN_STEPS+=("$CURRENT_STEP")
    return 1
  fi
  SUDO_READY=1
}

env_get() { [ -f "$ENV_FILE" ] && sed -n "s/^$1=//p" "$ENV_FILE" | tail -n1 | sed -e 's/^"\(.*\)"$/\1/' -e "s/^'\(.*\)'$/\1/" || true; }

# Writes KEY=VALUE (replacing the line, or an example line commented out with "# KEY=").
env_set() {
  local key="$1" value="$2" tmp
  tmp="$(mktemp)"
  if grep -q "^$key=" "$ENV_FILE"; then
    awk -v k="$key" -v v="$value" 'index($0, k "=") == 1 && !done {print k "=" v; done=1; next} {print}' "$ENV_FILE" > "$tmp"
  elif grep -q "^# *$key=" "$ENV_FILE"; then
    awk -v k="$key" -v v="$value" '!done && $0 ~ "^# *" k "=" {print k "=" v; done=1; next} {print}' "$ENV_FILE" > "$tmp"
  else
    cat "$ENV_FILE" > "$tmp"; printf '%s=%s\n' "$key" "$value" >> "$tmp"
  fi
  cat "$tmp" > "$ENV_FILE"; rm -f "$tmp"
  info "set $key in Server/.env"
}

# Sets KEY only when it is missing or empty; a value already in .env always wins.
env_default() { [ -n "$(env_get "$1")" ] || env_set "$1" "$2"; }

random_alnum() { python3 -c "import secrets, string; print(''.join(secrets.choice(string.ascii_letters + string.digits) for _ in range($1)))"; }

# ask "Question" default → the answer (default when empty or not interactive)
ask() {
  local answer=""
  if [ "$INTERACTIVE" = 1 ]; then read -r -p "    $1 [$2]: " answer </dev/tty || true; fi
  printf '%s' "${answer:-$2}"
}

# ---------------------------------------------------------------------------------------------------
# 0. Who and with which rights
# ---------------------------------------------------------------------------------------------------
section "User and privileges"
[ "$(id -u)" -ne 0 ] || die "run init.sh as the rootless service user (e.g. zhengc), not as root or with sudo"
ME="$(id -un)"
MY_UID="$(id -u)"
ok "running as $ME (uid $MY_UID); containers and the service will run as this user"
[ -f "$SERVER_DIR/server.py" ] || die "Server/server.py not found next to init.sh ($APP_DIR)"
case "$SUDO_STATE" in
  yes) ok "sudo available (no password needed right now)";;
  ask) ok "sudo available (member of a sudo group; you will be asked for your password once)";;
  no)  warn "no sudo rights: system-wide steps are checked, and the commands an administrator must run are listed at the end";;
esac
info "Needs root once: apt packages, subuid/subgid, loginctl enable-linger, cgroup delegation, sysctl for ports < 1024,"
info "ufw rules, PostgreSQL role/database. Runs as $ME: Podman, podman.socket, podman-restart.service, the service."
if [ "$SUDO_STATE" != no ]; then
  warn "$ME can use sudo. Web users run arbitrary commands in their agents; a container escape would get $ME's rights. Fine for testing; for production use a dedicated user without sudo."
fi
# ---------------------------------------------------------------------------------------------------
# 1. Operating system and systemd
# ---------------------------------------------------------------------------------------------------
section "Operating system and systemd"
# shellcheck disable=SC1091
. /etc/os-release
if [ "${ID:-}" != ubuntu ]; then
  warn "this script targets Ubuntu 24.04; found ${PRETTY_NAME:-unknown}"
elif version_ge "${VERSION_ID:-0}" 24.04; then
  ok "$PRETTY_NAME"
else
  die "Ubuntu ${VERSION_ID:-?} is too old: its Python and Podman are not supported. Use Ubuntu 24.04 or newer."
fi

[ "$(ps -p 1 -o comm=)" = systemd ] || die "systemd is not PID 1 (a container or WSL without systemd?); the service needs a systemd host"
SYSTEMD_VERSION="$(systemctl --version | awk 'NR==1{print $2}')"
if [ "${SYSTEMD_VERSION:-0}" -ge "$MIN_SYSTEMD" ]; then ok "systemd $SYSTEMD_VERSION"; else bad "systemd $SYSTEMD_VERSION is older than $MIN_SYSTEMD"; fi
if [ "$(stat -fc %T /sys/fs/cgroup)" = cgroup2fs ]; then ok "cgroup v2 (unified hierarchy)"; else bad "cgroup v1 in use; rootless resource limits need cgroup v2 (Ubuntu 24.04's default)"; fi

# ---------------------------------------------------------------------------------------------------
# 2. Packages
# ---------------------------------------------------------------------------------------------------
section "System packages"
missing=()
for pkg in "${APT_PACKAGES[@]}"; do
  [ "$(dpkg-query -W -f='${Status}' "$pkg" 2>/dev/null || true)" = "install ok installed" ] || missing+=("$pkg")
done
if [ "${#missing[@]}" -eq 0 ]; then
  ok "all packages installed (${#APT_PACKAGES[@]})"
else
  install_packages() {
    need_sudo || return 1
    sudo apt-get update -qq
    sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "${missing[@]}"
  }
  fix "apt install ${missing[*]}" install_packages && ok "installed ${missing[*]}" || true
fi

PY_VERSION="$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null || echo 0)"
if version_ge "$PY_VERSION" "$MIN_PYTHON"; then ok "Python $PY_VERSION"; else bad "Python $PY_VERSION; need $MIN_PYTHON or newer"; fi
if python3 -c 'import ensurepip, venv' 2>/dev/null; then ok "python3-venv / ensurepip available"; else bad "python3-venv missing (venv cannot create pip)"; fi

PODMAN_VERSION="$(podman version --format '{{.Client.Version}}' 2>/dev/null || echo 0)"
if version_ge "$PODMAN_VERSION" "$MIN_PODMAN"; then ok "Podman $PODMAN_VERSION"; else bad "Podman $PODMAN_VERSION; need $MIN_PODMAN or newer"; fi

PG_VERSION="$(psql --version 2>/dev/null | awk '{print $3}' | cut -d. -f1 || echo 0)"
if [ "${PG_VERSION:-0}" -ge "$MIN_POSTGRES" ] 2>/dev/null; then ok "PostgreSQL client $PG_VERSION"; else bad "PostgreSQL ${PG_VERSION:-missing}; need $MIN_POSTGRES or newer"; fi

# ---------------------------------------------------------------------------------------------------
# 3. Rootless prerequisites: subordinate ids, linger, user manager, cgroup delegation
# ---------------------------------------------------------------------------------------------------
section "Rootless user setup"
subid_ok() { awk -F: -v u="$ME" -v id="$MY_UID" -v n="$SUBID_COUNT" '($1==u || $1==id) && $3>=n {f=1} END{exit !f}' "$1"; }
if subid_ok /etc/subuid && subid_ok /etc/subgid; then
  ok "subuid/subgid: $(grep -h "^$ME:" /etc/subuid | head -n1) / $(grep -h "^$ME:" /etc/subgid | head -n1)"
else
  add_subids() {
    need_sudo || return 1
    # The next free 65536-wide range after every range already handed out.
    local start
    start="$(cat /etc/subuid /etc/subgid 2>/dev/null | awk -F: 'BEGIN{m=100000} {e=$2+$3; if (e>m) m=e} END{print m}')"
    sudo usermod --add-subuids "$start-$((start + SUBID_COUNT - 1))" --add-subgids "$start-$((start + SUBID_COUNT - 1))" "$ME"
    podman system migrate >/dev/null 2>&1 || true
  }
  fix "add $SUBID_COUNT subordinate uids/gids for $ME" add_subids && ok "subordinate ids added" || true
fi

if [ "$(loginctl show-user "$ME" -p Linger --value 2>/dev/null)" = yes ]; then
  ok "linger enabled: your systemd user manager, the service and the containers survive logout and start at boot"
else
  enable_linger() { need_sudo || return 1; sudo loginctl enable-linger "$ME"; }
  fix "loginctl enable-linger $ME" enable_linger && ok "linger enabled" || true
fi

# systemctl --user needs these; a `sudo -iu`/`su` shell does not set them.
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$MY_UID}"
export DBUS_SESSION_BUS_ADDRESS="${DBUS_SESSION_BUS_ADDRESS:-unix:path=$XDG_RUNTIME_DIR/bus}"
for _ in 1 2 3 4 5 6 7 8 9 10; do [ -S "$XDG_RUNTIME_DIR/bus" ] && break; sleep 0.5; done
if systemctl --user show-environment >/dev/null 2>&1; then
  ok "systemd user manager reachable ($XDG_RUNTIME_DIR)"
  USER_MANAGER=1
else
  bad "cannot reach your systemd user manager at $XDG_RUNTIME_DIR/bus. Log in over SSH as $ME directly (not via su), or re-run after linger takes effect."
  USER_MANAGER=0
fi

CTRL_FILE="/sys/fs/cgroup/user.slice/user-$MY_UID.slice/user@$MY_UID.service/cgroup.controllers"
controllers="$(cat "$CTRL_FILE" 2>/dev/null || true)"
if [[ " $controllers " == *" cpu "* && " $controllers " == *" memory "* && " $controllers " == *" pids "* ]]; then
  ok "cgroup controllers delegated to your user: $controllers"
else
  delegate() {
    need_sudo || return 1
    sudo mkdir -p /etc/systemd/system/user@.service.d
    printf '[Service]\nDelegate=cpu cpuset io memory pids\n' | sudo tee /etc/systemd/system/user@.service.d/delegate.conf >/dev/null
    sudo systemctl daemon-reload
  }
  if fix "delegate cpu/memory/pids cgroup controllers to user managers" delegate; then
    warn "delegation applies when your user manager restarts: log out of every session (or reboot), then re-run ./init.sh. Until then agent CPU/memory limits cannot be applied."
  fi
fi

# ---------------------------------------------------------------------------------------------------
# 4. Podman API socket (what the backend talks to)
# ---------------------------------------------------------------------------------------------------
section "Rootless Podman and its API socket"
if [ "$(podman info --format '{{.Host.Security.Rootless}}' 2>/dev/null || true)" = true ]; then ok "podman runs rootless"; else bad "podman info failed or is not rootless: run 'podman info' to see why"; fi
CGM="$(podman info --format '{{.Host.CgroupManager}}' 2>/dev/null || true)"
if [ "$CGM" = systemd ]; then
  ok "cgroup manager: systemd (each container gets its own scope under your user manager)"
else
  bad "cgroup manager is '${CGM:-unknown}', not systemd: install dbus-user-session and log in again; with cgroupfs, containers are not tracked by your user manager"
fi

SOCKET="$XDG_RUNTIME_DIR/podman/podman.sock"
if [ "$USER_MANAGER" = 1 ]; then
  if systemctl --user is-enabled podman.socket >/dev/null 2>&1 && systemctl --user is-active podman.socket >/dev/null 2>&1; then
    ok "podman.socket enabled and listening"
  else
    fix "systemctl --user enable --now podman.socket" systemctl --user enable --now podman.socket && ok "podman.socket enabled" || true
  fi
  if systemctl --user is-enabled podman-restart.service >/dev/null 2>&1; then
    ok "podman-restart.service enabled (starts restart=always containers at boot)"
  else
    fix "systemctl --user enable podman-restart.service" systemctl --user enable podman-restart.service && ok "podman-restart.service enabled" || true
  fi
fi
if [ -S "$SOCKET" ] && [ "$(curl -s --max-time 10 --unix-socket "$SOCKET" http://d/_ping 2>/dev/null)" = OK ]; then
  ok "Podman API answers on unix://$SOCKET"
else
  bad "Podman API does not answer on unix://$SOCKET"
fi

# ---------------------------------------------------------------------------------------------------
# 5. How agents get Hermes: your install (host) or the image
# ---------------------------------------------------------------------------------------------------
section "Hermes for the agent containers"
EXISTING_INSTALL="$(env_get HERMES_INSTALL_DIR)"
HERMES_DIR="${HERMES_DIR:-${EXISTING_INSTALL:-$HOME/.hermes/hermes-agent}}"
if [ -z "$MODE" ]; then
  if [ -n "$EXISTING_INSTALL" ]; then MODE=host
  # An already configured deployment without HERMES_INSTALL_DIR stays in image mode: its agents' volumes
  # belong to the image's user, and switching would break them.
  elif [ -n "$(env_get JWT_SECRET)" ]; then MODE=image
  elif [ -f "$HERMES_DIR/hermes_bootstrap.py" ]; then MODE=host
  else MODE=image; fi
fi
if [ "$MODE" = host ]; then
  if [ -f "$HERMES_DIR/hermes_bootstrap.py" ]; then
    ok "Hermes install: $HERMES_DIR (mounted read-only into every agent container)"
    # pm.environments.install_key: the first 16 hex digits of sha256(resolved checkout path).
    key="$(python3 -c 'import hashlib, os, sys; print(hashlib.sha256(os.path.realpath(sys.argv[1]).encode()).hexdigest()[:16])' "$HERMES_DIR")"
    facts="$(dirname "$HERMES_DIR")/installs/$key/facts.json"
    if [ -f "$facts" ]; then ok "dependency environment recorded in $facts"; else bad "missing $facts: run 'hermes --version' once (or 'hermes pm repair') as $ME"; fi
  else
    bad "no Hermes install at $HERMES_DIR (use --hermes-dir DIR, or --mode image)"
  fi
  IMAGE="$(env_get AGENT_BASE_IMAGE)"; IMAGE="${IMAGE:-$BASE_IMAGE_DEFAULT}"
else
  ok "image mode: agents run the Hermes Agent image"
  IMAGE="$(env_get HERMES_AGENT_IMAGE)"; IMAGE="${IMAGE:-$HERMES_IMAGE_DEFAULT}"
fi
if podman image exists "$IMAGE" 2>/dev/null; then
  ok "image present: $IMAGE"
else
  fix "podman pull $IMAGE" podman pull -q "$IMAGE" && ok "pulled $IMAGE" || true
fi
if podman image exists "$IMAGE" 2>/dev/null; then
  if [ "$MODE" = host ]; then
    got="$(podman run --rm --userns=keep-id --cap-drop=ALL --security-opt=no-new-privileges --init \
             --memory=64m --cpus=0.5 --pids-limit=64 "$IMAGE" id -u 2>&1 || true)"
    if [ "$got" = "$MY_UID" ]; then ok "test container ran as uid $MY_UID with keep-id and resource limits"; else bad "test container failed: $got"; fi
  else
    got="$(podman run --rm --memory=64m --cpus=0.5 --pids-limit=64 --entrypoint=true "$IMAGE" 2>&1 && echo ok || true)"
    if [ "$got" = ok ]; then ok "test container ran with resource limits"; else bad "test container failed: $got"; fi
  fi
fi

# ---------------------------------------------------------------------------------------------------
# 6. PostgreSQL server (the database itself is created in the last step)
# ---------------------------------------------------------------------------------------------------
section "PostgreSQL server"
# From /: the postgres user cannot enter this user's home directory.
psql_su() { (cd / && sudo -u postgres psql -v ON_ERROR_STOP=1 -qtA "$@"); }
CURRENT_STEP="sudo -u postgres psql (PostgreSQL superuser access)"
PG_ADMIN=0
if need_sudo; then PG_ADMIN=1; fi
if systemctl is-active --quiet postgresql; then
  ok "postgresql service active"
else
  start_pg() { need_sudo || return 1; sudo systemctl enable --now postgresql; }
  fix "sudo systemctl enable --now postgresql" start_pg && ok "postgresql started" || true
fi
if [ "$PG_ADMIN" = 1 ]; then
  SERVER_PG="$(psql_su -c 'SHOW server_version_num' 2>/dev/null || true)"
  if [ -n "$SERVER_PG" ] && [ "$SERVER_PG" -ge $((MIN_POSTGRES * 10000)) ]; then
    ok "PostgreSQL server $((SERVER_PG / 10000))"
  else
    bad "cannot query the PostgreSQL server as the postgres superuser (or it is older than $MIN_POSTGRES)"
  fi
  LISTEN="$(psql_su -c 'SHOW listen_addresses' 2>/dev/null || true)"
  if [ "$LISTEN" = localhost ] || [ "$LISTEN" = 127.0.0.1 ]; then
    ok "PostgreSQL listens on localhost only (agent containers cannot reach it)"
  else
    warn "PostgreSQL listen_addresses='$LISTEN': agents can reach your network; keep it on localhost unless needed"
  fi
fi

# ---------------------------------------------------------------------------------------------------
# 7. Python environment of the service
# ---------------------------------------------------------------------------------------------------
section "Python environment (Server/.venv)"
if [ -x "$VENV/bin/python" ] && "$VENV/bin/python" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
  ok "virtualenv $VENV"
else
  fix "python3 -m venv Server/.venv" python3 -m venv "$VENV" && ok "virtualenv created" || true
fi
if [ -x "$VENV/bin/python" ]; then
  if grep -q '^Would install' <<<"$("$VENV/bin/python" -m pip install --dry-run -r "$SERVER_DIR/requirements.txt" 2>/dev/null || true)"; then
    install_reqs() { "$VENV/bin/python" -m pip install -q --upgrade pip && "$VENV/bin/python" -m pip install -q -r "$SERVER_DIR/requirements.txt"; }
    fix "pip install -r Server/requirements.txt" install_reqs && ok "Python dependencies installed" || true
  else
    ok "Python dependencies satisfied"
  fi
  if (cd "$SERVER_DIR" && "$VENV/bin/python" -c 'import fastapi, uvicorn, psycopg, psycopg_pool, podman, jwt, cryptography, acme') 2>/dev/null; then
    ok "service modules import"
  else
    bad "service modules do not import in $VENV"
  fi
fi

# ---------------------------------------------------------------------------------------------------
# 8. Server/.env (everything but the database, which the last step sets)
# ---------------------------------------------------------------------------------------------------
section "Configuration (Server/.env)"
write_env() {
  if [ ! -f "$ENV_FILE" ]; then cp "$SERVER_DIR/.env.example" "$ENV_FILE"; info "created Server/.env from .env.example"; fi
  chmod 600 "$ENV_FILE"
  env_default JWT_SECRET "$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')"
  env_default MODEL_CONFIG_KEY "$(python3 -c 'import base64, secrets; print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())')"
  local ip; ip="$(hostname -I 2>/dev/null | awk '{print $1}')"
  if [ "$(env_get PUBLIC_BASE_URL)" = "http://localhost:8080" ] && [ -n "$ip" ]; then
    env_set PUBLIC_BASE_URL "http://$ip:$(env_get PORT | grep . || echo 8080)"
  fi
  if [ "$MODE" = host ]; then env_default HERMES_INSTALL_DIR "$HERMES_DIR"; fi
  env_default AGENT_DATA_ROOT "$DATA_ROOT_DEFAULT"
}
if [ "$CHECK_ONLY" = 1 ]; then
  [ -f "$ENV_FILE" ] || bad "needs: Server/.env (run ./init.sh without --check)"
else
  write_env
fi
if [ -f "$ENV_FILE" ]; then
  if [ "$(stat -c %a "$ENV_FILE")" = 600 ]; then ok "Server/.env is private (600)"; else warn "Server/.env should be chmod 600: it holds the database password and keys"; fi
  if [ "$MODE" = host ] && [ -z "$(env_get HERMES_INSTALL_DIR)" ]; then warn "Server/.env has no HERMES_INSTALL_DIR: agents would use the image"; fi
  info "Back up MODEL_CONFIG_KEY from Server/.env: without it, saved model tokens cannot be decrypted."
fi

# ---------------------------------------------------------------------------------------------------
# 9. Where agent data lives on this host
# ---------------------------------------------------------------------------------------------------
section "Agent data directory"
DATA_ROOT="$(env_get AGENT_DATA_ROOT)"; DATA_ROOT="${DATA_ROOT:-$DATA_ROOT_DEFAULT}"; DATA_ROOT="${DATA_ROOT/#\~/$HOME}"
if [ -d "$DATA_ROOT" ] && [ -O "$DATA_ROOT" ]; then
  ok "$DATA_ROOT (owned by $ME)"
else
  fix "mkdir -m 700 $DATA_ROOT" mkdir -p -m 700 "$DATA_ROOT" && ok "created $DATA_ROOT" || true
fi
if [ -d "$DATA_ROOT" ]; then
  if [ "$(stat -c %a "$DATA_ROOT")" = 700 ]; then ok "only $ME can open it (700)"; else
    fix "chmod 700 $DATA_ROOT" chmod 700 "$DATA_ROOT" && ok "permissions set to 700" || true; fi
  info "Layout: $DATA_ROOT/users/<user id>/agents/<agent id>/{agent.json, hermes-home/}"
  info "        hermes-home is the agent's HERMES_HOME (mounted at /opt/data in its container)."
fi

# ---------------------------------------------------------------------------------------------------
# 10. Ports, privileged ports and the firewall
# ---------------------------------------------------------------------------------------------------
section "Network ports and firewall"
TLS_MODE="$(env_get TLS_MODE)"; TLS_MODE="${TLS_MODE:-off}"
if [ "$TLS_MODE" = off ]; then
  PORT="$(env_get PORT)"; PORT="${PORT:-8080}"; SCHEME=http
  PORTS=("$PORT")
else
  PORT="$(env_get PORT)"; PORT="${PORT:-443}"; SCHEME=https
  HTTP_PORT="$(env_get HTTP_PORT)"; HTTP_PORT="${HTTP_PORT:-80}"
  PORTS=("$PORT"); [ "$HTTP_PORT" = 0 ] || PORTS+=("$HTTP_PORT")
fi
ok "the service listens on ${PORTS[*]} (TLS_MODE=$TLS_MODE)"

LOWEST="$(printf '%s\n' "${PORTS[@]}" | sort -n | head -n1)"
UNPRIV="$(sysctl -n net.ipv4.ip_unprivileged_port_start)"
if [ "$LOWEST" -ge "$UNPRIV" ]; then
  ok "port $LOWEST needs no privileges (unprivileged ports start at $UNPRIV)"
else
  allow_ports() {
    need_sudo || return 1
    echo "net.ipv4.ip_unprivileged_port_start=$LOWEST" | sudo tee /etc/sysctl.d/50-hermes-mum-ports.conf >/dev/null
    sudo sysctl -q --system
  }
  fix "allow non-root services to bind port $LOWEST (sysctl net.ipv4.ip_unprivileged_port_start=$LOWEST)" allow_ports \
    && ok "ports from $LOWEST up may be bound by $ME" || true
fi

for port in "${PORTS[@]}"; do
  holder="$(ss -ltnpH "sport = :$port" 2>/dev/null | head -n1 || true)"
  if [ -z "$holder" ]; then ok "port $port is free"
  elif grep -q 'server.py\|python' <<<"$holder" && systemctl --user is-active --quiet "$UNIT_NAME" 2>/dev/null; then ok "port $port is used by $UNIT_NAME"
  else bad "port $port is already in use: ${holder##* }  (change PORT / HTTP_PORT in Server/.env)"; fi
done

if ! command -v ufw >/dev/null; then
  warn "ufw not installed: make sure no other firewall blocks ${PORTS[*]}/tcp"
else
  CURRENT_STEP="sudo ufw status"
  UFW_STATUS=""
  if need_sudo; then UFW_STATUS="$(sudo ufw status 2>/dev/null || true)"; fi
  if [ -z "$UFW_STATUS" ]; then
    warn "could not read the ufw status (needs sudo)"
  elif grep -q 'Status: inactive' <<<"$UFW_STATUS"; then
    ok "ufw is inactive: the host firewall does not block ${PORTS[*]}/tcp"
  else
    for port in "${PORTS[@]}"; do
      if grep -qE "^$port(/tcp)?[[:space:]]+ALLOW" <<<"$UFW_STATUS"; then
        ok "ufw allows $port/tcp"
      else
        open_port() { need_sudo || return 1; sudo ufw allow "$1/tcp" comment 'hermes-mum' >/dev/null; }
        fix "sudo ufw allow $port/tcp" open_port "$port" && ok "ufw now allows $port/tcp" || true
      fi
    done
  fi
fi
info "Cloud or corporate firewalls (security groups) are outside this host: open ${PORTS[*]}/tcp there too."

# ---------------------------------------------------------------------------------------------------
# 11. Database: name, user, password → role, database, tables
# ---------------------------------------------------------------------------------------------------
section "Database"
mapfile -t TABLES < <(sed -n 's/^CREATE TABLE IF NOT EXISTS \([a-z_]*\).*/\1/p' "$SERVER_DIR/sql/01_schema.sql")
DB_URL="$(env_get DATABASE_URL)"
url_part() { "$VENV/bin/python" -c 'import sys; from urllib.parse import urlsplit, unquote; u = urlsplit(sys.argv[1]); print({"user": unquote(u.username or ""), "password": unquote(u.password or ""), "db": u.path.lstrip("/")}[sys.argv[2]])' "$DB_URL" "$1" 2>/dev/null || true; }
db_works() { [ -n "$1" ] && [[ "$1" != *CHANGE_ME* ]] && psql "$1" -qtAc 'SELECT 1' >/dev/null 2>&1; }

KEEP_DB=0
if db_works "$DB_URL"; then
  ok "Server/.env connects: database '$(url_part db)' as user '$(url_part user)'"
  if [ "$CHECK_ONLY" = 1 ] || [[ "$(ask "Keep this database? (y/n)" y)" =~ ^[Yy] ]]; then KEEP_DB=1; fi
elif [ "$CHECK_ONLY" = 1 ]; then
  bad "needs: database settings (DATABASE_URL in Server/.env does not connect); run ./init.sh"
fi

valid_ident() { [[ "$1" =~ ^[a-z_][a-z0-9_]{0,62}$ ]]; }
if [ "$KEEP_DB" = 0 ] && [ "$CHECK_ONLY" = 0 ]; then
  info "The database will hold these tables: ${TABLES[*]}"
  while :; do DB_NAME="$(ask "Database name" "$DB_NAME_DEFAULT")"; valid_ident "$DB_NAME" && break
    info "use lowercase letters, digits and _ (start with a letter)"; [ "$INTERACTIVE" = 1 ] || die "invalid database name"; done
  while :; do DB_ROLE="$(ask "Database user (PostgreSQL role) for the service" "$DB_ROLE_DEFAULT")"; valid_ident "$DB_ROLE" && break
    info "use lowercase letters, digits and _ (start with a letter)"; [ "$INTERACTIVE" = 1 ] || die "invalid role name"; done
  [ "$DB_ROLE" != postgres ] || die "use a dedicated role, not the postgres superuser"
  DB_PASSWORD=""
  if [ "$INTERACTIVE" = 1 ]; then
    while :; do
      read -r -s -p "    Password for '$DB_ROLE' (empty: generate a random one): " DB_PASSWORD </dev/tty || true; echo
      [ -z "$DB_PASSWORD" ] && break
      if [ "${#DB_PASSWORD}" -lt 12 ]; then info "at least 12 characters, please"; continue; fi
      read -r -s -p "    Repeat the password: " again </dev/tty || true; echo
      [ "$DB_PASSWORD" = "$again" ] && break
      info "the passwords differ, try again"
    done
  fi
  if [ -z "$DB_PASSWORD" ]; then DB_PASSWORD="$(random_alnum 32)"; info "generated a random password; it is stored only in Server/.env"; fi

  CURRENT_STEP="create PostgreSQL role $DB_ROLE and database $DB_NAME (sudo -u postgres psql)"
  setup_db() {
    need_sudo || return 1
    local owner
    owner="$(psql_su -v db="$DB_NAME" <<<"SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = :'db'" || true)"
    if [ -n "$owner" ] && [ "$owner" != "$DB_ROLE" ]; then
      bad "database $DB_NAME already exists and belongs to '$owner', not '$DB_ROLE': choose another name"; return 1
    fi
    if [ -n "$(psql_su -v role="$DB_ROLE" <<<"SELECT 1 FROM pg_roles WHERE rolname = :'role'" || true)" ]; then
      info "role $DB_ROLE exists: its password is set to the one given now"
    fi
    # Names and password travel as psql variables on stdin: no command line shows them, and %I / %L quote them.
    psql_su -v role="$DB_ROLE" -v db="$DB_NAME" -v pw="$DB_PASSWORD" <<'SQL'
SELECT format('CREATE ROLE %I LOGIN', :'role') WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'role') \gexec
SELECT format('ALTER ROLE %I LOGIN PASSWORD %L', :'role', :'pw') \gexec
SELECT format('CREATE DATABASE %I OWNER %I ENCODING ''UTF8'' TEMPLATE template0', :'db', :'role')
 WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = :'db') \gexec
\connect :"db"
SELECT format('ALTER SCHEMA public OWNER TO %I', :'role') \gexec
SQL
  }
  if fix "$CURRENT_STEP" setup_db; then
    ENCODED="$("$VENV/bin/python" -c 'import sys; from urllib.parse import quote; print(quote(sys.argv[1], safe=""))' "$DB_PASSWORD")"
    DB_URL="postgresql://$DB_ROLE:$ENCODED@127.0.0.1:5432/$DB_NAME"
    if db_works "$DB_URL"; then
      env_set DATABASE_URL "$DB_URL"
      ok "role '$DB_ROLE' and database '$DB_NAME' ready; DATABASE_URL written to Server/.env"
    else
      bad "created, but '$DB_ROLE' cannot log in over 127.0.0.1: check pg_hba.conf allows scram-sha-256 for host connections"
    fi
  fi
fi

if db_works "$DB_URL"; then
  apply_schema() { for f in "$SERVER_DIR"/sql/0[1-9]_*.sql; do psql "$DB_URL" -v ON_ERROR_STOP=1 -q -f "$f" >/dev/null 2>&1 || { info "failed: $(basename "$f")"; return 1; }; done; }
  schema_current() {
    [ "$(psql "$DB_URL" -qtAc "SELECT count(*) FROM information_schema.columns WHERE table_schema = 'public' AND
          ((table_name = 'agents' AND column_name IN ('host', 'data_dir', 'paused_at'))
           OR (table_name = 'oauth_states' AND column_name = 'link_user_id'))")" = 4 ]
  }
  if schema_current; then ok "schema up to date"
  else fix "create / upgrade the tables (sql/01..06, each safe to re-run)" apply_schema && ok "schema applied" || true; fi
  present="$(psql "$DB_URL" -qtAc "SELECT string_agg(table_name, ' ') FROM information_schema.tables WHERE table_schema = 'public'")"
  missing_tables=()
  for t in "${TABLES[@]}"; do [[ " $present " == *" $t "* ]] || missing_tables+=("$t"); done
  if [ "${#missing_tables[@]}" -eq 0 ]; then ok "all ${#TABLES[@]} tables present: ${TABLES[*]}"; else bad "missing tables: ${missing_tables[*]}"; fi
fi

# Everything is configured: load the settings the way the server does.
if [ -f "$ENV_FILE" ] && [ -x "$VENV/bin/python" ]; then
  if out="$(cd "$SERVER_DIR" && "$VENV/bin/python" -c 'from config import load_settings; s = load_settings(); print(s.public_base_url, "|", s.container_image(), "|", s.agent_data_root)' 2>&1)"; then
    ok "settings load: $out"
  else
    bad "settings do not load: ${out##*$'\n'}"
  fi
fi

# ---------------------------------------------------------------------------------------------------
# 12. The service itself (systemd user unit)
# ---------------------------------------------------------------------------------------------------
if [ "$INSTALL_SERVICE" = 1 ] && [ "$USER_MANAGER" = 1 ]; then
  section "Service ($UNIT_NAME)"
  UNIT_FILE="$HOME/.config/systemd/user/$UNIT_NAME"
  UNIT="[Unit]
Description=Hermes multi-user management
Wants=podman.socket
# After podman-restart: at boot the server re-stops containers of paused agents that it revived.
After=podman.socket podman-restart.service postgresql.service

[Service]
WorkingDirectory=$SERVER_DIR
ExecStart=$VENV/bin/python server.py
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target"
  if [ -f "$UNIT_FILE" ] && [ "$(cat "$UNIT_FILE")" = "$UNIT" ]; then
    ok "unit file $UNIT_FILE"
  else
    write_unit() { mkdir -p "$(dirname "$UNIT_FILE")"; printf '%s\n' "$UNIT" > "$UNIT_FILE"; systemctl --user daemon-reload; }
    fix "write $UNIT_FILE" write_unit && ok "unit file written" || true
  fi
  if [ "$PROBLEMS" -gt 0 ]; then
    warn "not starting $UNIT_NAME: fix the problems above first"
  elif systemctl --user is-active --quiet "$UNIT_NAME"; then
    [ "$CHECK_ONLY" = 1 ] || { systemctl --user restart "$UNIT_NAME"; info "restarted $UNIT_NAME to pick up changes"; }
    ok "$UNIT_NAME running"
  else
    fix "systemctl --user enable --now $UNIT_NAME" systemctl --user enable --now "$UNIT_NAME" && ok "$UNIT_NAME started" || true
  fi
  if systemctl --user is-active --quiet "$UNIT_NAME"; then
    healthy=0
    for _ in $(seq 1 30); do
      if grep -q '"ok"' <<<"$(curl -fsk --max-time 3 "$SCHEME://127.0.0.1:$PORT/api/health" 2>/dev/null || true)"; then healthy=1; break; fi
      sleep 1
    done
    if [ "$healthy" = 1 ]; then ok "health check: $SCHEME://127.0.0.1:$PORT/api/health"; else bad "service is not answering on port $PORT: journalctl --user -u $UNIT_NAME -n 50"; fi
  fi
fi

# ---------------------------------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------------------------------
section "Summary"
if [ "${#ADMIN_STEPS[@]}" -gt 0 ]; then
  printf '  %sAn administrator must run these for %s, then run ./init.sh again:%s\n' "$Y" "$ME" "$N"
  for step in "${ADMIN_STEPS[@]}"; do info "- $step"; done
fi
if [ "$PROBLEMS" -eq 0 ]; then
  printf '  %s✓ ready%s (%d warning(s)). Open %s in a browser.\n' "$G" "$N" "$WARNINGS" "$(env_get PUBLIC_BASE_URL)"
  info "Logs: journalctl --user -u $UNIT_NAME -f"
  info "Agents and their data directories: (cd Server && .venv/bin/python hosts.py --list-agents)"
  exit 0
fi
printf '  %s✗ %d problem(s)%s, %d warning(s).' "$R" "$PROBLEMS" "$N" "$WARNINGS"
[ "$CHECK_ONLY" = 1 ] && printf ' Run ./init.sh without --check to fix what it can.'
printf '\n'
exit 1
