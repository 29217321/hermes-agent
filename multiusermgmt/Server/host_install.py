"""Run agent containers on the Hermes installed for the service user on the host (``HERMES_INSTALL_DIR``).

A Hermes source install keeps three things outside each agent's data:

    <install dir>              the checkout, e.g. ~/.hermes/hermes-agent
    <home>/installs/<key>/     its dependency state; facts.json names the committed environment (venv)
    <home>/tools/              the managed Python that venv runs on

where ``<home>`` is the data root that owns the install (by default the parent of the checkout, i.e.
~/.hermes) and ``<key>`` is ``pm.environments.install_key``. All three are mounted read-only into every
agent container at the same absolute paths (the venv and its interpreter link to each other by absolute
path). ``<home>`` itself is never mounted: it holds the service user's own config, ``.env`` and credentials.

Each container runs Hermes the way the installer intends for a sandbox (``pm.environments.
named_install_state_dir``): on the committed environment's interpreter, with ``HERMES_INSTALL_STATE_DIR``
inside the agent's own data. Hermes then neither builds a private dependency environment (~700 MB per
home otherwise) nor writes into the shared install. ``HERMES_HOME`` and ``HOME`` are the agent's volume,
so config, sessions, memory, skills, logs and the gateway's lock files stay per agent.

The environment is resolved from facts.json each time a container starts or a console command runs, so
after ``hermes update`` on the host a restart picks up the new code and dependencies.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

AGENT_DATA_DIR = "/opt/data"
LAUNCHER_DIR = f"{AGENT_DATA_DIR}/.multiusermgmt/bin"

# What ``hermes_cli._launchers.runtime_command`` runs, with the checkout taken from the environment so no
# path is spliced into code.
BOOT_PY = ("import os, sys, runpy; os.environ.pop('PYTHONHOME', None); os.environ.pop('PYTHONPATH', None); "
           "os.environ.pop('VIRTUAL_ENV', None); sys.path.insert(0, os.environ['MUM_HERMES_ROOT']); "
           "import hermes_bootstrap; runpy.run_module('hermes_cli.main', run_name='__main__', alter_sys=True)")

# ``hermes "$@"`` inside a container: find the committed venv in facts.json (pretty-printed or not) and
# start Hermes on it. Used as ``sh -c LAUNCHER hermes ARGS...`` and installed as the container's ``hermes``.
LAUNCHER = r"""venv=$(awk '/"venv"[[:space:]]*:/ { found = 1 }
  found && /"environment"[[:space:]]*:/ {
    sub(/.*"environment"[[:space:]]*:[[:space:]]*"/, ""); sub(/".*/, ""); print; exit }' \
  "$MUM_HERMES_STATE/facts.json" 2>/dev/null)
if [ -z "$venv" ] || [ ! -x "$venv/bin/python" ]; then
  echo "[multiusermgmt] no usable Hermes environment in $MUM_HERMES_STATE/facts.json; run 'hermes pm repair' on the host" >&2
  exit 127
fi
exec "$venv/bin/python" -I -c "$MUM_HERMES_BOOT_PY" "$@"
"""

# Runs before agent_runtime.BOOT_SCRIPT, which then calls ``hermes`` from PATH like in the image.
PRELUDE = """\
mkdir -p "$MUM_LAUNCHER_DIR"
printf '#!/bin/sh\\n%s' "$MUM_HERMES_LAUNCHER" > "$MUM_LAUNCHER_DIR/hermes"
chmod 755 "$MUM_LAUNCHER_DIR/hermes"
"""


class InstallError(ValueError):
    """The host install cannot be used for agent containers."""


def install_key(root: Path) -> str:
    """Same as ``pm.environments.install_key``."""
    return hashlib.sha256(str(root.resolve()).encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class HostInstall:
    root: Path
    home: Path

    @property
    def state_dir(self) -> Path:
        return self.home / "installs" / install_key(self.root)

    @property
    def tools_dir(self) -> Path:
        return self.home / "tools"

    def environment(self) -> Path:
        """The committed dependency environment (a venv) recorded in facts.json."""
        facts = self.state_dir / "facts.json"
        try:
            return Path(json.loads(facts.read_text(encoding="utf-8"))["packages"]["venv"]["environment"])
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise InstallError(f"{facts} does not name a dependency environment ({exc}); "
                               f"start `hermes` once on the host or run `hermes pm repair`") from None

    def check(self) -> None:
        """Everything a container needs lies inside the three read-only mounts."""
        if not (self.root / "hermes_bootstrap.py").is_file():
            raise InstallError(f"HERMES_INSTALL_DIR {self.root} is not a Hermes source install")
        if self.root.resolve() == self.home.resolve():
            raise InstallError("HERMES_INSTALL_DIR must be the checkout, not the Hermes home that holds it")
        venv = self.environment()
        python = (venv / "bin" / "python").resolve()
        if not python.is_file():
            raise InstallError(f"{venv} has no Python; run `hermes pm repair` on the host")
        mounted = [self.state_dir.resolve(), self.tools_dir.resolve()]
        if not any(venv.resolve().is_relative_to(m) for m in mounted) or not python.is_relative_to(mounted[1]):
            raise InstallError(f"the Hermes environment {venv} (Python {python}) lies outside {self.state_dir} "
                               f"and {self.tools_dir}; only installs made by the Hermes installer are supported")

    def mounts(self) -> list[dict]:
        return [{"type": "bind", "source": str(path), "target": str(path), "read_only": True}
                for path in (self.root.resolve(), self.state_dir.resolve(), self.tools_dir.resolve())]

    def container_env(self) -> dict[str, str]:
        return {
            "HOME": AGENT_DATA_DIR,
            "HERMES_HOME": AGENT_DATA_DIR,
            # Locks and markers of this process tree; read-only install state is never written.
            "HERMES_INSTALL_STATE_DIR": f"{AGENT_DATA_DIR}/.multiusermgmt/install-state",
            "MUM_HERMES_ROOT": str(self.root.resolve()),
            "MUM_HERMES_STATE": str(self.state_dir.resolve()),
            "MUM_HERMES_BOOT_PY": BOOT_PY,
            "MUM_HERMES_LAUNCHER": LAUNCHER,
            "MUM_LAUNCHER_DIR": LAUNCHER_DIR,
            "PATH": f"{LAUNCHER_DIR}:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        }
