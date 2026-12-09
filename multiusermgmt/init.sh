#!/usr/bin/env bash
# shellcheck disable=SC2329  # the step functions run through fix "$@"
# Prepares and checks an Ubuntu 24.04 host for the multiusermgmt service, for the rootless user that will
# run it (e.g. zhengc). Run it as that user, never as root: it uses sudo only for the system-wide steps
# (apt, subuid/subgid, linger, cgroup delegation, sysctl, firewall, PostgreSQL role) and does everything
# else as you. Without sudo it still checks everything and prints what an administrator must run.
#
# Two roles. The master runs the web service, its database and (as host "local") agents; a slave only
# runs agent containers, which the master drives through an SSH tunnel to the slave's Podman API socket.
#
#   ./init.sh                       # master: install / configure what is missing, then check everything
#   ./init.sh --check               # check only; change nothing (exit 1 if anything needs fixing)
#   ./init.sh --mode image          # agents run the Hermes Agent image instead of your Hermes install
#   ./init.sh --no-service          # do not install / start the hermes-mum systemd user service
#   ./init.sh --yes                 # no questions: keep or generate the database settings
#   ./init.sh --build-base-image    # host-install mode: build the agents' base image on this machine from
#                                   # its own apt mirror (debootstrap + podman import), no registry needed
#   ./init.sh --role slave --master-key 'ssh-ed25519 AAAA... hermes-mum@master'   [--data-root DIR]
#                                   # slave: rootless Podman + data root + the master's key; prints step 3
#   ./init.sh --add-slave NAME ssh://USER@ADDR[:PORT]/run/user/UID/podman/podman.sock [--data-root DIR]
#                                   # master: trust and probe the slave, add it to hosts.json, restart
#
# The master's last step creates the PostgreSQL database: it asks for the database name (default
# multiusermgmt), the database user and its password. Safe to run again: every step checks first and only
# changes what is missing. Existing values in Server/.env are never overwritten (except DATABASE_URL).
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
LOCAL_BASE_IMAGE="localhost/hermes-agent-base:24.04"   # built here by --build-base-image (no registry needed)
# Everyday tools for the agent's terminal; Hermes itself comes from the mounted host install.
BASE_IMAGE_PACKAGES="ca-certificates,curl,git,less,procps,ripgrep,tzdata,unzip,xz-utils"
HERMES_IMAGE_DEFAULT="docker.io/nousresearch/hermes-agent:latest"

APT_PACKAGES=(
  systemd dbus-user-session                       # user systemd instance + user D-Bus (systemctl --user)
  podman uidmap slirp4netns passt catatonit       # rootless Podman, its user namespaces, networking, --init
  python3 curl ca-certificates
)
MASTER_PACKAGES=(postgresql python3-venv python3-pip git openssh-client)
SLAVE_PACKAGES=(openssh-server)                   # the master reaches this host's Podman socket over SSH
SLAVE_KEY_DEFAULT="$HOME/.ssh/hermes_nodes"       # the master's key for its slaves

CHECK_ONLY=0
INSTALL_SERVICE=1
ASSUME_YES=0
MODE=""                  # host | image; default: host when a Hermes install is found
HERMES_DIR=""
ROLE=master
MASTER_KEY=""
DATA_ROOT_ARG=""
ADD_SLAVE_NAME=""
ADD_SLAVE_URL=""
MAX_AGENTS_ARG=""
BUILD_BASE=0

usage() { sed -n '3,24p' "$0" | sed 's/^# \{0,1\}//'; }

while [ $# -gt 0 ]; do
  case "$1" in
    --check) CHECK_ONLY=1 ;;
    --no-service) INSTALL_SERVICE=0 ;;
    --yes|-y) ASSUME_YES=1 ;;
    --mode) MODE="${2:-}"; shift ;;
    --hermes-dir) HERMES_DIR="${2:-}"; shift ;;
    --role) ROLE="${2:-}"; shift ;;
    --master-key) MASTER_KEY="${2:-}"; shift ;;
    --master-key-file) MASTER_KEY="$(cat "${2:?}")"; shift ;;
    --data-root) DATA_ROOT_ARG="${2:-}"; shift ;;
    --add-slave) ADD_SLAVE_NAME="${2:-}"; ADD_SLAVE_URL="${3:-}"; shift 2 ;;
    --max-agents) MAX_AGENTS_ARG="${2:-}"; shift ;;
    --build-base-image) BUILD_BASE=1 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown option: $1 (see --help)" >&2; exit 2 ;;
  esac
  shift
done
case "$MODE" in ""|host|image) ;; *) echo "--mode must be host or image" >&2; exit 2 ;; esac
case "$ROLE" in master|slave) ;; worker) ROLE=slave ;; *) echo "--role must be master or slave" >&2; exit 2 ;; esac
if [ -n "$ADD_SLAVE_NAME" ] && { [ -z "$ADD_SLAVE_URL" ] || [ "$ROLE" != master ]; }; then
  echo "--add-slave NAME SSH_URL runs on the master" >&2; exit 2
fi
if [ "$ROLE" = slave ]; then APT_PACKAGES+=("${SLAVE_PACKAGES[@]}"); else APT_PACKAGES+=("${MASTER_PACKAGES[@]}"); fi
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
info "Role: $ROLE. Needs root once: apt packages, subuid/subgid, loginctl enable-linger, cgroup delegation,"
if [ "$ROLE" = master ]; then
  info "sysctl for ports < 1024, ufw rules, PostgreSQL role/database. Runs as $ME: Podman, podman.socket,"
  info "podman-restart.service, the web service."
else
  info "sshd settings, ufw rule for SSH. Runs as $ME: Podman, podman.socket, podman-restart.service,"
  info "the data root, the master's key in ~/.ssh/authorized_keys. No web service and no database here."
fi
if [ "$SUDO_STATE" != no ]; then
  warn "$ME can use sudo. Web users run arbitrary commands in their agents; a container escape would get $ME's rights. Fine for testing; for production use a dedicated user without sudo."
fi
finish() {
  section "Summary"
  if [ "${#ADMIN_STEPS[@]}" -gt 0 ]; then
    printf '  %sAn administrator must run these for %s, then run ./init.sh again:%s\n' "$Y" "$ME" "$N"
    for step in "${ADMIN_STEPS[@]}"; do info "- $step"; done
  fi
  if [ "$PROBLEMS" -eq 0 ]; then
    printf '  %s✓ %s%s (%d warning(s)).\n' "$G" "$1" "$N" "$WARNINGS"
    shift
    for line in "$@"; do info "$line"; done
    exit 0
  fi
  printf '  %s✗ %d problem(s)%s, %d warning(s).' "$R" "$PROBLEMS" "$N" "$WARNINGS"
  [ "$CHECK_ONLY" = 1 ] && printf ' Run ./init.sh without --check to fix what it can.'
  printf '\n'
  exit 1
}

# ---------------------------------------------------------------------------------------------------
# Master: add a slave host (./init.sh --add-slave NAME URL), then stop
# ---------------------------------------------------------------------------------------------------
if [ -n "$ADD_SLAVE_NAME" ]; then
  section "Add slave host '$ADD_SLAVE_NAME'"
  [ -x "$VENV/bin/python" ] && [ -f "$ENV_FILE" ] || die "set up the master first: ./init.sh"
  [ "$CHECK_ONLY" = 0 ] || die "--add-slave changes the configuration; it has no --check mode"
  read -r _ SL_HOST SL_PORT < <("$VENV/bin/python" -c 'import sys; from urllib.parse import urlsplit
u = urlsplit(sys.argv[1])
if u.scheme != "ssh" or not (u.username and u.hostname and u.path.endswith(".sock")): sys.exit(1)
print(u.username, u.hostname, u.port or 22)' "$ADD_SLAVE_URL") || die "the URL must look like ssh://USER@ADDR[:PORT]/run/user/UID/podman/podman.sock"
  SL_SPEC="$SL_HOST"; [ "$SL_PORT" = 22 ] || SL_SPEC="[$SL_HOST]:$SL_PORT"
  [ -f "$SLAVE_KEY_DEFAULT" ] || die "no $SLAVE_KEY_DEFAULT yet: run ./init.sh once on this master"
  ok "SSH key $SLAVE_KEY_DEFAULT"

  # The tunnel insists on a known host key (StrictHostKeyChecking=yes); trust it once, after a fingerprint check.
  if ssh-keygen -F "$SL_SPEC" >/dev/null 2>&1; then
    ok "host key of $SL_SPEC already in ~/.ssh/known_hosts"
  else
    keys="$(ssh-keyscan -T 10 -p "$SL_PORT" -t ed25519,ecdsa,rsa "$SL_HOST" 2>/dev/null || true)"
    [ -n "$keys" ] || die "cannot reach SSH on $SL_HOST:$SL_PORT"
    info "host key fingerprints offered by $SL_HOST:"
    while read -r line; do info "  $line"; done < <(ssh-keygen -lf - <<<"$keys")
    info "compare on the slave: for k in /etc/ssh/ssh_host_*_key.pub; do ssh-keygen -lf \$k; done"
    if [ "$INTERACTIVE" = 1 ]; then
      [[ "$(ask "Do they match the slave's own fingerprints? (y/n)" n)" =~ ^[Yy] ]] || die "not trusted; nothing changed"
    else
      warn "--yes: trusting the host key without a fingerprint check"
    fi
    mkdir -p "$HOME/.ssh"; chmod 700 "$HOME/.ssh"
    printf '%s\n' "$keys" >> "$HOME/.ssh/known_hosts"; chmod 600 "$HOME/.ssh/known_hosts"
    ok "host key of $SL_SPEC added to ~/.ssh/known_hosts"
  fi

  args=(--add-host "$ADD_SLAVE_NAME" "$ADD_SLAVE_URL" --identity "$SLAVE_KEY_DEFAULT")
  [ -z "$DATA_ROOT_ARG" ] || args+=(--data-root "$DATA_ROOT_ARG")
  [ -z "$MAX_AGENTS_ARG" ] || args+=(--max-agents "$MAX_AGENTS_ARG")
  info "→ probe the slave through its SSH tunnel and add it (Server/hosts.py ${args[*]})"
  if (cd "$SERVER_DIR" && "$VENV/bin/python" hosts.py "${args[@]}"); then
    ok "slave '$ADD_SLAVE_NAME' added"
    [ -n "$(env_get AGENT_HOSTS_FILE)" ] || env_set AGENT_HOSTS_FILE hosts.json
    export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$MY_UID}"
    if systemctl --user is-active --quiet "$UNIT_NAME" 2>/dev/null; then
      systemctl --user restart "$UNIT_NAME" && ok "restarted $UNIT_NAME: new agents may now be placed on '$ADD_SLAVE_NAME'"
    else
      info "start the service to use it: systemctl --user start $UNIT_NAME"
    fi
    (cd "$SERVER_DIR" && "$VENV/bin/python" hosts.py) || true
  else
    bad "slave '$ADD_SLAVE_NAME' was not added (see above); fix it on the slave and run this again"
  fi
  finish "slave added" "Status of all hosts: (cd Server && .venv/bin/python hosts.py)"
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
  IMAGE="$(env_get AGENT_BASE_IMAGE)"
  if [ "$BUILD_BASE" = 1 ]; then IMAGE="$LOCAL_BASE_IMAGE"; fi
  IMAGE="${IMAGE:-$BASE_IMAGE_DEFAULT}"
else
  ok "image mode: agents run the Hermes Agent image"
  IMAGE="$(env_get HERMES_AGENT_IMAGE)"; IMAGE="${IMAGE:-$HERMES_IMAGE_DEFAULT}"
  [ "$BUILD_BASE" = 0 ] || warn "--build-base-image is for host-install mode; image mode runs the Hermes Agent image"
fi

# The base image for host-install mode, built from this machine's apt sources: a minimal Ubuntu of the
# same release and architecture (debootstrap), imported into the rootless Podman store.
build_base_image() {
  need_sudo || return 1
  command -v debootstrap >/dev/null || sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq debootstrap || return 1
  local suite mirror rootfs rc=0
  suite="$VERSION_CODENAME"   # from /etc/os-release, read in section 1
  mirror="$(awk '/^URIs:/ {print $2; exit}' /etc/apt/sources.list.d/ubuntu.sources 2>/dev/null || true)"
  [ -n "$mirror" ] || mirror="$(awk '$1 == "deb" && $3 == "'"$suite"'" {print $2; exit}' /etc/apt/sources.list 2>/dev/null || true)"
  if [ -z "$mirror" ]; then
    case "$(dpkg --print-architecture)" in amd64|i386) mirror=http://archive.ubuntu.com/ubuntu ;; *) mirror=http://ports.ubuntu.com/ubuntu-ports ;; esac
  fi
  info "debootstrap $suite ($(dpkg --print-architecture)) from $mirror; this takes a few minutes"
  rootfs="$(mktemp -d /var/tmp/hermes-agent-base.XXXXXX)"
  # shellcheck disable=SC2024  # the log is meant to be written as this user
  if sudo debootstrap --variant=minbase --components=main,universe --include="$BASE_IMAGE_PACKAGES" \
       "$suite" "$rootfs" "$mirror" >"$rootfs.log" 2>&1; then
    printf 'deb %s %s main universe\n' "$mirror" "$suite" | sudo tee "$rootfs/etc/apt/sources.list" >/dev/null
    sudo rm -rf "$rootfs"/var/lib/apt/lists/* "$rootfs"/var/cache/apt/archives/*.deb "$rootfs"/etc/hostname
    # Root-owned files become the container's root (= this user) in the rootless store.
    sudo tar -C "$rootfs" --numeric-owner -c . \
      | podman import --change 'CMD ["/bin/bash"]' --change 'ENV LANG=C.UTF-8' \
          --message "multiusermgmt agent base: $suite from $mirror" - "$LOCAL_BASE_IMAGE" >/dev/null || rc=1
  else
    info "debootstrap failed; last lines of $rootfs.log:"; tail -n 5 "$rootfs.log" | while read -r line; do info "  $line"; done
    rc=1
  fi
  # debootstrap mounts /proc and /sys inside while it works: unmount anything left before deleting.
  findmnt -rn -o TARGET | grep "^$rootfs/" | sort -r | while read -r mnt; do sudo umount -l "$mnt"; done
  sudo rm -rf "$rootfs"; [ "$rc" = 0 ] && rm -f "$rootfs.log"
  return "$rc"
}

if podman image exists "$IMAGE" 2>/dev/null; then
  ok "image present: $IMAGE"
elif [ "$IMAGE" = "$LOCAL_BASE_IMAGE" ]; then
  fix "build $IMAGE on this machine (debootstrap + podman import)" build_base_image && ok "built $IMAGE" || true
elif ! fix "podman pull $IMAGE" podman pull -q "$IMAGE"; then
  if [ "$MODE" = host ]; then
    info "cannot pull from the registry? This machine can build the base image itself: ./init.sh --build-base-image"
    if [ "$INTERACTIVE" = 1 ] && [[ "$(ask "Build $LOCAL_BASE_IMAGE here now? (y/n)" y)" =~ ^[Yy] ]]; then
      if fix "build $LOCAL_BASE_IMAGE on this machine (debootstrap + podman import)" build_base_image; then
        IMAGE="$LOCAL_BASE_IMAGE"; PROBLEMS=$((PROBLEMS - 1))   # the failed pull no longer matters
        ok "built $IMAGE"
      fi
    fi
  else
    info "or build it from the Hermes source: podman build -t localhost/hermes-agent:latest $HERMES_DIR"
    info "and set HERMES_AGENT_IMAGE=localhost/hermes-agent:latest (its Dockerfile still pulls a Debian base image)"
  fi
else
  ok "pulled $IMAGE"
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
# Slave: data root, sshd, the master's key; then print the command for the master
# ---------------------------------------------------------------------------------------------------
if [ "$ROLE" = slave ]; then
  section "Agent data directory"
  DATA_ROOT="${DATA_ROOT_ARG:-$DATA_ROOT_DEFAULT}"; DATA_ROOT="${DATA_ROOT/#\~/$HOME}"
  case "$DATA_ROOT" in /*) ;; *) die "--data-root must be an absolute path" ;; esac
  if [ -d "$DATA_ROOT" ] && [ -O "$DATA_ROOT" ]; then ok "$DATA_ROOT (owned by $ME)"
  else fix "mkdir -m 700 $DATA_ROOT" mkdir -p -m 700 "$DATA_ROOT" && ok "created $DATA_ROOT" || true; fi
  if [ -d "$DATA_ROOT" ] && [ "$(stat -c %a "$DATA_ROOT")" != 700 ]; then
    fix "chmod 700 $DATA_ROOT" chmod 700 "$DATA_ROOT" && ok "permissions set to 700" || true
  fi

  section "SSH server (the master's way in)"
  if systemctl is-active --quiet ssh.socket 2>/dev/null || systemctl is-active --quiet ssh 2>/dev/null; then
    ok "sshd is running"
  else
    start_ssh() { need_sudo || return 1; sudo systemctl enable --now ssh; }
    fix "sudo systemctl enable --now ssh" start_ssh && ok "sshd started" || true
  fi
  SSH_PORT=22
  CURRENT_STEP="sudo sshd -T (read the effective sshd settings)"
  if need_sudo; then
    sshd_settings="$(sudo sshd -T -C "user=$ME,host=master,addr=127.0.0.1" 2>/dev/null || true)"
    SSH_PORT="$(awk '$1 == "port" {print $2; exit}' <<<"$sshd_settings")"; SSH_PORT="${SSH_PORT:-22}"
    streamlocal="$(awk '$1 == "allowstreamlocalforwarding" {print $2}' <<<"$sshd_settings")"
    disabled="$(awk '$1 == "disableforwarding" {print $2}' <<<"$sshd_settings")"
    if [[ "$streamlocal" =~ ^(yes|all|local)$ ]] && [ "$disabled" != yes ]; then
      ok "sshd allows forwarding Unix sockets for $ME (AllowStreamLocalForwarding $streamlocal)"
    else
      allow_streamlocal() {
        need_sudo || return 1
        printf 'Match User %s\n    AllowStreamLocalForwarding local\n    DisableForwarding no\n' "$ME" \
          | sudo tee /etc/ssh/sshd_config.d/50-hermes-mum.conf >/dev/null
        sudo sshd -t && sudo systemctl reload ssh
      }
      fix "allow Unix socket forwarding for $ME (/etc/ssh/sshd_config.d/50-hermes-mum.conf)" allow_streamlocal \
        && ok "sshd now allows it" || true
    fi
    if command -v ufw >/dev/null && grep -q 'Status: active' <<<"$(sudo ufw status 2>/dev/null || true)"; then
      if grep -qE "^($SSH_PORT(/tcp)?|OpenSSH)[[:space:]]+ALLOW" <<<"$(sudo ufw status)"; then ok "ufw allows SSH ($SSH_PORT/tcp)"
      else
        open_ssh() { need_sudo || return 1; sudo ufw allow "$SSH_PORT/tcp" comment 'hermes-mum master' >/dev/null; }
        fix "sudo ufw allow $SSH_PORT/tcp" open_ssh && ok "ufw now allows $SSH_PORT/tcp" || true
      fi
    else
      ok "no active ufw firewall in the way"
    fi
  fi

  section "The master's key"
  AUTH_KEYS="$HOME/.ssh/authorized_keys"
  if [ -z "$MASTER_KEY" ]; then
    if grep -q 'hermes-mum' "$AUTH_KEYS" 2>/dev/null; then ok "a hermes-mum master key is in $AUTH_KEYS"
    else bad "no master key: run again with --master-key '<the line init.sh printed on the master>'"; fi
  else
    read -r key_type key_blob _ <<<"$MASTER_KEY"
    [[ "$key_type" =~ ^(ssh-ed25519|ecdsa-sha2-nistp(256|384|521)|ssh-rsa)$ ]] && [ -n "$key_blob" ] \
      || die "--master-key is not an SSH public key line"
    if grep -qF "$key_blob" "$AUTH_KEYS" 2>/dev/null; then
      ok "master key already in $AUTH_KEYS"
    else
      # The key may only forward: no shell, no commands, no agent or X11 forwarding.
      add_key() {
        mkdir -p "$HOME/.ssh"; chmod 700 "$HOME/.ssh"
        printf 'restrict,port-forwarding,command="/bin/false" %s\n' "$MASTER_KEY" >> "$AUTH_KEYS"
        chmod 600 "$AUTH_KEYS"
      }
      fix "add the master key to $AUTH_KEYS (forwarding only)" add_key && ok "master key added (forwarding only)" || true
    fi
  fi

  ADDR="$(hostname -I 2>/dev/null | awk '{print $1}')"
  NAME="$(hostname -s | tr '[:upper:]_' '[:lower:]-' | tr -cd 'a-z0-9-' | cut -c1-32)"
  PORT_PART=""; [ "$SSH_PORT" = 22 ] || PORT_PART=":$SSH_PORT"
  MEM_GIB="$(awk '/MemTotal/ {printf "%.1f", $2 / 1048576}' /proc/meminfo)"
  finish "slave ready" \
    "This host: $ADDR, $(nproc) CPUs, $MEM_GIB GiB. Its host key fingerprints (the master will ask):" \
    "  $(ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub 2>/dev/null || echo 'ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub')" \
    "Agent image here: $IMAGE (the master's AGENT_BASE_IMAGE must be present here too: use the same" \
    "  --build-base-image choice on master and slaves)." \
    "Now run on the master (in multiusermgmt/):" \
    "  ./init.sh --add-slave ${NAME:-node} ssh://$ME@$ADDR$PORT_PART$XDG_RUNTIME_DIR/podman/podman.sock --data-root $DATA_ROOT"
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
  if [ "$MODE" = host ]; then
    env_default HERMES_INSTALL_DIR "$HERMES_DIR"
    if [ "$IMAGE" != "$BASE_IMAGE_DEFAULT" ] && [ "$(env_get AGENT_BASE_IMAGE)" != "$IMAGE" ]; then env_set AGENT_BASE_IMAGE "$IMAGE"; fi
  fi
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
# 13. Slave hosts: the master's SSH key
# ---------------------------------------------------------------------------------------------------
section "Slave hosts"
if [ -f "$SLAVE_KEY_DEFAULT" ]; then
  ok "SSH key for slave hosts: $SLAVE_KEY_DEFAULT"
elif [ "$CHECK_ONLY" = 0 ]; then
  make_key() { mkdir -p "$HOME/.ssh"; chmod 700 "$HOME/.ssh"; ssh-keygen -q -t ed25519 -N '' -C "hermes-mum@$(hostname -s)" -f "$SLAVE_KEY_DEFAULT"; }
  fix "ssh-keygen -t ed25519 -f $SLAVE_KEY_DEFAULT" make_key && ok "created $SLAVE_KEY_DEFAULT" || true
else
  info "no SSH key for slave hosts yet (created by ./init.sh)"
fi
HOSTS_FILE="$(env_get AGENT_HOSTS_FILE)"
if [ -n "$HOSTS_FILE" ]; then
  ok "hosts file: Server/$HOSTS_FILE ($(cd "$SERVER_DIR" && "$VENV/bin/python" -c 'import json, sys; print(len(json.load(open(sys.argv[1]))["hosts"]))' "$HOSTS_FILE" 2>/dev/null || echo '?') hosts)"
else
  info "single host: agents run on this machine only"
fi
if [ -f "$SLAVE_KEY_DEFAULT.pub" ]; then
  info "To add a slave host (another Ubuntu 24.04 machine with the same user and, in host-install mode,"
  info "the same Hermes install path):"
  info "  1. on the slave, in multiusermgmt/:  ./init.sh --role slave --master-key '$(cat "$SLAVE_KEY_DEFAULT.pub")'"
  info "  2. here: run the ./init.sh --add-slave ... command the slave prints"
fi

finish "ready. Open $(env_get PUBLIC_BASE_URL) in a browser" \
  "Logs: journalctl --user -u $UNIT_NAME -f" \
  "Hosts: (cd Server && .venv/bin/python hosts.py)    Agents and data: hosts.py --list-agents"
