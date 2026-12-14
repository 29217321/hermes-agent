"""Podman operations for per-user Hermes Agent containers (podman-py, talking to the Podman API socket).

Each agent is one container from the Hermes Agent image running ``hermes gateway run`` (kept
alive and supervised inside the image) with a named volume at ``/opt/data`` (the agent's
HERMES_HOME), so the agent's configuration, memory and sessions survive restarts. A console
message runs ``hermes chat -Q`` through ``podman exec`` against the persistent gateway, continuing
one named Hermes session per agent.

The agent's backend model reaches the container as environment variables (``model_env``); the
container's start command (``BOOT_SCRIPT``) writes them into Hermes' own config before the
gateway starts. A container's environment is fixed when it is created, so changing the model
configuration replaces the container (``replace``), keeping the data volume.

Agents can be spread over several machines (``Settings.hosts()``); every call names the host the
agent lives on. Remote hosts are reached through one long-lived SSH tunnel each (``SshTunnel``),
which forwards that host's rootless Podman socket to a local socket.

Two ways to provide Hermes in the container:

* image mode (default): the Hermes Agent image; its init drops privileges to its ``hermes`` user.
* host-install mode (``HERMES_INSTALL_DIR``): a plain base image plus the service user's own Hermes
  install mounted read-only (``host_install``). The container uses ``--userns=keep-id``, so Hermes runs
  with the service user's uid and files in the agent's volume belong to that user on the host.

Agent data lives in a host directory, one per agent (``agent_data_dir``):

    <data root>/users/<user id>/agents/<agent id>/agent.json     who owns it, which container uses it
    <data root>/users/<user id>/agents/<agent id>/hermes-home/   bind-mounted as /opt/data = HERMES_HOME

It is created and deleted by a short-lived helper container through the same Podman API (so remote
hosts need no other access, and files owned by the container's subordinate uids can be removed).
Agents created before this layout keep their named volume (``AgentSpec.volume_name``).

Every method is blocking; call it from a worker thread.
"""

from __future__ import annotations

import codecs
import json
import logging
import os
import socket
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit

import requests
import urllib3
from podman import PodmanClient
from podman.api import stream_frames
from podman.errors import APIError, NotFound, PodmanError

import host_install
from config import LOCAL_HOST, HostConfig, Settings

logger = logging.getLogger(__name__)

LABEL_MANAGED = "io.hermes.multiusermgmt.managed"
LABEL_OWNER = "io.hermes.multiusermgmt.owner"
LABEL_AGENT = "io.hermes.multiusermgmt.agent"
AGENT_DATA_DIR = host_install.AGENT_DATA_DIR
HERMES_SESSION_TITLE = "web-console"
# Time the supervised gateway gets to shut down cleanly before Podman kills it.
STOP_TIMEOUT_SECONDS = 20

# Runs as the image's main program (main-wrapper.sh drops it to the hermes user). The image seeds
# config.yaml with provider "auto" and an OpenRouter base_url, and Hermes lets config.yaml beat
# HERMES_INFERENCE_PROVIDER, so the endpoint must be written into config.yaml itself. Values arrive
# only as environment variables and are always quoted: user input is never part of the script text.
# A failed config step is reported but does not keep the gateway from starting. The per-agent settings
# (agent_settings.settings_env) follow the same pattern: MUM_CONFIG_SET holds "key=value" lines of
# whitelisted keys, applied with ``hermes config set``; keys applied before but gone now are unset.
# MUM_SOUL, when present, becomes SOUL.md. ``hermes`` reads no stdin here (</dev/null).
BOOT_SCRIPT = """\
home="${HERMES_HOME:-/opt/data}"
marker="$home/.multiusermgmt-model"
warn() { echo "[multiusermgmt] could not apply the configuration: $1" >&2; }
if [ -n "${MUM_MODEL_BASE_URL:-}" ]; then
  hermes config set model.provider custom </dev/null || warn provider
  hermes config set model.base_url "$MUM_MODEL_BASE_URL" </dev/null || warn base_url
  hermes config set model.default "$MUM_MODEL_NAME" </dev/null || warn model
  : > "$marker"
elif [ -f "$marker" ]; then
  hermes config set model.provider auto </dev/null || warn provider
  hermes config unset model.base_url </dev/null || warn base_url
  hermes config unset model.default </dev/null || warn model
  rm -f "$marker"
fi
settings_marker="$home/.multiusermgmt-settings"
keys=$(printf '%s\\n' "${MUM_CONFIG_SET:-}" | sed -n 's/=.*//p')
if [ -f "$settings_marker" ]; then
  while IFS= read -r key; do
    printf '%s\\n' "$keys" | grep -qxF -- "$key" || hermes config unset "$key" </dev/null || warn "$key"
  done < "$settings_marker"
fi
if [ -n "$keys" ]; then
  printf '%s\\n' "$MUM_CONFIG_SET" | while IFS= read -r line; do
    hermes config set "${line%%=*}" "${line#*=}" </dev/null || warn "${line%%=*}"
  done
  printf '%s\\n' "$keys" > "$settings_marker"
else
  rm -f "$settings_marker"
fi
soul_marker="$home/.multiusermgmt-soul"
if [ -n "${MUM_SOUL+set}" ]; then
  if printf '%s\\n' "$MUM_SOUL" > "$home/SOUL.md"; then : > "$soul_marker"; else warn SOUL.md; fi
elif [ -f "$soul_marker" ]; then
  rm -f "$home/SOUL.md" "$soul_marker"
fi
exec hermes gateway run
"""


class RuntimeUnavailable(RuntimeError):
    """The Podman service could not be reached or refused the request."""


class ContainerMissing(RuntimeUnavailable):
    """The agent's container no longer exists."""


@dataclass(frozen=True)
class AgentSpec:
    agent_id: str
    owner_id: str
    container_name: str
    volume_name: str | None  # legacy agents only
    image: str
    host: str = LOCAL_HOST
    data_dir: str | None = None  # host path of the agent's hermes-home (agent_data_dir)
    name: str = ""


HELPER_ROOT = "/agent-data"
IMAGE_HERMES_UID = 10000  # the Hermes image's ``hermes`` user (Dockerfile: useradd -u 10000)


def agent_relative_dir(owner_id: str, agent_id: str) -> str:
    """``users/<user id>/agents/<agent id>``; both must be UUIDs, so the path cannot leave the data root."""
    return f"users/{uuid.UUID(owner_id)}/agents/{uuid.UUID(agent_id)}"


def agent_data_dir(data_root: str, owner_id: str, agent_id: str) -> str:
    return f"{data_root.rstrip('/')}/{agent_relative_dir(owner_id, agent_id)}/hermes-home"


def data_root_of(spec: AgentSpec) -> str:
    """The data root a stored ``data_dir`` was created under (it may differ from today's setting)."""
    suffix = f"/{agent_relative_dir(spec.owner_id, spec.agent_id)}/hermes-home"
    if not spec.data_dir or not spec.data_dir.endswith(suffix):
        raise ValueError(f"unexpected agent data directory {spec.data_dir!r}")
    return spec.data_dir[: -len(suffix)] or "/"


# Helper container scripts. Paths arrive as environment variables, never as script text.
PREPARE_SCRIPT = """\
set -eu
dir="$HELPER_ROOT/$AGENT_REL"
mkdir -p "$dir/hermes-home"
chmod 700 "$HELPER_ROOT/users/$OWNER_ID" "$dir" "$dir/hermes-home"
printf '%s\\n' "$AGENT_MANIFEST" > "$dir/agent.json"
if [ -n "${HOME_UID:-}" ]; then chown "$HOME_UID:$HOME_UID" "$dir/hermes-home"; fi
"""
# ``hermes --version`` through the host-install launcher (which execs with "$@").
PROBE_HERMES_SCRIPT = "set -- --version\n" + host_install.LAUNCHER
# The web console talks ACP to each agent (acp_console.py); ``hermes acp`` needs Hermes' optional ``acp`` extra.
PROBE_ACP_SCRIPT = "set -- acp --check\n" + host_install.LAUNCHER
ACP_INSTALL_HINT = "hermes pm install --extra acp"
# Libpod API version used for the raw exec attach; Podman >= 4.4 (init.sh's minimum) serves it.
LIBPOD_API = "/v4.0.0/libpod"
REMOVE_SCRIPT = """\
set -eu
rm -rf "$HELPER_ROOT/$AGENT_REL"
rmdir "$HELPER_ROOT/users/$OWNER_ID/agents" "$HELPER_ROOT/users/$OWNER_ID" 2>/dev/null || true
"""


@dataclass(frozen=True)
class ContainerInfo:
    id: str
    name: str
    state: str
    agent_id: str | None


@dataclass(frozen=True)
class ExecOutput:
    stream: str  # "stdout" | "stderr"
    text: str


@dataclass(frozen=True)
class ExecExit:
    exit_code: int | None  # None: the run was cut off before Podman reported an exit status


ExecEvent = ExecOutput | ExecExit


@dataclass(frozen=True)
class ModelConfig:
    base_url: str
    model: str
    api_token: str | None


def model_env(config: ModelConfig | None) -> dict[str, str]:
    """Container environment for an agent's backend model (empty: the image's own defaults).

    ``MUM_MODEL_*`` drive ``BOOT_SCRIPT``. ``CUSTOM_BASE_URL`` also selects the endpoint at
    runtime. The token rides in ``OPENAI_API_KEY`` paired with ``OPENAI_BASE_URL``: Hermes then
    sends that key only to the configured endpoint's exact origin.
    """
    if config is None:
        return {}
    env = {"MUM_MODEL_BASE_URL": config.base_url, "MUM_MODEL_NAME": config.model,
           "CUSTOM_BASE_URL": config.base_url, "OPENAI_BASE_URL": config.base_url}
    if config.api_token:
        env["OPENAI_API_KEY"] = config.api_token
    return env


class AgentRuntime(Protocol):
    """``host`` is a name from ``Settings.hosts()``; ``AgentSpec.host`` says where an agent lives."""

    def provision(self, spec: AgentSpec, env: dict[str, str]) -> str: ...
    def replace(self, spec: AgentSpec, env: dict[str, str]) -> str: ...
    def list_containers(self, host: str, owner_id: str) -> list[ContainerInfo]: ...
    def list_managed_containers(self, host: str) -> list[ContainerInfo]: ...
    def ensure_running(self, host: str, container_name: str) -> None: ...
    def pause(self, host: str, container_name: str) -> None: ...
    def resume(self, host: str, container_name: str) -> None: ...
    def remove(self, spec: AgentSpec) -> None: ...
    def exec_stream(self, host: str, container_name: str, argv: list[str]) -> Iterator[ExecEvent]: ...
    def open_console(self, host: str, container_name: str, argv: list[str]) -> socket.socket: ...
    def ping(self, host: str) -> None: ...
    def probe(self, host: str) -> dict: ...
    def close(self) -> None: ...


def console_session_title(generation: int) -> str:
    """The Hermes session the web console continues; a new generation starts a fresh one."""
    return HERMES_SESSION_TITLE if generation == 0 else f"{HERMES_SESSION_TITLE}-{generation}"


def hermes_console_command(text: str, generation: int = 0) -> list[str]:
    """argv for one console message. ``--query=`` keeps text that starts with ``-`` from parsing as a flag."""
    return ["hermes", "chat", "-Q", f"--continue={console_session_title(generation)}", "--create-if-missing",
            f"--query={text}"]


def _labels(spec: AgentSpec) -> dict[str, str]:
    return {LABEL_MANAGED: "true", LABEL_OWNER: spec.owner_id, LABEL_AGENT: spec.agent_id}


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
    path = Path(tempfile.gettempdir()) / f"hermes-mum-{os.getuid()}"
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
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()

    def command(self) -> list[str]:
        argv = ["ssh", "-N", "-T",
                "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "ExitOnForwardFailure=yes",
                "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3",
                "-o", "StreamLocalBindUnlink=yes",
                "-L", f"{self.local_socket}:{self._remote_socket}"]
        if self._port:
            argv += ["-p", str(self._port)]
        if self._identity:
            argv += ["-i", self._identity, "-o", "IdentitiesOnly=yes"]
        return argv + [self.destination]

    def ensure(self) -> Path:
        """The local socket, (re)starting ssh if needed. OpenSSH opens it only after authenticating."""
        with self._lock:
            if self._proc is not None and self._proc.poll() is None and self.local_socket.exists():
                return self.local_socket
            self._stop()
            self.local_socket.unlink(missing_ok=True)
            self._proc = subprocess.Popen(self.command(), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                          stderr=subprocess.PIPE)
            deadline = time.monotonic() + self.START_TIMEOUT_SECONDS
            while not self.local_socket.exists():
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

    def _socket_path(self, host: HostConfig) -> Path:
        """The Podman API socket for ``host`` on this machine: its own, or the local end of its SSH tunnel."""
        url = host.podman_url
        if urlsplit(url).scheme == "ssh":
            with self._tunnels_lock:
                tunnel = self._tunnels.get(host.name)
                if tunnel is None:
                    tunnel = self._tunnels[host.name] = SshTunnel(host, _tunnel_dir())
            return tunnel.ensure()
        return Path(urlsplit(url).path)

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

    def provision(self, spec: AgentSpec, env: dict[str, str]) -> str:
        """Pull the image if missing, create the agent's data directory and container, start it; returns the
        container id."""
        with self._client(spec.host) as client:
            client.images.pull(spec.image, policy="missing")
            if spec.data_dir:
                self._prepare_data_dir(client, spec)
            else:
                client.volumes.create(spec.volume_name, labels=_labels(spec))
            try:
                container = self._create(client, spec, env, spec.container_name)
                container.start()
            except Exception:
                self._remove_quietly(client, spec)
                raise
            return container.id

    def replace(self, spec: AgentSpec, env: dict[str, str]) -> str:
        """Swap the agent's container for one created with ``env``; the data volume is kept.

        The new container is created before the old one is touched, so a failed create leaves the
        agent as it was. Returns the new container id.
        """
        staging = f"{spec.container_name}-next"
        with self._client(spec.host) as client:
            old = client.containers.get(spec.container_name)
            try:
                client.containers.get(staging).remove(force=True)  # left over from an interrupted swap
            except NotFound:
                pass
            new = self._create(client, spec, env, staging)
            try:
                old.stop(timeout=STOP_TIMEOUT_SECONDS, ignore=True)
                old.remove(force=True)
            except Exception:
                new.remove(force=True)
                raise
            new.rename(spec.container_name)
            new.start()
            return new.id

    def _ensure_local_root(self, host: str, root: str) -> None:
        """A unix:// host is this machine: create the data root here. A remote host must already have it."""
        config = next(h for h in self._settings.hosts() if h.name == host)
        if urlsplit(config.podman_url).scheme == "unix":
            Path(root).mkdir(mode=0o700, parents=True, exist_ok=True)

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
            network_mode="none", security_opt=["no-new-privileges"],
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

    def _prepare_data_dir(self, client: PodmanClient, spec: AgentSpec) -> None:
        root = data_root_of(spec)
        self._ensure_local_root(spec.host, root)
        manifest = json.dumps({"user_id": spec.owner_id, "agent_id": spec.agent_id, "agent_name": spec.name,
                               "host": spec.host, "container": spec.container_name,
                               "hermes_home": spec.data_dir, "mounted_at": AGENT_DATA_DIR,
                               "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())},
                              ensure_ascii=False)
        env = {"AGENT_REL": agent_relative_dir(spec.owner_id, spec.agent_id), "OWNER_ID": spec.owner_id,
               "AGENT_MANIFEST": manifest}
        if self._settings.hermes_install is None:
            # Image mode: Hermes runs as the image's hermes user; host-install mode runs as the service user.
            env["HOME_UID"] = str(IMAGE_HERMES_UID)
        self._run_helper(client, spec.image, root, PREPARE_SCRIPT, env)

    def _create(self, client: PodmanClient, spec: AgentSpec, env: dict[str, str], name: str):
        s = self._settings
        options: dict = {"mounts": []}
        script = BOOT_SCRIPT
        if s.hermes_install is not None:
            # Platform variables last: neither AGENT_ENV_FILE nor a model config may move the install.
            env = {**env, **s.hermes_install.container_env()}
            script = host_install.PRELUDE + BOOT_SCRIPT
            options = {"mounts": s.hermes_install.mounts(), "userns_mode": "keep-id", "init": True,
                       "cap_drop": ["ALL"], "working_dir": AGENT_DATA_DIR}
        if spec.data_dir:
            options["mounts"] = [*options["mounts"], {"type": "bind", "source": spec.data_dir,
                                                       "target": AGENT_DATA_DIR, "read_only": False}]
        else:
            options["volumes"] = {spec.volume_name: {"bind": AGENT_DATA_DIR, "mode": "rw"}}
        if not options["mounts"]:
            del options["mounts"]
        return client.containers.create(
            spec.image,
            command=["sh", "-c", script],
            name=name,
            hostname="hermes-agent",
            labels=_labels(spec),
            environment={**s.agent_env, **env},
            restart_policy={"Name": "always"},
            mem_limit=s.agent_memory_limit,
            nano_cpus=int(s.agent_cpus * 1_000_000_000),
            pids_limit=s.agent_pids_limit,
            security_opt=["no-new-privileges"],
            **options,
        )

    def _remove_quietly(self, client: PodmanClient, spec: AgentSpec) -> None:
        """Best-effort cleanup after a failed create, so a retry does not hit name conflicts. A data
        directory is kept: deleting the agent removes it."""
        removals = [lambda: client.containers.get(spec.container_name).remove(force=True)]
        if spec.volume_name:
            removals.append(lambda: client.volumes.get(spec.volume_name).remove(force=True))
        for remove in removals:
            try:
                remove()
            except (PodmanError, requests.RequestException):
                logger.debug("cleanup after failed provisioning of %s", spec.container_name, exc_info=True)

    def remove(self, spec: AgentSpec) -> None:
        """Delete the agent for good: its container (and an interrupted swap's), its volume or data directory.
        Idempotent: parts already gone are skipped."""
        with self._client(spec.host) as client:
            for name in (spec.container_name, f"{spec.container_name}-next"):
                try:
                    client.containers.get(name).remove(force=True)
                except NotFound:
                    pass
            if spec.volume_name:
                try:
                    client.volumes.get(spec.volume_name).remove(force=True)
                except NotFound:
                    pass
            if spec.data_dir:
                root = data_root_of(spec)
                config = next(h for h in self._settings.hosts() if h.name == spec.host)
                if urlsplit(config.podman_url).scheme == "unix" and not Path(root).is_dir():
                    return  # nothing was ever written here
                client.images.pull(spec.image, policy="missing")
                self._run_helper(client, spec.image, root, REMOVE_SCRIPT,
                                 {"AGENT_REL": agent_relative_dir(spec.owner_id, spec.agent_id),
                                  "OWNER_ID": spec.owner_id})

    def list_containers(self, host: str, owner_id: str) -> list[ContainerInfo]:
        return self._list(host, [f"{LABEL_MANAGED}=true", f"{LABEL_OWNER}={owner_id}"])

    def list_managed_containers(self, host: str) -> list[ContainerInfo]:
        """Every container this platform created on ``host``, across all users."""
        return self._list(host, [f"{LABEL_MANAGED}=true"])

    def probe(self, host: str) -> dict:
        """Everything an agent on ``host`` needs, checked through that host's Podman API (and tunnel):
        rootless Podman, the agent image, the data root and, in host-install mode, the Hermes install.
        Raises RuntimeUnavailable naming the first problem. Used before a host is added (hosts.py)."""
        s = self._settings
        image = s.container_image()
        root = s.data_root(host)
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
                try:
                    self._run_helper(client, image, None, PROBE_ACP_SCRIPT, env, mounts=s.hermes_install.mounts(),
                                     keep_id=True)
                except RuntimeUnavailable as exc:
                    raise RuntimeUnavailable(f"the Hermes install on host {host} lacks ACP support, which the web "
                                             f"console needs; run there: {ACP_INSTALL_HINT} ({exc})") from None
        return facts

    def ping(self, host: str) -> None:
        with self._client(host) as client:
            if not client.ping():
                raise RuntimeUnavailable(f"Podman on host {host} did not answer the ping")

    def _list(self, host: str, labels: list[str]) -> list[ContainerInfo]:
        with self._client(host) as client:
            containers = client.containers.list(all=True, filters={"label": labels})
            return [ContainerInfo(id=c.id, name=c.name, state=c.status, agent_id=c.labels.get(LABEL_AGENT))
                    for c in containers]

    def ensure_running(self, host: str, container_name: str) -> None:
        with self._client(host) as client:
            container = client.containers.get(container_name)
            if container.status != "running":
                container.start()

    def restart(self, host: str, container_name: str) -> None:
        """Restart a running container, e.g. so it runs the host's Hermes after ``hermes update``."""
        with self._client(host) as client:
            client.containers.get(container_name).restart(timeout=STOP_TIMEOUT_SECONDS)

    def pause(self, host: str, container_name: str) -> None:
        """Stop the container, keeping it and the agent's data. Idempotent.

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

    def _container_argv(self, argv: list[str]) -> list[str]:
        if self._settings.hermes_install is not None and argv[:1] == ["hermes"]:
            # Not the launcher file in the agent's volume: the user can change that one.
            return ["sh", "-c", host_install.LAUNCHER, "hermes", *argv[1:]]
        return argv

    def open_console(self, host: str, container_name: str, argv: list[str]) -> socket.socket:
        """Start ``argv`` in the container with stdin attached and return the connection carrying it.

        Like ``podman exec -i``: the exec is created through the API, then started on a raw connection to
        the Podman socket, which Podman takes over. From then on the socket carries the program's stdin
        (raw bytes) one way and its stdout/stderr as multiplexed frames the other (``acp_console.ExecStream``).
        Closing the socket closes the program's stdin. No shell is involved unless ``argv`` names one."""
        config = self._hosts.get(host)
        if config is None:
            raise RuntimeUnavailable(f"agent host {host!r} is not configured (AGENT_HOSTS_FILE)")
        with self._client(host) as client:
            created = client.api.post(f"/containers/{container_name}/exec", data=json.dumps(
                {"AttachStdin": True, "AttachStdout": True, "AttachStderr": True, "Tty": False,
                 "Cmd": self._container_argv(argv)}))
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
            body = json.dumps({"Detach": False, "Tty": False}).encode()
            sock.sendall(
                f"POST {LIBPOD_API}/exec/{exec_id}/start HTTP/1.1\r\nHost: podman\r\n"
                f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n"
                "Connection: Upgrade\r\nUpgrade: tcp\r\n\r\n".encode() + body)
            head = _read_http_head(sock)
            status = head.split(b" ", 2)[1:2]
            if status not in ([b"101"], [b"200"]):
                raise RuntimeUnavailable(f"Podman refused the console exec: {head.splitlines()[0].decode(errors='replace')}")
            sock.settimeout(None)
            return sock
        except (OSError, IndexError) as exc:
            sock.close()
            raise RuntimeUnavailable(f"console exec on host {host} failed: {exc}") from exc
        except RuntimeUnavailable:
            sock.close()
            raise

    def exec_stream(self, host: str, container_name: str, argv: list[str]) -> Iterator[ExecEvent]:
        """Run ``argv`` in the container, yielding output as it arrives, then one ``ExecExit``."""
        timeout = self._settings.agent_exec_timeout_seconds
        deadline = time.monotonic() + timeout
        argv = self._container_argv(argv)
        with self._client(host) as client:
            api = client.api
            created = api.post(f"/containers/{container_name}/exec", data=json.dumps(
                {"AttachStdout": True, "AttachStderr": True, "AttachStdin": False, "Tty": False, "Cmd": argv}))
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
