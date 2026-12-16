"""Daemon-only durability barrier. Command locks keep their normal lifetimes."""

from contextlib import contextmanager, nullcontext
import os
import re


def group_transaction():
    """#601 can add BEGIN IMMEDIATE after #817 item 1 unifies lock order."""
    return nullcontext()


class Group:
    """Sync what keyed commands wrote once per group. Other requests are not tracked."""

    def __init__(self):
        self.files, self.directories, self.chains, self.owners = {}, set(), {}, []
        self.keys = None
        self.identities = {}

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
        stat = os.fstat(fd)
        key = ("path", path) if replace else ("inode", stat.st_dev, stat.st_ino)
        self.identities[key] = [path, stat.st_dev, stat.st_ino]
        self.keys.add(key)
        try:
            if replace or key not in self.files:
                previous, self.files[key] = self.files.get(key), os.dup(fd)
                if previous is not None:
                    os.close(previous)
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
        """Always include every ancestor. A previous process or group may have failed to sync it."""
        if self.keys is None:
            return
        if folder not in self.chains:
            chain = self.chains[folder] = [folder]
            while (parent := os.path.dirname(chain[-1])) != chain[-1]:
                chain.append(parent)
        self.directories.update(self.chains[folder])
        self.keys.update(("directory", name) for name in self.chains[folder])

    def entries(self, receipts):
        """Retain the identity even when dup failed and this group cannot acknowledge the write."""
        self.directory(receipts)
        entries = [[key[1]] for key in self.keys if key and key[0] == "directory"]
        entries.extend(self.identities[key] for key in self.keys & self.identities.keys())
        return sorted(entries)

    def sync(self):
        """Return the results whose files or folders did not reach storage. A removed folder's chain holds its parent."""
        failed = {None}
        for key, fd in self.files.items():
            try:
                if os.fstat(fd).st_nlink:
                    os.fsync(fd)
            except OSError:
                failed.add(key)
        for folder in sorted(self.directories, key=len, reverse=True):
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
        for fd in self.files.values():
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


def sync_replay(core, args, assets, receipt, entries, result):
    """Re-establish the barrier for the durable worker or a direct local fallback."""
    ledger = core._ledger
    path = os.path.realpath(core._opt_str(args, "ledger") or core.def_ledger(assets))
    active = ledger._group
    with nullcontext(active) if active else tracking(ledger) as group:
        with group.command() as owner:
            if entries is None:
                if args.cmd != "log" or not _sync_stream(ledger, path):
                    raise ValueError("inspect the ledger and the original receipt before relying on this unverified result")
                group.directory(os.path.dirname(path))
                _record_existing(group, path + ".order")
            else:
                for name, *identity in entries:
                    if not identity:
                        group.directory(name)
                    elif name in (path, path + ".usage.jsonl"):
                        _replay_stream(group, ledger, name, identity)
                    else:
                        _record_existing(group, name)
            group.record(receipt)
            owner.append(result)
        if not active and group.sync():
            raise OSError("could not sync the replayed mutation")


def _record_existing(group, path):
    try:
        group.record(path)
    except FileNotFoundError:
        pass


def _replay_stream(group, ledger, path, identity):
    """Pin the opened inode, or cover all retained segments after a migration or rotation."""
    try:
        with open(path, "rb") as stream:
            stat = os.fstat(stream.fileno())
            if [stat.st_dev, stat.st_ino] == identity:
                group.touch(path, stream.fileno())
                return
    except FileNotFoundError:
        pass
    _sync_stream(ledger, path)


def _sync_stream(ledger, path):
    """Synchronize the retained set under the writer lock. An empty set means no retained segment."""
    folder, base = os.path.split(path)
    pattern = re.compile(re.escape(base) + r"(?:\.(?:archive|rollup)-[0-9]{16})?")
    with ledger._file_lock(path + ".lock"):
        found = False
        with os.scandir(folder) as files:
            for entry in files:
                if pattern.fullmatch(entry.name):
                    with open(entry.path, "rb") as stream:
                        if not os.path.samestat(os.fstat(stream.fileno()), entry.stat(follow_symlinks=False)):
                            raise OSError("ledger segment changed during replay")
                        os.fsync(stream.fileno())
                    found = True
        ledger._sync_directory(folder)
        return found
