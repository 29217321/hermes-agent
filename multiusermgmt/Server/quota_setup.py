"""Administrator-only installation steps for init.sh --enable-quota."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile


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
    command = "/usr/bin/python3 -I /usr/local/libexec/tanggou-isolation.py"
    rule = f"#{uid} ALL=(root) NOPASSWD: {command} provision, {command} check\n"
    install(Path("/etc/sudoers.d/tanggou-quota"), rule, 0o440, ["/usr/sbin/visudo", "-cf"])
    install(Path("/etc/tanggou-quota.json"), json.dumps(config), 0o600, [])


if __name__ == "__main__":
    if sys.argv[1] == "fstab":
        fstab = Path("/etc/fstab")
        install(fstab, quota_fstab(fstab.read_text(), sys.argv[2]), fstab.stat().st_mode & 0o777,
                ["/usr/bin/findmnt", "--verify", "--tab-file"], backup=True)
    elif sys.argv[1] == "policy":
        policy(Path(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4]))
    else:
        raise SystemExit("Expected fstab or policy")
