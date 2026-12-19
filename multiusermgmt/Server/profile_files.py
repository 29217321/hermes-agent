"""Executed with isolated Python in a disposable, offline Podman helper."""
import json
import os
import shutil
import stat


def directory(parent, name):
    try:
        os.mkdir(name, 0o700, dir_fd=parent)
    except FileExistsError:
        pass
    return os.open(name, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)


def export_names(folder):
    def fail(error):
        raise error

    for base, _, files, parent in os.fwalk(".", dir_fd=folder, follow_symlinks=False, onerror=fail):
        for filename in files:
            try:
                info = os.stat(filename, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                yield os.path.join(base, filename).removeprefix("./")


def main():
    action, profile, name, limit = json.loads(os.environ["FILE_REQUEST"])
    root = os.open("/agent-data", os.O_DIRECTORY)
    profiles = os.open("profiles", os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root)
    home = os.open(profile, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=profiles)
    folder = directory(home, "exports" if action in ("list", "export") else "attachments")
    if action == "list":
        with open("/tmp/result", "x") as result:
            json.dump(sorted(export_names(folder)), result)
        return
    if action == "export":
        *parents, name = name.split("/")
        for part in parents:
            if part in ("", ".", ".."):
                raise ValueError("invalid export directory")
            child = os.open(part, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=folder)
            os.close(folder)
            folder = child
    if not name or name in (".", "..") or "/" in name:
        raise ValueError("invalid file name")
    if action == "delete":
        try:
            os.unlink(name, dir_fd=folder)
        except FileNotFoundError:
            return
    elif action == "put":
        os.close(directory(home, "exports"))
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=folder)
        with os.fdopen(fd, "wb") as dest, open("/tmp/upload", "rb") as src:
            shutil.copyfileobj(src, dest)
    elif action in ("get", "export"):
        fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=folder)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
            raise ValueError("invalid attachment")
        with os.fdopen(fd, "rb") as src, open("/tmp/result", "xb") as dest:
            remaining = limit
            while chunk := src.read(min(1024**2, remaining + 1)):
                remaining -= len(chunk)
                if remaining < 0:
                    raise ValueError("attachment too large")
                dest.write(chunk)
    else:
        raise ValueError("unknown action")


if __name__ == "__main__":
    main()
