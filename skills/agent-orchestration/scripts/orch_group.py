"""Daemon-only durability barrier. Command locks keep their normal lifetimes."""

from contextlib import contextmanager, nullcontext
import os
import time

COARSE_CLOCK_SLACK_NS = 1_000_000_000


def group_transaction():
    """#601 can add BEGIN IMMEDIATE after #817 item 1 unifies lock order."""
    return nullcontext()


class Group:
    """Sync what keyed commands wrote once per group. Other requests are not tracked."""

    def __init__(self):
        self.files, self.directories, self.chains, self.owners = {}, set(), {}, []
        self.keys = None
        self.start = time.time_ns() - COARSE_CLOCK_SLACK_NS

    @contextmanager
    def command(self):
        """Attribute the writes inside to the result the caller appends to the yielded list."""
        self.keys, owner = set(), []
        try:
            yield owner
        finally:
            if owner:
                self.owners.append((owner[0], self.keys))
            self.keys = None

    def touch(self, path, fd, *, replace=False):
        """Pin appends by inode through rotation and symlinks. Keep only the last replacement of a named entry."""
        if self.keys is None:
            return
        path = os.path.abspath(path) if replace else os.path.realpath(path)
        try:
            stat = os.fstat(fd)
            key = ("path", path) if replace else ("inode", stat.st_dev, stat.st_ino)
            if replace or key not in self.files:
                previous, self.files[key] = self.files.get(key), (os.dup(fd), path)
                if previous:
                    os.close(previous[0])
            self.keys.add(key)
        except OSError:
            self.keys.add(None)
        self.directory(os.path.dirname(path))

    def record(self, path):
        """Track a file that was already written and renamed into place."""
        if self.keys is not None:
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
            try:
                self.touch(path, fd)
            finally:
                os.close(fd)

    def directory(self, folder):
        """Sync a folder whose entries changed, and the parent of each folder created since the group began.

        Making a folder changes its own ctime and its parent's; a new entry changes only the folder's.
        """
        if self.keys is None:
            return
        chain = self.chains.get(folder)
        if chain is None:
            chain = self.chains[folder] = [folder]
            try:
                while (parent := os.path.dirname(chain[-1])) != chain[-1] and min(
                        os.stat(name).st_ctime_ns for name in (chain[-1], parent)) >= self.start:
                    chain.append(parent)
            except OSError:
                pass
        self.directories.update(chain)
        self.keys.update(("directory", name) for name in chain)

    def entries(self, receipts):
        """Name what a retry must sync again. A retry skips a file that is gone by then."""
        self.directory(receipts)
        entries = [[key[1]] for key in self.keys if key and key[0] == "directory"]
        for key in self.keys & self.files.keys():
            fd, path = self.files[key]
            stat = os.fstat(fd)
            entries.append([path, stat.st_dev, stat.st_ino])
        return sorted(entries)

    def sync(self):
        """Return the results whose files or folders did not reach storage. A removed folder's chain holds its parent."""
        failed = {None}
        for key, (fd, _) in self.files.items():
            try:
                if os.fstat(fd).st_nlink:
                    os.fsync(fd)
            except OSError:
                failed.add(key)
        for folder in self.directories:
            try:
                fd = os.open(folder, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            except FileNotFoundError:
                pass
            except OSError:
                failed.add(("directory", folder))
        return [result for result, keys in self.owners if keys & failed]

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


def sync_replay(group, receipt, entries, result):
    """A receipt can outlive a killed worker or a failed barrier, even on fallback."""
    if group is not None:
        _again(group, receipt, entries, result)
        return
    group = Group()
    try:
        _again(group, receipt, entries, result)
        if group.sync():
            raise OSError("could not sync the replayed mutation")
    finally:
        group.close()


def _again(group, receipt, entries, result):
    with group.command() as owner:
        for path, *inode in entries:
            if not inode:
                group.directory(path)
            elif name := _locate(path, *inode):
                group.record(name)
        group.record(receipt)
        owner.append(result)


def _locate(path, device, inode):
    """Find a written inode. Rotation renames ledger segments inside their folder.

    Only a synced rollup or retention removes a segment; a rewrite holds the rows at the same path.
    """
    try:
        found = os.stat(path)
        if (found.st_dev, found.st_ino) == (device, inode):
            return path
    except FileNotFoundError:
        pass
    try:
        with os.scandir(os.path.dirname(path)) as names:
            for entry in names:
                if entry.inode() == inode and entry.stat(follow_symlinks=False).st_dev == device:
                    return entry.path
    except FileNotFoundError:
        return None
    return path if os.path.exists(path) else None
