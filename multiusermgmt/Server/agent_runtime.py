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

Every method is blocking; call it from a worker thread.
"""

from __future__ import annotations

import codecs
import json
import logging
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Protocol

import requests
import urllib3
from podman import PodmanClient
from podman.api import stream_frames
from podman.errors import APIError, NotFound, PodmanError

from config import Settings

logger = logging.getLogger(__name__)

LABEL_MANAGED = "io.hermes.multiusermgmt.managed"
LABEL_OWNER = "io.hermes.multiusermgmt.owner"
LABEL_AGENT = "io.hermes.multiusermgmt.agent"
AGENT_DATA_DIR = "/opt/data"
HERMES_SESSION_TITLE = "web-console"
# Time the supervised gateway gets to shut down cleanly before Podman kills it.
STOP_TIMEOUT_SECONDS = 20

# Runs as the image's main program (main-wrapper.sh drops it to the hermes user). The image seeds
# config.yaml with provider "auto" and an OpenRouter base_url, and Hermes lets config.yaml beat
# HERMES_INFERENCE_PROVIDER, so the endpoint must be written into config.yaml itself. Values arrive
# only as environment variables and are always quoted: user input is never part of the script text.
# A failed config step is reported but does not keep the gateway from starting.
BOOT_SCRIPT = """\
marker="${HERMES_HOME:-/opt/data}/.multiusermgmt-model"
warn() { echo "[multiusermgmt] could not apply the model configuration: $1" >&2; }
if [ -n "${MUM_MODEL_BASE_URL:-}" ]; then
  hermes config set model.provider custom || warn provider
  hermes config set model.base_url "$MUM_MODEL_BASE_URL" || warn base_url
  hermes config set model.default "$MUM_MODEL_NAME" || warn model
  : > "$marker"
elif [ -f "$marker" ]; then
  hermes config set model.provider auto || warn provider
  hermes config unset model.base_url || warn base_url
  hermes config unset model.default || warn model
  rm -f "$marker"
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
    volume_name: str
    image: str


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
    def provision(self, spec: AgentSpec, env: dict[str, str]) -> str: ...
    def replace(self, spec: AgentSpec, env: dict[str, str]) -> str: ...
    def list_containers(self, owner_id: str) -> list[ContainerInfo]: ...
    def list_managed_containers(self) -> list[ContainerInfo]: ...
    def ensure_running(self, container_name: str) -> None: ...
    def stop(self, container_name: str) -> None: ...
    def exec_stream(self, container_name: str, argv: list[str]) -> Iterator[ExecEvent]: ...


def hermes_console_command(text: str) -> list[str]:
    """argv for one console message. ``--query=`` keeps text that starts with ``-`` from parsing as a flag."""
    return ["hermes", "chat", "-Q", f"--continue={HERMES_SESSION_TITLE}", "--create-if-missing", f"--query={text}"]


def _labels(spec: AgentSpec) -> dict[str, str]:
    return {LABEL_MANAGED: "true", LABEL_OWNER: spec.owner_id, LABEL_AGENT: spec.agent_id}


class PodmanRuntime:
    def __init__(self, settings: Settings, client_factory: Callable[[], PodmanClient] | None = None) -> None:
        self._settings = settings
        self._client_factory = client_factory or (lambda: PodmanClient(base_url=settings.podman_url, timeout=60))

    @contextmanager
    def _client(self) -> Iterator[PodmanClient]:
        try:
            client = self._client_factory()
        except (PodmanError, requests.RequestException, OSError) as exc:
            raise RuntimeUnavailable(f"cannot connect to Podman at {self._settings.podman_url}: {exc}") from exc
        try:
            yield client
        except NotFound as exc:
            raise ContainerMissing(str(exc)) from exc
        except (PodmanError, requests.RequestException, urllib3.exceptions.HTTPError, OSError) as exc:
            raise RuntimeUnavailable(str(exc)) from exc
        finally:
            client.close()

    def provision(self, spec: AgentSpec, env: dict[str, str]) -> str:
        """Pull the image if missing, create the data volume and container, start it; returns the container id."""
        with self._client() as client:
            client.images.pull(spec.image, policy="missing")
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
        with self._client() as client:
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

    def _create(self, client: PodmanClient, spec: AgentSpec, env: dict[str, str], name: str):
        s = self._settings
        return client.containers.create(
            spec.image,
            command=["sh", "-c", BOOT_SCRIPT],
            name=name,
            hostname="hermes-agent",
            labels=_labels(spec),
            environment={**s.agent_env, **env},
            volumes={spec.volume_name: {"bind": AGENT_DATA_DIR, "mode": "rw"}},
            restart_policy={"Name": "always"},
            mem_limit=s.agent_memory_limit,
            nano_cpus=int(s.agent_cpus * 1_000_000_000),
            pids_limit=s.agent_pids_limit,
            security_opt=["no-new-privileges"],
        )

    def _remove_quietly(self, client: PodmanClient, spec: AgentSpec) -> None:
        """Best-effort cleanup after a failed create, so a retry does not hit name conflicts."""
        for remove in (lambda: client.containers.get(spec.container_name).remove(force=True),
                       lambda: client.volumes.get(spec.volume_name).remove(force=True)):
            try:
                remove()
            except (PodmanError, requests.RequestException):
                logger.debug("cleanup after failed provisioning of %s", spec.container_name, exc_info=True)

    def list_containers(self, owner_id: str) -> list[ContainerInfo]:
        return self._list([f"{LABEL_MANAGED}=true", f"{LABEL_OWNER}={owner_id}"])

    def list_managed_containers(self) -> list[ContainerInfo]:
        """Every container this platform created, across all users."""
        return self._list([f"{LABEL_MANAGED}=true"])

    def _list(self, labels: list[str]) -> list[ContainerInfo]:
        with self._client() as client:
            containers = client.containers.list(all=True, filters={"label": labels})
            return [ContainerInfo(id=c.id, name=c.name, state=c.status, agent_id=c.labels.get(LABEL_AGENT))
                    for c in containers]

    def ensure_running(self, container_name: str) -> None:
        with self._client() as client:
            container = client.containers.get(container_name)
            if container.status != "running":
                container.start()

    def stop(self, container_name: str) -> None:
        """Stop the container for good. Idempotent: an already stopped container is left as it is.

        The restart policy is dropped first so ``podman-restart.service`` does not revive it at boot.
        Podman 4.x (Ubuntu 24.04) cannot change it on an existing container; there the server's
        start-up pass (``agents_routes.stop_terminated_containers``) stops revived containers again.
        """
        with self._client() as client:
            container = client.containers.get(container_name)
            try:
                container.update(restart_policy="no")
            except (APIError, PodmanError):
                logger.info("Podman kept the restart policy of %s; the start-up pass will re-stop it",
                            container_name, exc_info=True)
            container.stop(timeout=STOP_TIMEOUT_SECONDS, ignore=True)

    def exec_stream(self, container_name: str, argv: list[str]) -> Iterator[ExecEvent]:
        """Run ``argv`` in the container, yielding output as it arrives, then one ``ExecExit``."""
        timeout = self._settings.agent_exec_timeout_seconds
        deadline = time.monotonic() + timeout
        with self._client() as client:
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
