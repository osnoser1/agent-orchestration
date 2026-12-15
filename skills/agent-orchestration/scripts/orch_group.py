"""Daemon-only durability barrier. Command locks keep their normal lifetimes."""

from contextlib import contextmanager, nullcontext
import os


def group_transaction():
    """#601 can add BEGIN IMMEDIATE after #817 item 1 unifies lock order."""
    return nullcontext()


class Group:
    def __init__(self):
        self.files = {}
        self.directories = {}
        self.failed = set()
        self.paths = set()
        self.index = 0

    def begin(self, index):
        self.index = index
        self.paths.clear()

    def touch(self, path, fd, *, replace=False):
        """Pin appends through rotation and keep only the last atomic replacement."""
        path = os.path.abspath(path)
        self.paths.add(path)
        self.directories.setdefault(os.path.dirname(path), set()).add(self.index)
        try:
            stat = os.fstat(fd)
            key = path if replace else (stat.st_dev, stat.st_ino)
            if key not in self.files:
                self.files[key] = os.dup(fd), set()
            elif replace:
                previous, owners = self.files[key]
                self.files[key] = os.dup(fd), owners
                os.close(previous)
            self.files[key][1].add(self.index)
        except OSError:
            self.failed.add(self.index)

    def sync(self):
        for fd, owners in self.files.values():
            try:
                os.fsync(fd)
            except OSError:
                self.failed.update(owners)
        for directory, owners in self.directories.items():
            try:
                fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            except OSError:
                self.failed.update(owners)
        return self.failed

    def close(self):
        for fd, _ in self.files.values():
            os.close(fd)


@contextmanager
def tracking(ledger):
    group = Group()
    ledger._group = group
    try:
        yield group
    finally:
        ledger._group = None
        group.close()


def sync_replay(ledger, path, dependencies):
    """A receipt can outlive a killed worker or a failed barrier, even on fallback."""
    active = ledger._group
    with nullcontext(active) if active else tracking(ledger) as group:
        for name in [*dependencies, path]:
            fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK)
            try:
                group.touch(name, fd, replace=name == path)
            finally:
                os.close(fd)
        if not active and group.sync():
            raise OSError("could not sync the replayed mutation")
