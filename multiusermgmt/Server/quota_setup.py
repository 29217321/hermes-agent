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


def select_ext4() -> tuple[str, str]:
    """List mounted filesystems without privileges. The installer rechecks the selected device."""
    output = subprocess.check_output(
        ["findmnt", "--json", "--list", "--bytes", "--output",
         "SOURCE,TARGET,FSTYPE,SIZE,AVAIL,OPTIONS,MAJ:MIN,FSROOT"], text=True)
    rows = json.loads(output)["filesystems"]
    root_devices = {row["maj:min"] for row in rows if row["target"] == "/"}
    if not root_devices:
        raise ValueError("无法识别系统根分区")
    choices = []
    print("编号  设备  挂载点  总容量  可用容量  状态", file=sys.stderr)
    for row in rows:
        if row["fstype"] != "ext4":
            continue
        source, target = row["source"], row["target"]
        options = set(row["options"].split(","))
        number = "-"
        if row["maj:min"] in root_devices:
            status = "系统根分区，禁止使用"
        elif target == str(MOUNT) or source.startswith("/dev/loop"):
            status = "回环存储，请使用 --enable-loop-quota"
        elif row["fsroot"] != "/" or not source.startswith("/dev/") or not target.isprintable():
            status = "不是独立的本地分区"
        elif not {"rw", "noexec", "nosuid", "nodev"} <= options:
            status = "需 rw,noexec,nosuid,nodev"
        else:
            choices.append((source, target))
            number = str(len(choices))
            status = "可选择"
        sizes = [f"{row[key] / GIB:.1f} GiB" if row[key] is not None else "未知" for key in ("size", "avail")]
        print(number, source, target, *sizes, status, sep="  ", file=sys.stderr)
    if not choices:
        raise ValueError("没有可选的独立 ext4 挂载点，请先准备分区或使用 --enable-loop-quota")
    print(f"请选择分区 [1-{len(choices)}]（回车取消）：", end="", file=sys.stderr, flush=True)
    choice = input().strip()
    if not choice.isdecimal() or not 1 <= int(choice) <= len(choices):
        raise ValueError("未选择有效分区，已取消")
    return choices[int(choice) - 1]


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
                raise ValueError("fstab 中的回环镜像或挂载点冲突")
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
        raise ValueError("回环镜像必须为普通文件，容量为 2–65536 的整数 GiB")
    return total


def prepare_image(image: Path, size: int) -> None:
    if image.is_symlink():
        raise ValueError("回环镜像不能是符号链接")
    if image.exists():
        info = image.stat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077
                or info.st_size != size or info.st_nlink != 1):
            raise ValueError("镜像或容量不符，拒绝调整大小或重新格式化")
        if subprocess.check_output(["e2label", str(image)], text=True).strip() != "tanggou-agents":
            raise ValueError("不是唐狗平台的镜像，拒绝复用")
        return
    if shutil.disk_usage(image.parent).free < size + RESERVE_GIB * GIB:
        raise ValueError(f"空间不足，分配镜像后至少应保留 {RESERVE_GIB} GiB")
    # Format only a new private file. Never pass an existing image or a device to mkfs.
    with tempfile.NamedTemporaryFile(dir=image.parent) as tmp:
        os.posix_fallocate(tmp.fileno(), 0, size)
        subprocess.run(["mkfs.ext4", "-F", "-m", "1", "-L", "tanggou-agents", "-O", "project,quota",
                        "-E", "nodiscard,quotatype=prjquota", tmp.name], check=True)
        os.fsync(tmp.fileno())
        os.link(tmp.name, image)


def loop_storage(uid: int, total: int, gib: int) -> None:
    if not (uid > 0 and 1 <= gib < total <= 65536):
        raise ValueError("请使用非 root 用户的 UID，容量须满足 1 ≤ 每用户配额 < 镜像容量 ≤ 65536 GiB")
    fstab = Path("/etc/fstab")
    original = fstab.read_text()
    updated = loop_fstab(original)
    for path, mode in ((IMAGE.parent, 0o700), (MOUNT, 0o755)):
        path.mkdir(mode=mode, exist_ok=True)
        if path.resolve() != path or path.stat().st_uid != 0 or path.stat().st_mode & 0o022:
            raise ValueError(f"存储路径不安全：{path}")
    mounted = MOUNT.is_mount()
    if not mounted and any(MOUNT.iterdir()):
        raise ValueError(f"拒绝覆盖 {MOUNT} 中的现有数据")
    if (mounted or original == updated) and not IMAGE.exists():
        raise ValueError("已配置的镜像丢失，拒绝创建空镜像替代")
    prepare_image(IMAGE, total * GIB)
    if not mounted:
        subprocess.run(["mount", "-t", "ext4", "-o", LOOP_OPTIONS, str(IMAGE), str(MOUNT)], check=True)
    device, fs, options = subprocess.check_output(
        ["findmnt", "-n", "-o", "SOURCE,FSTYPE,OPTIONS", "--mountpoint", str(MOUNT)], text=True).split()
    if not (re.fullmatch(r"/dev/loop\d+", device) and fs == "ext4"
            and {"rw", "prjquota", "noexec", "nodev", "nosuid"} <= set(options.split(","))):
        raise ValueError("需要启用 rw,prjquota,noexec,nodev,nosuid 的 ext4 回环挂载")
    backing = subprocess.check_output(["losetup", "-lnO", "BACK-FILE", device], text=True).strip()
    if backing != str(IMAGE):
        raise ValueError("回环设备对应的镜像文件不符")
    data = MOUNT / "data"
    if not data.exists():
        data.mkdir(mode=0o700)
        os.chown(data, uid, -1)
    if (data.is_symlink() or not data.is_dir() or data.stat().st_uid != uid
            or data.stat().st_dev != MOUNT.stat().st_dev or stat.S_IMODE(data.stat().st_mode) != 0o700):
        raise ValueError("回环数据目录或权限不符合要求")
    if updated != original:
        if fstab.read_text() != original:
            raise ValueError("配置期间 fstab 已变更，请重试")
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
        raise ValueError("fstab 必须有且仅有一条匹配记录")
    index, fields = matches[0]
    if len(fields) < 4 or fields[2].group() != "ext4":
        raise ValueError("必须明确指定 ext4 挂载类型")
    options = fields[3].group().split(",")
    if any(opt in {"noquota", "ro", "bind", "rbind"} or "jquota" in opt and opt != "prjquota"
           for opt in options):
        raise ValueError("挂载选项冲突，请手动检查 fstab")
    if "prjquota" not in options:
        end = fields[3].end()
        lines[index] = lines[index][:end] + ",prjquota" + lines[index][end:]
    return "".join(lines)


def install(path: Path, text: str, mode: int, validate: list[str], *, backup=False):
    if path.is_symlink():
        raise ValueError(f"拒绝使用符号链接：{path}")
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
                print(f"已备份：{old.name}")
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def policy(root: Path, uid: int, gib: int, relay: str):
    if not (0 < uid and root.stat().st_uid == uid and 1 <= gib <= 65536):
        raise ValueError("配额策略无效")
    config = dict(root=str(root), uid=uid, inode=root.stat().st_ino, gib=gib, relay=relay)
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
User=root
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
    if sys.argv[1] == "select-ext4":
        try:
            print(*select_ext4(), sep="\t")
        except (ValueError, EOFError, OSError, subprocess.CalledProcessError) as exc:
            raise SystemExit(f"无法选择 ext4 存储：{exc}") from None
    elif sys.argv[1] == "recommend":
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
        policy(Path(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4]), sys.argv[5])
    else:
        raise SystemExit("请指定 select-ext4、recommend、image-size、fstab、loop 或 policy")
