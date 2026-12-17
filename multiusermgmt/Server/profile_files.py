"""Executed with isolated Python in a disposable, offline Podman helper."""
import json
import os
import stat


def directory(parent, name):
    try:
        os.mkdir(name, 0o700, dir_fd=parent)
    except FileExistsError:
        pass
    return os.open(name, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)


def main():
    action, profile, name = json.loads(os.environ["FILE_REQUEST"])
    root = os.open("/agent-data", os.O_DIRECTORY)
    profiles = os.open("profiles", os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root)
    home = os.open(profile, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=profiles)
    folder = directory(home, "exports" if action in ("list", "export") else "attachments")
    if action == "list":
        names = []
        with os.scandir(folder) as entries:
            for entry in entries:
                if entry.is_file(follow_symlinks=False):
                    names.append(entry.name)
                    if len(names) >= 200:
                        break
        with open("/tmp/result", "x") as result:
            json.dump(names, result)
        return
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
            dest.write(src.read())
    elif action in ("get", "export"):
        fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=folder)
        info = os.fstat(fd)
        limit = 40 * 1024**2
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
            raise ValueError("invalid attachment")
        with os.fdopen(fd, "rb") as src, open("/tmp/result", "xb") as dest:
            data = src.read(limit + 1)
            if len(data) > limit:
                raise ValueError("attachment too large")
            dest.write(data)
    else:
        raise ValueError("unknown action")


if __name__ == "__main__":
    main()
