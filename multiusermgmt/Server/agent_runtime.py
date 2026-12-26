"""Podman operations for the Hermes Agent containers (podman-py, talking to the Podman API socket).

One container per web user, one Hermes profile per agent. Each user's container runs ``hermes gateway
run`` with its data directory at ``/opt/data`` (the Hermes root, ``HERMES_HOME``) and
``gateway.multiplex_profiles`` on, so that one gateway serves every profile under
``/opt/data/profiles/``. Each of the user's agents is the profile ``agent-<12 hex digits of its id>``
there: its own config.yaml (model, settings), .env (model token), SOUL.md, memories, skills and
sessions. The container is shared, so files and resources are not isolated between one user's agents;
different users are isolated by their containers.

A profile is created and configured inside the running container (``PROFILE_SCRIPT`` through ``podman
exec``): changing an agent's model or settings never restarts the container or touches the user's other
agents. The web console is Hermes' own command-line chat on a pseudo-terminal (``podman exec -t``), kept by
the server across browser reconnects (terminal_sessions.py).

Containers can be spread over several machines (``Settings.hosts()``); every call names the host the
container lives on. Remote hosts are reached through one long-lived SSH tunnel each (``SshTunnel``),
which forwards that host's rootless Podman socket to a local socket.

Two ways to provide Hermes in the container:

* image mode (default): the Hermes Agent image; its init drops privileges to its ``hermes`` user.
* host-install mode (``HERMES_INSTALL_DIR``): a plain base image plus the service user's own Hermes
  install mounted read-only (``host_install``). The container uses ``--userns=keep-id``, so Hermes runs
  with the service user's uid and the user's files belong to that user on the host.

The shared policy and per-container user data live separately on each host:

    <data root>/managed/                                                read-only at /etc/hermes/managed
    <data root>/users/<user id>/containers/<container id>/container.json   whose it is, which container
    <data root>/users/<user id>/containers/<container id>/hermes-home/     bind-mounted as /opt/data

It is created and deleted by a short-lived helper container through the same Podman API (so remote
hosts need no other access, and files owned by the container's subordinate uids can be removed).

Every method is blocking; call it from a worker thread.
"""

from __future__ import annotations

import base64
import codecs
import hashlib
import io
import json
import logging
import os
import re
import socket
import subprocess
import tarfile
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Protocol
from urllib.parse import urlsplit

import requests
import urllib3
from podman import PodmanClient
from podman.api import stream_frames
from podman.errors import APIError, NotFound, PodmanError

import host_install
import isolation_client
from isolation import private_relay
from config import LOCAL_HOST, HostConfig, Settings

logger = logging.getLogger(__name__)

LABEL_MANAGED = "io.hermes.multiusermgmt.managed"
LABEL_OWNER = "io.hermes.multiusermgmt.owner"
LABEL_CONTAINER = "io.hermes.multiusermgmt.container"
AGENT_DATA_DIR = host_install.AGENT_DATA_DIR
MANAGED_DIR = "/etc/hermes/managed"
RELAY_DIR = "/etc/tanggou-relay"
MAX_PROFILE_FILE_MIB = 100
HERMES_SESSION_TITLE = "web-console"
# Time the supervised gateway gets to shut down cleanly before Podman kills it.
STOP_TIMEOUT_SECONDS = 20
# Profile commands: creating one installs the bundled skills, which takes a while.
PROFILE_SCRIPT_TIMEOUT_SECONDS = 300
CPU_PERIOD_US = 100_000

# The container's main program (in image mode main-wrapper.sh drops it to the hermes user). The gateway
# decides at boot whether it serves every profile; an explicit setting is used as is, so a user whose
# first agent is being created gets a gateway that also picks up the profiles added later.
BOOT_SCRIPT = """\
for file in config.yaml .env; do
  test -s "$HERMES_MANAGED_DIR/$file" && test -r "$HERMES_MANAGED_DIR/$file" || {
    echo "[multiusermgmt] missing global policy: $file" >&2; exit 1; }
done
if [ -n "${MUM_HERMES_LAUNCHER:-}" ]; then
  # Podman can restart containers before the host has re-applied network rules.
  start=$(awk '{print $22}' /proc/1/stat) || exit 1
  net=$(stat -Lc %i /proc/1/ns/net) || exit 1
  until [ "$(cat /etc/tanggou-gate/ready 2>/dev/null)" = "$start:$net" ]; do sleep 1; done
  set -- /bin/sh -c "$MUM_HERMES_LAUNCHER" hermes
else
  set -- hermes
fi
"$@" config set gateway.multiplex_profiles true </dev/null >/dev/null \\
  || echo "[multiusermgmt] could not enable gateway.multiplex_profiles" >&2
exec "$@" gateway run
"""

# Runs through ``podman exec`` in a user's running container (``PodmanRuntime.configure_profile``): creates
# the agent's profile if it is missing, then makes its model, managed settings and SOUL.md match the
# environment. Values arrive only as environment variables and are always quoted: user input is never part
# of the script text. Tokens never reach the output. Exit 1: the profile could not be created; exit 2: it
# exists but something listed on stderr was not applied.
PROFILE_SCRIPT = """\
set -u
if [ -n "${MUM_POLICY_VERSION:-}" ]; then
  test -s "$HERMES_MANAGED_DIR/config.yaml" &&
    grep -Fxq "TANGGOU_POLICY_VERSION=$MUM_POLICY_VERSION" "$HERMES_MANAGED_DIR/.env" || {
      echo "[multiusermgmt] host policy not synchronized" >&2; exit 1; }
fi
P="$MUM_PROFILE"
home="${HERMES_HOME:-/opt/data}/profiles/$P"
if [ -n "${MUM_HERMES_LAUNCHER:-}" ]; then
  hermes() { sh -c "$MUM_HERMES_LAUNCHER" hermes "$@"; }
fi
failed=""
warn() { echo "[multiusermgmt] profile $P: could not apply $1" >&2; failed="$failed $1"; }
hp() { hermes -p "$P" "$@" </dev/null >/dev/null; }
unset_key() {
  reason=$(hp config unset "$1" 2>&1) || {
    case "$reason" in
      *"Config key not set: $1") ;;
      *) warn "$1"; return 1 ;;
    esac
  }
}
if [ ! -e "$home/config.yaml" ] && [ ! -e "$home/SOUL.md" ]; then
  hermes profile create "$P" --no-alias --no-credentials </dev/null >/dev/null || {
    echo "[multiusermgmt] could not create profile $P" >&2; exit 1; }
  # A 2 GiB quota immediately trips Hermes' absolute low-space prompt. Keep history by default.
  hp config set sessions.auto_prune false || warn sessions.auto_prune
  hp config set terminal.cwd "$home/exports" || warn terminal.cwd
fi
mkdir -p "$home/exports" && [ ! -L "$home/exports" ] || {
  echo "[multiusermgmt] invalid exports directory" >&2; exit 1; }
# A paused agent's profile is parked (PARK_SCRIPT); the gateway serves it again on its next rescan.
rm -f "$home/gateway.parked" || warn gateway.parked
marker="$home/.multiusermgmt-model"
if [ -n "${MUM_MODEL_NAME:-}" ]; then
  hp config set model.default "$MUM_MODEL_NAME" || warn model.default
  touch "$marker" || warn model-marker
elif [ -f "$marker" ]; then
  unset_key model.default
  if [ -z "$failed" ]; then rm -f "$marker" || warn model-marker; fi
fi

settings_marker="$home/.multiusermgmt-settings"
remaining=""
keys=$(printf '%s\\n' "${MUM_CONFIG_SET:-}" | sed -n 's/=.*//p')
if [ -f "$settings_marker" ]; then
  while IFS= read -r key; do
    [ -n "$key" ] || continue
    if ! printf '%s\\n' "$keys" | grep -qxF -- "$key"; then
      unset_key "$key" || remaining="$remaining$key
"
    fi
  done < "$settings_marker" || { warn settings-marker; exit 2; }
fi
while IFS= read -r line; do
  [ -n "$line" ] || continue
  hp config set "${line%%=*}" "${line#*=}" || warn "${line%%=*}"
done <<EOF
${MUM_CONFIG_SET:-}
EOF
if [ -n "$remaining$keys" ]; then
  printf '%s%s\\n' "$remaining" "$keys" > "$settings_marker" || warn settings-marker
else
  rm -f "$settings_marker" || warn settings-marker
fi

soul_marker="$home/.multiusermgmt-soul"
soul_orig="$home/.multiusermgmt-soul.orig"
if [ -n "${MUM_SOUL+set}" ]; then
  if [ ! -f "$soul_marker" ] && [ -f "$home/SOUL.md" ]; then
    cp "$home/SOUL.md" "$soul_orig" || { warn SOUL.md; exit 2; }
  fi
  touch "$soul_marker" && printf '%s\\n' "$MUM_SOUL" > "$home/SOUL.md" || warn SOUL.md
elif [ -f "$soul_marker" ]; then
  if [ -f "$soul_orig" ]; then mv "$soul_orig" "$home/SOUL.md" || { warn SOUL.md; exit 2; }; fi
  rm -f "$soul_marker" || warn soul-marker
fi
[ -z "$failed" ] || exit 2
"""

# Deletes an agent's profile (``hermes profile delete`` tells the gateway to stop serving it first).
DELETE_PROFILE_SCRIPT = """\
set -u
P="$MUM_PROFILE"
home="${HERMES_HOME:-/opt/data}/profiles/$P"
if [ -n "${MUM_HERMES_LAUNCHER:-}" ]; then
  hermes() { sh -c "$MUM_HERMES_LAUNCHER" hermes "$@"; }
fi
if [ -e "$home" ]; then
  hermes profile delete "$P" --yes </dev/null >/dev/null || rm -rf "$home"
fi
[ ! -e "$home" ]
"""

# Pauses an agent while the user's container keeps running for other agents: Hermes' ``gateway.parked``
# marker keeps the gateway from serving the profile (its cron jobs and bots stop), now and after restarts;
# ``gateway stop --yes`` also unserves it at once, interrupting its running turn.
PARK_SCRIPT = """\
set -u
P="$MUM_PROFILE"
home="${HERMES_HOME:-/opt/data}/profiles/$P"
if [ -n "${MUM_HERMES_LAUNCHER:-}" ]; then
  hermes() { sh -c "$MUM_HERMES_LAUNCHER" hermes "$@"; }
fi
[ -d "$home" ] || exit 0
: > "$home/gateway.parked" || exit 1
hermes -p "$P" gateway stop --yes </dev/null >/dev/null 2>&1 || true
[ -e "$home/gateway.parked" ]
"""

# Writes an agent's connectors (connectors.profile_files) into its profile; values arrive as environment
# variables only. MUM_RESET names state files (in the profile) to remove.
CONNECTORS_SCRIPT = """\
set -eu
home="${HERMES_HOME:-/opt/data}/profiles/$MUM_PROFILE"
[ -d "$home" ] || { echo "[multiusermgmt] profile $MUM_PROFILE missing" >&2; exit 1; }
skill_dir="$home/skills/tanggou/tanggou-connectors"
umask 077
printf '%s\\n' "${MUM_RESET:-}" | while IFS= read -r f; do
  case "$f" in ""|*/*|.*) ;; *) rm -f "$home/$f" ;; esac
done
if [ -n "${MUM_CONNECTORS:-}" ]; then
  printf '%s\\n' "$MUM_CONNECTORS" > "$home/connectors.json.tmp" && mv "$home/connectors.json.tmp" "$home/connectors.json"
  mkdir -p "$skill_dir"
  printf '%s\\n' "$MUM_SKILL" > "$skill_dir/SKILL.md"
else
  rm -f "$home/connectors.json"
  rm -rf "$skill_dir"
fi
"""


class RuntimeUnavailable(RuntimeError):
    """The Podman service could not be reached or refused the request."""


class IsolationUnavailable(RuntimeUnavailable):
    """Host policy is missing or does not cover the running container."""


class ContainerMissing(RuntimeUnavailable):
    """The user's container no longer exists."""


class ProfileError(RuntimeError):
    """A profile command ran but failed; the message is its stderr (never a secret)."""

    def __init__(self, message: str, *, created: bool) -> None:
        super().__init__(message)
        self.created = created  # the profile exists (only some settings were not applied)


@dataclass(frozen=True)
class RuntimePolicy:
    memory_mb: int = 2048
    cpus: float = 1.0
    pids: int = 512
    timeout: int = 900


@dataclass(frozen=True)
class ContainerSpec:
    """One web user's container: where it runs and where its data lives."""

    container_id: str      # this platform's id of the container (user_containers.id), not Podman's
    owner_id: str
    container_name: str
    image: str
    host: str = LOCAL_HOST
    data_dir: str = ""     # host path mounted as /opt/data (container_data_dir)
    policy: RuntimePolicy = RuntimePolicy()

    @property
    def relay_dir(self) -> str:
        data_root_of(self)
        return str(PurePosixPath(self.data_dir).parent / "relay")


HELPER_ROOT = "/agent-data"
IMAGE_HERMES_UID = 10000  # the Hermes image's ``hermes`` user (Dockerfile: useradd -u 10000)


def profile_name(agent_id: str | uuid.UUID) -> str:
    """The agent's Hermes profile: a valid profile id (lowercase, digits, '-'), unique within its container."""
    return f"agent-{uuid.UUID(str(agent_id)).hex[:12]}"


def container_relative_dir(owner_id: str, container_id: str) -> str:
    """``users/<user id>/containers/<container id>``; both must be UUIDs, so the path cannot leave the root."""
    return f"users/{uuid.UUID(owner_id)}/containers/{uuid.UUID(container_id)}"


def container_data_dir(data_root: str, owner_id: str, container_id: str) -> str:
    return f"{data_root.rstrip('/')}/{container_relative_dir(owner_id, container_id)}/hermes-home"


def data_root_of(spec: ContainerSpec) -> str:
    """The data root a stored ``data_dir`` was created under (it may differ from today's setting)."""
    suffix = f"/{container_relative_dir(spec.owner_id, spec.container_id)}/hermes-home"
    if not spec.data_dir.endswith(suffix):
        raise ValueError(f"unexpected container data directory {spec.data_dir!r}")
    return spec.data_dir[: -len(suffix)] or "/"


# Helper container scripts. Paths arrive as environment variables, never as script text.
CHECK_POLICY_SCRIPT = """\
set -eu
managed="$HELPER_ROOT/managed"
test ! -L "$managed"
test "$(cat "$managed/config.yaml")" = "$MANAGED_YAML"
test "$(cat "$managed/.env")" = "$MANAGED_ENV"
if [ -n "${RELAY_CERT:-}" ]; then
  test "$(cat "$managed/relay.crt")" = "$RELAY_CERT"
else
  test ! -e "$managed/relay.crt"
fi
"""
PUBLISH_SCRIPT = """\
set -eu
managed="$HELPER_ROOT/managed"
test ! -L "$managed"
mkdir -p "$managed"
chmod 755 "$managed"
tmp=$(mktemp -d "$managed/.publish.XXXXXXXX")
trap 'rm -f "$tmp/config.yaml" "$tmp/.env" "$tmp/relay.crt"; rmdir "$tmp"' EXIT
printf '%s\\n' "$MANAGED_YAML" > "$tmp/config.yaml"
printf '%s\\n' "$MANAGED_ENV" > "$tmp/.env"
chmod 644 "$tmp/config.yaml" "$tmp/.env"
if [ -n "${RELAY_CERT:-}" ]; then
  printf '%s\\n' "$RELAY_CERT" > "$tmp/relay.crt"
  chmod 644 "$tmp/relay.crt"
  mv -fT "$tmp/relay.crt" "$managed/relay.crt"
fi
mv -fT "$tmp/config.yaml" "$managed/config.yaml"
if [ -z "${RELAY_CERT:-}" ]; then rm -f "$managed/relay.crt"; fi
mv -fT "$tmp/.env" "$managed/.env"
""" + CHECK_POLICY_SCRIPT
PREPARE_SCRIPT = """\
set -eu
dir="$HELPER_ROOT/$CONTAINER_REL"
mkdir -p "$dir/hermes-home" "$dir/relay"
chmod 700 "$dir/relay"
chmod 700 "$HELPER_ROOT/users/$OWNER_ID" "$HELPER_ROOT/users/$OWNER_ID/containers" "$dir" "$dir/hermes-home"
printf '%s\\n' "$CONTAINER_MANIFEST" > "$dir/container.json"
if [ -n "${HOME_UID:-}" ]; then chown "$HOME_UID:$HOME_UID" "$dir/hermes-home" "$dir/relay"; fi
"""
PUBLISH_TOKEN_SCRIPT = """\
set -eu
umask 077
cd "$HELPER_ROOT"
tmp=$(mktemp .next.XXXXXXXX)
trap 'rm -f "$tmp"' EXIT
printf '%s %s\\n' "$EXPIRES" "$TOKEN" > "$tmp"
if [ -n "${HOME_UID:-}" ]; then chown "$HOME_UID:$HOME_UID" "$tmp"; fi
mv -fT "$tmp" "$PROFILE"
"""
# ``hermes --version`` through the host-install launcher (which execs with "$@").
PROBE_HERMES_SCRIPT = "set -- --version\n" + host_install.LAUNCHER
CATALOG_QUERY = """\
import json, sys, uuid
from websockets.sync.client import connect

endpoint = json.load(sys.stdin)
with connect(endpoint["url"], subprotocols=endpoint["protocols"], proxy=None) as ws:
    if ws.subprotocol != endpoint["protocol"]:
        sys.exit("Hermes gateway protocol mismatch")
    ws.send(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "session.create",
                        "params": {"source": "cli", "request_id": uuid.uuid4().hex}}))
    while True:
        frame = json.loads(ws.recv(timeout=20))
        if frame.get("id") == 1:
            break
    info = frame["result"]["info"]
    groups = info["tools"]
    for item in info["tool_availability"]["unavailable_toolsets"]:
        groups.setdefault(item.get("id") or item["name"], []).extend(item.get("tools", []))
    print("TANGGOU_TOOLS=" + json.dumps(groups))
"""

CATALOG_SCRIPT = """\
set -eu
mkdir -p "$HOME"
if [ -n "${MUM_HERMES_LAUNCHER:-}" ]; then
  hermes() { sh -c "$MUM_HERMES_LAUNCHER" hermes "$@"; }
fi
hermes profile create catalog --no-alias --no-credentials </dev/null >/dev/null
# The session snapshot feeds the welcome panel; /tools also lists deferred tools.
umask 077
hermes -p catalog gateway attach --start --json --timeout 25 > "$HOME/endpoint.json"
if [ -n "${MUM_HERMES_LAUNCHER:-}" ]; then
  MUM_HERMES_BOOT_PY="$MUM_CATALOG_QUERY" sh -c "$MUM_HERMES_LAUNCHER" python < "$HOME/endpoint.json"
else
  python3 -c "$MUM_CATALOG_QUERY" < "$HOME/endpoint.json"
fi
# Include Kanban-only skills after recording the unmodified CLI defaults.
hermes -p catalog config set toolsets '["hermes-cli", "kanban"]' </dev/null >/dev/null
hermes -p catalog skills list
"""


def parse_catalog(output: str) -> tuple[dict[str, list[str]], dict[str, str]]:
    text = re.sub(r"\x1b\[[0-9;]*m", "", output)
    snapshot = re.search(r"^TANGGOU_TOOLS=(.+)$", text, re.MULTILINE)
    try:
        groups = json.loads(snapshot[1]) if snapshot else None
    except ValueError as exc:
        raise RuntimeUnavailable("Hermes 工具清单不完整") from exc
    if not isinstance(groups, dict):
        raise RuntimeUnavailable("缺少 Hermes 会话工具清单")
    tools: dict[str, list[str]] = {}
    for group, names in groups.items():
        if not group or not isinstance(names, list) or not all(isinstance(n, str) and n for n in names):
            raise RuntimeUnavailable("Hermes 工具分组格式错误")
        name = group.removesuffix("_tools")
        key = "browser" if name == "browser-use" else name
        tools[key] = sorted(set(tools.get(key, [])).union(names))
    skills = {}
    for line in text.splitlines():
        cells = [cell.strip() for cell in line.strip().split("│")]
        if len(cells) == 7 and cells[5] in ("enabled", "disabled"):
            if not cells[1] or "…" in line:
                raise RuntimeUnavailable("Hermes Skills 列表不完整")
            skills[cells[1]] = cells[2] or "general"
    total = re.search(r"(\d+) enabled, (\d+) disabled", text)
    if not tools or not total or len(skills) != sum(map(int, total.groups())):
        raise RuntimeUnavailable("无法核对 Hermes 工具集或 Skills 清单")
    return tools, skills


# Libpod API version used for the raw exec attach; Podman >= 4.4 (init.sh's minimum) serves it.
LIBPOD_API = "/v4.0.0/libpod"
SCAN_DATA_SCRIPT = r"""
set -eu
users="$HELPER_ROOT/users"
test ! -L "$users"
if [ ! -e "$users" ]; then exit 0; fi
test -d "$users"
find "$users" -mindepth 4 -maxdepth 4 -type f -path '*/containers/*/container.json' -size -8192c \
  -printf '%P\t' -exec base64 -w0 {} \; -printf '\n'
"""

REMOVE_SCRIPT = """\
set -eu
test ! -L "$HELPER_ROOT/users"
test ! -L "$HELPER_ROOT/users/$OWNER_ID"
test ! -L "$HELPER_ROOT/users/$OWNER_ID/containers"
if [ -n "${MANIFEST_SHA256:-}" ]; then
  dir="$HELPER_ROOT/$CONTAINER_REL"
  test ! -L "$dir"
  test ! -L "$dir/container.json"
  test -f "$dir/container.json"
  printf '%s  %s\\n' "$MANIFEST_SHA256" "$dir/container.json" | sha256sum -c - >/dev/null
fi
rm -rf "$HELPER_ROOT/$CONTAINER_REL"
rmdir "$HELPER_ROOT/users/$OWNER_ID/containers" "$HELPER_ROOT/users/$OWNER_ID" 2>/dev/null || true
"""


@dataclass(frozen=True)
class ContainerInfo:
    id: str
    name: str
    state: str
    owner_id: str | None
    record: str | None = None
    created: str | None = None


@dataclass(frozen=True)
class EnvironmentData:
    spec: ContainerSpec
    created: str
    digest: str

    @property
    def identifier(self) -> str:
        return f"data-{self.digest}"


def parse_environment_data(output: str, host: str, root: str, image: str) -> list[EnvironmentData]:
    result = []
    for line in output.splitlines():
        relative, _, encoded = line.partition("\t")
        match = re.fullmatch(r"([0-9a-f-]{36})/containers/([0-9a-f-]{36})/container\.json", relative)
        if not match:
            raise RuntimeUnavailable("环境目录格式异常，请检查节点数据目录")
        owner, record = match.groups()
        try:
            path = container_data_dir(root, owner, record)
            raw = base64.b64decode(encoded, validate=True)
            data = json.loads(raw)
        except (ValueError, RecursionError) as exc:
            raise RuntimeUnavailable("无法解析节点环境清单") from exc
        name = f"hermes-{owner[:8]}-{record[:8]}"
        expected = {"user_id": owner, "container_id": record, "host": host, "container": name,
                    "hermes_home": path, "mounted_at": AGENT_DATA_DIR}
        if (not isinstance(data, dict) or not isinstance(data.get("created_at"), str)
                or any(data.get(k) != v for k, v in expected.items())
                or relative != container_relative_dir(owner, record).removeprefix("users/") + "/container.json"):
            raise RuntimeUnavailable("环境清单与主机或目录不一致，请人工核对")
        spec = ContainerSpec(record, owner, name, image, host, path)
        result.append(EnvironmentData(spec, data["created_at"], hashlib.sha256(raw).hexdigest()))
    return result


@dataclass(frozen=True)
class ExecOutput:
    stream: str  # "stdout" | "stderr"
    text: str


@dataclass(frozen=True)
class ExecExit:
    exit_code: int | None  # None: the run was cut off before Podman reported an exit status


ExecEvent = ExecOutput | ExecExit


class AgentRuntime(Protocol):
    """``host`` is a name from ``Settings.hosts()``; ``ContainerSpec.host`` says where a container lives."""

    def profile_file(self, spec: ContainerSpec, profile: str, action: str, name: str, data: bytes = b"") -> bytes: ...

    def sync_policy(self, host: str, config: str, dotenv: str, certificate: str, *, check: bool) -> None: ...
    def apply_resources(self, spec: ContainerSpec) -> None: ...
    def ensure_container(self, spec: ContainerSpec) -> str: ...
    def publish_relay_token(self, spec: ContainerSpec, profile: str, token: str, expires: int) -> None: ...
    def configure_profile(self, host: str, container_name: str, profile: str, env: dict[str, str]) -> None: ...
    def delete_profile(self, host: str, container_name: str, profile: str) -> None: ...
    def park_profile(self, host: str, container_name: str, profile: str) -> None: ...
    def write_connectors(self, host: str, container_name: str, profile: str, data: str, skill: str,
                         reset_state: list[str]) -> None: ...
    def remove_container(self, spec: ContainerSpec, *, expected_id: str | None = None) -> None: ...
    def list_containers(self, host: str, owner_id: str) -> list[ContainerInfo]: ...
    def list_managed_containers(self, host: str) -> list[ContainerInfo]: ...
    def list_environment_data(self, host: str) -> list[EnvironmentData]: ...
    def remove_environment_data(self, data: EnvironmentData) -> None: ...
    def ensure_running(self, host: str, container_name: str) -> None: ...
    def pause(self, host: str, container_name: str) -> None: ...
    def resume(self, host: str, container_name: str) -> None: ...
    def exec_stream(self, host: str, container_name: str, argv: list[str], timeout: int = 900) -> Iterator[ExecEvent]: ...
    def open_terminal(self, host: str, container_name: str, argv: list[str], cols: int,
                      rows: int, *, profile: str, light: bool) -> tuple[str, socket.socket]: ...
    def check_native_console(self, host: str, container_name: str, user_id: uuid.UUID, *,
                             verify_only: bool = False) -> str: ...
    def resize_terminal(self, host: str, exec_id: str, cols: int, rows: int) -> None: ...
    def ping(self, host: str) -> None: ...
    def probe(self, host: str) -> dict: ...
    def catalog(self, host: str) -> tuple[dict[str, list[str]], dict[str, str]]: ...
    def node_stats(self, host: str) -> dict: ...
    def environment_details(self, host: str, identifier: str) -> dict: ...
    def close(self) -> None: ...


def console_session_title(generation: int) -> str:
    """The Hermes session the web console continues; a new generation starts a fresh one."""
    return HERMES_SESSION_TITLE if generation == 0 else f"{HERMES_SESSION_TITLE}-{generation}"


def hermes_console_command(profile: str, text: str, generation: int = 0) -> list[str]:
    """argv for one console message. ``--query=`` keeps text that starts with ``-`` from parsing as a flag."""
    return ["hermes", "-p", profile, "chat", "-Q", f"--continue={console_session_title(generation)}",
            "--create-if-missing", f"--query={text}"]


def terminal_command(profile: str, generation: int = 0) -> list[str]:
    """The web console's program: Hermes' classic command-line chat (``--cli``: no Node TUI), continuing the
    console's session by title, so a restarted program shows the same conversation."""
    return ["hermes", "-p", profile, "chat", "--cli", f"--continue={console_session_title(generation)}",
            "--create-if-missing"]


# The console's pseudo-terminal. EDITOR/VISUAL: Hermes' /prompt opens an editor, and editors run shell commands.
TERMINAL_ENV = {"TERM": "xterm-256color", "COLORTERM": "truecolor",
                "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
                "EDITOR": "/bin/false", "VISUAL": "/bin/false"}


def _listed_state(attrs: dict) -> str:
    """A listed container's state. The libpod list gives ``State`` as a string ("running"), where an inspect
    gives an object; podman-py's ``Container.status`` only reads the latter (and raises TypeError here)."""
    state = attrs.get("State")
    if isinstance(state, dict):
        state = state.get("Status")
    return state if isinstance(state, str) and state else "unknown"


def _labels(spec: ContainerSpec) -> dict[str, str]:
    return {LABEL_MANAGED: "true", LABEL_OWNER: spec.owner_id, LABEL_CONTAINER: spec.container_id}


def _read_http_head(sock: socket.socket, limit: int = 16 * 1024) -> bytes:
    """The status line and headers of the response on ``sock``, read byte by byte so nothing of the
    stream that follows is consumed."""
    head = bytearray()
    while not head.endswith(b"\r\n\r\n"):
        chunk = sock.recv(1)
        if not chunk:
            raise OSError("Podman closed the connection before answering")
        head += chunk
        if len(head) > limit:
            raise OSError("oversized response head from Podman")
    return bytes(head)


def _tunnel_dir() -> Path:
    # Short, private and per-user: a Unix socket path must stay under ~104 bytes.
    # The user service, management service and installer own independent SSH forwards.
    path = Path(tempfile.gettempdir()) / f"hermes-mum-{os.getuid()}-{os.getpid()}"
    path.mkdir(mode=0o700, exist_ok=True)
    if path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o077:
        raise RuntimeUnavailable(f"{path} must be owned by this user and private (mode 700)")
    return path


class SshTunnel:
    """``ssh -L`` forwarding a remote host's Podman socket to a local socket; restarted when it dies.

    The host key must already be trusted (``known_hosts``): an unknown or changed key fails instead
    of being accepted, because the remote socket controls every container on that host.
    """

    START_TIMEOUT_SECONDS = 15

    def __init__(self, host: HostConfig, socket_dir: Path) -> None:
        parts = urlsplit(host.podman_url)
        self.destination = f"{parts.username}@{parts.hostname}"
        self._port = parts.port
        self._remote_socket = parts.path
        self._identity = host.identity
        self.local_socket = socket_dir / f"{host.name}.sock"
        self.isolation_socket = socket_dir / f"{host.name}.isolation.sock"
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()

    def command(self) -> list[str]:
        argv = ["ssh", "-N", "-T",
                "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "ExitOnForwardFailure=yes",
                "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3",
                "-o", "StreamLocalBindUnlink=yes",
                "-L", f"{self.local_socket}:{self._remote_socket}",
                "-L", f"{self.isolation_socket}:{isolation_client.SOCKET}"]
        if self._port:
            argv += ["-p", str(self._port)]
        if self._identity:
            argv += ["-i", self._identity, "-o", "IdentitiesOnly=yes"]
        return argv + [self.destination]

    def ensure(self) -> Path:
        """The local socket, (re)starting ssh if needed. OpenSSH opens it only after authenticating."""
        with self._lock:
            if (self._proc is not None and self._proc.poll() is None
                    and self.local_socket.exists() and self.isolation_socket.exists()):
                return self.local_socket
            self._stop()
            self.local_socket.unlink(missing_ok=True)
            self.isolation_socket.unlink(missing_ok=True)
            self._proc = subprocess.Popen(self.command(), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                          stderr=subprocess.PIPE)
            deadline = time.monotonic() + self.START_TIMEOUT_SECONDS
            while not (self.local_socket.exists() and self.isolation_socket.exists()):
                if self._proc.poll() is not None:
                    error = self._proc.stderr.read().decode(errors="replace").strip()[-300:]
                    self._proc = None
                    raise RuntimeUnavailable(f"SSH tunnel to {self.destination} failed: {error or 'ssh exited'}")
                if time.monotonic() > deadline:
                    self._stop()
                    raise RuntimeUnavailable(f"SSH tunnel to {self.destination} did not open within "
                                             f"{self.START_TIMEOUT_SECONDS}s")
                time.sleep(0.05)
            return self.local_socket

    def _stop(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._proc.kill()
        self._proc = None

    def close(self) -> None:
        with self._lock:
            self._stop()
            self.local_socket.unlink(missing_ok=True)
            self.isolation_socket.unlink(missing_ok=True)


class PodmanRuntime:
    def __init__(self, settings: Settings,
                 client_factory: Callable[[HostConfig], PodmanClient] | None = None) -> None:
        self._settings = settings
        self._hosts = {host.name: host for host in settings.hosts()}
        self._tunnels: dict[str, SshTunnel] = {}
        self._tunnels_lock = threading.Lock()
        self._client_factory = client_factory or self._connect

    def _connect(self, host: HostConfig) -> PodmanClient:
        return PodmanClient(base_url=f"unix://{self._socket_path(host)}", timeout=60)

    def _socket_path(self, host: HostConfig, *, isolation: bool = False) -> Path:
        """The Podman API socket for ``host`` on this machine: its own, or the local end of its SSH tunnel."""
        url = host.podman_url
        if urlsplit(url).scheme == "ssh":
            with self._tunnels_lock:
                tunnel = self._tunnels.get(host.name)
                if tunnel is None:
                    tunnel = self._tunnels[host.name] = SshTunnel(host, _tunnel_dir())
            path = tunnel.ensure()
            return tunnel.isolation_socket if isolation else path
        if urlsplit(url).scheme != "unix":
            raise RuntimeUnavailable("Expected a local or SSH-forwarded Unix socket")
        return isolation_client.SOCKET if isolation else Path(urlsplit(url).path)

    def _isolation(self, host: str, action: str, **target) -> str:
        try:
            return isolation_client.request(self._socket_path(self._hosts[host], isolation=True),
                                            action, self._settings.data_root(host),
                                            self._settings.agent_project_quota_gib, **target)
        except (OSError, ValueError, KeyError) as exc:
            raise IsolationUnavailable(f"Host {host} isolation {action} failed: {exc}") from exc

    def close(self) -> None:
        with self._tunnels_lock:
            tunnels, self._tunnels = list(self._tunnels.values()), {}
        for tunnel in tunnels:
            tunnel.close()

    @contextmanager
    def _client(self, host_name: str) -> Iterator[PodmanClient]:
        host = self._hosts.get(host_name)
        if host is None:
            raise RuntimeUnavailable(f"agent host {host_name!r} is not configured (AGENT_HOSTS_FILE)")
        try:
            client = self._client_factory(host)
        except (PodmanError, requests.RequestException, OSError) as exc:
            raise RuntimeUnavailable(f"cannot connect to Podman on host {host_name}: {exc}") from exc
        try:
            yield client
        except NotFound as exc:
            raise ContainerMissing(str(exc)) from exc
        except (PodmanError, requests.RequestException, urllib3.exceptions.HTTPError, OSError) as exc:
            raise RuntimeUnavailable(str(exc)) from exc
        finally:
            client.close()

    def apply_resources(self, spec: ContainerSpec) -> None:
        with self._client(spec.host) as client:
            client.containers.get(spec.container_name).update(
                cpu={"period": CPU_PERIOD_US, "quota": round(spec.policy.cpus * CPU_PERIOD_US)},
                memory={"limit": spec.policy.memory_mb * 1024**2}, pids={"limit": spec.policy.pids})

    def sync_policy(self, host: str, config: str, dotenv: str, certificate: str, *, check: bool) -> None:
        root = self._settings.data_root(host)
        mount = {"type": "bind", "source": root, "target": HELPER_ROOT, "read_only": check}
        with self._client(host) as client:
            self._run_helper(client, self._settings.container_image(), None,
                             CHECK_POLICY_SCRIPT if check else PUBLISH_SCRIPT,
                             {"MANAGED_YAML": config, "MANAGED_ENV": dotenv, "RELAY_CERT": certificate}, mounts=[mount])

    def ensure_container(self, spec: ContainerSpec) -> str:
        """The user's container, running: created (with its data directory) when missing, started when
        stopped. Returns Podman's container id. Idempotent."""
        if self._settings.hermes_install or self._settings.agent_project_quota_gib:
            if data_root_of(spec) != self._settings.data_root(spec.host):
                raise IsolationUnavailable("Unexpected quota data root")
            self._isolation(spec.host, "provision", user=spec.owner_id)
        with self._client(spec.host) as client:
            try:
                container = client.containers.get(spec.container_name)
            except NotFound:
                container = None
            if container is None:
                client.images.pull(spec.image, policy="missing")
                self._prepare_data_dir(client, spec)
                try:
                    container = self._create(client, spec)
                except Exception:
                    try:
                        client.containers.get(spec.container_name).remove(force=True)
                    except (PodmanError, requests.RequestException):
                        logger.debug("cleanup after a failed create of %s", spec.container_name, exc_info=True)
                    raise
            else:
                try:
                    container.update(restart_policy="always")
                except (APIError, PodmanError):
                    logger.debug("Podman kept the restart policy of %s", spec.container_name, exc_info=True)
            if container.status != "running":
                container.start()
            if self._settings.hermes_install:
                self._protect(client, spec.host, spec.container_name, spec.owner_id)
            return container.id

    def _prepare_data_dir(self, client: PodmanClient, spec: ContainerSpec) -> None:
        root = data_root_of(spec)
        self._ensure_local_root(spec.host, root)
        manifest = json.dumps({"user_id": spec.owner_id, "container_id": spec.container_id, "host": spec.host,
                               "container": spec.container_name, "hermes_home": spec.data_dir,
                               "mounted_at": AGENT_DATA_DIR,
                               "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())},
                              ensure_ascii=False)
        env = {"CONTAINER_REL": container_relative_dir(spec.owner_id, spec.container_id), "OWNER_ID": spec.owner_id,
               "CONTAINER_MANIFEST": manifest}
        if self._settings.hermes_install is None:
            # Image mode: Hermes runs as the image's hermes user; host-install mode runs as the service user.
            env["HOME_UID"] = str(IMAGE_HERMES_UID)
        self._run_helper(client, spec.image, root, PREPARE_SCRIPT, env)

    def _create(self, client: PodmanClient, spec: ContainerSpec):
        s = self._settings
        env: dict[str, str] = {}
        options: dict = {"mounts": []}
        if s.hermes_install is not None:
            env = s.hermes_install.container_env()
            options = {"mounts": s.hermes_install.mounts(), "userns_mode": "keep-id", "init": True,
                       "read_only": True, "read_write_tmpfs": True,
                       "cap_drop": ["ALL"], "working_dir": AGENT_DATA_DIR, "network_mode": "slirp4netns"}
        env["HERMES_MANAGED_DIR"] = MANAGED_DIR
        managed = s.data_root(spec.host) + "/managed"
        # podman-py preserves these bind flags through extended_mode, not mounts[].options.
        options["volumes"] = {
            spec.data_dir: {"bind": AGENT_DATA_DIR, "mode": "rw", "extended_mode": ["noexec", "nosuid", "nodev"]},
            spec.relay_dir: {"bind": RELAY_DIR, "mode": "ro", "extended_mode": ["noexec", "nosuid", "nodev"]},
            managed: {"bind": MANAGED_DIR, "mode": "ro", "extended_mode": ["noexec", "nosuid", "nodev"]},
        }
        if s.hermes_install:
            options["volumes"][f"/var/lib/tanggou-gates/{uuid.UUID(spec.owner_id)}"] = {
                "bind": "/etc/tanggou-gate", "mode": "ro", "extended_mode": ["noexec", "nosuid", "nodev"]}
        return client.containers.create(
            spec.image,
            command=["sh", "-c", BOOT_SCRIPT],
            name=spec.container_name,
            hostname="hermes-agent",
            labels=_labels(spec),
            environment=env,
            restart_policy={"Name": "always"},
            mem_limit=spec.policy.memory_mb * 1024**2,
            cpu_period=CPU_PERIOD_US,
            cpu_quota=round(spec.policy.cpus * CPU_PERIOD_US),
            pids_limit=spec.policy.pids,
            no_new_privileges=True,
            **options,
        )

    def remove_container(self, spec: ContainerSpec, *, expected_id: str | None = None) -> None:
        """Admin cleanup pins the inspected ID and keeps the stopped item visible until disk cleanup succeeds."""
        with self._client(spec.host) as client:
            root = data_root_of(spec)
            if expected_id is not None:
                item = client.containers.get(expected_id)
                if (item.id != expected_id or item.name != spec.container_name
                        or any(item.labels.get(k) != v for k, v in _labels(spec).items())):
                    raise RuntimeUnavailable("安全运行环境标识已变化")
                if item.status == "running":
                    item.stop(timeout=STOP_TIMEOUT_SECONDS)
                elif item.status not in ("created", "configured", "stopped", "exited"):
                    raise RuntimeUnavailable("安全运行环境不处于可清理状态")
            else:
                try:
                    client.containers.get(spec.container_name).remove(force=True)
                except NotFound:
                    pass
            config = next(h for h in self._settings.hosts() if h.name == spec.host)
            if urlsplit(config.podman_url).scheme == "unix" and not Path(root).is_dir():
                if expected_id is not None:
                    raise RuntimeUnavailable("无法确认节点数据目录")
                return  # nothing was ever written here
            client.images.pull(spec.image, policy="missing")
            self._run_helper(client, spec.image, root, REMOVE_SCRIPT,
                             {"CONTAINER_REL": container_relative_dir(spec.owner_id, spec.container_id),
                              "OWNER_ID": spec.owner_id})
            if expected_id is not None:
                item.remove()

    def publish_relay_token(self, spec: ContainerSpec, profile: str, token: str, expires: int) -> None:
        if not re.fullmatch(r"agent-[0-9a-f]{12}", profile):
            raise ValueError("invalid relay profile")
        env = {"PROFILE": profile, "TOKEN": token, "EXPIRES": str(expires)}
        if not self._settings.hermes_install:
            env["HOME_UID"] = str(IMAGE_HERMES_UID)
        with self._client(spec.host) as client:
            self._run_helper(client, spec.image, spec.relay_dir, PUBLISH_TOKEN_SCRIPT, env)

    def configure_profile(self, host: str, container_name: str, profile: str, env: dict[str, str]) -> None:
        """Create the profile if missing and apply settings. Raises ProfileError naming what failed."""
        code, output = self._exec_script(host, container_name, PROFILE_SCRIPT, {"MUM_PROFILE": profile, **env})
        if code:
            raise ProfileError(output[-500:] or f"exit code {code}", created=code == 2)

    def delete_profile(self, host: str, container_name: str, profile: str) -> None:
        code, output = self._exec_script(host, container_name, DELETE_PROFILE_SCRIPT, {"MUM_PROFILE": profile})
        if code:
            raise ProfileError(output[-500:] or f"exit code {code}", created=True)

    def park_profile(self, host: str, container_name: str, profile: str) -> None:
        """Stop serving a paused agent's profile (configure_profile serves it again)."""
        code, output = self._exec_script(host, container_name, PARK_SCRIPT, {"MUM_PROFILE": profile})
        if code:
            raise ProfileError(output[-500:] or f"exit code {code}", created=True)

    def write_connectors(self, host: str, container_name: str, profile: str, data: str, skill: str,
                         reset_state: list[str]) -> None:
        """Writes the agent's connectors.json and connector skill (connectors.profile_files); empty removes them.
        ``reset_state``: state files to drop, e.g. a Baidu token file after a new refresh token was entered."""
        code, output = self._exec_script(host, container_name, CONNECTORS_SCRIPT, {
            "MUM_PROFILE": profile, "MUM_CONNECTORS": data, "MUM_SKILL": skill, "MUM_RESET": "\n".join(reset_state)})
        if code:
            raise ProfileError(output[-500:] or f"exit code {code}", created=True)

    def _exec_script(self, host: str, container_name: str, script: str, env: dict[str, str]) -> tuple[int, str]:
        """``sh -c script`` in the container with ``env`` added; returns (exit code, combined output)."""
        output: list[str] = []
        code: int | None = None
        for event in self._exec(host, container_name, ["sh", "-c", script], env, PROFILE_SCRIPT_TIMEOUT_SECONDS):
            if isinstance(event, ExecOutput):
                output.append(event.text)
            else:
                code = event.exit_code
        return (code if code is not None else -1), "".join(output).strip()

    def _ensure_local_root(self, host: str, root: str) -> None:
        """A unix:// host is this machine: create the data root here. A remote host must already have it."""
        config = next(h for h in self._settings.hosts() if h.name == host)
        if urlsplit(config.podman_url).scheme == "unix":
            Path(root).mkdir(mode=0o700, parents=True, exist_ok=True)

    def profile_file(self, spec: ContainerSpec, profile: str, action: str, name: str, data: bytes = b"") -> bytes:
        """Only transfer a fixed staging file, never unpack an archive in a user-controlled directory."""
        if not profile.startswith("agent-") or "/" in profile:
            raise ValueError("invalid profile")
        data_root_of(spec)
        install = self._settings.hermes_install
        options = {"userns_mode": "keep-id"} if install else {"user": str(IMAGE_HERMES_UID)}
        mounts = install.mounts() if install else []
        mounts.append({"type": "bind", "source": spec.data_dir, "target": HELPER_ROOT, "read_only": False})
        env = install.container_env() if install else {}
        limit = MAX_PROFILE_FILE_MIB * 1024**2
        env["FILE_REQUEST"] = json.dumps([action, profile, name, limit])
        code = Path(__file__).with_name("profile_files.py").read_text(encoding="utf8")
        if install:
            env["MUM_HERMES_BOOT_PY"] = code
            entry = ["/bin/sh", "-c", host_install.LAUNCHER]
        else:
            entry = ["python3", "-I", "-S", "-c", code]
        with self._client(spec.host) as client:
            helper = client.containers.create(
                spec.image, entrypoint=entry, command=[], network_mode="none", environment=env, mounts=mounts,
                no_new_privileges=True, cap_drop=["ALL"], mem_limit=256 * 1024**2,
                labels={"io.hermes.multiusermgmt.helper": "true"}, **options)
            try:
                if action == "put":
                    archive = io.BytesIO()
                    with tarfile.open(fileobj=archive, mode="w") as tar:
                        item = tarfile.TarInfo("upload")
                        item.size = len(data)
                        tar.addfile(item, io.BytesIO(data))
                    if not helper.put_archive("/tmp", archive.getvalue()):
                        raise RuntimeUnavailable("cannot stage attachment")
                helper.start()
                if helper.wait() != 0:
                    raise RuntimeUnavailable(f"attachment helper failed: {action}")
                if action in ("delete", "put"):
                    return b""
                chunks, _ = helper.get_archive("/tmp/result")
                try:
                    with tarfile.open(fileobj=io.BytesIO(b"".join(chunks)), mode="r:*") as tar:
                        item = next((entry for entry in tar if entry.isfile()), None)
                        if not item or item.size > limit:
                            raise RuntimeUnavailable("invalid attachment response")
                        stream = tar.extractfile(item)
                        if stream is None:
                            raise RuntimeUnavailable("missing attachment data")
                        return stream.read()
                except tarfile.TarError as exc:
                    raise RuntimeUnavailable("invalid attachment archive") from exc
            finally:
                helper.remove(force=True)

    def _run_helper(self, client: PodmanClient, image: str, root: str | None, script: str, env: dict[str, str],
                    *, mounts: list[dict] | None = None, keep_id: bool = False) -> str:
        """Runs ``script`` in a throw-away container without network; returns its output, raises on failure.

        By default as the container's root (= the service user on the host) with ``root`` at HELPER_ROOT;
        ``keep_id`` runs it as the service user's uid instead, like a host-install agent."""
        options: dict = {"userns_mode": "keep-id"} if keep_id else {"user": "0"}
        all_mounts = list(mounts or [])
        if root is not None:
            all_mounts.append({"type": "bind", "source": root, "target": HELPER_ROOT, "read_only": False})
        helper = client.containers.create(
            image, entrypoint=["/bin/sh", "-c"], command=[script],
            environment={"HELPER_ROOT": HELPER_ROOT, **env}, mounts=all_mounts,
            network_mode="none", no_new_privileges=True,
            labels={"io.hermes.multiusermgmt.helper": "true"}, **options)
        try:
            helper.start()
            code = helper.wait()
            output = b"".join(helper.logs(stdout=True, stderr=True)).decode(errors="replace").strip()
            if code != 0:
                raise RuntimeUnavailable(f"helper container exited with {code}: {output[-300:]}")
            return output
        finally:
            try:
                helper.remove(force=True)
            except (PodmanError, requests.RequestException):
                logger.debug("removing the data helper container failed", exc_info=True)

    def list_containers(self, host: str, owner_id: str) -> list[ContainerInfo]:
        return self._list(host, [f"{LABEL_MANAGED}=true", f"{LABEL_OWNER}={owner_id}"])

    def list_managed_containers(self, host: str) -> list[ContainerInfo]:
        """Every container this platform created on ``host``, across all users."""
        return self._list(host, [f"{LABEL_MANAGED}=true"])

    def list_environment_data(self, host: str) -> list[EnvironmentData]:
        root = self._settings.data_root(host)
        image = self._settings.container_image()
        with self._client(host) as client:
            output = self._run_helper(client, image, None, SCAN_DATA_SCRIPT, {},
                                      mounts=[{"type": "bind", "source": root,
                                               "target": HELPER_ROOT, "read_only": True}])
        return parse_environment_data(output, host, root, image)

    def remove_environment_data(self, data: EnvironmentData) -> None:
        spec = data.spec
        directory = PurePosixPath(spec.data_dir).parent
        with self._client(spec.host) as client:
            # A stopped or renamed container can still own a bind mount.
            for item in client.containers.list(all=True):
                container = client.containers.get(item.id)
                if container.labels.get(LABEL_CONTAINER) == spec.container_id or container.name == spec.container_name:
                    raise RuntimeUnavailable("容器仍存在，不能删除目录")
                for mount in container.attrs.get("Mounts") or []:
                    source = mount.get("Source")
                    if source and (PurePosixPath(source).is_relative_to(directory)
                                   or directory.is_relative_to(source)):
                        raise RuntimeUnavailable("容器仍挂载此目录")
            self._run_helper(client, spec.image, data_root_of(spec), REMOVE_SCRIPT,
                             {"CONTAINER_REL": container_relative_dir(spec.owner_id, spec.container_id),
                              "OWNER_ID": spec.owner_id, "MANIFEST_SHA256": data.digest})

    def catalog(self, host: str) -> tuple[dict[str, list[str]], dict[str, str]]:
        install = self._settings.hermes_install
        env = install.container_env() if install else {}
        env.update(HOME="/tmp/catalog", HERMES_HOME="/tmp/catalog", HERMES_INSTALL_STATE_DIR="/tmp/catalog/.state",
                   NO_COLOR="1", COLUMNS="512", MUM_CATALOG_QUERY=CATALOG_QUERY)
        with self._client(host) as client:
            output = self._run_helper(client, self._settings.container_image(), None, CATALOG_SCRIPT, env,
                                      mounts=install.mounts() if install else None, keep_id=bool(install))
        return parse_catalog(output)

    def node_stats(self, host: str) -> dict:
        with self._client(host) as client:
            info = client.info()
        machine, store = info["host"], info.get("store", {})
        return {"podman": info["version"].get("Version"), "cpus": machine.get("cpus"),
                "memory": machine.get("memTotal"), "free": machine.get("memFree"),
                "disk": store.get("graphRootAllocated"), "used": store.get("graphRootUsed"),
                "hostname": machine.get("hostname"), "arch": machine.get("arch")}

    def environment_details(self, host: str, identifier: str) -> dict:
        with self._client(host) as client:
            item = client.containers.get(identifier)
            if item.id != identifier or item.labels.get(LABEL_MANAGED) != "true":
                raise RuntimeUnavailable("非平台托管的安全运行环境")
            data = item.attrs
            state = data.get("State") or {}
            return {"id": item.id, "name": item.name, "owner": item.labels.get(LABEL_OWNER),
                    "record": item.labels.get(LABEL_CONTAINER), "image": data.get("ImageName"),
                    "created": data.get("Created"), "state": _listed_state(data),
                    "started": state.get("StartedAt"), "finished": state.get("FinishedAt"),
                    "mounts": [{k: mount.get(k) for k in ("Source", "Destination", "Type", "RW")}
                               for mount in data.get("Mounts") or []]}

    def probe(self, host: str) -> dict:
        """Everything an agent on ``host`` needs, checked through that host's Podman API (and tunnel):
        rootless Podman, the agent image, the data root and, in host-install mode, the Hermes install.
        Raises RuntimeUnavailable naming the first problem. Used before a host is added (hosts.py)."""
        s = self._settings
        image = s.container_image()
        root = s.data_root(host)
        if s.hermes_install and self._isolation(host, "check") != private_relay(s.public_base_url):
            raise IsolationUnavailable(f"{host} 的内网中继策略与主机不一致，请核对 PUBLIC_BASE_URL 后重新初始化")
        with self._client(host) as client:
            info = client.info()
            facts = {"podman": info["version"]["Version"], "rootless": info["host"]["security"]["rootless"],
                     "mem_total": info["host"]["memTotal"], "cpus": info["host"]["cpus"],
                     "cgroup_manager": info["host"].get("cgroupManager"), "image": image, "data_root": root,
                     "hermes": None}
            if not facts["rootless"]:
                raise RuntimeUnavailable(f"Podman on host {host} is not rootless")
            try:
                client.images.pull(image, policy="missing")
            except (PodmanError, requests.RequestException) as exc:
                hint = ("it is built on each host; build it there: ./init.sh --role slave --master-key '...'"
                        if image.startswith("localhost/") else "check that the host can pull it")
                raise RuntimeUnavailable(f"image {image} is not available on host {host}; {hint} ({exc})") from None
            try:
                self._run_helper(client, image, root, 'test -d "$HELPER_ROOT" && test -w "$HELPER_ROOT"', {})
            except RuntimeUnavailable as exc:
                raise RuntimeUnavailable(f"data root {root} is missing or not writable on host {host}; "
                                         f"create it there (mkdir -m 700 {root}): {exc}") from None
            if s.hermes_install is not None:
                # Starts Hermes like an agent would (keep-id, read-only install), on a scratch home.
                env = {**s.hermes_install.container_env(), "HOME": "/tmp/probe", "HERMES_HOME": "/tmp/probe",
                       "HERMES_INSTALL_STATE_DIR": "/tmp/probe/.state"}
                try:
                    output = self._run_helper(client, image, None, PROBE_HERMES_SCRIPT, env,
                                              mounts=s.hermes_install.mounts(), keep_id=True)
                except RuntimeUnavailable as exc:
                    raise RuntimeUnavailable(f"the Hermes install {s.hermes_install.root} does not start on host "
                                             f"{host} (install the same version at the same path): {exc}") from None
                lines = output.splitlines()
                facts["hermes"] = next((line for line in lines if line.startswith("Hermes Agent")), lines[0] if lines else "")
        return facts

    def ping(self, host: str) -> None:
        with self._client(host) as client:
            if not client.ping():
                raise RuntimeUnavailable(f"Podman on host {host} did not answer the ping")

    def _list(self, host: str, labels: list[str]) -> list[ContainerInfo]:
        with self._client(host) as client:
            # A list, not {"label": labels}: podman-py stringifies a dict's list value into one bogus label.
            containers = client.containers.list(all=True, filters=[f"label={label}" for label in labels])
            return [ContainerInfo(id=c.id, name=c.name, state=_listed_state(c.attrs), owner_id=c.labels.get(LABEL_OWNER),
                                  record=c.labels.get(LABEL_CONTAINER), created=c.attrs.get("Created"))
                    for c in containers]

    def ensure_running(self, host: str, container_name: str) -> None:
        with self._client(host) as client:
            container = client.containers.get(container_name)
            if container.status != "running":
                container.start()
            if self._settings.hermes_install:
                self._protect(client, host, container_name)

    def restart(self, host: str, container_name: str) -> None:
        """Restart a running container, e.g. so it runs the host's Hermes after ``hermes update``."""
        with self._client(host) as client:
            client.containers.get(container_name).restart(timeout=STOP_TIMEOUT_SECONDS)
            if self._settings.hermes_install:
                self._protect(client, host, container_name)

    def pause(self, host: str, container_name: str) -> None:
        """Stop the user's container (when all of the user's agents are paused), keeping it and its data.
        Idempotent.

        The restart policy is dropped first so ``podman-restart.service`` does not revive it at boot.
        Podman 4.x (Ubuntu 24.04) cannot change it on an existing container; there the server's
        start-up pass (``agents_routes.stop_paused_containers``) stops revived containers again.
        """
        with self._client(host) as client:
            container = client.containers.get(container_name)
            try:
                container.update(restart_policy="no")
            except (APIError, PodmanError):
                logger.info("Podman kept the restart policy of %s; the start-up pass will re-stop it",
                            container_name, exc_info=True)
            container.stop(timeout=STOP_TIMEOUT_SECONDS, ignore=True)

    def resume(self, host: str, container_name: str) -> None:
        """Start a paused container again, restoring ``restart=always``."""
        with self._client(host) as client:
            container = client.containers.get(container_name)
            try:
                container.update(restart_policy="always")
            except (APIError, PodmanError):
                logger.info("Podman kept the restart policy of %s", container_name, exc_info=True)
            if container.status != "running":
                container.start()
            if self._settings.hermes_install:
                self._protect(client, host, container_name)

    def _container_argv(self, argv: list[str]) -> list[str]:
        if self._settings.hermes_install is not None and argv[:1] == ["hermes"]:
            # Start the trusted launcher without looking up a command in the user's workspace.
            return ["sh", "-c", host_install.LAUNCHER, "hermes", *argv[1:]]
        return argv

    def _terminal_user(self, client: PodmanClient, container_name: str) -> str:
        if client.info().get("host", {}).get("security", {}).get("rootless") is not True:
            raise RuntimeUnavailable("Console requires rootless Podman")
        if self._settings.hermes_install is None:
            return str(IMAGE_HERMES_UID)
        attrs = client.containers.get(container_name).attrs
        user = attrs["Config"].get("User") or ""
        if not re.fullmatch(r"[1-9][0-9]*(?::[1-9][0-9]*)?", user):
            raise RuntimeUnavailable("Console requires a non-root numeric keep-id user")
        return user

    def check_native_console(self, host: str, container_name: str, user_id: uuid.UUID, *,
                             verify_only: bool = False) -> str:
        if not self._settings.hermes_install:
            raise IsolationUnavailable("Console requires host-installed Hermes")
        with self._client(host) as client:
            return self._protect(client, host, container_name, str(user_id), verify_only=verify_only)

    def _protect(self, client: PodmanClient, host: str, container_name: str, owner: str | None = None,
                 *, verify_only: bool = False) -> str:
        self._terminal_user(client, container_name)
        try:
            attrs = client.containers.get(container_name).attrs
            config = attrs["HostConfig"]
            labels = attrs["Config"]["Labels"]
            user = str(uuid.UUID(labels[LABEL_OWNER]))
            container = str(uuid.UUID(labels[LABEL_CONTAINER]))
            pid = attrs["State"]["Pid"]
            if (labels.get(LABEL_MANAGED) != "true" or (owner and user != owner)
                    or config.get("Privileged") is not False or config.get("ReadonlyRootfs") is not True
                    or config.get("NetworkMode", "").split(":")[0] != "slirp4netns"
                    or not isinstance(pid, int) or pid <= 1):
                raise IsolationUnavailable("Unexpected container identity or host settings")
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise IsolationUnavailable(f"Invalid container metadata: {container_name}") from exc
        return self._isolation(host, "verify" if verify_only else "protect",
                               user=user, container=container, pid=pid)

    def open_terminal(self, host: str, container_name: str, argv: list[str], cols: int,
                      rows: int, *, profile: str, light: bool) -> tuple[str, socket.socket]:
        """Start ``argv`` in the container on a pseudo-terminal and return (exec id, the connection carrying it).

        Like ``podman exec -it``: the exec is created through the API, then started on a raw connection to the
        Podman socket, which Podman takes over. From then on the socket carries the terminal's input one way
        and its output the other, both raw bytes. Closing the socket hangs the terminal up. No shell is
        involved in interpreting user input."""
        config = self._hosts.get(host)
        if config is None:
            raise RuntimeUnavailable(f"agent host {host!r} is not configured (AGENT_HOSTS_FILE)")
        with self._client(host) as client:
            user = self._terminal_user(client, container_name)
            command = ["/bin/sh", "-c",
                       'test "$(/usr/bin/id -u)" = "$1" || exit 126; shift; exec "$@"',
                       "console", user.split(":")[0], *self._container_argv(argv)]
            # Explicit in both modes: avoid OSC 11 probing over the asynchronous WebSocket.
            env = {**TERMINAL_ENV, "HERMES_LIGHT": "1" if light else "0"}
            created = client.api.post(f"/containers/{container_name}/exec", data=json.dumps(
                {"AttachStdin": True, "AttachStdout": True, "AttachStderr": True, "Tty": True,
                 "User": user, "Privileged": False, "WorkingDir": f"{AGENT_DATA_DIR}/profiles/{profile}/exports",
                 "Env": [f"{k}={v}" for k, v in env.items()], "Cmd": command}))
            created.raise_for_status()
            exec_id = created.json()["Id"]
        try:
            path = self._socket_path(config)
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        except OSError as exc:
            raise RuntimeUnavailable(f"cannot reach Podman on host {host}: {exc}") from exc
        try:
            sock.settimeout(15)
            sock.connect(str(path))
            body = json.dumps({"Detach": False, "Tty": True, "h": rows, "w": cols}).encode()
            sock.sendall(
                f"POST {LIBPOD_API}/exec/{exec_id}/start HTTP/1.1\r\nHost: podman\r\n"
                f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n"
                "Connection: Upgrade\r\nUpgrade: tcp\r\n\r\n".encode() + body)
            head = _read_http_head(sock)
            status = head.split(b" ", 2)[1:2]
            if status not in ([b"101"], [b"200"]):
                raise RuntimeUnavailable(f"Podman refused the console exec: {head.splitlines()[0].decode(errors='replace')}")
            sock.settimeout(None)
        except (OSError, IndexError) as exc:
            sock.close()
            raise RuntimeUnavailable(f"console exec on host {host} failed: {exc}") from exc
        except RuntimeUnavailable:
            sock.close()
            raise
        try:
            self.resize_terminal(host, exec_id, cols, rows)
        except RuntimeUnavailable:
            logger.debug("initial resize of exec %s failed", exec_id, exc_info=True)  # the next resize retries
        return exec_id, sock

    def resize_terminal(self, host: str, exec_id: str, cols: int, rows: int) -> None:
        """Set the terminal size of a running exec; the program gets SIGWINCH and redraws."""
        with self._client(host) as client:
            response = client.api.post(f"/exec/{exec_id}/resize", params={"h": rows, "w": cols})
            if response.status_code not in (200, 201, 204):
                logger.debug("resizing exec %s: HTTP %s", exec_id, response.status_code)

    def exec_stream(self, host: str, container_name: str, argv: list[str], timeout: int = 900) -> Iterator[ExecEvent]:
        """Run ``argv`` in the container, yielding output as it arrives, then one ``ExecExit``."""
        return self._exec(host, container_name, self._container_argv(argv), {}, timeout)

    def _exec(self, host: str, container_name: str, argv: list[str], env: dict[str, str],
              timeout: int) -> Iterator[ExecEvent]:
        deadline = time.monotonic() + timeout
        with self._client(host) as client:
            api = client.api
            body = {"AttachStdout": True, "AttachStderr": True, "AttachStdin": False, "Tty": False, "Cmd": argv}
            if env:
                body["Env"] = [f"{key}={value}" for key, value in env.items()]
            created = api.post(f"/containers/{container_name}/exec", data=json.dumps(body))
            created.raise_for_status()
            exec_id = created.json()["Id"]
            # Read timeout bounds silence between frames; the deadline bounds the whole run.
            started = api.post(f"/exec/{exec_id}/start", data=json.dumps({"Detach": False, "Tty": False}),
                               stream=True, timeout=(10, timeout))
            started.raise_for_status()
            # Incremental: a multi-byte character may be split across two frames.
            decoders = {name: codecs.getincrementaldecoder("utf-8")(errors="replace") for name in ("stdout", "stderr")}
            try:
                for stdout, stderr in stream_frames(started, demux=True):
                    for stream, raw in (("stdout", stdout), ("stderr", stderr)):
                        if raw and (text := decoders[stream].decode(raw)):
                            yield ExecOutput(stream, text)
                    if time.monotonic() > deadline:
                        yield ExecOutput("stderr", f"\n[已超过 {timeout} 秒的执行时限，停止接收输出]\n")
                        yield ExecExit(None)
                        return
            finally:
                started.close()
            inspected = api.get(f"/exec/{exec_id}/json")
            inspected.raise_for_status()
            yield ExecExit(inspected.json().get("ExitCode"))
