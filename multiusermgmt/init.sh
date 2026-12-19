#!/usr/bin/env bash
# shellcheck disable=SC2329  # the step functions run through fix "$@"
# Sets up and checks the hosts of the multiusermgmt service: see ./init.sh --help (usage below). Each
# command runs only its own steps; every step checks first and changes only what is missing.
set -Eeuo pipefail

usage() {
  cat <<'EOF'
Usage: ./init.sh [COMMAND] [OPTIONS]     Ubuntu 24.04+ | one command per run
Run as the service user, not root. System changes may prompt for sudo.

Setup and maintenance
  ./init.sh [--role master]     Configure the master: packages, Podman, database,
                                TLS, firewall and app settings. Start or restart.
  --check [--role master|slave] Check without applying fixes. Slave: [--data-root DIR].
                                May use sudo, test SMTP and run a temporary container.
  --restart-service NAME        Restart and verify one master service (starts if stopped):
                                Multiusermgmt, ManagementConsole or BackendService (sudo).
                                The corresponding systemd unit name is also accepted.
  --set-hermes-dir DIR          Save the Hermes path on the master and restart
                                the running service. Existing containers keep theirs.
  --build-base-image            Rebuild and test this host's Podman image.
                                Installs debootstrap if needed. No container upgrade.
  -h, --help                    Show this summary without making changes.

Storage on each host (setup requires quotas and installs the isolation service)
  Default data root: /srv/tanggou-agents/data on the protected mount.
  Stop a running hermes-mum.service first. Neither quota command starts it.
  --enable-loop-quota [TOTAL_GiB [USER_GiB]] [--role slave]
      Reserve a protected ext4 image and switch the data path.
      Reuse existing sizes when omitted (initially 50 GiB total, 5 per user).
      Updates fstab and app settings. No repartitioning or data migration.
  --enable-quota [USER_GiB] [--role slave [--data-root DIR]]
      Limit users on existing ext4 storage (initial default: 5 GiB each).
      May update fstab and app settings. No automatic reboot.

Multiple hosts
  --role slave [--master-key KEY | --master-key-file FILE] [--data-root DIR]
      Prepare Podman, storage and SSH access on a slave. Supply the master's
      public key on first setup. No web service or database is installed.
  --add-slave NAME SSH_URL [--data-root DIR] [--max-agents N]
      Register a slave on the master. Update SSH trust and host settings,
      then restart the running service. N must be a positive integer.
  --data-root DIR               Absolute path to the slave's agent data directory.

Exit codes: 0 success / READY, 1 FAILED, 2 invalid arguments, 3 PENDING (--check).
EOF
}

# ---------------------------------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------------------------------
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SERVER_DIR="$APP_DIR/Server"
ENV_FILE="$SERVER_DIR/.env"
VENV="$SERVER_DIR/.venv"
UNIT_NAME="hermes-mum.service"
ADMIN_UNIT="management-console.service"
RESTART_UNIT=""
FRONT_DIR="$HOME/BackendService"

MIN_SYSTEMD=249          # cgroup v2 controller delegation to user managers
MIN_PYTHON="3.11"
MIN_PODMAN="4.4"         # --userns=keep-id with ids, restart policies over the API, podman-restart.service
MIN_POSTGRES=13          # gen_random_uuid() without the pgcrypto extension
SUBID_COUNT=65536
DB_NAME_DEFAULT="multiusermgmt"
DB_ROLE_DEFAULT="hermes_mum"
LOOP_ROOT=/srv/tanggou-agents/data
HERMES_DIR_DEFAULT="$HOME/.hermes/hermes-agent"
BASE_IMAGE="localhost/hermes-agent-base:24.04"   # the agents' image, built on every host (no registry needed)
# Everyday tools for the agent's terminal; Hermes itself comes from the mounted host install.
# openssh-client, sshpass: the "连接本地电脑" connector (connectors.py).
BASE_IMAGE_PACKAGES="ca-certificates,curl,git,less,openssh-client,procps,ripgrep,sshpass,tzdata,unzip,xz-utils"

APT_PACKAGES=(
  systemd dbus-user-session                       # user systemd instance + user D-Bus (systemctl --user)
  podman uidmap slirp4netns passt catatonit       # rootless Podman, its user namespaces, networking, --init
  python3 curl ca-certificates quota nftables e2fsprogs util-linux
)
MASTER_PACKAGES=(postgresql python3-venv python3-pip git openssh-client
                 acl openssl)                     # setfacl and checks for the shared HTTPS certificate
SLAVE_PACKAGES=(openssh-server)                   # the master reaches this host's Podman socket over SSH
SLAVE_KEY_DEFAULT="$HOME/.ssh/hermes_nodes"       # the master's key for its slaves

# HTTPS: one shared certificate, optionally managed by certbot. BackendService (FRONT_UNIT, a system
# service) serves it on 443 and forwards https://<host>/AgentService/... to this service's PORT, which serves the
# same files (TLS_MODE=files). Port 80 stays free for `certbot renew --standalone`.
TLS_CERT_DEFAULT="/etc/letsencrypt/live/cloudtools.ltd/fullchain.pem"
FRONT_UNIT="backend-service.service"
FRONT_PREFIX="/AgentService"
TLS_HOOK="/etc/letsencrypt/renewal-hooks/deploy/50-hermes-mum-tls.sh"
CERTBOT_CRON="/etc/cron.d/hermes-mum-certbot-renew"

# ---------------------------------------------------------------------------------------------------
# Command line: one command, and only the options that belong to it
# ---------------------------------------------------------------------------------------------------
COMMAND=""
ROLE=""
MASTER_KEY=""
MASTER_KEY_FILE=""
DATA_ROOT_ARG=""
ADD_SLAVE_NAME=""
ADD_SLAVE_URL=""
MAX_AGENTS_ARG=""
HERMES_DIR_ARG=""
QUOTA_GIB=""
LOOP_GIB=""
QUOTA_HELPER=/usr/local/libexec/tanggou-isolation.py

usage_error() { echo "init.sh: $1 (see ./init.sh --help)" >&2; exit 2; }
set_command() {
  [ -z "$COMMAND" ] || usage_error "--$COMMAND and --$1 cannot be combined"
  COMMAND="$1"
}

require_value() {
  [[ -n "${2:-}" && "$2" != -* ]] || usage_error "$1 needs a value"
}

valid_gib() { [[ "$1" =~ ^[1-9][0-9]{0,4}$ ]] && (( $1 <= 65536 )); }

while [ $# -gt 0 ]; do
  case "$1" in
    --role|--master-key|--master-key-file|--data-root|--max-agents|--set-hermes-dir|--add-slave)
      require_value "$1" "${2:-}" ;;
  esac
  case "$1" in
    --check) set_command check ;;
    --restart-service)
      set_command restart-service
      require_value "$1" "${2:-}"
      case "${2,,}" in
        multiusermgmt|hermes-mum|"$UNIT_NAME") RESTART_UNIT="$UNIT_NAME" ;;
        managementconsole|management-console|"$ADMIN_UNIT") RESTART_UNIT="$ADMIN_UNIT" ;;
        backendservice|backend-service|"$FRONT_UNIT") RESTART_UNIT="$FRONT_UNIT" ;;
        *) usage_error "expected Multiusermgmt, ManagementConsole or BackendService" ;;
      esac
      shift ;;
    --add-slave)
      set_command add-slave
      require_value "--add-slave NAME" "${3:-}"
      [[ "$2" =~ ^[a-z0-9][a-z0-9-]{0,31}$ && "$2" != local ]] || usage_error "invalid slave name"
      ADD_SLAVE_NAME="$2"; ADD_SLAVE_URL="$3"; shift 2 ;;
    --set-hermes-dir)
      set_command set-hermes-dir
      HERMES_DIR_ARG="$2"; shift ;;
    --build-base-image) set_command build-base-image ;;
    --enable-quota)
      set_command enable-quota
      if [[ ${2:-} =~ ^[0-9]+$ ]]; then QUOTA_GIB="$2"; shift; fi ;;
    --enable-loop-quota)
      set_command enable-loop-quota
      if [[ ${2:-} =~ ^[0-9]+$ ]]; then LOOP_GIB="$2"; shift; fi
      if [[ ${2:-} =~ ^[0-9]+$ ]]; then QUOTA_GIB="$2"; shift; fi ;;
    --role)
      [ -z "$ROLE" ] || usage_error "duplicate --role"
      ROLE="$2"; shift ;;
    --master-key|--master-key-file)
      [ -z "$MASTER_KEY$MASTER_KEY_FILE" ] || usage_error "supply only one master key"
      if [ "$1" = --master-key ]; then MASTER_KEY="$2"; else MASTER_KEY_FILE="$2"; fi
      shift ;;
    --data-root)
      [ -z "$DATA_ROOT_ARG" ] || usage_error "duplicate --data-root"
      [[ "$2" = /* ]] || usage_error "--data-root needs an absolute path"
      DATA_ROOT_ARG="$2"; shift ;;
    --max-agents)
      [ -z "$MAX_AGENTS_ARG" ] || usage_error "duplicate --max-agents"
      [[ "$2" =~ ^[1-9][0-9]*$ ]] || usage_error "--max-agents needs a positive integer"
      MAX_AGENTS_ARG="$2"; shift ;;
    -h|--help) set_command help ;;
    *) usage_error "unknown option: $1" ;;
  esac
  shift
done
COMMAND="${COMMAND:-setup}"
if [ -n "$ROLE" ] && [[ "$COMMAND" != setup && "$COMMAND" != check && "$COMMAND" != enable-*quota ]]; then
  usage_error "--role goes only with setup, --check or quota configuration"
fi
ROLE="${ROLE:-master}"
case "$ROLE" in master|slave) ;; *) usage_error "--role must be master or slave" ;; esac
if [ -n "$DATA_ROOT_ARG" ] && { [ "$COMMAND" = enable-loop-quota ] || { [ "$ROLE" != slave ] && [ "$COMMAND" != add-slave ]; }; }; then
  usage_error "--data-root goes only with --role slave or --add-slave"
fi
if [ -n "$MAX_AGENTS_ARG" ] && [ "$COMMAND" != add-slave ]; then usage_error "--max-agents goes only with --add-slave"; fi
if [ "$COMMAND" = add-slave ]; then
  read -r SL_HOST SL_PORT < <(python3 -I -c 'import sys
from urllib.parse import urlsplit
try:
    u = urlsplit(sys.argv[1])
    port = u.port
except ValueError:
    sys.exit(1)
if (u.scheme != "ssh" or not u.username or not u.hostname or not u.path.endswith(".sock")
        or u.password is not None or port == 0 or u.query or u.fragment
        or any(c.isspace() for c in sys.argv[1])):
    sys.exit(1)
print(u.hostname, port or 22)' "$ADD_SLAVE_URL") ||
    usage_error "expected ssh://USER@ADDR[:PORT]/run/user/UID/podman/podman.sock"
fi
if [ -n "$MASTER_KEY$MASTER_KEY_FILE" ]; then
  [ "$COMMAND:$ROLE" = setup:slave ] || usage_error "master keys are only for slave setup"
  if [ -n "$MASTER_KEY_FILE" ]; then
    [ -f "$MASTER_KEY_FILE" ] && MASTER_KEY="$(cat -- "$MASTER_KEY_FILE")" ||
      usage_error "cannot read --master-key-file"
  fi
  [[ "$MASTER_KEY" != *$'\n'* && "$MASTER_KEY" =~ ^(ssh-ed25519|ecdsa-sha2-nistp(256|384|521)|ssh-rsa)[[:space:]] ]] &&
    ssh-keygen -lf - <<<"$MASTER_KEY" >/dev/null 2>&1 || usage_error "expected one SSH public key line"
fi
if [ -n "$QUOTA_GIB" ]; then valid_gib "$QUOTA_GIB" || usage_error "expected 1–65536 GiB per user"; fi
if [ -n "$LOOP_GIB" ]; then
  valid_gib "$LOOP_GIB" && (( LOOP_GIB > ${QUOTA_GIB:-1} )) ||
    usage_error "expected USER_GiB < TOTAL_GiB <= 65536"
fi
if [ "$COMMAND" = help ]; then usage; exit 0; fi

CHECK_ONLY=0
if [ "$COMMAND" = check ]; then CHECK_ONLY=1; fi
# The command that repairs what --check reports for this role.
SETUP_CMD="./init.sh"
if [ "$ROLE" = slave ]; then
  SETUP_CMD="./init.sh --role slave"
  if [ -n "$DATA_ROOT_ARG" ]; then SETUP_CMD+=" --data-root $(printf '%q' "$DATA_ROOT_ARG")"; fi
fi
if [ "$ROLE" = slave ]; then APT_PACKAGES+=("${SLAVE_PACKAGES[@]}"); else APT_PACKAGES+=("${MASTER_PACKAGES[@]}"); fi
INTERACTIVE=0
if [ "$CHECK_ONLY" = 0 ] && [ -t 0 ] && { : </dev/tty; } 2>/dev/null; then INTERACTIVE=1; fi

# ---------------------------------------------------------------------------------------------------
# Output and helpers
# ---------------------------------------------------------------------------------------------------
if [ -t 1 ]; then G=$'\e[32m'; Y=$'\e[33m'; R=$'\e[31m'; B=$'\e[1m'; N=$'\e[0m'; else G='' Y='' R='' B='' N=''; fi
PROBLEMS=0
PROBLEM_LINES=()         # each ✗, repeated in the summary
WARNINGS=0
ADMIN_STEPS=()           # what an administrator must run when this user cannot use sudo
PENDING=()               # under --check: what the setup command sets up by itself, as this user
# Do not print empty headings for checks that only found first-run setup work.
CHECK_HEADING=""
show_heading() {
  if [ -n "$CHECK_HEADING" ]; then
    printf '\n%s== %s ==%s\n' "$B" "$CHECK_HEADING" "$N"
    CHECK_HEADING=""
  fi
}
section() {
  CHECK_HEADING="$1"
  if [ "$CHECK_ONLY" = 0 ] || [ "$1" = Summary ]; then show_heading; fi
}
ok()      { show_heading; printf '  %s✓%s %s\n' "$G" "$N" "$1"; }
warn()    { show_heading; printf '  %s!%s %s\n' "$Y" "$N" "$1"; WARNINGS=$((WARNINGS + 1)); }
bad()     { show_heading; printf '  %s✗%s %s\n' "$R" "$N" "$1"; PROBLEMS=$((PROBLEMS + 1)); PROBLEM_LINES+=("$1"); }
info()    { show_heading; printf '    %s\n' "$1"; }
die()     { printf '\n%s✗ FAILED: %s%s\n' "$R" "$1" "$N" >&2; exit 1; }
trap 'die "init.sh stopped at line $LINENO: $BASH_COMMAND"' ERR

# "→ to fix: ..." under a failed check: what to do and who does it.
todo() { info "→ to fix: $1"; }

# Under --check, a missing step the setup command does by itself as this user: not a problem, only
# listed in the summary as what that command will do.
pending() { PENDING+=("$1"); }

# Who repairs a root step --check found missing: $1 = the command.
fix_hint() {
  local cmd="${1:-$SETUP_CMD}"
  if [ "$SUDO_STATE" = no ]; then
    todo "needs root and $ME has no sudo rights: an administrator must do it (running $cmd lists the exact commands)"
  else
    todo "run $cmd as $ME; this step uses sudo (you may be asked for your password)"
  fi
}

# fix [--root] [--cmd COMMAND] WHAT FUNCTION [ARGS...]: runs a changing step. Under --check, a step
# without root is left for the setup command; a root step is a problem, with the command that does it
# (default: the setup command) and who may run it.
CURRENT_STEP=""
fix() {
  local root=0 cmd=""
  while :; do
    case "$1" in
      --root) root=1; shift ;;
      --cmd) cmd="$2"; shift 2 ;;
      *) break ;;
    esac
  done
  local what="$1"; shift
  if [ "$CHECK_ONLY" = 1 ]; then
    if [ "$root" = 0 ]; then pending "$what"; else bad "needs: $what"; fix_hint "$cmd"; fi
    return 1
  fi
  info "→ $what"
  CURRENT_STEP="$what"
  if "$@"; then return 0; fi
  bad "failed: $what"
  return 1
}

version_ge() { [ "$(printf '%s\n%s\n' "$2" "$1" | sort -V | head -n1)" = "$2" ]; }

# sudo: "yes" (works without a password now), "ask" (member of sudo/admin: will prompt), "no".
SUDO_STATE=no
if [ "$COMMAND" != restart-service ] && command -v sudo >/dev/null; then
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

env_read() { [ -f "$2" ] && sed -n "s/^$1=//p" "$2" | tail -n1 | sed -e 's/\r$//' -e 's/^"\(.*\)"$/\1/' -e "s/^'\(.*\)'$/\1/" || true; }
env_get() { env_read "$1" "$ENV_FILE"; }

# The setup command collects the values Server/.env needs while it checks, and writes them only at the
# end, once every check has passed (step_write_env).
declare -A ENV_STAGED=()
ENV_ORDER=()
env_stage() { [ -n "${ENV_STAGED[$1]+x}" ] || ENV_ORDER+=("$1"); ENV_STAGED[$1]="$2"; }
# What KEY will be: the collected value, else Server/.env, else .env.example (from which .env is made).
env_value() {
  if [ -n "${ENV_STAGED[$1]+x}" ]; then printf '%s' "${ENV_STAGED[$1]}"
  elif [ -f "$ENV_FILE" ]; then env_get "$1"
  else env_read "$1" "$SERVER_DIR/.env.example"; fi
}
# Collects KEY only when it is missing or empty; a value already in .env always wins.
env_stage_default() { [ -n "$(env_value "$1")" ] || env_stage "$1" "$2"; }

# Writes KEY=VALUE (replacing the line, or an example line commented out with "# KEY=").
env_set() {
  local key="$1" value="$2" tmp
  tmp="$(mktemp)"
  # The value goes through ENVIRON, not awk -v, which would expand backslash escapes (e.g. in a password).
  if grep -q "^$key=" "$ENV_FILE"; then
    V="$value" awk -v k="$key" 'index($0, k "=") == 1 && !done {print k "=" ENVIRON["V"]; done=1; next} {print}' "$ENV_FILE" > "$tmp"
  elif grep -q "^# *$key=" "$ENV_FILE"; then
    V="$value" awk -v k="$key" '!done && $0 ~ "^# *" k "=" {print k "=" ENVIRON["V"]; done=1; next} {print}' "$ENV_FILE" > "$tmp"
  else
    cat "$ENV_FILE" > "$tmp"; printf '%s=%s\n' "$key" "$value" >> "$tmp"
  fi
  cat "$tmp" > "$ENV_FILE"; rm -f "$tmp"
  info "set $key in Server/.env"
}

ensure_env_file() {
  if [ ! -f "$ENV_FILE" ]; then
    (umask 077; sed 's/\r$//' "$SERVER_DIR/.env.example" > "$ENV_FILE")
    info "created Server/.env from .env.example"
  fi
  chmod 600 "$ENV_FILE"
}

random_alnum() { python3 -c "import secrets, string; print(''.join(secrets.choice(string.ascii_letters + string.digits) for _ in range($1)))"; }

# ask "Question" default → the answer (default when empty or not interactive)
ask() {
  local answer=""
  if [ "$INTERACTIVE" = 1 ]; then read -r -p "    $1 [$2]: " answer </dev/tty || true; fi
  printf '%s' "${answer:-$2}"
}

restart_service_if_running() {
  local unit
  for unit in "$UNIT_NAME" "$ADMIN_UNIT"; do
    if ! systemctl --user is-active --quiet "$unit" 2>/dev/null; then
      info "$unit is not running; the change applies when it starts"
    elif systemctl --user restart "$unit"; then
      ok "restarted $unit: $1"
    else
      bad "could not restart $unit: journalctl --user -u $unit -n 50"
    fi
  done
}

finish() {
  section "Summary"
  if [ "${#ADMIN_STEPS[@]}" -gt 0 ]; then
    printf '  %sAn administrator must run these for %s, then run this command again:%s\n' "$Y" "$ME" "$N"
    for step in "${ADMIN_STEPS[@]}"; do info "- $step"; done
  fi
  if [ "$PROBLEMS" -eq 0 ] && [ "${#PENDING[@]}" -gt 0 ]; then
    printf '  %s↻ PENDING%s (%d warning(s))\n' "$Y" "$N" "$WARNINGS"
    info "Run $SETUP_CMD as $ME to complete ${#PENDING[@]} setup item(s)."
    exit 3
  fi
  if [ "$PROBLEMS" -eq 0 ]; then
    if [ "$CHECK_ONLY" = 1 ]; then
      printf '  %s✓ READY%s: %s checks passed (%d warning(s)).\n' "$G" "$N" "$ROLE" "$WARNINGS"
      exit 0
    fi
    printf '  %s✓ %s%s (%d warning(s)).\n' "$G" "$1" "$N" "$WARNINGS"
    shift
    for line in "$@"; do info "$line"; done
    exit 0
  fi
  printf '  %s✗ FAILED: %d problem(s)%s, %d warning(s).' "$R" "$PROBLEMS" "$N" "$WARNINGS"
  [ "$CHECK_ONLY" = 1 ] && printf ' Run %s as %s to fix what it can (see each "→ to fix" line).' "$SETUP_CMD" "$ME"
  printf '\n'
  for line in "${PROBLEM_LINES[@]}"; do info "✗ $line"; done
  exit 1
}

# ---------------------------------------------------------------------------------------------------
# Steps shared by the commands
# ---------------------------------------------------------------------------------------------------
step_user() {
  [ "$(id -u)" -ne 0 ] || die "run init.sh as the rootless service user (e.g. zhengc), not as root or with sudo"
  ME="$(id -un)"
  MY_UID="$(id -u)"
  # systemctl --user needs these; a `sudo -iu`/`su` shell does not set them.
  export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$MY_UID}"
  export DBUS_SESSION_BUS_ADDRESS="${DBUS_SESSION_BUS_ADDRESS:-unix:path=$XDG_RUNTIME_DIR/bus}"
  if [ "$COMMAND" = restart-service ]; then return 0; fi
  section "User and privileges"
  ok "running as $ME (uid $MY_UID); containers and the service run as this user"
  [ -f "$SERVER_DIR/server.py" ] || die "Server/server.py not found next to init.sh ($APP_DIR)"
  case "$SUDO_STATE" in
    yes) ok "sudo available (no password needed right now)";;
    ask) ok "sudo available (member of a sudo group; you will be asked for your password once)";;
    no)  warn "no sudo rights: system-wide steps are checked, and the commands an administrator must run are listed at the end";;
  esac
}

step_os() {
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
  if [ "${SYSTEMD_VERSION:-0}" -ge "$MIN_SYSTEMD" ]; then ok "systemd $SYSTEMD_VERSION"; else
    bad "systemd $SYSTEMD_VERSION is older than $MIN_SYSTEMD"; todo "an administrator upgrades this host to Ubuntu 24.04 or newer (init.sh cannot)"; fi
  if [ "$(stat -fc %T /sys/fs/cgroup)" = cgroup2fs ]; then ok "cgroup v2 (unified hierarchy)"; else
    bad "cgroup v1 in use; rootless resource limits need cgroup v2 (Ubuntu 24.04's default)"
    todo "an administrator removes systemd.unified_cgroup_hierarchy=0 from the kernel command line (GRUB) and reboots (init.sh cannot)"
  fi
}

podman_probe() {
  timeout --kill-after=2s 10s podman "$@"
}

podman_probe_failed() {
  case "$2" in
    124|137)
      bad "podman $1 timed out after 10s; stopping before further Podman operations"
      todo "as $ME run: timeout -k 2s 10s podman --log-level=debug info; check for stuck container cleanup processes"
      finish "Podman unavailable" ;;
    *) bad "podman $1 failed (exit $2)${3:+: $3}" ;;
  esac
}

check_podman_version() {
  PODMAN_VERSION="$(podman_probe version --format '{{.Client.Version}}' 2>/dev/null)" || {
    podman_probe_failed version "$?"
    todo "check that Podman is installed and accessible to $ME"
    return 0
  }
  if version_ge "$PODMAN_VERSION" "$MIN_PODMAN"; then ok "Podman $PODMAN_VERSION"; else
    bad "Podman $PODMAN_VERSION; need $MIN_PODMAN or newer"
    todo "missing: the apt step of $SETUP_CMD installs it (uses sudo); too old: an administrator upgrades to Ubuntu 24.04 or newer"
  fi
}

step_packages() {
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
    fix --root "apt install ${missing[*]}" install_packages && ok "installed ${missing[*]}" || true
  fi
  PY_VERSION="$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null || echo 0)"
  if version_ge "$PY_VERSION" "$MIN_PYTHON"; then ok "Python $PY_VERSION"; else
    bad "Python $PY_VERSION; need $MIN_PYTHON or newer"
    todo "missing: the apt step of $SETUP_CMD installs it (uses sudo); too old: an administrator upgrades to Ubuntu 24.04 or newer"
  fi
  check_podman_version
  if [ "$ROLE" = master ]; then
    if python3 -c 'import ensurepip, venv' 2>/dev/null; then ok "python3-venv / ensurepip available"; else
      bad "python3-venv missing (venv cannot create pip)"; todo "the apt step of $SETUP_CMD installs python3-venv (uses sudo)"; fi
    PG_VERSION="$(psql --version 2>/dev/null | awk '{print $3}' | cut -d. -f1 || echo 0)"
    if [ "${PG_VERSION:-0}" -ge "$MIN_POSTGRES" ] 2>/dev/null; then ok "PostgreSQL client $PG_VERSION"; else
      bad "PostgreSQL ${PG_VERSION:-missing}; need $MIN_POSTGRES or newer"; todo "the apt step of $SETUP_CMD installs postgresql (uses sudo)"; fi
  fi
}

step_rootless() {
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
    fix --root "add $SUBID_COUNT subordinate uids/gids for $ME" add_subids && ok "subordinate ids added" || true
  fi

  if [ "$(loginctl show-user "$ME" -p Linger --value 2>/dev/null)" = yes ]; then
    ok "linger enabled: your systemd user manager, the service and the containers survive logout and start at boot"
  else
    enable_linger() { need_sudo || return 1; sudo loginctl enable-linger "$ME"; }
    fix --root "loginctl enable-linger $ME" enable_linger && ok "linger enabled" || true
  fi

  for _ in 1 2 3 4 5 6 7 8 9 10; do [ -S "$XDG_RUNTIME_DIR/bus" ] && break; sleep 0.5; done
  if systemctl --user show-environment >/dev/null 2>&1; then
    ok "systemd user manager reachable ($XDG_RUNTIME_DIR)"
    USER_MANAGER=1
  else
    bad "cannot reach your systemd user manager at $XDG_RUNTIME_DIR/bus"
    todo "log in over SSH as $ME directly (not via su or sudo -iu); right after enabling linger, log out and in again"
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
    if fix --root "delegate cpu/memory/pids cgroup controllers to user managers" delegate; then
      warn "delegation applies when your user manager restarts: log out of every session (or reboot), then re-run ./init.sh. Until then agent CPU/memory limits cannot be applied."
    fi
  fi
}

step_podman() {
  section "Rootless Podman and its API socket"
  local details rootless manager
  info "Checking podman info (10s timeout)…"
  if details="$(podman_probe info --format '{{.Host.Security.Rootless}} {{.Host.CgroupManager}}')"; then
    read -r rootless manager <<<"$details"
    if [ "$rootless" = true ]; then ok "podman runs rootless"; else
      bad "podman is not running rootless"
      todo "run this command as $ME without sudo"
    fi
    if [ "$manager" = systemd ]; then
      ok "cgroup manager: systemd (each container gets its own scope under your user manager)"
    else
      bad "cgroup manager is '${manager:-unknown}', not systemd: with cgroupfs, containers are not tracked by your user manager"
      todo "$SETUP_CMD installs dbus-user-session (uses sudo); then $ME logs out and in again over SSH"
    fi
  else
    podman_probe_failed info "$?"
    todo "check the Podman error above; missing packages or subuid/subgid are set up by $SETUP_CMD"
  fi

  SOCKET="$XDG_RUNTIME_DIR/podman/podman.sock"
  SOCKET_PENDING=0
  if [ "$USER_MANAGER" = 1 ]; then
    if systemctl --user is-enabled podman.socket >/dev/null 2>&1 && systemctl --user is-active podman.socket >/dev/null 2>&1; then
      ok "podman.socket enabled and listening"
    elif fix "systemctl --user enable --now podman.socket" systemctl --user enable --now podman.socket; then
      ok "podman.socket enabled"
    elif [ "$CHECK_ONLY" = 1 ]; then
      SOCKET_PENDING=1
    fi
    if systemctl --user is-enabled podman-restart.service >/dev/null 2>&1; then
      ok "podman-restart.service enabled (starts restart=always containers at boot)"
    else
      fix "systemctl --user enable podman-restart.service" systemctl --user enable podman-restart.service && ok "podman-restart.service enabled" || true
    fi
  fi
  if [ -S "$SOCKET" ] && [ "$(curl -s --max-time 10 --unix-socket "$SOCKET" http://d/_ping 2>/dev/null)" = OK ]; then
    ok "Podman API answers on unix://$SOCKET"
  elif [ "$SOCKET_PENDING" = 1 ]; then
    info "the Podman API answers on unix://$SOCKET once podman.socket is enabled"
  else
    bad "Podman API does not answer on unix://$SOCKET"
    todo "$SETUP_CMD enables podman.socket (as $ME, no sudo); if it still fails, $ME runs: systemctl --user status podman.socket"
  fi
}

# Reports on the Hermes checkout in $1 and its dependency environment; returns 1 when incomplete.
check_hermes_install() {
  local dir="$1" key facts
  if [ ! -f "$dir/hermes_bootstrap.py" ]; then bad "no Hermes install at $dir (hermes_bootstrap.py missing)"; return 1; fi
  ok "Hermes install: $dir (mounted read-only into every agent container)"
  # pm.environments.install_key: the first 16 hex digits of sha256(resolved checkout path).
  key="$(python3 -c 'import hashlib, os, sys; print(hashlib.sha256(os.path.realpath(sys.argv[1]).encode()).hexdigest()[:16])' "$dir")"
  facts="$(dirname "$dir")/installs/$key/facts.json"
  if [ ! -f "$facts" ]; then
    bad "missing $facts (the install's dependency environment)"
    todo "$ME runs 'hermes --version' once (or 'hermes pm repair') on this host"
    return 1
  fi
  ok "dependency environment recorded in $facts"
}

# The agents' base image, built from this machine's apt sources: a minimal Ubuntu of the same release
# and architecture (debootstrap), imported into the rootless Podman store.
build_base_image() {
  need_sudo || return 1
  command -v debootstrap >/dev/null || sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq debootstrap || return 1
  local suite mirror rootfs rc=0
  suite="$VERSION_CODENAME"   # from /etc/os-release, read by step_os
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
    # Keep the CLI entry point on the read-only image, never on the noexec user data mount.
    printf '%s\n' '#!/bin/sh' 'exec /bin/sh -c "${MUM_HERMES_LAUNCHER:?}" hermes "$@"' \
      | sudo install -D -m 755 /dev/stdin "$rootfs/usr/local/bin/hermes" || return 1
    sudo rm -rf "$rootfs"/var/lib/apt/lists/* "$rootfs"/var/cache/apt/archives/*.deb "$rootfs"/etc/hostname
    # Root-owned files become the container's root (= this user) in the rootless store.
    sudo tar -C "$rootfs" --numeric-owner -c . \
      | podman import --change 'CMD ["/bin/bash"]' --change 'ENV LANG=C.UTF-8' \
          --message "multiusermgmt agent base: $suite from $mirror" - "$BASE_IMAGE" >/dev/null || rc=1
  else
    info "debootstrap failed; last lines of $rootfs.log:"; tail -n 5 "$rootfs.log" | while read -r line; do info "  $line"; done
    rc=1
  fi
  # debootstrap mounts /proc and /sys inside while it works: unmount anything left before deleting.
  findmnt -rn -o TARGET | grep "^$rootfs/" | sort -r | while read -r mnt; do sudo umount -l "$mnt"; done
  sudo rm -rf "$rootfs"; [ "$rc" = 0 ] && rm -f "$rootfs.log"
  return "$rc"
}

test_base_image() {
  local got
  got="$(podman_probe run --rm --pull=never --userns=keep-id --cap-drop=ALL --security-opt=no-new-privileges --init \
           --memory=64m --cpus=0.5 --pids-limit=64 "$BASE_IMAGE" id -u 2>&1)" || {
    podman_probe_failed run "$?" "$got"
    return 0
  }
  if [ "$got" = "$MY_UID" ]; then ok "test container ran as uid $MY_UID with keep-id and resource limits"; else
    bad "test container failed: $got"
    todo "fix the Podman problems above first; after cgroup delegation, $ME logs out of every session (or reboots) and runs this again"
  fi
}

# Builds the base image only when it is missing (the setup commands).
step_base_image() {
  section "Agent base image"
  local rc
  if podman_probe image exists "$BASE_IMAGE"; then
    ok "image present: $BASE_IMAGE (rebuild with ./init.sh --build-base-image)"
  else
    rc=$?
    if [ "$rc" != 1 ]; then
      podman_probe_failed "image exists" "$rc"
      return 0
    fi
    fix --root --cmd "$SETUP_CMD (or only this step: ./init.sh --build-base-image)" \
      "build $BASE_IMAGE on this machine (debootstrap + podman import)" build_base_image || return 0
    ok "built $BASE_IMAGE"
  fi
  test_base_image
}

# Creates (or checks) the agent data root $DATA_ROOT, private to this user.
step_data_root() {
  section "Agent data directory"
  case "$DATA_ROOT" in /*) ;; *) die "the agent data root must be an absolute path: $DATA_ROOT" ;; esac
  if [ "$DATA_ROOT" = "$LOOP_ROOT" ] && ! mountpoint -q "${LOOP_ROOT%/data}"; then
    info "$LOOP_ROOT requires the dedicated mount at ${LOOP_ROOT%/data}; no directory will be created on the host filesystem."
    return 0
  fi
  if [ -d "$DATA_ROOT" ] && [ -O "$DATA_ROOT" ]; then
    ok "$DATA_ROOT (owned by $ME)"
  else
    fix "mkdir -m 700 $DATA_ROOT" mkdir -p -m 700 "$DATA_ROOT" && ok "created $DATA_ROOT" || true
  fi
  if [ -d "$DATA_ROOT" ]; then
    if [ "$(stat -c %a "$DATA_ROOT")" = 700 ]; then ok "only $ME can open it (700)"; else
      fix "chmod 700 $DATA_ROOT" chmod 700 "$DATA_ROOT" && ok "permissions set to 700" || true; fi
    info "Layout: $DATA_ROOT/users/<user id>/containers/<container id>/{container.json, hermes-home/profiles/agent-*}"
    info "        hermes-home is the agent's HERMES_HOME (mounted at /opt/data in its container)."
  fi
}

# ---------------------------------------------------------------------------------------------------
# Master-only steps
# ---------------------------------------------------------------------------------------------------
step_hermes() {
  section "Hermes for the agent containers"
  EXISTING_INSTALL="$(env_get HERMES_INSTALL_DIR)"
  HERMES_DIR="${EXISTING_INSTALL:-$HERMES_DIR_DEFAULT}"
  if [ -z "$EXISTING_INSTALL" ] && [ -n "$(env_get JWT_SECRET)" ]; then
    # Agents created by the server's image mode own their volumes as the image's user (uid 10000).
    warn "Server/.env has no HERMES_INSTALL_DIR: agents created before now ran the Hermes Agent image; delete them and create them again"
  fi
  check_hermes_install "$HERMES_DIR" || todo "$ME installs Hermes at $HERMES_DIR, or points to the install: ./init.sh --set-hermes-dir DIR"
}

step_postgres_server() {
  section "PostgreSQL server"
  CURRENT_STEP="sudo -u postgres psql (PostgreSQL superuser access)"
  PG_ADMIN=0
  if need_sudo; then PG_ADMIN=1; fi
  if systemctl is-active --quiet postgresql; then
    ok "postgresql service active"
  else
    start_pg() { need_sudo || return 1; sudo systemctl enable --now postgresql; }
    fix --root "sudo systemctl enable --now postgresql" start_pg && ok "postgresql started" || true
  fi
  if [ "$PG_ADMIN" = 1 ]; then
    SERVER_PG="$(psql_su -c 'SHOW server_version_num' 2>/dev/null || true)"
    if [ -n "$SERVER_PG" ] && [ "$SERVER_PG" -ge $((MIN_POSTGRES * 10000)) ]; then
      ok "PostgreSQL server $((SERVER_PG / 10000))"
    else
      bad "cannot query the PostgreSQL server as the postgres superuser (or it is older than $MIN_POSTGRES)"
      todo "an administrator checks: sudo systemctl status postgresql; sudo -u postgres psql -c 'SHOW server_version'"
    fi
    LISTEN="$(psql_su -c 'SHOW listen_addresses' 2>/dev/null || true)"
    if [ "$LISTEN" = localhost ] || [ "$LISTEN" = 127.0.0.1 ]; then
      ok "PostgreSQL listens on localhost only (agent containers cannot reach it)"
    else
      warn "PostgreSQL listen_addresses='$LISTEN': agents can reach your network; keep it on localhost unless needed"
    fi
  fi
}
# From /: the postgres user cannot enter this user's home directory.
psql_su() { (cd / && sudo -u postgres psql -v ON_ERROR_STOP=1 -qtA "$@"); }

# The agent containers on this host belong to the database whose agents are being deleted.
remove_agent_containers() {
  local old root
  if command -v podman >/dev/null; then
    mapfile -t old < <(podman ps -aq --filter label=io.hermes.multiusermgmt.managed=true 2>/dev/null)
    if [ "${#old[@]}" -gt 0 ]; then podman rm -f -t 5 "${old[@]}" >/dev/null && info "removed ${#old[@]} agent container(s) on this host"; fi
  fi
  root="$(env_value AGENT_DATA_ROOT)"; root="${root:-$LOOP_ROOT}"
  info "their data under $root/users/ is no longer used; delete it with: podman unshare rm -rf ${root/#\~/$HOME}/users"
}

SERVICE_MODULES="fastapi, uvicorn, psycopg, psycopg_pool, podman, jwt, cryptography, acme, python_multipart, PIL, pypdf, defusedxml"
modules_import() { (cd "$SERVER_DIR" && "$VENV/bin/python" -c "import $SERVICE_MODULES") >/dev/null 2>&1; }
import_error() { (cd "$SERVER_DIR" && "$VENV/bin/python" -c "import $SERVICE_MODULES") 2>&1 | tail -n1 || true; }
# A venv made while python3-venv was missing has bin/python but no pip: it must be made again.
venv_usable() {
  [ -x "$VENV/bin/python" ] && "$VENV/bin/python" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null \
    && "$VENV/bin/python" -m pip --version >/dev/null 2>&1
}

step_venv() {
  section "Python environment (Server/.venv)"
  VENV_READY=0
  if venv_usable; then
    ok "virtualenv $VENV"
  elif [ -e "$VENV" ]; then
    fix "python3 -m venv --clear Server/.venv (it has no working Python ${MIN_PYTHON}+ with pip)" python3 -m venv --clear "$VENV" \
      && ok "virtualenv created again" || true
  else
    fix "python3 -m venv Server/.venv" python3 -m venv "$VENV" && ok "virtualenv created" || true
  fi
  if ! venv_usable; then return 0; fi
  # Install when anything is missing: --dry-run finds outdated pins; the import finds what pip could not tell.
  if modules_import && ! grep -q '^Would install' <<<"$("$VENV/bin/python" -m pip install --dry-run -r "$SERVER_DIR/requirements.txt" 2>/dev/null || true)"; then
    ok "Python dependencies satisfied; service modules import"
    VENV_READY=1
    return 0
  fi
  install_reqs() { "$VENV/bin/python" -m pip install -q --upgrade pip && "$VENV/bin/python" -m pip install -q -r "$SERVER_DIR/requirements.txt"; }
  if fix "pip install -r Server/requirements.txt" install_reqs; then
    if modules_import; then
      ok "Python dependencies installed; service modules import"
      VENV_READY=1
    else
      bad "installed Server/requirements.txt, but the service modules do not import: $(import_error)"
      todo "$ME compares Server/requirements.txt with the imports of Server/*.py, then runs ./init.sh again"
    fi
  elif [ "$CHECK_ONLY" = 0 ]; then
    todo "pip's messages above say why (often no network, or a proxy: export HTTPS_PROXY=... or set PIP_INDEX_URL), then run ./init.sh again"
  fi
}

# The values Server/.env needs besides the database (step_database collects DATABASE_URL). The setup
# command only collects them here; step_write_env writes them once every check has passed.
step_env() {
  ENV_PENDING=0
  section "Configuration (Server/.env)"
  if [ "$CHECK_ONLY" = 0 ]; then
    env_stage_default JWT_SECRET "$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')"
    env_stage_default MODEL_CONFIG_KEY "$(python3 -c 'import base64, secrets; print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())')"
    local ip; ip="$(hostname -I 2>/dev/null | awk '{print $1}')"
    if [ "$(env_value PUBLIC_BASE_URL)" = "http://localhost:8080" ] && [ -n "$ip" ]; then
      env_stage PUBLIC_BASE_URL "http://$ip:$(env_value PORT | grep . || echo 8080)"
    fi
    env_stage_default HERMES_INSTALL_DIR "$HERMES_DIR"
    [ "$(env_value AGENT_BASE_IMAGE)" = "$BASE_IMAGE" ] || env_stage AGENT_BASE_IMAGE "$BASE_IMAGE"
    env_stage_default AGENT_DATA_ROOT "$LOOP_ROOT"
    if [ ! -f "$ENV_FILE" ]; then ok "Server/.env is created from .env.example at the end, once every check passes"
    elif [ "${#ENV_ORDER[@]}" -gt 0 ]; then ok "Server/.env gets ${ENV_ORDER[*]} at the end, once every check passes"
    else ok "Server/.env has the keys, data root, Hermes install and base image"; fi
  elif [ ! -f "$ENV_FILE" ]; then
    pending "create Server/.env"; ENV_PENDING=1
  else
    local missing=() key
    for key in JWT_SECRET MODEL_CONFIG_KEY HERMES_INSTALL_DIR AGENT_DATA_ROOT; do [ -n "$(env_get "$key")" ] || missing+=("$key"); done
    [ "$(env_get AGENT_BASE_IMAGE)" = "$BASE_IMAGE" ] || missing+=("AGENT_BASE_IMAGE=$BASE_IMAGE")
    if [ "${#missing[@]}" -eq 0 ]; then ok "Server/.env has the keys, data root, Hermes install and base image"
    else pending "add to Server/.env: ${missing[*]}"; ENV_PENDING=1; fi
    if [ "$(stat -c %a "$ENV_FILE")" = 600 ]; then ok "Server/.env is private (600)"; else pending "chmod 600 Server/.env"; fi
  fi
}

# Email for registration (verification codes): asks for the server, port, account, password and sender, and
# signs in once to prove them. SMTP_STARTTLS, VERIFICATION_CODE_TTL_MINUTES and VERIFICATION_RESEND_SECONDS keep
# their .env.example defaults. The password is never printed; it is stored only in Server/.env (mode 600).
SMTP_HOST_DEFAULT="smtpdm.aliyun.com"
SMTP_PORT_DEFAULT=465                              # implicit TLS (SMTP over SSL); Aliyun DirectMail: 25, 80, 465
SMTP_USER_DEFAULT="root@cloudtools.ltd"

step_smtp() {
  section "Email for registration (SMTP)"
  local host port user password from starttls saved_password key out
  host="$(env_value SMTP_HOST)"; port="$(env_value SMTP_PORT)"; user="$(env_value SMTP_USER)"
  saved_password="$(env_value SMTP_PASSWORD)"; from="$(env_value SMTP_FROM)"
  # Until SMTP is configured, .env may still hold an older .env.example placeholder (SMTP_PORT=587).
  if [ -z "$host" ]; then port=""; fi
  if [ "$CHECK_ONLY" = 0 ]; then
    for key in SMTP_STARTTLS:true VERIFICATION_CODE_TTL_MINUTES:15 VERIFICATION_RESEND_SECONDS:60; do
      env_stage_default "${key%%:*}" "${key#*:}"
    done
    if [ "$INTERACTIVE" = 0 ] && { [ -z "$host" ] || [ -z "$saved_password" ]; }; then
      warn "SMTP is not configured and stdin is not a terminal: verification codes go to the server log only"
      todo "$ME runs ./init.sh in a terminal and enters the SMTP account"
      return 0
    fi
    host="$(ask "SMTP server ('off' = no email: codes go to the server log)" "${host:-$SMTP_HOST_DEFAULT}")"
    if [ "$host" = off ]; then
      [ -z "$(env_value SMTP_HOST)" ] || env_stage SMTP_HOST ""
      warn "SMTP off: verification codes go to the server log only (development)"; return 0
    fi
    while :; do
      port="$(ask "SMTP port (465 = SSL; 587 = STARTTLS, not offered by Aliyun DirectMail)" "${port:-$SMTP_PORT_DEFAULT}")"
      [[ "$port" =~ ^[0-9]+$ ]] && [ "$port" -ge 1 ] && [ "$port" -le 65535 ] && break
      info "a port number, please"; port=""
    done
    user="$(ask "SMTP user" "${user:-$SMTP_USER_DEFAULT}")"
    password=""
    if [ "$INTERACTIVE" = 1 ]; then
      read -r -s -p "    SMTP password for $user${saved_password:+ (Enter keeps the saved one)}: " password </dev/tty || true; echo
    fi
    password="${password:-$saved_password}"
    from="$(ask "Sender address (From)" "${from:-$user}")"
    if [ -z "$password" ]; then
      bad "no SMTP password"; todo "$ME runs ./init.sh again and enters the password of $user"; return 0
    fi
    for key in SMTP_HOST:"$host" SMTP_PORT:"$port" SMTP_USER:"$user" SMTP_FROM:"$from"; do
      [ "$(env_value "${key%%:*}")" = "${key#*:}" ] || env_stage "${key%%:*}" "${key#*:}"
    done
    [ "$password" = "$saved_password" ] || env_stage SMTP_PASSWORD "$password"
  else
    if [ -z "$host" ]; then
      warn "SMTP is not configured: verification codes go to the server log only"
      todo "$ME runs ./init.sh and enters the SMTP account"
      return 0
    fi
    password="$saved_password"
  fi
  starttls="$(env_value SMTP_STARTTLS)"
  # Signs in the way Server/mailer.py sends; the password travels in the environment, never on a command line.
  if out="$(SMTP_HOST="$host" SMTP_PORT="$port" SMTP_USER="$user" SMTP_PASSWORD="$password" SMTP_STARTTLS="${starttls:-true}" \
      python3 - 2>&1 <<'PY'
import os, smtplib, ssl
e = os.environ
context = ssl.create_default_context()
port = int(e["SMTP_PORT"])
try:
    if port == 465:
        smtp = smtplib.SMTP_SSL(e["SMTP_HOST"], port, context=context, timeout=15)
    else:
        smtp = smtplib.SMTP(e["SMTP_HOST"], port, timeout=15)
        if e["SMTP_STARTTLS"].lower() in {"1", "true", "yes", "on"}:
            smtp.starttls(context=context)
    with smtp:
        if e["SMTP_USER"]:
            smtp.login(e["SMTP_USER"], e["SMTP_PASSWORD"])
except (OSError, smtplib.SMTPException) as exc:
    raise SystemExit(f"{type(exc).__name__}: {exc}")
PY
  )"; then
    ok "SMTP: signed in to $host:$port as $user; codes are sent from ${from:-$user}"
  else
    bad "SMTP sign-in to $host:$port as $user failed: ${out##*$'\n'}"
    todo "$ME runs ./init.sh again with the right server, port, user and password (a cloud firewall may block outbound port $port)"
  fi
}

# The certbot deploy hook (TLS_HOOK): certbot runs it as root after every renewal. @USER@, @CERT@, @KEY@ and
# @FRONT@ are filled in by tls_hook_script.
# shellcheck disable=SC2016  # the $-expressions are the hook's own, expanded when certbot runs it
TLS_HOOK_TEMPLATE='#!/bin/sh
# Installed by hermes-agent multiusermgmt/init.sh. One certificate serves the whole server: BackendService
# (@FRONT@) and hermes-mum.service (user @USER@). certbot runs this after every renewal:
# 1. @USER@ may read the certificate and key again: a renewal writes new files under archive/ (mode 600, no ACL).
# 2. BackendService loads its certificate only when it starts: restart it. hermes-mum reloads by itself.
set -eu
grant() {  # $1: @USER@ may reach and read this file, through the symlink and at its target
  for p in "$1" "$(readlink -f "$1")"; do
    d=""
    for part in $(dirname "$p" | tr / " "); do
      d="$d/$part"
      runuser -u @USER@ -- test -x "$d" || setfacl -m "u:@USER@:x" "$d"
    done
  done
  f="$(readlink -f "$1")"
  runuser -u @USER@ -- test -r "$f" || setfacl -m "u:@USER@:r" "$f"
}
grant "@CERT@"
grant "@KEY@"
if [ -n "${RENEWED_LINEAGE:-}" ]; then systemctl try-restart @FRONT@ || true; fi'

tls_hook_script() {
  local script="${TLS_HOOK_TEMPLATE//@USER@/$ME}"
  script="${script//@CERT@/$1}"; script="${script//@KEY@/$2}"
  printf '%s' "${script//@FRONT@/$FRONT_UNIT}"
}

renewal_scheduled() {
  local unit
  for unit in certbot.timer snap.certbot.renew.timer; do
    if systemctl is-enabled --quiet "$unit" 2>/dev/null; then return 0; fi
  done
  if grep -qsE 'certbot.*renew' /etc/crontab /etc/cron.d/*; then return 0; fi
  [ "$SUDO_READY" = 1 ] && sudo grep -qsE 'certbot.*renew' /var/spool/cron/crontabs/root
}

# systemd expands %d to a private directory that disappears when the front service stops.
front_tls_path() {
  local variable="$1" path id
  path="$(systemctl show "$FRONT_UNIT" -p Environment --value |
    tr ' ' '\n' | sed -n "s/^$variable=//p" | tail -n1)" || return 1
  if [[ "$path" == "/run/credentials/$FRONT_UNIT/"* ]]; then
    id="${path##*/}"
    path="$(systemctl cat "$FRONT_UNIT" | awk -v id="$id" '
      /^LoadCredential=$/ { path="" }
      index($0, "LoadCredential=" id ":") == 1 { path=substr($0, length("LoadCredential=" id ":")+1) }
      END { print path }')" || return 1
  fi
  [[ "$path" =~ ^/[a-zA-Z0-9_./+-]+$ ]] || return 1
  printf '%s' "$path"
}

tls_key_default() {
  case "$1" in
    */fullchain.pem|/etc/letsencrypt/live/*/cert.pem) printf '%s/privkey.pem' "$(dirname "$1")" ;;
    *.pem|*.crt) printf '%s.key' "${1%.*}" ;;
    *) printf '%s/privkey.pem' "$(dirname "$1")" ;;
  esac
}

# HTTPS with the server's shared certificate: asks where it is (default: BackendService's), checks it, lets this
# user read it, keeps that working across certbot renewals and makes sure renewals are scheduled. Collects
# TLS_MODE=files, TLS_CERT_FILE, TLS_KEY_FILE, HTTP_PORT=0 and PUBLIC_BASE_URL for Server/.env.
step_tls() {
  section "HTTPS certificate (shared with BackendService)"
  local mode cert key answer certbot_dir=0 front=0 names="" end hook lineage conf auth holder certbot_bin candidate port url domain san
  local -a addresses
  mode="$(env_value TLS_MODE)"; cert="$(env_value TLS_CERT_FILE)"; key="$(env_value TLS_KEY_FILE)"
  if [ "$mode" = acme ]; then ok "TLS_MODE=acme: the service obtains and renews its own certificate (tls.py)"; return 0; fi
  if [ "$CHECK_ONLY" = 1 ] && [ "$mode" = files ] && { [ -z "$cert" ] || [ -z "$key" ]; }; then
    bad "TLS_MODE=files requires TLS_CERT_FILE and TLS_KEY_FILE in Server/.env"; return 0
  fi
  if [ -f "$FRONT_DIR/server.py" ] || systemctl cat "$FRONT_UNIT" >/dev/null 2>&1; then front=1; fi
  if [ -z "$cert" ] && [ "$front" = 1 ] && cert="$(front_tls_path TLS_CERT_FILE)"; then
    if [ -z "$key" ]; then key="$(front_tls_path TLS_KEY_FILE || tls_key_default "$cert")"; fi
  fi
  cert="${cert:-$TLS_CERT_DEFAULT}"
  if [ "$CHECK_ONLY" = 1 ] && [ "$mode" != files ]; then
    info "HTTPS is off (TLS_MODE=${mode:-off}); setup defaults to $cert and ${key:-$(tls_key_default "$cert")}"
    return 0
  fi
  if [ "$CHECK_ONLY" = 0 ]; then
    answer="$(ask "HTTPS certificate or full chain (PEM content, .crt or .pem; 'off' = plain HTTP)" "$cert")"
    if [ "$answer" = off ]; then
      [ "$mode" = off ] || env_stage TLS_MODE off
      ok "HTTPS off: the service speaks plain HTTP"; return 0
    fi
    [ "$answer" = "$cert" ] || key=""
    cert="$answer"
    key="$(ask "Its private key" "${key:-$(tls_key_default "$cert")}")"
  fi
  [ -n "$key" ] || key="$(tls_key_default "$cert")"
  if [[ ! "$cert" =~ ^/[a-zA-Z0-9_./+-]+$ || ! "$key" =~ ^/[a-zA-Z0-9_./+-]+$ ]]; then
    bad "use absolute certificate and key paths without spaces or shell metacharacters"; return 0
  fi
  case "$cert" in /etc/letsencrypt/live/*) certbot_dir=1 ;; esac

  # /etc/letsencrypt/live and archive are root-only until this user has been granted access.
  TLS_SUDO=()
  if [ ! -r "$cert" ] || [ ! -r "$key" ]; then
    CURRENT_STEP="read $cert and $key as root, to check them"
    if need_sudo; then TLS_SUDO=(sudo); fi
  fi
  tls_root() { "${TLS_SUDO[@]}" "$@"; }
  if ! tls_root test -f "$cert" || ! tls_root test -f "$key"; then
    if [ "$CHECK_ONLY" = 0 ] && [ "$INTERACTIVE" = 0 ] && [ "$mode" != files ]; then
      warn "no certificate at $cert: HTTPS stays off (run ./init.sh in a terminal to enter its path)"; return 0
    fi
    bad "certificate not found (or not readable to check it): $cert / $key"
    todo "$ME runs ./init.sh again and enters the right paths (certbot keeps them in /etc/letsencrypt/live/<domain>/), or 'off'"
    return 0
  fi
  end="$(tls_root openssl x509 -inform PEM -in "$cert" -noout -enddate 2>/dev/null | cut -d= -f2 || true)"
  if [ -z "$end" ]; then
    bad "$cert is not a PEM certificate"; todo "provide a PEM-encoded certificate or full chain (.crt or .pem)"; return 0
  fi
  san="$(tls_root openssl x509 -in "$cert" -noout -ext subjectAltName 2>/dev/null || true)"
  names="$(tr ',' '\n' <<<"$san" | sed -nE 's/^[[:space:]]*(DNS:|IP Address:)//p' | paste -sd ' ' -)"
  domain=""
  read -r -a addresses <<<"$names"
  for candidate in "${addresses[@]}"; do
    case "$candidate" in localhost|127.*|::1|0:0:0:0:0:0:0:1|*'*'*) continue ;; esac
    if [[ "$candidate" == *:* ]]; then domain="[$candidate]"; else domain="$candidate"; fi
    break
  done
  if [ -z "$domain" ]; then
    warn "no public DNS name or IP in the certificate; specify the public URL explicitly"
    domain=localhost
  fi
  if ! tls_root openssl x509 -in "$cert" -noout -checkend 0 >/dev/null 2>&1; then
    bad "the certificate for ${names:-?} expired on $end"
    todo "renew the certificate with its issuer, then run ./init.sh again"
  elif ! tls_root openssl x509 -in "$cert" -noout -checkend $((14 * 86400)) >/dev/null 2>&1; then
    warn "the certificate for ${names:-?} expires soon: $end"
    todo "check renewal with the issuer before $end"
  else
    ok "certificate for ${names:-?}, valid until $end"
  fi
  if [ "$(tls_root openssl x509 -in "$cert" -noout -pubkey 2>/dev/null || true)" = \
       "$(tls_root openssl pkey -in "$key" -pubout 2>/dev/null || echo none)" ]; then
    ok "the private key matches the certificate"
  else
    bad "$key is not the private key of $cert"; todo "$ME runs ./init.sh again and enters the matching key"
  fi

  hook="$(tls_hook_script "$cert" "$key")"
  if [ -r "$cert" ] && [ -r "$key" ] && { [ "$certbot_dir" = 0 ] || [ "$(cat "$TLS_HOOK" 2>/dev/null || true)" = "$hook" ]; }; then
    ok "$ME may read the certificate and key$([ "$certbot_dir" = 0 ] || echo ", also after each renewal ($TLS_HOOK)")"
  else
    grant_tls() {
      need_sudo || return 1
      if [ "$certbot_dir" = 1 ]; then
        sudo mkdir -p "$(dirname "$TLS_HOOK")"
        printf '%s\n' "$hook" | sudo tee "$TLS_HOOK" >/dev/null
        sudo chmod 755 "$TLS_HOOK"
        sudo sh "$TLS_HOOK"
      else
        printf '%s\n' "$hook" | sudo sh -s
      fi
      [ -r "$cert" ] && [ -r "$key" ]
    }
    fix --root "let $ME read the certificate and key (setfacl)$([ "$certbot_dir" = 0 ] || echo "; certbot deploy hook $TLS_HOOK keeps that after each renewal and restarts $FRONT_UNIT")" grant_tls \
      && ok "$ME may read the certificate and key" || true
  fi
  if [ "$certbot_dir" = 0 ]; then
    info "Manual renewal: keep the replacement certificate and key readable by $ME."
  else
    lineage="$(basename "$(dirname "$cert")")"
    conf="$(tls_root cat "/etc/letsencrypt/renewal/$lineage.conf" 2>/dev/null || true)"
    if [ -z "$conf" ]; then
      warn "no /etc/letsencrypt/renewal/$lineage.conf: certbot does not renew this certificate"
      todo "an administrator issues it with certbot (e.g. sudo certbot certonly --standalone -d $domain)"
    else
      auth="$(sed -n 's/^authenticator *= *//p' <<<"$conf" | head -n1)"
      if renewal_scheduled; then
        ok "certbot renewal is scheduled (systemd timer or cron)"
      else
        certbot_bin="$(command -v certbot || true)"
        for candidate in /usr/local/bin/certbot /opt/certbot/bin/certbot /snap/bin/certbot; do
          if [ -z "$certbot_bin" ] && [ -x "$candidate" ]; then certbot_bin="$candidate"; fi
        done
        if [ -z "$certbot_bin" ]; then
          bad "certbot not found, and nothing renews $lineage"; todo "an administrator installs certbot, then runs ./init.sh again"
        else
          schedule_renewal() {
            need_sudo || return 1
            if renewal_scheduled; then info "already scheduled in root's crontab"; return 0; fi
            printf '%s\n' "# Installed by hermes-agent multiusermgmt/init.sh. certbot renews only certificates due within" \
              "# 30 days, then runs the hooks in /etc/letsencrypt/renewal-hooks/deploy/ (see $TLS_HOOK)." \
              "SHELL=/bin/sh" "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin" \
              "17 3,15 * * * root $certbot_bin renew -q" | sudo tee "$CERTBOT_CRON" >/dev/null
          }
          fix --root "schedule '$certbot_bin renew' twice a day ($CERTBOT_CRON)" schedule_renewal \
            && ok "certbot renewal scheduled ($CERTBOT_CRON)" || true
        fi
      fi
      if [ "$auth" = standalone ]; then
        holder="$(ss -ltnpH 'sport = :80' 2>/dev/null | head -n1 || true)"
        if [ -z "$holder" ]; then ok "port 80 is free for certbot's standalone renewal"
        else
          warn "certbot renews $lineage with --standalone, which needs port 80, but it is in use: ${holder##* }"
          todo "an administrator frees port 80 (this service keeps HTTP_PORT=0) or renews with --webroot / a DNS plugin"
        fi
      fi
    fi
  fi

  port="$(env_value PORT)"
  if [ "$CHECK_ONLY" = 0 ]; then
    [ "$mode" = files ] || env_stage TLS_MODE files
    [ "$(env_value TLS_CERT_FILE)" = "$cert" ] || env_stage TLS_CERT_FILE "$cert"
    [ "$(env_value TLS_KEY_FILE)" = "$key" ] || env_stage TLS_KEY_FILE "$key"
    [ "$(env_value HTTP_PORT)" = 0 ] || env_stage HTTP_PORT 0
    if [ -z "$port" ] || { [ "$front" = 1 ] && [ "$port" = 443 ]; }; then port=8080; env_stage PORT 8080; fi
    url="$(env_value PUBLIC_BASE_URL)"
    if [[ "$url" != https://* ]]; then
      if [ "$front" = 1 ]; then url="https://$domain$FRONT_PREFIX"; else url="https://$domain:$port"; fi
    fi
    while :; do
      url="$(ask "Public URL users open (via BackendService: https://<domain-or-IP>$FRONT_PREFIX)" "$url")"; url="${url%/}"
      [[ "$url" == https://?* ]] && break
      info "it must start with https://"; [ "$INTERACTIVE" = 1 ] || die "invalid PUBLIC_BASE_URL $url"
    done
    [ "$(env_value PUBLIC_BASE_URL)" = "$url" ] || env_stage PUBLIC_BASE_URL "$url"
    # Behind BackendService only it talks to this service: nothing outside this host reaches the port.
    if [ "$front" = 1 ] && [[ "$url" == *"$FRONT_PREFIX" ]] && [ "$(env_value HOST)" != 127.0.0.1 ]; then
      env_stage HOST 127.0.0.1
    fi
    ok "HTTPS on port $port with $cert; users open $url/ (written to Server/.env at the end)"
  else
    ok "HTTPS on port ${port:-443} with $cert; users open $(env_value PUBLIC_BASE_URL)/"
  fi
}

step_ports() {
  section "Local TCP ports"
  TLS_MODE="$(env_value TLS_MODE)"; TLS_MODE="${TLS_MODE:-off}"
  if [ "$TLS_MODE" = off ]; then
    PORT="$(env_value PORT)"; PORT="${PORT:-8080}"; SCHEME=http
    PORTS=("$PORT")
  else
    PORT="$(env_value PORT)"; PORT="${PORT:-443}"; SCHEME=https
    HTTP_PORT="$(env_value HTTP_PORT)"; HTTP_PORT="${HTTP_PORT:-80}"
    PORTS=("$PORT"); [ "$HTTP_PORT" = 0 ] || PORTS+=("$HTTP_PORT")
  fi
  info "Configured ports: user service ${PORTS[*]} (TLS_MODE=$TLS_MODE); ManagementConsole 8443 (localhost only)"

  LOWEST="$(printf '%s\n' "${PORTS[@]}" | sort -n | head -n1)"
  UNPRIV="$(sysctl -n net.ipv4.ip_unprivileged_port_start)"
  if [ "$LOWEST" -ge "$UNPRIV" ]; then
    ok "no root privileges needed to bind TCP ports $UNPRIV and above"
  else
    allow_ports() {
      need_sudo || return 1
      echo "net.ipv4.ip_unprivileged_port_start=$LOWEST" | sudo tee /etc/sysctl.d/50-hermes-mum-ports.conf >/dev/null
      sudo sysctl -q --system
    }
    fix --root "allow non-root services to bind port $LOWEST (sysctl net.ipv4.ip_unprivileged_port_start=$LOWEST)" allow_ports \
      && ok "ports from $LOWEST up may be bound by $ME" || true
  fi

  if [[ " ${PORTS[*]} " == *" 8443 "* ]]; then bad "port 8443 is reserved for ManagementConsole"; fi
  local listener_unit listener_pid
  for port in "${PORTS[@]}" 8443; do
    listener_unit="$UNIT_NAME"
    if [ "$port" = 8443 ]; then listener_unit="$ADMIN_UNIT"; fi
    if ! holder="$(ss -ltnpH "sport = :$port")"; then
      bad "could not check local TCP listeners on port $port"
      todo "check that ss is installed and run: ss -ltnp 'sport = :$port'"
    elif [ -z "$holder" ]; then ok "TCP $port: no local process is listening"
    elif listener_pid="$(systemctl --user show -p MainPID --value "$listener_unit" 2>/dev/null)" &&
         [[ "$listener_pid" =~ ^[1-9][0-9]*$ && "$holder" == *"pid=$listener_pid,"* ]]; then
      ok "TCP $port: $listener_unit is listening"
    else
      bad "TCP $port: already in use by a local listener: ${holder%%$'\n'*}"
      todo "stop that program (its owner or an administrator), or $ME sets another PORT / HTTP_PORT in Server/.env"
    fi
  done

  section "Inbound firewall (UFW)"
  host="$(env_value HOST)"
  if [ "$host" = 127.0.0.1 ] || [ "$host" = ::1 ] || [ "$host" = localhost ]; then
    info "Configured for $host only: external access uses BackendService ($FRONT_PREFIX on 443)"
    firewall_front_only
    return 0
  elif ! command -v ufw >/dev/null; then
    warn "ufw not installed: make sure no other firewall blocks ${PORTS[*]}/tcp"
  else
    CURRENT_STEP="sudo ufw status"
    UFW_STATUS=""
    if need_sudo; then UFW_STATUS="$(sudo ufw status 2>/dev/null || true)"; fi
    if [ -z "$UFW_STATUS" ]; then
      warn "could not read the ufw status (needs sudo)"
      todo "an administrator checks that 'sudo ufw status' allows ${PORTS[*]}/tcp"
    elif grep -q 'Status: inactive' <<<"$UFW_STATUS"; then
      ok "UFW is inactive: UFW does not filter incoming traffic"
    else
      for port in "${PORTS[@]}"; do
        if grep -qE "^$port(/tcp)?[[:space:]]+ALLOW" <<<"$UFW_STATUS"; then
          ok "UFW: found an inbound ALLOW rule for $port/tcp"
        else
          open_port() { need_sudo || return 1; sudo ufw allow "$1/tcp" comment 'hermes-mum' >/dev/null; }
          fix --root "inbound UFW rule for $port/tcp (no explicit ALLOW rule found): sudo ufw allow $port/tcp" open_port "$port" && ok "UFW now allows $port/tcp" || true
        fi
      done
    fi
  fi
  info "External connectivity not tested. For direct access, also check cloud security groups and corporate firewalls."
}

# Behind BackendService: the host firewall admits SSH, 80 and 443 only (8080 stays on 127.0.0.1 anyway).
# The SSH ports come from sshd and from this session, so the rule set never locks the administrator out.
firewall_front_only() {
  local ssh_ports=() want=() status verbose missing=() port stale=0
  if ! command -v ufw >/dev/null; then
    warn "ufw not installed: make sure the host firewall only admits SSH, 80/tcp and 443/tcp"
    return 0
  fi
  CURRENT_STEP="sudo ufw status"
  need_sudo || { warn "could not read the ufw status (needs sudo)"; todo "an administrator allows only SSH, 80 and 443 in ufw"; return 0; }
  mapfile -t ssh_ports < <({ sudo sshd -T 2>/dev/null | awk '$1 == "port" {print $2}'; [ -z "${SSH_CONNECTION:-}" ] || echo "${SSH_CONNECTION##* }"; } | sort -un)
  [ "${#ssh_ports[@]}" -gt 0 ] || ssh_ports=(22)
  want=("${ssh_ports[@]}" 80 443)
  verbose="$(sudo ufw status verbose 2>/dev/null || true)"
  status="$(sudo ufw status 2>/dev/null || true)"
  for port in "${want[@]}"; do
    grep -qE "^$port(/tcp)?[[:space:]]+ALLOW" <<<"$status" || missing+=("$port")
  done
  if grep -qE "^$PORT(/tcp)?[[:space:]]+ALLOW" <<<"$status"; then stale=1; fi
  if grep -q 'Status: active' <<<"$verbose" && grep -q 'deny (incoming)' <<<"$verbose" \
     && [ "${#missing[@]}" -eq 0 ] && [ "$stale" = 0 ]; then
    ok "ufw admits only SSH (${ssh_ports[*]}), 80 and 443; port $PORT is closed to other machines"
    return 0
  fi
  if [ "$CHECK_ONLY" = 0 ] && ! [[ "$(ask "Set ufw to admit only SSH (${ssh_ports[*]}), 80 and 443 and deny all other incoming traffic? (y/n)" y)" =~ ^[Yy] ]]; then
    warn "ufw left as it is: make sure only SSH, 80 and 443 are open"
    return 0
  fi
  front_firewall() {
    need_sudo || return 1
    local p
    for p in "${want[@]}"; do sudo ufw allow "$p/tcp" comment 'hermes-mum: ssh / web' >/dev/null || return 1; done
    while sudo ufw status | grep -qE "^$PORT(/tcp)?[[:space:]]+ALLOW"; do sudo ufw --force delete allow "$PORT/tcp" >/dev/null || break; done
    sudo ufw default deny incoming >/dev/null && sudo ufw default allow outgoing >/dev/null && sudo ufw --force enable >/dev/null
  }
  fix --root "ufw: allow SSH (${ssh_ports[*]}), 80 and 443, deny other incoming, remove the rule for $PORT/tcp, enable" front_firewall \
    && ok "ufw admits only SSH (${ssh_ports[*]}), 80 and 443" || true
  info "Cloud firewalls (security groups) are outside this host: open only SSH, 80 and 443 there too."
}

# Database: name, user, password → role, database, tables.
step_database() {
  section "Database"
  mapfile -t TABLES < <(sed -n 's/^CREATE TABLE IF NOT EXISTS \([a-z_]*\).*/\1/p' "$SERVER_DIR/sql/01_schema.sql")
  DB_URL="$(env_get DATABASE_URL)"
  url_part() { "$VENV/bin/python" -c 'import sys; from urllib.parse import urlsplit, unquote; u = urlsplit(sys.argv[1]); print({"user": unquote(u.username or ""), "password": unquote(u.password or ""), "db": u.path.lstrip("/")}[sys.argv[2]])' "$DB_URL" "$1" 2>/dev/null || true; }
  db_works() { [ -n "$1" ] && [[ "$1" != *CHANGE_ME* ]] && psql "$1" -qtAc 'SELECT 1' >/dev/null 2>&1; }

  KEEP_DB=0
  DB_PENDING=0
  local prompted_db="" reset_db=""
  confirm_reset() {
    if [[ "$(ask "Delete ALL data in '$1' (users, agents, billing) and remove local agent containers? n: only reconfigure (y/n)" n)" =~ ^[Yy]$ ]]; then
      reset_db="$1"
    fi
  }
  if db_works "$DB_URL"; then
    prompted_db="$(url_part db)"
    ok "Server/.env connects: database '$prompted_db' as user '$(url_part user)'"
    if [ "$CHECK_ONLY" = 1 ] || ! [[ "$(ask "Keep this database and its data? (y/n)" y)" =~ ^[Nn]$ ]]; then
      KEEP_DB=1
    else
      confirm_reset "$prompted_db"
      if [ -n "$reset_db" ]; then info "'$reset_db' is recreated empty only if you keep its name below"; fi
    fi
  elif [ "$CHECK_ONLY" = 1 ] && [ "$SUDO_STATE" != no ]; then
    pending "create the database: it asks for its name, user and password (uses sudo for 'sudo -u postgres psql')"
    DB_PENDING=1
  elif [ "$CHECK_ONLY" = 1 ]; then
    bad "needs: database settings (DATABASE_URL in Server/.env does not connect)"
    todo "needs root and $ME has no sudo rights: an administrator creates the role and database (running ./init.sh lists the exact step)"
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
      owner="$(psql_su -v db="$DB_NAME" <<<"SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = :'db'")" || return 1
      if [ -n "$owner" ] && [ "$owner" != "$DB_ROLE" ]; then
        bad "database $DB_NAME already exists and belongs to '$owner', not '$DB_ROLE': choose another name"; return 1
      fi
      if [ -n "$owner" ] && [ "$DB_NAME" != "$prompted_db" ] &&
         [[ "$(ask "Database '$DB_NAME' exists. Keep this database and its data? (y/n)" y)" =~ ^[Nn]$ ]]; then
        confirm_reset "$DB_NAME"
      fi
      if [ -n "$owner" ] && [ "$DB_NAME" = "$reset_db" ]; then
        # WITH (FORCE): the running service's connections are closed first (PostgreSQL 13+).
        psql_su -v db="$DB_NAME" <<<"SELECT format('DROP DATABASE %I WITH (FORCE)', :'db') \gexec" || return 1
        remove_agent_containers
        info "deleted database $DB_NAME and all its data"
      elif [ -n "$owner" ]; then
        info "database $DB_NAME exists: its tables and data are kept"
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
        env_stage DATABASE_URL "$DB_URL"
        ok "role '$DB_ROLE' and database '$DB_NAME' ready; DATABASE_URL goes into Server/.env at the end, once every check passes"
      else
        bad "created, but '$DB_ROLE' cannot log in over 127.0.0.1: check pg_hba.conf allows scram-sha-256 for host connections"
      fi
    fi
  fi

  if db_works "$DB_URL"; then
    apply_schema() { psql "$DB_URL" -v ON_ERROR_STOP=1 -q -f "$SERVER_DIR/sql/01_schema.sql" >/dev/null 2>&1 || { info "failed: sql/01_schema.sql"; return 1; }; }
    schema_current() {
      [ "$(psql "$DB_URL" -qtAc "SELECT count(*) FROM information_schema.columns WHERE table_schema = 'public' AND
            ((table_name = 'agents' AND column_name IN ('profile', 'paused_at', 'console_session'))
             OR (table_name = 'agent_connectors' AND column_name = 'secrets')
             OR (table_name = 'user_containers' AND column_name IN ('host', 'container_name', 'data_dir'))
             OR (table_name = 'agent_settings' AND column_name = 'soul')
             OR (table_name = 'admin_users' AND column_name = 'password_hash')
             OR (table_name = 'admin_sessions' AND column_name = 'digest')
             OR (table_name = 'platform_defaults' AND column_name IN ('config_version', 'default_model_id'))
             OR (table_name = 'platform_defaults' AND column_name = 'policy' AND data_type = 'jsonb')
             OR (table_name = 'platform_models' AND column_name IN ('id', 'token_ciphertext'))
             OR (table_name = 'agents' AND column_name IN ('selected_model_id', 'applied_config_version', 'config_sync_status',
                                                          'config_sync_at', 'config_sync_error'))
             OR (table_name = 'agent_attachments' AND column_name = 'expires_at')
             OR (table_name = 'oauth_states' AND column_name = 'link_user_id'))")" = 22 ]
    }
    if schema_current; then ok "schema up to date"
    elif fix "create the tables (sql/01_schema.sql, safe to re-run)" apply_schema; then
      if schema_current; then ok "schema applied"; else
        # CREATE TABLE IF NOT EXISTS leaves existing tables as they are (no migrations: pre-release).
        bad "the existing tables differ from sql/01_schema.sql"
        todo "run $SETUP_CMD again, answer n to keeping the database and y to deleting all its data"
        return 0
      fi
    elif [ "$CHECK_ONLY" = 1 ]; then DB_PENDING=1; fi
    if [ "$DB_PENDING" = 0 ]; then
      present="$(psql "$DB_URL" -qtAc "SELECT string_agg(table_name, ' ') FROM information_schema.tables WHERE table_schema = 'public'")"
      missing_tables=()
      for t in "${TABLES[@]}"; do [[ " $present " == *" $t "* ]] || missing_tables+=("$t"); done
      if [ "${#missing_tables[@]}" -eq 0 ]; then ok "all ${#TABLES[@]} tables present: ${TABLES[*]}"; else
        bad "missing tables: ${missing_tables[*]}"; todo "$ME reads why: psql \"\$DATABASE_URL\" -f Server/sql/01_schema.sql"; fi
    fi
  fi
}

step_admin() {
  section "ManagementConsole (Admin)"
  local db args=() waiting=()
  db="$(env_value DATABASE_URL)"
  if [ "$VENV_READY" != 1 ]; then waiting+=("Python environment"); fi
  if [ "$DB_PENDING" != 0 ]; then
    waiting+=("database setup")
  elif ! db_works "$db"; then
    bad "Admin account not checked: database connection failed"
    todo "check DATABASE_URL and the PostgreSQL service, then run $SETUP_CMD again"
    return 0
  fi
  if [ "${#waiting[@]}" -gt 0 ]; then
    local reason="${waiting[0]}${waiting[1]:+ and ${waiting[1]}}"
    if [ "$CHECK_ONLY" = 1 ]; then
      # The prerequisite steps already count these items in the summary.
      show_heading
      printf '  %s↻ PENDING%s: Admin account not checked; waiting for %s.\n' "$Y" "$N" "$reason"
    else
      bad "Admin setup blocked: $reason not ready"
    fi
    return 0
  fi
  if [ "$CHECK_ONLY" = 1 ]; then args+=(--check); fi
  if (cd "$SERVER_DIR" && DATABASE_URL="$db" "$VENV/bin/python" -m management "${args[@]}"); then
    ok "Admin account configured"
  elif [ "$CHECK_ONLY" = 1 ]; then
    pending "initialize Admin with ./init.sh in an interactive terminal"
  else
    bad "could not initialize Admin; run ./init.sh in an interactive terminal"
    return 0
  fi

  section "Hermes platform policy"
  if (cd "$SERVER_DIR" && DATABASE_URL="$db" "$VENV/bin/python" -m policy_setup "${args[@]}"); then
    ok "Hermes policy validated; edit at /ManagementConsole/"
  else
    bad "Hermes policy missing or invalid"
    todo "run ./init.sh interactively for first setup; edit published settings at /ManagementConsole/"
  fi
}

# Persist MODEL_CONFIG_KEY before publishing encrypted tokens. Load settings with the values collected
# above (real environment variables override Server/.env), then write them into Server/.env, but only
# when every check passed. Under --check: only the settings check, once nothing is left for ./init.sh.
step_write_env() {
  if [ "$CHECK_ONLY" = 1 ] && [ "$ENV_PENDING$DB_PENDING" != 00 ]; then
    return 0
  fi
  section "Server settings"
  if [ "$VENV_READY" != 1 ] || ! db_works "$(env_value DATABASE_URL)"; then
    info "the settings are checked once Server/.venv and the database work (see above)"
  elif out="$(
      if [ ! -f "$ENV_FILE" ]; then
        while read -r key; do
          export "$key=$(env_read "$key" "$SERVER_DIR/.env.example")"
        done < <(sed -n 's/^\([A-Z_][A-Z0-9_]*\)=.*/\1/p' "$SERVER_DIR/.env.example")
      fi
      for key in "${ENV_ORDER[@]}"; do export "$key=${ENV_STAGED[$key]}"; done
      cd "$SERVER_DIR" && "$VENV/bin/python" -c 'from config import load_settings; s = load_settings(); print(s.public_base_url, "|", s.container_image(), "|", s.agent_data_root)' 2>&1
    )"; then
    ok "settings load: $out"
  else
    bad "settings do not load: ${out##*$'\n'}"
    todo "$ME corrects that setting in Server/.env (see Server/.env.example), then runs ./init.sh again"
  fi
  [ "$CHECK_ONLY" = 0 ] || return 0
  if [ "$PROBLEMS" -gt 0 ]; then
    warn "Server/.env is not written: $PROBLEMS problem(s) above come first"
    if [ "${#ENV_ORDER[@]}" -gt 0 ]; then
      info "not saved yet: ${ENV_ORDER[*]} (made again on the next run; a database password is asked again or generated)"
    fi
    todo "fix each ✗ above (see its '→ to fix' line), then run ./init.sh again: it writes Server/.env and starts the service"
    return 0
  fi
  ensure_env_file
  local key
  for key in "${ENV_ORDER[@]}"; do env_set "$key" "${ENV_STAGED[$key]}"; done
  ok "Server/.env is complete and private (600)"
  info "Back up MODEL_CONFIG_KEY from Server/.env: without it, saved model tokens cannot be decrypted."
}

service_url() {
  local mode port scheme=http
  case "$1" in
    "$FRONT_UNIT") echo "https://127.0.0.1:443/" ;;
    "$ADMIN_UNIT") echo "http://127.0.0.1:8443/api/health" ;;
    "$UNIT_NAME")
      mode="$(env_value TLS_MODE)"; port="$(env_value PORT)"
      if [ "${mode:-off}" != off ]; then scheme=https; port="${port:-443}"; fi
      printf '%s://127.0.0.1:%s/api/health\n' "$scheme" "${port:-8080}" ;;
  esac
}

health_response() {
  local url="$1" response
  local -a options=(-fsk --noproxy '*' --max-time 3)
  if [ "$url" = "https://127.0.0.1:443/" ]; then
    [ "$(curl "${options[@]}" -o /dev/null -w '%{http_code}' "$url")" = 200 ]
  else
    response="$(curl "${options[@]}" "$url")" &&
      grep -qE '"status"[[:space:]]*:[[:space:]]*"ok"' <<<"$response"
  fi
}

service_healthy() {
  local unit="$1" url="$2" deadline=$((SECONDS + $3))
  local -a scope=(--user)
  if [ "$unit" = "$FRONT_UNIT" ]; then scope=(); fi
  while :; do
    if systemctl "${scope[@]}" is-active --quiet "$unit" && health_response "$url"; then return 0; fi
    if (( SECONDS >= deadline )); then return 1; fi
    sleep 1
  done
}

cmd_restart_service() {
  local url logs="journalctl --user" manager=(systemctl --user)
  if [ "$RESTART_UNIT" = "$FRONT_UNIT" ]; then manager=(sudo systemctl); logs=journalctl; fi
  url="$(service_url "$RESTART_UNIT")"
  section "Restart $RESTART_UNIT"
  if ! "${manager[@]}" restart "$RESTART_UNIT" || ! service_healthy "$RESTART_UNIT" "$url" 30; then
    die "$RESTART_UNIT restart or health check failed ($url). Run: $logs -u $RESTART_UNIT -n 50 --no-pager"
  fi
  ok "$RESTART_UNIT restarted; health check passed: $url"
}

user_unit() {
  local start="$VENV/bin/python server.py" description="Hermes multi-user management"
  if [ "$1" = "$ADMIN_UNIT" ]; then
    description="Tang Gou ManagementConsole"
    start="$VENV/bin/python -m uvicorn server:create_management_app --factory --host 127.0.0.1 --port 8443 --no-proxy-headers --no-access-log"
  fi
  cat <<EOF
[Unit]
Description=$description
Wants=podman.socket
# After podman-restart: at boot the server re-stops containers of paused agents that it revived.
After=podman.socket podman-restart.service postgresql.service

[Service]
WorkingDirectory=$SERVER_DIR
ExecStart=$start
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
EOF
}

front_unit() {
  local cert key
  cert="$(env_value TLS_CERT_FILE)"; key="$(env_value TLS_KEY_FILE)"
  [[ "$cert" =~ ^/[a-zA-Z0-9_./+-]+$ && "$key" =~ ^/[a-zA-Z0-9_./+-]+$ &&
     "$FRONT_DIR" =~ ^/[a-zA-Z0-9_./+-]+$ && "$ME" =~ ^[a-zA-Z_][a-zA-Z0-9_-]*$ ]] || return 1
  cat <<EOF
# Managed by multiusermgmt/init.sh
[Unit]
Description=Tang Gou BackendService
After=network.target

[Service]
Type=exec
User=$ME
WorkingDirectory=$FRONT_DIR
EnvironmentFile=/etc/backend-service/backend.env
LoadCredential=server.crt:$cert
LoadCredential=server.key:$key
Environment=TLS_CERT_FILE=%d/server.crt TLS_KEY_FILE=%d/server.key
ExecStart=$FRONT_DIR/.venv/bin/python -u $FRONT_DIR/server.py
AmbientCapabilities=CAP_NET_BIND_SERVICE
CapabilityBoundingSet=CAP_NET_BIND_SERVICE
NoNewPrivileges=yes
PrivateTmp=yes
UMask=0077
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
}

write_unit() {
  local path="$1" text="$2"
  if [[ "$path" == /etc/systemd/system/* ]]; then
    need_sudo && printf '%s\n' "$text" | sudo install -D -m 644 /dev/stdin "$path" &&
      sudo systemctl daemon-reload
  else
    mkdir -p "$(dirname "$path")" && printf '%s\n' "$text" > "$path" && systemctl --user daemon-reload
  fi
}

ensure_unit() {
  local path="$1" text="$2"
  if [ -f "$path" ] && [ "$(cat "$path")" = "$text" ]; then
    ok "unit configuration: $path"
  elif [ "$CHECK_ONLY" = 1 ]; then
    if [[ "$path" == /etc/systemd/system/* && "$SUDO_STATE" = no ]]; then
      bad "needs administrator access to write $path"
      todo "ask an administrator to install the BackendService unit configuration"
    else
      pending "write $path"
      info "↻ PENDING: setup will write $path"
    fi
  else
    fix "write $path" write_unit "$path" "$text" && ok "wrote $path" || true
  fi
}

setup_front() {
  local path="/etc/systemd/system/$FRONT_UNIT" text
  if { [ ! -e "$path" ] && ! systemctl cat "$FRONT_UNIT" >/dev/null 2>&1; } ||
     grep -qxF '# Managed by multiusermgmt/init.sh' "$path" 2>/dev/null; then
    if [ ! -f "$FRONT_DIR/server.py" ]; then
      bad "BackendService source missing: $FRONT_DIR/server.py"
      return 0
    fi
    if ! "$FRONT_DIR/.venv/bin/python" -c 'import uvicorn, fastapi, openai, longport, pyarrow' >/dev/null 2>&1; then
      fix "create BackendService virtualenv and install requirements" install_front_venv || true
    fi
    if [ ! -f /etc/backend-service/backend.env ] && ! sudo -n test -f /etc/backend-service/backend.env 2>/dev/null; then
      if [ "$CHECK_ONLY" = 1 ] && [ "$SUDO_STATE" != no ]; then
        pending "verify or create private BackendService environment file"
        info "↻ PENDING: setup will verify /etc/backend-service/backend.env with sudo"
      else
        fix --root "ensure private /etc/backend-service/backend.env exists" ensure_front_env || true
      fi
    fi
    if text="$(front_unit)"; then
      ensure_unit "$path" "$text"
    elif [ "$CHECK_ONLY" = 1 ] && [ "$TLS_MODE" = off ]; then
      pending "configure BackendService TLS and system unit"
    else
      bad "BackendService needs TLS certificate and key paths; check TLS_CERT_FILE and TLS_KEY_FILE"
    fi
  else
    ok "existing $FRONT_UNIT preserved (including credentials and environment)"
  fi
  if [[ "$(env_value PUBLIC_BASE_URL)" == *"$FRONT_PREFIX" ]]; then
    [[ "$PORT" =~ ^[0-9]{1,5}$ ]] || { bad "invalid upstream port"; return 0; }
    ensure_unit "$path.d/50-multiusermgmt.conf" "[Service]
Environment=AGENT_SERVICE_UPSTREAM=$SCHEME://127.0.0.1:$PORT"
  fi
}

ensure_front_env() {
  need_sudo || return 1
  sudo sh -ec '
    umask 077
    mkdir -p /etc/backend-service
    if [ ! -e /etc/backend-service/backend.env ]; then
      set -C
      token=$(openssl rand -hex 32)
      printf "VALID_TOKEN=%s\n" "$token" > /etc/backend-service/backend.env
    fi'
}

install_front_venv() {
  python3 -m venv "$FRONT_DIR/.venv" &&
    "$FRONT_DIR/.venv/bin/python" -m pip install -r "$FRONT_DIR/requirements.txt"
}

step_service() {
  local unit="$1" url logs="journalctl --user" timeout=30
  local -a scope=(--user) manager=(systemctl --user)
  section "Service ($unit)"
  if [ "$unit" = "$FRONT_UNIT" ]; then
    if [ ! -f "$FRONT_DIR/server.py" ] && ! systemctl cat "$unit" >/dev/null 2>&1 &&
       [[ "$(env_value PUBLIC_BASE_URL)" != *"$FRONT_PREFIX" ]]; then
      info "Standalone deployment: no BackendService installed"
      return 0
    fi
    scope=(); manager=(sudo systemctl); logs=journalctl
    if [ "$CHECK_ONLY" = 0 ] && [ "$PROBLEMS" -gt 0 ]; then
      warn "not configuring or restarting $unit: $PROBLEMS problem(s) above come first"
      return 0
    fi
    setup_front
  else
    [ "$USER_MANAGER" = 1 ] || return 0
    ensure_unit "$HOME/.config/systemd/user/$unit" "$(user_unit "$unit")"
  fi
  url="$(service_url "$unit")"
  if [ "$CHECK_ONLY" = 1 ]; then
    timeout=0
    if ! systemctl "${scope[@]}" is-enabled --quiet "$unit" 2>/dev/null; then
      pending "enable $unit"
      info "↻ PENDING: $unit not enabled at boot"
    fi
    if ! systemctl "${scope[@]}" is-active --quiet "$unit"; then
      if systemctl "${scope[@]}" is-failed --quiet "$unit"; then
        bad "$unit failed"
        todo "$logs -u $unit -n 50 --no-pager"
      else
        pending "start $unit"
        info "↻ PENDING: $unit not running; cannot check $url"
      fi
      return 0
    fi
  elif [ "$PROBLEMS" -gt 0 ]; then
    warn "not restarting $unit: $PROBLEMS problem(s) above come first"
    return 0
  elif ! "${manager[@]}" enable "$unit" || ! "${manager[@]}" restart "$unit"; then
    bad "could not enable or restart $unit"
    todo "$logs -u $unit -n 50 --no-pager"
    return 0
  fi
  if service_healthy "$unit" "$url" "$timeout"; then
    ok "$unit active; health check passed: $url"
  else
    bad "$unit unhealthy: $url"
    todo "$logs -u $unit -n 50 --no-pager"
    return 0
  fi
  if [ "$unit" = "$FRONT_UNIT" ] && [[ "$(env_value PUBLIC_BASE_URL)" == *"$FRONT_PREFIX" ]]; then
    local target prefix
    for target in "$UNIT_NAME" "$ADMIN_UNIT"; do
      systemctl --user is-active --quiet "$target" || continue
      prefix="$FRONT_PREFIX"
      if [ "$target" = "$ADMIN_UNIT" ]; then prefix=/ManagementConsole; fi
      if health_response "https://127.0.0.1:443$prefix/api/health"; then
        ok "BackendService forwards $prefix/ to $target"
      else
        bad "BackendService proxy failed: $prefix/api/health"
        todo "check $FRONT_UNIT upstream settings and $target"
      fi
    done
  fi
}

# Where the web service listens, for the summary of a successful setup: LISTEN_LINES.
listen_lines() {
  local port addr host ip
  LISTEN_LINES=("Listening (this host):" "  127.0.0.1:8443 (HTTP, ManagementConsole)")
  for port in "${PORTS[@]}"; do
    while read -r addr; do
      if [ -n "$addr" ]; then LISTEN_LINES+=("  $addr  ($SCHEME, $UNIT_NAME)"); fi
    done < <(ss -ltnH "sport = :$port" 2>/dev/null | awk '{print $4}' || true)
  done
  host="$(env_value HOST)"; host="${host:-0.0.0.0}"
  if [ "$host" = 0.0.0.0 ] || [ "$host" = "::" ]; then
    for ip in $(hostname -I 2>/dev/null || true); do
      if [[ "$ip" != *:* ]]; then LISTEN_LINES+=("  direct: $SCHEME://$ip:$PORT/"); fi
    done
  else
    LISTEN_LINES+=("  direct: $SCHEME://$host:$PORT/")
  fi
  LISTEN_LINES+=("Users open: $(env_value PUBLIC_BASE_URL)/")
  if [[ "$(env_value PUBLIC_BASE_URL)" == *"$FRONT_PREFIX" ]]; then
    local public; public="$(env_value PUBLIC_BASE_URL)"
    LISTEN_LINES+=("Admin: ${public%"$FRONT_PREFIX"}/ManagementConsole/")
    LISTEN_LINES+=("  (BackendService, $FRONT_UNIT, serves 443 and forwards $FRONT_PREFIX/ to port $PORT)")
  fi
}

step_slave_key() {
  section "Slave hosts"
  if [ -f "$SLAVE_KEY_DEFAULT" ]; then
    ok "SSH key for slave hosts: $SLAVE_KEY_DEFAULT"
  elif [ "$CHECK_ONLY" = 0 ]; then
    make_key() { mkdir -p "$HOME/.ssh"; chmod 700 "$HOME/.ssh"; ssh-keygen -q -t ed25519 -N '' -C "hermes-mum@$(hostname -s)" -f "$SLAVE_KEY_DEFAULT"; }
    fix "ssh-keygen -t ed25519 -f $SLAVE_KEY_DEFAULT" make_key && ok "created $SLAVE_KEY_DEFAULT" || true
  else
    info "no SSH key for slave hosts yet (./init.sh creates it when you want to add slaves; nothing is wrong)"
  fi
  HOSTS_FILE="$(env_get AGENT_HOSTS_FILE)"
  if [ -z "$HOSTS_FILE" ]; then
    info "single host: agents run on this machine only"
  elif [ "$VENV_READY" != 1 ]; then
    info "the hosts in Server/$HOSTS_FILE are checked once Server/.venv is ready (see above)"
  else
    info "checking every host through its Podman API (and SSH tunnel), as --add-slave did:"
    if probe_out="$(cd "$SERVER_DIR" && "$VENV/bin/python" hosts.py --probe-hosts 2>&1)"; then
      while read -r line; do ok "${line#ok }"; done <<<"$probe_out"
    else
      while read -r line; do
        case "$line" in
          "ok "*) ok "${line#ok }" ;;
          FAILED*) bad "${line#FAILED }" ;;
          *) bad "$line" ;;
        esac
      done <<<"$probe_out"
      todo "on the failing host, as $ME: ./init.sh --check --role slave shows what is missing there; Hermes must be the master's version at $(env_get HERMES_INSTALL_DIR). Then run ./init.sh --check here"
    fi
  fi
  if [ -f "$SLAVE_KEY_DEFAULT.pub" ]; then
    info "To add a slave host (another Ubuntu 24.04 machine with the same user and the same Hermes install path):"
    info "  1. on the slave, in multiusermgmt/:  ./init.sh --role slave --master-key '$(cat "$SLAVE_KEY_DEFAULT.pub")'"
    info "  2. here: run the ./init.sh --add-slave ... command the slave prints"
  fi
}

# ---------------------------------------------------------------------------------------------------
# Slave-only steps
# ---------------------------------------------------------------------------------------------------
step_sshd() {
  section "SSH server (the master's way in)"
  if systemctl is-active --quiet ssh.socket 2>/dev/null || systemctl is-active --quiet ssh 2>/dev/null; then
    ok "sshd is running"
  else
    start_ssh() { need_sudo || return 1; sudo systemctl enable --now ssh; }
    fix --root "sudo systemctl enable --now ssh" start_ssh && ok "sshd started" || true
  fi
  SSH_PORT=22
  CURRENT_STEP="sudo sshd -T (read the effective sshd settings)"
  if ! need_sudo; then
    warn "could not read the sshd and ufw settings (needs sudo)"
    todo "an administrator checks that sshd allows AllowStreamLocalForwarding for $ME and that the SSH port is open"
    return 0
  fi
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
    fix --root "allow Unix socket forwarding for $ME (/etc/ssh/sshd_config.d/50-hermes-mum.conf)" allow_streamlocal \
      && ok "sshd now allows it" || true
  fi
  if command -v ufw >/dev/null && grep -q 'Status: active' <<<"$(sudo ufw status 2>/dev/null || true)"; then
    if grep -qE "^($SSH_PORT(/tcp)?|OpenSSH)[[:space:]]+ALLOW" <<<"$(sudo ufw status)"; then ok "ufw allows SSH ($SSH_PORT/tcp)"
    else
      open_ssh() { need_sudo || return 1; sudo ufw allow "$SSH_PORT/tcp" comment 'hermes-mum master' >/dev/null; }
      fix --root "sudo ufw allow $SSH_PORT/tcp" open_ssh && ok "ufw now allows $SSH_PORT/tcp" || true
    fi
  else
    ok "no active ufw firewall in the way"
  fi
}

step_master_key() {
  section "The master's key"
  AUTH_KEYS="$HOME/.ssh/authorized_keys"
  if [ -z "$MASTER_KEY" ]; then
    if grep -q 'hermes-mum' "$AUTH_KEYS" 2>/dev/null; then ok "a hermes-mum master key is in $AUTH_KEYS"
    else
      bad "no master key in $AUTH_KEYS"
      todo "$ME runs on this slave: ./init.sh --role slave --master-key '<the line ./init.sh printed on the master>'"
    fi
    return 0
  fi
  read -r _ key_blob _ <<<"$MASTER_KEY"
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
}

# ---------------------------------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------------------------------
storage_advice() {
  local gib="$1" free size reserve
  read -r free size reserve < <(python3 -I "$SERVER_DIR/quota_setup.py" recommend "$gib") ||
    { bad "cannot determine free space for isolated storage"; return 0; }
  warn "Use a dedicated agent data filesystem with prjquota,noexec,nosuid,nodev (user quota and upload isolation)."
  info "Image storage: $free GiB available; keep at least $reserve GiB free for the host."
  if [ "$size" = 0 ]; then
    info "No suitable image size for $gib GiB per user with this reserve; provide more space or a separate data filesystem."
  elif [ -d "$DATA_ROOT/users" ] && [ -n "$(find "$DATA_ROOT/users" -mindepth 1 -print -quit)" ]; then
    info "Existing user data detected; do not switch storage in place. Set up isolated storage on a fresh deployment."
  else
    info "Use the same user limit on every host: $SETUP_CMD --enable-loop-quota $size $gib"
    info "This reserves $size GiB for all agents and limits each user to $gib GiB. No changes without confirmation."
    if [ "$CHECK_ONLY" = 1 ] && [ "$SUDO_STATE" != no ] && [ -z "$DATA_ROOT_ARG" ]; then
      pending "confirm isolated storage"
      return 0
    fi
    if [ "$CHECK_ONLY" = 0 ] && [ "$INTERACTIVE" = 1 ] && [ "$PROBLEMS" = 0 ] && [ -z "$DATA_ROOT_ARG" ]; then
      LOOP_GIB="$size"
      QUOTA_GIB="$gib"
      configure_loop
      return 0
    fi
  fi
  bad "isolated storage is required; configure loop storage or use a protected ext4 data mount"
}

isolation_ready() {
  cmp -s "$SERVER_DIR/isolation.py" "$QUOTA_HELPER" &&
    systemctl is-enabled --quiet tanggou-isolation.socket &&
    systemctl is-enabled --quiet tanggou-isolation.service &&
    systemctl is-active --quiet tanggou-isolation.socket &&
    systemctl is-active --quiet tanggou-isolation.service &&
    python3 -I "$SERVER_DIR/isolation_client.py" "$DATA_ROOT" "$QUOTA_GIB"
}

step_quota() {
  section "Host isolation: storage, container limits and network"
  QUOTA_GIB="$(env_value AGENT_PROJECT_QUOTA_GIB)"
  if [ "${QUOTA_GIB:-0}" = 0 ]; then QUOTA_GIB=5; fi
  if ! valid_gib "$QUOTA_GIB"; then
    bad "invalid AGENT_PROJECT_QUOTA_GIB: expected 1–65536 GiB"
    return 0
  fi
  if [ "$DATA_ROOT" = "$LOOP_ROOT" ] && ! mountpoint -q "${LOOP_ROOT%/data}"; then
    if findmnt --fstab -n -M "${LOOP_ROOT%/data}" >/dev/null; then
      bad "configured loop storage is not mounted at ${LOOP_ROOT%/data}; check the image and restore the mount"
    elif [ -n "$DATA_ROOT_ARG" ]; then
      bad "$LOOP_ROOT is not mounted; run ./init.sh --enable-loop-quota TOTAL_GiB $QUOTA_GIB --role slave"
    else
      storage_advice "$QUOTA_GIB"
    fi
    return 0
  fi
  if ! findmnt -n -t ext4 -O prjquota,noexec,nosuid,nodev -T "$DATA_ROOT" >/dev/null; then
    if [ "$DATA_ROOT" = "$LOOP_ROOT" ] || [ -n "$DATA_ROOT_ARG" ]; then
      bad "$DATA_ROOT requires a mounted ext4 filesystem with prjquota,noexec,nosuid,nodev"
    else
      storage_advice "$QUOTA_GIB"
    fi
    return 0
  fi
  if ! isolation_ready || [ "$(env_value AGENT_PROJECT_QUOTA_GIB)" != "$QUOTA_GIB" ]; then
    if [ "$CHECK_ONLY" = 1 ] || [ "$PROBLEMS" != 0 ]; then
      bad "host isolation not ready; run $SETUP_CMD to configure this host"
      return 0
    fi
    CURRENT_STEP="install host isolation service"
    need_sudo || die "administrator required"
    install_quota
  fi
  ok "isolation service active; $QUOTA_GIB GiB per user, 10 Mbps each direction"
}

quota_settings() {
  local saved
  section "Local ext4 project quotas"
  saved="$(env_value AGENT_PROJECT_QUOTA_GIB)"
  [ "${saved:-0}" != 0 ] || saved=5
  QUOTA_GIB="${QUOTA_GIB:-$saved}"
  valid_gib "$QUOTA_GIB" || die "invalid AGENT_PROJECT_QUOTA_GIB: expected 1–65536 GiB"
  resolve_data_root
  if [ "$COMMAND" = enable-loop-quota ] && [ "$DATA_ROOT" = "$LOOP_ROOT" ]; then return 0; fi
  [ -d "$DATA_ROOT" ] && [ -O "$DATA_ROOT" ] && [ "$(realpath "$DATA_ROOT")" = "$DATA_ROOT" ] ||
    die "run ./init.sh first; AGENT_DATA_ROOT must be an existing absolute directory owned by $ME"
}

check_loop_source() {
  local entry
  [ "$DATA_ROOT" != "$LOOP_ROOT" ] || return 0
  if [ -e "$DATA_ROOT/users" ] || [ -L "$DATA_ROOT/users" ]; then
    [ -d "$DATA_ROOT/users" ] && [ ! -L "$DATA_ROOT/users" ] &&
      entry="$(find "$DATA_ROOT/users" -mindepth 1 -print -quit)" && [ -z "$entry" ] ||
      die "existing user data in $DATA_ROOT/users; refusing to switch storage (no migration)"
  fi
}

cmd_enable_loop_quota() {
  quota_settings
  configure_loop
  finish "loop storage ready: $LOOP_GIB GiB, $QUOTA_GIB GiB per user at $DATA_ROOT"
}

check_storage_service() {
  local state unit
  [ "$ROLE" = master ] || return 0
  for unit in "$UNIT_NAME" "$ADMIN_UNIT"; do
    [ -f "$HOME/.config/systemd/user/$unit" ] || continue
    state="$(systemctl --user show -p SubState --value "$unit")" ||
      die "cannot determine $unit state; check systemctl --user status $unit"
    case "$state" in
      dead|failed) continue ;;
      auto-restart)
        if [ "${1:-}" != recheck ]; then warn "$unit is retrying a failed start; quota setup will not manage it"; fi ;;
      *) die "$unit is ${state:-unknown}; before changing storage run: systemctl --user stop $UNIT_NAME $ADMIN_UNIT" ;;
    esac
  done
}

configure_loop() {
  check_storage_service
  check_loop_source
  if [ -z "$LOOP_GIB" ]; then
    CURRENT_STEP="inspect loop storage"
    need_sudo || die "administrator required"
    LOOP_GIB="$(sudo /usr/bin/python3 -I "$SERVER_DIR/quota_setup.py" image-size)" ||
      die "cannot determine loop image size"
  fi
  valid_gib "$LOOP_GIB" && (( LOOP_GIB > QUOTA_GIB )) ||
    usage_error "expected USER_GiB < TOTAL_GiB <= 65536"
  info "Reserve $LOOP_GIB GiB at /var/lib/tanggou-storage/agents.ext4; limit each user to $QUOTA_GIB GiB."
  info "Mount at /srv/tanggou-agents with prjquota,noexec,nosuid,nodev; back up and update /etc/fstab."
  info "Switch AGENT_DATA_ROOT to $LOOP_ROOT."
  info "No existing partition or image will be formatted."
  [ "$(ask 'Type ENABLE to confirm' no)" = ENABLE ] || die "loop setup cancelled"
  CURRENT_STEP="configure loop storage"
  need_sudo || die "administrator required"
  if [ "$DATA_ROOT" = "$LOOP_ROOT" ] && { mountpoint -q "${LOOP_ROOT%/data}" || findmnt --fstab -n -M "${LOOP_ROOT%/data}" >/dev/null; }; then
    sudo test -f /var/lib/tanggou-storage/agents.ext4 || die "configured loop image missing; restore it from backup"
  fi
  sudo apt-get install -y quota nftables e2fsprogs util-linux
  sudo /usr/bin/python3 -I "$SERVER_DIR/quota_setup.py" loop "$MY_UID" "$LOOP_GIB" "$QUOTA_GIB"
  sudo systemctl daemon-reload
  check_storage_service recheck
  check_loop_source
  DATA_ROOT="$LOOP_ROOT"
  install_quota
}

cmd_enable_quota() {
  local device mount options features source persistent
  quota_settings
  [ "$DATA_ROOT" != "$LOOP_ROOT" ] || die "use --enable-loop-quota TOTAL_GiB USER_GiB for the loop image"
  check_storage_service
  [ "$(findmnt -n -o FSTYPE -T "$DATA_ROOT")" = ext4 ] || die "AGENT_DATA_ROOT requires ext4"
  device="$(findmnt -n -o SOURCE -T "$DATA_ROOT")"
  mount="$(findmnt -n -o TARGET -T "$DATA_ROOT")"
  options="$(findmnt -n -o OPTIONS -T "$DATA_ROOT")"
  [ "$mount" != / ] && findmnt -n -O noexec,nosuid,nodev -T "$DATA_ROOT" >/dev/null ||
    die "use a dedicated noexec,nosuid,nodev mount or --enable-loop-quota; never apply these flags to /"
  [ -b "$device" ] || die "expected a local block device, got $device"
  info "$DATA_ROOT: $device mounted at $mount ($options)"
  CURRENT_STEP="enable project quotas"
  need_sudo || die "administrator required"
  sudo apt-get install -y quota nftables e2fsprogs
  features="$(sudo env LC_ALL=C tune2fs -l "$device" | sed -n 's/^Filesystem features: *//p')"
  if [[ " $features " != *" project "* || " $features " != *" quota "* ]]; then
    info "Back up first. In rescue mode, verify the device and unmount it before maintenance:"
    info "  e2fsck -f $device"
    info "  tune2fs -O project,quota -Q prjquota $device"
    info "  e2fsck -f $device"
    die "Missing ext4 features. Do NOT run these on a mounted filesystem. Boot normally and rerun --enable-quota $QUOTA_GIB."
  fi
  if ! sudo env LC_ALL=C tune2fs -l "$device" | grep -E '^Project quota inode: +[1-9]' >/dev/null; then
    die "Missing project quota inode. Back up and use tune2fs -Q prjquota on the unmounted device in rescue mode, then rerun."
  fi
  source="$(findmnt --fstab --evaluate -n -o SOURCE --mountpoint "$mount" || true)"
  [ -b "$source" ] && [ "$(realpath "$source")" = "$(realpath "$device")" ] ||
    die "fstab does not uniquely match the live ext4 mount; verify it manually"
  persistent="$(findmnt --fstab -n -o OPTIONS --mountpoint "$mount")"
  if [[ ",$persistent," != *,prjquota,* ]]; then
    info "Append prjquota to the $mount ext4 entry in /etc/fstab (with backup and validation)."
    [ "$(ask 'Type ENABLE to confirm' no)" = ENABLE ] || die "fstab unchanged"
    sudo /usr/bin/python3 -I "$SERVER_DIR/quota_setup.py" fstab "$mount"
    sudo systemctl daemon-reload
  fi
  [[ ",$options," == *,prjquota,* ]] ||
    die "Schedule a reboot and rerun ./init.sh --enable-quota $QUOTA_GIB; quota is not active yet"
  check_storage_service recheck
  install_quota
  finish "local user quota enabled: $QUOTA_GIB GiB"
}

install_quota() {
  findmnt -n -t ext4 -O prjquota,noexec,nosuid,nodev -T "$DATA_ROOT" >/dev/null ||
    die "use a protected ext4 data mount with prjquota,noexec,nosuid,nodev; do not apply these flags to /"
  sudo install -d -o root -g root -m 700 /var/lib/tanggou-projects
  sudo install -D -o root -g root -m 644 "$SERVER_DIR/isolation.py" "$QUOTA_HELPER"
  sudo /usr/bin/python3 -I "$SERVER_DIR/quota_setup.py" policy "$DATA_ROOT" "$MY_UID" "$QUOTA_GIB"
  sudo systemctl daemon-reload
  sudo systemctl enable tanggou-isolation.socket tanggou-isolation.service
  sudo systemctl restart tanggou-isolation.socket tanggou-isolation.service
  isolation_ready || die "host isolation failed; see sudo journalctl -u tanggou-isolation.service -n 50"
  if [ "$COMMAND" = setup ] && [ "$ROLE" = master ]; then
    env_stage AGENT_PROJECT_QUOTA_GIB "$QUOTA_GIB"
    env_stage AGENT_DATA_ROOT "$DATA_ROOT"
  else
    ensure_env_file
    env_set AGENT_PROJECT_QUOTA_GIB "$QUOTA_GIB"
    env_set AGENT_DATA_ROOT "$DATA_ROOT"
  fi
}

resolve_data_root() {
  DATA_ROOT="${DATA_ROOT_ARG:-$(env_value AGENT_DATA_ROOT)}"
  DATA_ROOT="${DATA_ROOT:-$LOOP_ROOT}"
  DATA_ROOT="${DATA_ROOT/#\~/$HOME}"
}

cmd_setup_master() {
  info "Master $COMMAND: system dependencies, application settings and service health."
  if [ "$SUDO_STATE" != no ]; then
    warn "$ME can use sudo. Web users run arbitrary commands in their agents; a container escape would get $ME's rights. Fine for testing; for production use a dedicated user without sudo."
  fi
  step_os
  step_packages
  step_rootless
  step_podman
  step_hermes
  step_base_image
  step_postgres_server
  step_venv
  step_env
  resolve_data_root
  step_data_root
  step_quota
  step_tls
  step_smtp
  step_ports
  step_database
  step_write_env
  if [ "$CHECK_ONLY" = 1 ] || [ "$PROBLEMS" = 0 ]; then step_admin; fi
  step_service "$UNIT_NAME"
  step_service "$ADMIN_UNIT"
  step_service "$FRONT_UNIT"
  step_slave_key
  if [ "$CHECK_ONLY" = 1 ]; then finish; fi
  listen_lines
  finish "master ready. Open $(env_value PUBLIC_BASE_URL)/ in a browser" \
    "${LISTEN_LINES[@]}" \
    "Logs: journalctl --user -u $UNIT_NAME -u $ADMIN_UNIT -f; journalctl -u $FRONT_UNIT -f" \
    "Hosts: (cd Server && .venv/bin/python hosts.py)    Agents and data: hosts.py --list-agents"
}

cmd_setup_slave() {
  info "Slave $COMMAND: Podman, agent storage and SSH access."
  step_os
  step_packages
  step_rootless
  step_podman
  step_base_image
  resolve_data_root
  step_data_root
  step_quota
  step_sshd
  step_master_key
  if [ "$CHECK_ONLY" = 1 ]; then finish; fi
  ADDR="$(hostname -I 2>/dev/null | awk '{print $1}')"
  NAME="$(hostname -s | tr '[:upper:]_' '[:lower:]-' | tr -cd 'a-z0-9-' | cut -c1-32)"
  PORT_PART=""; [ "$SSH_PORT" = 22 ] || PORT_PART=":$SSH_PORT"
  MEM_GIB="$(awk '/MemTotal/ {printf "%.1f", $2 / 1048576}' /proc/meminfo)"
  finish "slave ready" \
    "This host: $ADDR, $(nproc) CPUs, $MEM_GIB GiB. Its host key fingerprints (the master will ask):" \
    "  $(ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub 2>/dev/null || echo 'ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub')" \
    "Hermes: install the master's Hermes version at the master's HERMES_INSTALL_DIR path; --add-slave checks it." \
    "Now run on the master (in multiusermgmt/):" \
    "  ./init.sh --add-slave ${NAME:-node} ssh://$ME@$ADDR$PORT_PART$XDG_RUNTIME_DIR/podman/podman.sock --data-root $(printf '%q' "$DATA_ROOT")"
}

cmd_add_slave() {
  section "Add slave host '$ADD_SLAVE_NAME'"
  [ -x "$VENV/bin/python" ] && [ -f "$ENV_FILE" ] || die "set up the master first: ./init.sh"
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
      warn "not interactive: trusting the host key without a fingerprint check"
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
    restart_service_if_running "new agents may now be placed on '$ADD_SLAVE_NAME'"
    (cd "$SERVER_DIR" && "$VENV/bin/python" hosts.py) || true
  else
    bad "slave '$ADD_SLAVE_NAME' was not added (see above); fix it on the slave and run this again"
  fi
  finish "slave added" "Status of all hosts: (cd Server && .venv/bin/python hosts.py)"
}

cmd_set_hermes_dir() {
  section "Hermes install for the agents"
  [ -d "$HERMES_DIR_ARG" ] || die "no such directory: $HERMES_DIR_ARG"
  local dir old
  dir="$(cd "$HERMES_DIR_ARG" && pwd)"
  if ! check_hermes_install "$dir"; then finish "Hermes install not usable"; fi
  old="$(env_get HERMES_INSTALL_DIR)"
  if [ "$old" = "$dir" ]; then
    ok "Server/.env already uses $dir"
  else
    ensure_env_file
    env_set HERMES_INSTALL_DIR "$dir"
    ok "HERMES_INSTALL_DIR=$dir (was: ${old:-not set})"
    if [ -n "$old" ]; then
      info "existing agent containers keep $old until they are recreated; keep it installed until then"
    fi
    restart_service_if_running "new agents use $dir"
  fi
  finish "Hermes install set" "Every slave needs the same Hermes version at $dir."
}

cmd_build_base_image() {
  step_os
  section "Agent base image"
  check_podman_version
  # A failed rebuild keeps the old image: podman import only retags on success.
  fix "rebuild $BASE_IMAGE on this machine (debootstrap + podman import)" build_base_image && ok "built $BASE_IMAGE" || true
  test_base_image
  finish "base image rebuilt" \
    "Existing agent containers keep the old image until they are recreated (e.g. a model configuration change)."
}

step_user
case "$COMMAND" in
  setup|check)      if [ "$ROLE" = slave ]; then cmd_setup_slave; else cmd_setup_master; fi ;;
  restart-service)  cmd_restart_service ;;
  add-slave)        cmd_add_slave ;;
  set-hermes-dir)   cmd_set_hermes_dir ;;
  build-base-image) cmd_build_base_image ;;
  enable-quota)     cmd_enable_quota ;;
  enable-loop-quota) cmd_enable_loop_quota ;;
esac
