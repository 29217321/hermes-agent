"""Unprivileged client of the local or SSH-forwarded host isolation socket."""

import json
from pathlib import Path
import socket
import sys

SOCKET = Path("/run/tanggou-isolation.sock")


def request(path: Path, action: str, root: str, gib: int, **target) -> str:
    if not 1 <= gib <= 65536:
        raise ValueError("Host isolation requires a project quota")
    payload = dict(action=action, root=root, gib=gib, **target)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(30)
        client.connect(str(path))
        client.sendall(json.dumps(payload).encode() + b"\n")
        with client.makefile("rb") as stream:
            line = stream.readline(4096)
    if not line.endswith(b"\n"):
        raise ValueError("Incomplete isolation response")
    response = json.loads(line)
    if not isinstance(response, dict) or response.get("ok") is not True:
        raise ValueError(response.get("error", "Isolation denied") if isinstance(response, dict)
                         else "Invalid isolation response")
    identity = response.get("identity", "")
    if action in ("protect", "verify"):
        prefix = f"{target['pid']}:"
        if not isinstance(identity, str) or not identity.startswith(prefix) or not identity[len(prefix):].isdecimal():
            raise ValueError("Isolation response does not identify the running container")
    return identity


if __name__ == "__main__":
    try:
        relay = request(SOCKET, "check", sys.argv[1], int(sys.argv[2]))
        if relay != sys.argv[3]:
            raise ValueError("主机的模型中继地址与配置不一致")
    except (OSError, ValueError) as exc:
        raise SystemExit(f"主机隔离检查失败：{exc}") from exc
