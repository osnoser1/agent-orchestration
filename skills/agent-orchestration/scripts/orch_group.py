"""Daemon durability. A group shares syncs, never command locks."""

from contextlib import contextmanager, nullcontext
import os
import re
import tempfile


class DurableReplayError(ValueError):
    durable = True


def group_transaction():
    """#601 can add BEGIN IMMEDIATE after #817 item 1 unifies lock order."""
    return nullcontext()


def capacity():
    try:
        import resource
    except ImportError:
        return 128
    soft = resource.getrlimit(resource.RLIMIT_NOFILE)[0]
    return 128 if soft == resource.RLIM_INFINITY else max(1, min(128, soft // 4))


def _folders(folder):
    """Stop at the caller's store boundary, including its entry in the home or project root."""
    home = os.path.realpath(os.path.expanduser("~"))
    roots = {home, os.path.realpath(os.getcwd()), os.path.realpath(tempfile.gettempdir())}
    roots.update(os.path.realpath(os.environ[key]) for key in ("XDG_STATE_HOME", "XDG_CONFIG_HOME") if os.getenv(key))
    while folder != os.path.dirname(folder):
        yield folder
        if folder in roots:
            break
        folder = os.path.dirname(folder)


class Group:
    def __init__(self):
        self.files = {}
        self.active = {}
        self.directories = set()
        self.owners = []
        self.failed = set()
        self.replay_errors = []
        self.keys = None
        self.limit = capacity() * 2

    @contextmanager
    def command(self):
        self.keys = set()
        self.paths = set()
        self.streams = set()
        try:
            yield
        finally:
            self.keys = None

    def outputs(self):
        """Omit transient outputs removed by their own command, such as a completed queue attempt."""
        for path in self.paths:
            try:
                os.lstat(path)
            except FileNotFoundError:
                continue
            yield path

    def directory(self, folder):
        if self.keys is not None:
            for name in _folders(folder):
                self.directories.add(name)
                self.keys.add(name)

    def rotated(self, path):
        """Leave the old pin with its owners. The next writer starts a new segment."""
        self.active.pop(path, None)
        self.directory(os.path.dirname(path))

    def touch(self, path, fd, *, replace=False):
        """Keep the latest writer fd in each active slot under the writer lock.

        Local rewrites between commands make the displaced data durable themselves.
        A replace always gets its own pin, even for a repeated destination.
        """
        if self.keys is None:
            return
        path = os.path.abspath(path)
        self.directory(os.path.dirname(path))
        if len(self.files) >= self.limit and (replace or path not in self.active):
            self._drain()
        if replace:
            self.paths.add(path)
            key = object()
        else:
            self.streams.add(path)
            key = self.active.setdefault(path, object())
        self.keys.add(key)
        try:
            pin = os.dup(fd)
        except OSError:
            self.failed.add(key)
            return
        previous = self.files.get(key)
        self.files[key] = pin
        if previous is not None:
            os.close(previous)

    def _drain(self):
        """Bound pins even inside one large array or multi-file command."""
        for key, fd in self.files.items():
            try:
                os.fsync(fd)
            except OSError:
                self.failed.add(key)
            finally:
                os.close(fd)
        self.files.clear()
        self.active.clear()

    def sync(self):
        self._drain()
        for folder in sorted(self.directories, key=len, reverse=True):
            try:
                _sync(folder, directory=True)
            except OSError:
                self.failed.add(folder)
        return self.replay_errors + [result for result, keys in self.owners if keys & self.failed]


@contextmanager
def tracking(ledger):
    group = Group()
    ledger._group = group
    try:
        yield group
    finally:
        ledger._group = None
        for fd in group.files.values():
            os.close(fd)


def _sync(path, *, directory=False):
    flags = getattr(os, "O_DIRECTORY", 0) if directory else os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, os.O_RDONLY | flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _segments(path):
    folder, base = os.path.split(path)
    pattern = re.compile(re.escape(base) + r"(?:\.(?:archive|rollup)-[0-9]{16})?")
    found = False
    with os.scandir(folder) as files:
        for entry in files:
            if pattern.fullmatch(entry.name):
                _sync(entry.path)
                found = True
    if not found:
        raise FileNotFoundError(path)


def sync_replay(ledger, path, receipt, data, command):
    """Rebuild stream obligations from the entire retained set while writers are excluded."""
    streams = data.get("streams")
    if streams is None:
        if command != "log":
            raise DurableReplayError("inspect the original receipt and local state before relying on this result")
        streams = [path]
    files = data.get("files", [])
    if not all(isinstance(names, list) and all(isinstance(p, str) and os.path.isabs(p) for p in names)
               for names in (streams, files)):
        raise DurableReplayError("inspect the invalid idempotency receipt before retrying the mutation")
    try:
        if streams and (os.path.realpath(path) != path or
                        not set(streams) <= {path, path + ".usage.jsonl", path + ".order"}):
            raise OSError("recorded ledger path changed")
        store = ledger.backend(path) if streams else None
        with store.both_locks() if store else nullcontext():
            folders = set()
            for stream in streams:
                if stream != path + ".order":
                    _segments(stream)
                folders.update(_folders(os.path.dirname(stream)))
            if streams:
                try:
                    _sync(path + ".order")
                except FileNotFoundError:
                    if path + ".order" in streams:
                        raise
            for name in [*files, receipt]:
                _sync(name)
                folders.update(_folders(os.path.dirname(name)))
            for folder in sorted(folders, key=len, reverse=True):
                _sync(folder, directory=True)
    except OSError as exc:
        if ledger._group is None or "result" not in data:
            raise DurableReplayError("restore storage access and retry with the same idempotency key") from exc
        ledger._group.replay_errors.append(data["result"])
