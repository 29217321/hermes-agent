"""Single-host Linux isolation. The service may only request a quota for a UUID."""

import argparse
import ctypes
import ipaddress
import json
import os
from pathlib import Path
import secrets
import stat
import struct
import subprocess
import sys
import uuid

STATE = Path("/run/tanggou-isolation")
POLICY = Path("/etc/tanggou-quota.json")
PROJECTS = Path("/var/lib/tanggou-projects")
HELPER = "/usr/local/libexec/tanggou-isolation.py"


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


def verify_host(user_id: uuid.UUID, pid: int, root: Path) -> str:
    record = STATE / f"{user_id}.json"
    for path in (STATE, record):
        info = path.lstat()
        _require(info.st_uid == 0 and not info.st_mode & 0o022 and not stat.S_ISLNK(info.st_mode),
                 "Untrusted isolation record")
    data = json.loads(record.read_text())
    user = root / "users" / str(user_id)
    _require(data["identity"] == _identity(pid) and data["directory"] == str(user.resolve(strict=True))
             and data["inode"] == user.stat().st_ino and data["device"] == user.stat().st_dev,
             "Container changed; reapply isolation")
    _check_limits(Path("/proc") / str(pid))
    fd = os.open(user, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        _project(fd, data["project"])
        _check_space(fd, data["gib"])
    finally:
        os.close(fd)
    return data["identity"]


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
    if directory == Path("/srv/tanggou-agents/data"):
        _require({"noexec", "nodev", "nosuid"} <= set(options.split(",")),
                 "Loop storage requires noexec,nodev,nosuid")
    _require(os.stat(device).st_rdev == directory.stat().st_dev, "Unexpected filesystem device")
    return device


def _limits(device: str, project: int):
    # quotactl(Q_GETQUOTA, PRJQUOTA) returns the hard block limit in KiB.
    quota = (ctypes.c_uint64 * 9)()
    libc = ctypes.CDLL(None, use_errno=True)

    if libc.quotactl(ctypes.c_uint(0x80000702), os.fsencode(device), project, ctypes.byref(quota)):
        raise OSError(ctypes.get_errno(), "Cannot read project quota")
    return quota


def ensure_quota(root: Path, owner: str, gib: int) -> None:
    user = str(uuid.UUID(owner))
    directory = root / "users" / user
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    result = subprocess.run(["/usr/bin/sudo", "-n", "/usr/bin/python3", "-I", HELPER, "provision"],
                            input=user, text=True, capture_output=True, timeout=20)
    if result.returncode:
        raise ValueError(f"Quota helper failed: {result.stderr[-500:]}")
    project = int(result.stdout)
    fd = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        _project(fd, project)
        _check_space(fd, gib)
    finally:
        os.close(fd)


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


def network_rules(mbps: int, relay: str | None) -> str:
    # nft byte rates use KiB. Police the two directions independently, inside the container netns.
    rate = mbps * 1_000_000 // 8192
    exception = ""
    if relay:
        address = ipaddress.IPv4Address(relay)
        _require(not (address.is_loopback or address.is_link_local or address.is_multicast
                      or address.is_unspecified), "Invalid Relay IP")
        exception = f"ip daddr {address} tcp dport 443 accept"
    return f"""add table inet tanggou
delete table inet tanggou
table inet tanggou {{
 chain outbound {{
  type filter hook output priority 0; policy drop;
  oifname "lo" accept
  limit rate over {rate} kbytes/second burst 128 kbytes drop
  ip daddr 10.0.2.3 meta l4proto {{ tcp, udp }} th dport 53 accept
  {exception}
  ip daddr {{ 0.0.0.0/8, 10.0.0.0/8, 100.64.0.0/10, 127.0.0.0/8, 169.254.0.0/16, 172.16.0.0/12, 192.0.0.0/24, 192.168.0.0/16, 198.18.0.0/15, 224.0.0.0/3 }} drop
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


def protect(directory: Path, args):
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
    _require(home.samefile(mounted), "The container does not mount this user's data")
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
        cmd = ["nsenter", f"--net=/proc/self/fd/{net}", "--", "nft"]
        subprocess.run([*cmd, "-f", "-"], pass_fds=(net,), input=network_rules(args.mbps, args.relay),
                       text=True, check=True)
        subprocess.run([*cmd, "list", "table", "inet", "tanggou"], pass_fds=(net,), check=True)
    finally:
        os.close(net)
    _require(identity == _identity(pid), "Process changed during verification")
    STATE.mkdir(mode=0o755, exist_ok=True)
    _require(STATE.lstat().st_uid == 0 and stat.S_ISDIR(STATE.lstat().st_mode)
             and not STATE.stat().st_mode & 0o022, "Unsafe state directory")
    record = STATE / f"{args.user}.json"
    data = dict(identity=identity, directory=str(directory), inode=directory.stat().st_ino,
                device=directory.stat().st_dev, project=args.project, gib=args.gib, mbps=args.mbps)
    tmp = record.with_suffix(".tmp")
    tmp.write_text(json.dumps(data))
    tmp.chmod(0o644)
    tmp.replace(record)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("provision", "protect", "check"))
    parser.add_argument("--user", type=uuid.UUID)
    parser.add_argument("--mbps", type=int, default=10)
    parser.add_argument("--pid", type=int)
    parser.add_argument("--container", type=uuid.UUID, help="Database user_containers.id, not Podman ID")
    parser.add_argument("--relay", help="Optional private Relay IPv4, HTTPS only")
    args = parser.parse_args()
    os.environ["PATH"] = "/usr/sbin:/usr/bin:/sbin:/bin"
    config = json.loads(POLICY.read_text())
    root = Path(config["root"])
    args.uid, args.gib = config["uid"], config["gib"]
    _require(os.geteuid() == 0 and args.uid > 0 and 1 <= args.gib <= 65536, "Invalid quota policy")
    _require(root.resolve(strict=True) == root and root.stat().st_ino == config["inode"]
             and root.stat().st_uid == args.uid, "Data root changed; rerun init.sh --enable-quota")
    if args.action == "check":
        _require(sys.stdin.readline(4096).rstrip("\n") == str(root)
                 and sys.stdin.readline(16).strip() == str(args.gib), "Quota settings differ from host policy")
        _limits(_filesystem(root), 0)
        print(f"ext4 project quotas ready: {root}, {args.gib} GiB")
        return
    if args.action == "provision":
        user = uuid.UUID(sys.stdin.read(37))
        print(_provision(root, args.uid, user, args.gib, True))
        return
    _require(args.user and args.container and args.pid and 1 <= args.mbps <= 100000,
             "Specify --user, --container, --pid and a valid bandwidth limit")
    args.project = _provision(root, args.uid, args.user, args.gib, False)
    protect(root / "users" / str(args.user), args)
    print(f"protect: OK ({args.user})")


if __name__ == "__main__":
    main()
