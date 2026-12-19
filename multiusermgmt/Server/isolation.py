"""Root-owned, socket-activated isolation service for one rootless Podman host."""

import argparse
import ctypes
from ipaddress import IPv4Address, IPv4Network
import json
import logging
import os
from pathlib import Path
import secrets
import socket
import stat
import struct
import subprocess
import time
import uuid
from types import SimpleNamespace
from urllib.parse import urlsplit

GATES = Path("/var/lib/tanggou-gates")
POLICY = Path("/etc/tanggou-quota.json")
PROJECTS = Path("/var/lib/tanggou-projects")
LABEL = "io.hermes.multiusermgmt."
ERRORS = (OSError, ValueError, KeyError, TypeError, IndexError, subprocess.SubprocessError)


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _identity(pid: int) -> str:
    _require(pid > 1, "Container must be running")
    proc = Path("/proc") / str(pid)
    start = (proc / "stat").read_text().rsplit(")", 1)[1].split()[19]
    return f"{pid}:{start}"


def _check_limits(proc: Path) -> None:
    group = (proc / "cgroup").read_text().strip()
    _require(group.startswith("0::/") and "\n" not in group, "Unified cgroup v2 required")
    directory = Path("/sys/fs/cgroup") / group[4:]
    for name in ("cpu.max", "memory.max", "pids.max"):
        limit = (directory / name).read_text().split()[0]
        _require(limit.isdecimal() and int(limit) > 0, f"Missing container limit: {name}")


def _trusted_dir(path: Path):
    path.mkdir(mode=0o755, exist_ok=True)
    info = path.lstat()
    _require(info.st_uid == 0 and stat.S_ISDIR(info.st_mode) and not info.st_mode & 0o022,
             "Unsafe isolation directory")


def _project(fd: int, project: int, *, assign=False):
    import fcntl

    # Linux fs.h: FS_IOC_FSGETXATTR / FS_IOC_FSSETXATTR, FS_XFLAG_PROJINHERIT.
    attrs = bytearray(28)
    fcntl.ioctl(fd, 0x801C581F, attrs)
    flags, _, _, current = struct.unpack_from("=4I", attrs)
    if assign and not current:
        _require(not os.listdir(fd), "Only an empty new account directory can be assigned")
        struct.pack_into("=I", attrs, 0, flags | 0x200)
        struct.pack_into("=I", attrs, 12, project)
        fcntl.ioctl(fd, 0x401C5820, attrs)
        return _project(fd, project)
    _require(current == project and flags & 0x200, "Wrong project ID or project inheritance is off")


def _filesystem(directory: Path) -> str:
    device, fs, options = subprocess.check_output(
        ["findmnt", "-n", "-o", "SOURCE,FSTYPE,OPTIONS", "-T", str(directory)], text=True).split()
    _require(fs == "ext4" and "prjquota" in options.split(","), "ext4 with prjquota required")
    _require({"noexec", "nodev", "nosuid"} <= set(options.split(",")),
             "Data storage requires noexec,nodev,nosuid")
    _require(os.stat(device).st_rdev == directory.stat().st_dev, "Unexpected filesystem device")
    return device


def _limits(device: str, project: int):
    # quotactl(Q_GETQUOTA, PRJQUOTA) returns the hard block limit in KiB.
    quota = (ctypes.c_uint64 * 9)()
    libc = ctypes.CDLL(None, use_errno=True)

    if libc.quotactl(ctypes.c_uint(0x80000702), os.fsencode(device), project, ctypes.byref(quota)):
        raise OSError(ctypes.get_errno(), "Cannot read project quota")
    return quota


def _check_space(fd: int, gib: int):
    stats = os.fstatvfs(fd)
    _require(stats.f_blocks * stats.f_frsize == gib * 1024**3,
             "ext4 is not reporting the expected project limit")


def _provision(root: Path, uid: int, user: uuid.UUID, gib: int, assign: bool) -> int:
    import fcntl

    device = _filesystem(root)
    flags = os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(root / "users", flags)
    try:
        fd = os.open(str(user), flags, dir_fd=parent)
    finally:
        os.close(parent)
    try:
        info = os.fstat(fd)
        _require(info.st_uid == uid and info.st_dev == root.stat().st_dev, "Unexpected user directory")
        record = PROJECTS / str(user)
        # Persist the reservation before setquota so a failed first creation is retryable.
        with (PROJECTS / "lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if not record.exists():
                _require(assign and not os.listdir(fd), "Only new empty account directories can be provisioned")
                project = 2**30 + secrets.randbelow(2**30)
                _require(not any(_limits(device, project)[:6]), "Project ID in use; retry provisioning")
                record.write_text(str(project))
            project = int(record.read_text())
            limit = gib * 1024**2
            if assign and _limits(device, project)[0] != limit:
                subprocess.run(["setquota", "-P", str(project), "0", str(limit), "0", "0", device], check=True)
            _require(_limits(device, project)[0] == limit, "Unexpected project hard limit")
            _project(fd, project, assign=assign)
            _check_space(fd, gib)
            return project
    finally:
        os.close(fd)


def private_relay(url: str) -> str:
    """Only a literal RFC1918 HTTPS endpoint can be pinned by the host administrator."""
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname:
        return ""
    try:
        address = IPv4Address(parsed.hostname)
    except ValueError:
        return ""
    if not any(address in IPv4Network(block) for block in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")):
        return ""
    _require(address not in IPv4Network("10.0.2.0/24") and parsed.port != 0 and parsed.username is None,
             "Invalid relay address or reserved slirp network")
    return f"https://{address}:{parsed.port or 443}"


def network_rules(relay: str = "") -> str:
    # nft byte rates use KiB. Police the two directions independently, inside the container netns.
    rate = 10 * 1_000_000 // 8192
    exception = ""
    if relay:
        _require(private_relay(relay) == relay, "Invalid host relay policy")
        endpoint = urlsplit(relay)
        exception = f"  ip daddr {endpoint.hostname} tcp dport {endpoint.port} accept\n"
    return f"""add table inet tanggou
delete table inet tanggou
table inet tanggou {{
 chain outbound {{
  type filter hook output priority 0; policy drop;
  oifname "lo" accept
  limit rate over {rate} kbytes/second burst 128 kbytes drop
  ip daddr 10.0.2.3 meta l4proto {{ tcp, udp }} th dport 53 accept
{exception}  ip daddr {{ 0.0.0.0/8, 10.0.0.0/8, 100.64.0.0/10, 127.0.0.0/8, 169.254.0.0/16, 172.16.0.0/12, 192.0.0.0/24, 192.168.0.0/16, 198.18.0.0/15, 224.0.0.0/3 }} drop
  meta nfproto ipv4 accept
 }}
 chain inbound {{
  type filter hook input priority 0; policy drop;
  iifname "lo" accept
  limit rate over {rate} kbytes/second burst 128 kbytes drop
  ct state established,related accept
 }}
}}
"""


def protect(directory: Path, args, records, *, verify_only):
    pid = args.pid
    identity = _identity(pid)
    proc = Path("/proc") / str(pid)
    _check_limits(proc)
    status = dict(line.split(":", 1) for line in (proc / "status").read_text().splitlines() if ":" in line)
    _require(int(status["Uid"].split()[1]) == args.uid and int(status["NoNewPrivs"]) == 1
             and int(status["CapEff"], 16) == 0 and int(status["CapBnd"], 16) == 0,
             "Expected unprivileged keep-id container with all capabilities dropped")
    home = directory / "containers" / str(args.container) / "hermes-home"
    mounted = proc / "root/opt/data"
    _require(home.resolve(strict=True) == home and home.samefile(mounted),
             "The container does not mount this user's data")
    gate = GATES / str(args.user)
    gate_mount = proc / "root/etc/tanggou-gate"
    _require(gate.samefile(gate_mount) and os.statvfs(gate_mount).f_flag & os.ST_RDONLY,
             "Missing read-only isolation gate")
    _require((proc / "ns/user").stat().st_ino != Path("/proc/self/ns/user").stat().st_ino,
             "Expected a private user namespace")
    required = os.ST_NOEXEC | os.ST_NODEV | os.ST_NOSUID
    _require(os.statvfs(mounted).f_flag & required == required,
             "Container /opt/data requires noexec,nodev,nosuid")
    fd = os.open(home, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        _project(fd, args.project)
        _require(os.fstat(fd).st_dev == directory.stat().st_dev, "Unexpected data filesystem")
    finally:
        os.close(fd)
    net = os.open(proc / "ns/net", os.O_RDONLY)
    try:
        _require(os.fstat(net).st_ino != Path("/proc/1/ns/net").stat().st_ino
                 and os.fstat(net).st_ino != Path("/proc/self/ns/net").stat().st_ino,
                 "Refusing to change host networking")
        inode = os.fstat(net).st_ino
        _require(identity == _identity(pid), "Container changed")
        cmd = ["nsenter", f"--net=/proc/self/fd/{net}", "--", "nft"]
        key = (identity, inode, args.container)
        rules = _enforce(cmd, net, key, records.get(args.user), verify_only, args.relay)
    finally:
        os.close(net)
    _require(identity == _identity(pid) and (proc / "ns/net").stat().st_ino == inode,
             "Process changed during verification")
    ready = gate / "ready"
    marker = f"{identity.split(':')[1]}:{inode}"
    if not ready.exists() or ready.read_text() != marker:
        _require(not verify_only, "Isolation gate not ready")
        tmp = gate / "ready.tmp"
        tmp.write_text(marker)
        tmp.chmod(0o644)
        tmp.replace(ready)
    records[args.user] = (key, rules)
    return identity


def _enforce(cmd, net, key, previous, verify_only, relay=""):
    def nft(*args, data=None, check=True):
        return subprocess.run([*cmd, *args], pass_fds=(net,), input=data, text=True, check=check,
                              capture_output=True, timeout=5)

    listing = ("-n", "list", "table", "inet", "tanggou")
    if previous and previous[0] == key:
        current = nft(*listing, check=False)
        if current.returncode == 0 and current.stdout == previous[1]:
            return current.stdout
    _require(not verify_only, "Network isolation changed")
    nft("-f", "-", data=network_rules(relay))
    rules = nft(*listing).stdout
    _require("chain outbound" in rules and "chain inbound" in rules, "Missing network policy")
    return rules


def _as_user(uid, *command):
    import pwd

    account = pwd.getpwuid(uid)
    runtime = f"/run/user/{uid}"
    env = dict(HOME=account.pw_dir, USER=account.pw_name, PATH=os.environ["PATH"],
               XDG_RUNTIME_DIR=runtime, DBUS_SESSION_BUS_ADDRESS=f"unix:path={runtime}/bus")
    return subprocess.check_output(command, user=uid, group=account.pw_gid, extra_groups=[],
                                   env=env, text=True, timeout=10, stdin=subprocess.DEVNULL)


def _running(uid):
    ids = _as_user(uid, "/usr/bin/podman", "ps", "--no-trunc", "-q",
                   "--filter", f"label={LABEL}managed=true").split()
    if not ids:
        return set()
    _require(all(len(cid) == 64 and not set(cid) - set("0123456789abcdef") for cid in ids),
             "Invalid Podman container ID")
    template = "{{.State.Pid}} " + " ".join('{{index .Config.Labels "' + LABEL + name + '"}}'
                                            for name in ("managed", "owner", "container"))
    rows = _as_user(uid, "/usr/bin/podman", "container", "inspect", "--format", template, *ids)
    running = set()
    for row in rows.splitlines():
        pid, managed, owner, container = row.split()
        if managed == "true" and int(pid) > 1:
            running.add((uuid.UUID(owner), uuid.UUID(container), int(pid)))
    return running


class Isolation:
    def __init__(self, config):
        self.root = Path(config["root"])
        self.uid, self.gib, self.inode = config["uid"], config["gib"], config["inode"]
        self.records = {}
        self.relay = config.get("relay", "")
        _require(private_relay(self.relay) == self.relay, "Invalid host relay policy")
        _require(self.uid > 0 and 1 <= self.gib <= 65536, "Invalid quota policy")

    def check_root(self):
        root = self.root
        _require(root.is_absolute() and root.resolve(strict=True) == root
                 and root.stat().st_ino == self.inode and root.stat().st_uid == self.uid,
                 "Data root changed")

    def apply(self, user, container, pid, verify_only=False):
        self.check_root()
        project = _provision(self.root, self.uid, user, self.gib, False)
        target = SimpleNamespace(user=user, container=container, pid=pid, uid=self.uid, project=project, relay=self.relay)
        return protect(self.root / "users" / str(user), target, self.records, verify_only=verify_only)

    def handle(self, request):
        _require(isinstance(request, dict) and request.get("root") == str(self.root)
                 and type(request.get("gib")) is int and request["gib"] == self.gib,
                 "Quota settings differ from host policy")
        self.check_root()
        action = request["action"]
        keys = {"root", "gib", "action"}
        if action == "check" and request.keys() == keys:
            _limits(_filesystem(self.root), 0)
            return self.relay
        user = uuid.UUID(str(request["user"]))
        if action == "provision" and request.keys() == keys | {"user"}:
            _filesystem(self.root)
            _as_user(self.uid, "/usr/bin/mkdir", "-p", "-m", "700", str(self.root / "users" / str(user)))
            _provision(self.root, self.uid, user, self.gib, True)
            _trusted_dir(GATES / str(user))
            return ""
        _require(action in ("protect", "verify") and request.keys() == keys | {"user", "container", "pid"},
                 "Unexpected isolation operation")
        container, pid = uuid.UUID(str(request["container"])), request["pid"]
        _require(type(pid) is int and pid > 1 and (user, container, pid) in _running(self.uid),
                 "Not a running managed container")
        return self.apply(user, container, pid, verify_only=action == "verify")

    def reconcile(self):
        running = _running(self.uid)
        healthy = set()
        for user, container, pid in running:
            try:
                self.apply(user, container, pid)
                healthy.add(user)
            except ERRORS as exc:
                logging.error("Container %s isolation failed: %s", container, exc)
        for user in self.records.keys() - healthy:
            (GATES / str(user) / "ready").unlink(missing_ok=True)
            del self.records[user]


def _respond(conn, service):
    conn.settimeout(3)
    try:
        _, uid, _ = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        _require(uid == service.uid, "Unauthorized client")
        with conn.makefile("rb") as stream:
            line = stream.readline(4096)
        _require(line.endswith(b"\n"), "Invalid isolation request")
        reply = {"ok": True, "identity": service.handle(json.loads(line))}
    except ERRORS as exc:
        logging.warning("Host isolation denied: %s", exc)
        reply = {"ok": False, "error": "Host policy check failed; see tanggou-isolation.service"}
    conn.sendall(json.dumps(reply).encode() + b"\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("serve", "relay"))
    parser.add_argument("url", nargs="?", default="")
    args = parser.parse_args()
    if args.action == "relay":
        print(private_relay(args.url))
        return
    os.environ["PATH"] = "/usr/sbin:/usr/bin:/sbin:/bin"
    _require(os.geteuid() == 0 and os.environ.get("LISTEN_PID") == str(os.getpid())
             and os.environ.get("LISTEN_FDS") == "1", "Expected systemd socket activation")
    service = Isolation(json.loads(POLICY.read_text()))
    _trusted_dir(PROJECTS)
    _trusted_dir(GATES)
    for directory in GATES.iterdir():
        _trusted_dir(directory)
        (directory / "ready").unlink(missing_ok=True)
    with socket.socket(fileno=3) as listener:
        deadline = 0
        while True:
            if time.monotonic() >= deadline:
                try:
                    service.reconcile()
                except ERRORS as exc:
                    logging.error("Reconciliation failed: %s", exc)
                deadline = time.monotonic() + 30
            listener.settimeout(max(0.01, deadline - time.monotonic()))
            try:
                conn, _ = listener.accept()
            except TimeoutError:
                continue
            with conn:
                try:
                    _respond(conn, service)
                except OSError as exc:
                    logging.warning("Isolation connection closed: %s", exc)


if __name__ == "__main__":
    main()
