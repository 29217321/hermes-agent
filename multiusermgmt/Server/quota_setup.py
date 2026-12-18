"""Administrator-only installation steps for init.sh quota commands."""

import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile

IMAGE = Path("/var/lib/tanggou-storage/agents.ext4")
MOUNT = Path("/srv/tanggou-agents")
LOOP_OPTIONS = "loop,noexec,nodev,nosuid,prjquota,nofail,x-systemd.before=local-fs.target"
GIB = 1024**3
RESERVE_GIB = 10


def recommended_size(free: int, user_gib: int) -> int:
    available = free // GIB - RESERVE_GIB
    return min(max(50, user_gib + 1), available) if user_gib < min(available, 65536) else 0


def loop_fstab(text: str) -> str:
    source, target = IMAGE.as_posix(), MOUNT.as_posix()
    entry = f"{source} {target} ext4 {LOOP_OPTIONS} 0 0"
    found = False
    for line in text.splitlines():
        fields = line.partition("#")[0].split()
        if len(fields) >= 2 and (fields[0] == source or fields[1].rstrip("/") == target):
            if found or fields != entry.split():
                raise ValueError("Conflicting loop image or mount point in fstab")
            found = True
    if found:
        return text
    return text + ("\n" if text and not text.endswith("\n") else "") + entry + "\n"


def image_size_gib(image: Path) -> int:
    try:
        info = image.lstat()
    except FileNotFoundError:
        return 50
    total, remainder = divmod(info.st_size, GIB)
    if not stat.S_ISREG(info.st_mode) or remainder or not 2 <= total <= 65536:
        raise ValueError("Expected a regular loop image of 2–65536 whole GiB")
    return total


def prepare_image(image: Path, size: int) -> None:
    if image.is_symlink():
        raise ValueError("Refusing a symlink as the loop image")
    if image.exists():
        info = image.stat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077
                or info.st_size != size or info.st_nlink != 1):
            raise ValueError("Unexpected image or size; refusing to resize or reformat it")
        if subprocess.check_output(["e2label", str(image)], text=True).strip() != "tanggou-agents":
            raise ValueError("Not a Tang Gou image; refusing to reuse it")
        return
    if shutil.disk_usage(image.parent).free < size + RESERVE_GIB * GIB:
        raise ValueError(f"Insufficient space: leave at least {RESERVE_GIB} GiB free after allocating the image")
    # Format only a new private file. Never pass an existing image or a device to mkfs.
    with tempfile.NamedTemporaryFile(dir=image.parent) as tmp:
        os.posix_fallocate(tmp.fileno(), 0, size)
        subprocess.run(["mkfs.ext4", "-F", "-m", "1", "-L", "tanggou-agents", "-O", "project,quota",
                        "-E", "nodiscard,quotatype=prjquota", tmp.name], check=True)
        os.fsync(tmp.fileno())
        os.link(tmp.name, image)


def loop_storage(uid: int, total: int, gib: int) -> None:
    if not (uid > 0 and 1 <= gib < total <= 65536):
        raise ValueError("Expected a non-root UID and 1 <= user GiB < image GiB <= 65536")
    fstab = Path("/etc/fstab")
    original = fstab.read_text()
    updated = loop_fstab(original)
    for path, mode in ((IMAGE.parent, 0o700), (MOUNT, 0o755)):
        path.mkdir(mode=mode, exist_ok=True)
        if path.resolve() != path or path.stat().st_uid != 0 or path.stat().st_mode & 0o022:
            raise ValueError(f"Unsafe storage path: {path}")
    mounted = MOUNT.is_mount()
    if not mounted and any(MOUNT.iterdir()):
        raise ValueError(f"Refusing to cover existing data at {MOUNT}")
    if (mounted or original == updated) and not IMAGE.exists():
        raise ValueError("Configured image missing; refusing to create an empty replacement")
    prepare_image(IMAGE, total * GIB)
    if not mounted:
        subprocess.run(["mount", "-t", "ext4", "-o", LOOP_OPTIONS, str(IMAGE), str(MOUNT)], check=True)
    device, fs, options = subprocess.check_output(
        ["findmnt", "-n", "-o", "SOURCE,FSTYPE,OPTIONS", "--mountpoint", str(MOUNT)], text=True).split()
    if not (re.fullmatch(r"/dev/loop\d+", device) and fs == "ext4"
            and {"rw", "prjquota", "noexec", "nodev", "nosuid"} <= set(options.split(","))):
        raise ValueError("Expected ext4 loop mount with rw,prjquota,noexec,nodev,nosuid")
    backing = subprocess.check_output(["losetup", "-lnO", "BACK-FILE", device], text=True).strip()
    if backing != str(IMAGE):
        raise ValueError("Loop device is backed by another file")
    data = MOUNT / "data"
    if not data.exists():
        data.mkdir(mode=0o700)
        os.chown(data, uid, -1)
    if (data.is_symlink() or not data.is_dir() or data.stat().st_uid != uid
            or data.stat().st_dev != MOUNT.stat().st_dev or stat.S_IMODE(data.stat().st_mode) != 0o700):
        raise ValueError("Unexpected loop data directory or permissions")
    if updated != original:
        if fstab.read_text() != original:
            raise ValueError("fstab changed during setup; retry")
        install(fstab, updated, fstab.stat().st_mode & 0o777,
                ["/usr/bin/findmnt", "--verify", "--tab-file"], backup=True)


def quota_fstab(text: str, mount: str) -> str:
    lines = text.splitlines(keepends=True)
    matches = []
    for index, line in enumerate(lines):
        fields = list(re.finditer(r"\S+", line.partition("#")[0]))
        if len(fields) >= 2 and fields[1].group() == mount:
            matches.append((index, fields))
    if len(matches) != 1:
        raise ValueError("Expected one matching fstab entry")
    index, fields = matches[0]
    if len(fields) < 4 or fields[2].group() != "ext4":
        raise ValueError("Expected an explicit ext4 mount")
    options = fields[3].group().split(",")
    if any(opt in {"noquota", "ro", "bind", "rbind"} or "jquota" in opt and opt != "prjquota"
           for opt in options):
        raise ValueError("Conflicting mount options; review fstab manually")
    if "prjquota" not in options:
        end = fields[3].end()
        lines[index] = lines[index][:end] + ",prjquota" + lines[index][end:]
    return "".join(lines)


def install(path: Path, text: str, mode: int, validate: list[str], *, backup=False):
    if path.is_symlink():
        raise ValueError(f"Refusing symlink: {path}")
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as stream:
        tmp = Path(stream.name)
        stream.write(text)
        stream.flush()
        os.fsync(stream.fileno())
    try:
        tmp.chmod(mode)
        if validate:
            subprocess.run([*validate, str(tmp)], check=True)
        if backup:
            with tempfile.NamedTemporaryFile(dir=path.parent, prefix="fstab.tanggou.", delete=False) as old:
                shutil.copy2(path, old.name)
                os.fsync(old.fileno())
                print(f"Backup: {old.name}")
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def policy(root: Path, uid: int, gib: int):
    if not (0 < uid and root.stat().st_uid == uid and 1 <= gib <= 65536):
        raise ValueError("Invalid quota policy")
    config = dict(root=str(root), uid=uid, inode=root.stat().st_ino, gib=gib)
    install(Path("/etc/tanggou-quota.json"), json.dumps(config), 0o600, [])
    units = Path("/etc/systemd/system")
    install(units / "tanggou-isolation.socket", f"""[Unit]
Description=Tang Gou host isolation API

[Socket]
ListenStream=/run/tanggou-isolation.sock
SocketUser={uid}
SocketMode=0600
RemoveOnStop=yes

[Install]
WantedBy=sockets.target
""", 0o644, [])
    install(units / "tanggou-isolation.service", f"""[Unit]
Description=Tang Gou container isolation
Requires=tanggou-isolation.socket
After=local-fs.target tanggou-isolation.socket
Before=user@{uid}.service

[Service]
ExecStart=/usr/bin/python3 -I /usr/local/libexec/tanggou-isolation.py serve
Restart=on-failure
RestartSec=3
UMask=0022
ProtectKernelModules=yes
ProtectKernelTunables=yes
ProtectControlGroups=yes

[Install]
WantedBy=multi-user.target
""", 0o644, [])


if __name__ == "__main__":
    if sys.argv[1] == "recommend":
        storage = IMAGE.parent if IMAGE.parent.is_dir() else IMAGE.parent.parent
        free = shutil.disk_usage(storage).free
        print(free // GIB, recommended_size(free, int(sys.argv[2])), RESERVE_GIB)
    elif sys.argv[1] == "image-size":
        print(image_size_gib(IMAGE))
    elif sys.argv[1] == "fstab":
        fstab = Path("/etc/fstab")
        install(fstab, quota_fstab(fstab.read_text(), sys.argv[2]), fstab.stat().st_mode & 0o777,
                ["/usr/bin/findmnt", "--verify", "--tab-file"], backup=True)
    elif sys.argv[1] == "loop":
        loop_storage(int(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4]))
    elif sys.argv[1] == "policy":
        policy(Path(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4]))
    else:
        raise SystemExit("Expected recommend, image-size, fstab, loop or policy")
