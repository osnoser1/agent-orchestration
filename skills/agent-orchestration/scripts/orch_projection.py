"""Private ledger session. The child can only prepare and refresh a disposable projection."""
import base64
from contextlib import contextmanager, ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import select
import stat
import subprocess
import sys
import time
import uuid

if os.name == "posix":
    import fcntl

DEFAULTS = dict(index=True, index_timeout_ms=5000, index_retry_min_us=50, index_retry_max_us=500,
                index_rebuild_attempts=2)
NAME = re.compile("[0-9a-f]{32}")


def positive(value):
    return type(value) is int and 0 < value <= 2**53 - 1


def fields(core, assets):
    options = dict(index=core._preference(assets, "ledger.index", DEFAULTS["index"]),
                   index_timeout_ms=core._preference(assets, "ledger.index_timeout_ms", DEFAULTS["index_timeout_ms"]),
                   index_retry_min_us=core._preference(assets, "ledger.index_retry_min_us", DEFAULTS["index_retry_min_us"]),
                   index_retry_max_us=core._preference(assets, "ledger.index_retry_max_us", DEFAULTS["index_retry_max_us"]),
                   index_rebuild_attempts=core._preference(assets, "ledger.index_rebuild_attempts", DEFAULTS["index_rebuild_attempts"]))
    minimum, maximum = options["index_retry_min_us"], options["index_retry_max_us"]
    for key, value in options.items():
        valid, expected = positive, "positive safe integer"
        if key == "index":
            valid, expected = core._BOOL, "boolean"
        elif key.startswith("index_retry") and positive(minimum) and positive(maximum) and minimum > maximum:
            valid, expected = lambda value: False, "index_retry_min_us <= index_retry_max_us"
        path = "ledger." + key
        yield path, value, valid, expected


def resolve_index(core, assets, native_entry=None):
    override = os.environ.get("AO_LEDGER_INDEX", "")
    if override == "0":
        return None
    settings = list(fields(core, assets))
    invalid = ["preferences." + key for key, value, valid, _ in settings if not valid(value)]
    if override not in ("", "1"):
        invalid.append("AO_LEDGER_INDEX")
    if invalid:
        print("warning: invalid " + ", ".join(invalid) + ". Set AO_LEDGER_INDEX=0 to scan", file=sys.stderr)
        return None
    engine, native, error, _, _ = core._check_module.runtime_settings(core, assets)
    options = {key.split(".")[1]: value for key, value, _, _ in settings}
    if error or engine == "python" or sys.platform not in ("darwin", "linux") or not options["index"]:
        return None
    entry = Path(native_entry) if native_entry else Path(__file__).resolve().with_name("orch-native")
    if native and entry.is_absolute():
        try:
            info = entry.lstat()
            if (stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid in (0, os.getuid())
                    and not info.st_mode & 0o022 and os.access(entry, os.X_OK)):
                with entry.open("rb") as binary:
                    if binary.read(4) == (b"\x7fELF" if sys.platform == "linux" else b"\xcf\xfa\xed\xfe"):
                        return LedgerProjection([entry], options, native=True)
        except OSError:
            pass
    if core._check_module.source_available():
        root = Path(__file__).resolve().parents[3] / "engine"
        return LedgerProjection([root / "node_modules/.bin/node", root / "src/index-store/entry.ts"], options, native=False)
    return None


class Fallback(Exception):
    pass


class SnapshotChanged(Fallback):
    pass


class Rebuild(Fallback):
    pass


def manifest(store):
    files = []
    for stream in (store.path, store.usage, store.order):
        archives = [] if stream == store.order else store.ledger._ledger_archives(stream)
        for path in [*archives, stream]:
            try:
                s = os.lstat(path)
            except FileNotFoundError:
                if path != stream:
                    raise
                continue
            if not stat.S_ISREG(s.st_mode) or s.st_nlink != 1:
                raise Fallback("Unsafe source")
            files.append(dict(suffix=path[len(store.path):], dev=str(s.st_dev), ino=str(s.st_ino),
                              size=s.st_size, stamp=f"{s.st_mtime_ns}:{s.st_ctime_ns}"))
    return files


def packet_bytes(obj):
    return json.dumps(obj, separators=(",", ":")).encode()


class Wire:
    def __init__(self, driver):
        self.id = uuid.uuid4().hex
        self.turn = 0

        try:
            self.process = subprocess.Popen([*driver.cmd, driver.store.path, driver.cache, self.id],
                                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, umask=0o077,
                                            env={"AO_INTERNAL_STREAM": "ledger"}, stderr=subprocess.DEVNULL, bufsize=0)
        except OSError as exc:
            raise Fallback("Helper unavailable") from exc
        self.pending = b""
        self.deadline = driver.end
        try:
            os.set_blocking(self.process.stdin.fileno(), False)
        except OSError:
            self.close()
            raise

    def token(self):
        self.turn += 1
        return f"{self.id}-{self.turn-1}"

    def send(self, op, **data):
        try:
            self._send(op, **data)
        except OSError as exc:
            raise Fallback("Helper disconnected") from exc

    def _send(self, op, **data):
        request = self.token()
        raw = packet_bytes(dict(op=op, **data))
        if len(raw) > 12000000:
            raise Fallback("Frame limit")
        for seq, start in enumerate(range(0, len(raw), 12000)):
            chunk = base64.b64encode(raw[start:start+12000]).decode()
            packet = packet_bytes(dict(version=1, request=request, sequence=seq, count=(len(raw)+11999)//12000,
                                      size=len(raw), data=chunk)) + b"\n"
            while packet:
                if not select.select([], [self.process.stdin], [], max(0, self.deadline-time.monotonic()))[1]:
                    raise Fallback("Send timeout")
                written = self.process.stdin.write(packet)
                if not written:
                    raise Fallback("Blocked helper")
                packet = packet[written:]

    def line(self):
        while b"\n" not in self.pending:
            remaining = max(0, self.deadline-time.monotonic())
            if len(self.pending) >= 16384 or not select.select([self.process.stdout], [], [], remaining)[0]:
                raise Fallback("Frame timeout")
            chunk = self.process.stdout.read(16384)
            if not chunk:
                raise Fallback("Helper closed")
            self.pending += chunk
        line, self.pending = self.pending.split(b"\n", 1)
        if len(line) >= 16384:
            raise Fallback("Frame too large")
        return json.loads(line)

    def receive(self):
        request = self.token()
        raw = bytearray()
        first = self.line()
        size = first["size"]
        if type(size) is not int or not 0 < size <= 12000000:
            raise Fallback("Bad size")
        count = (size+11999)//12000
        for seq in range(count):
            frame = self.line() if seq else first
            expected = dict(version=1, request=request, sequence=seq, count=count, size=size, data=frame["data"])
            if frame != expected or any(type(frame[k]) is not int for k in ("version", "sequence", "count", "size")):
                raise Fallback("Bad frame")
            payload = base64.b64decode(frame["data"], validate=True)
            if len(payload) != min(size-len(raw), 12000):
                raise Fallback("Bad payload")
            raw.extend(payload)
        if self.pending or (self.process.stdout in select.select([self.process.stdout], [], [], 0)[0]
                            and self.process.stdout.read(1)):
            raise Fallback("Extra frame")
        return json.loads(raw)

    def expect(self, op):
        try:
            return self._expect(op)
        except (KeyError, TypeError, ValueError, OSError) as exc:
            raise Fallback("Invalid response") from exc

    def _expect(self, op):
        reply = self.receive()
        if not isinstance(reply, dict):
            raise Fallback("Invalid message")
        if reply["op"] in ("retry", "rebuild", "scan") and set(reply) != {"op", "busy", "code", "reason"}:
            raise Fallback("Invalid error")
        if reply["op"] == "retry":
            raise SnapshotChanged("Snapshot changed")
        if reply["op"] == "rebuild":
            raise Rebuild("Rebuild required")
        if reply["op"] == "scan" and "permanent lock" in str(reply.get("reason")):
            raise Fallback("Check permanent ledger lock database")
        if reply["op"] != op:
            raise Fallback("Index busy" if reply.get("busy") else "Index unavailable")
        keys = {"ready": {"boot", "generation"}, "candidates": {"generation", "revision", "scanned", "bytes", "total"}}
        expected = keys.get(op, set()) | {"op"}
        if op == "candidates":
            if "found" in reply and isinstance(reply["found"], bool):
                expected.add("found")
            elif "rows" in reply:
                expected.add("rows")
            elif "recorded" in reply:
                expected.update(("recorded", "identities"))
            else:
                raise Fallback("Missing candidates")
        if set(reply) != expected:
            raise Fallback("Unexpected fields")
        return reply

    def close(self):
        if self.process.stdout.closed:
            return
        self.process.stdin.close()
        try:
            self.process.wait(timeout=min(1, max(0, self.deadline-time.monotonic())))
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        finally:
            self.process.stdout.close()


def pointer(cache):
    path = cache / "current"
    try:
        s = path.lstat()
        if not stat.S_ISREG(s.st_mode) or s.st_nlink != 1 or s.st_size > 1024 or s.st_uid != os.getuid() or s.st_mode & 0o077:
            raise Fallback("Unsafe pointer")
        info = json.loads(path.read_bytes())
        if (isinstance(info, dict) and set(info) == {"schema", "generation", "boot"} and info["schema"] == 1
                and NAME.fullmatch(info["generation"]) and set(info["boot"]) == {"kind", "value"}):
            return info
    except (FileNotFoundError, ValueError, TypeError):
        pass
    return None


@contextmanager
def lease(cache, name, exclusive=False):
    fd = os.open(cache / (name+".lease"), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise Fallback("Unsafe lease")
        fcntl.flock(stream, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        yield


def reclaim(cache):
    for path in cache.glob("*.lease"):
        name = path.stem
        if not NAME.fullmatch(name):
            continue
        try:
            with lease(cache, name, True):
                if (pointer(cache) or {}).get("generation") != name:
                    for suffix in (".sqlite", ".sqlite-wal", ".sqlite-shm", ".sqlite-journal", ".tmp", ".lease"):
                        (cache / (name+suffix)).unlink(missing_ok=True)
        except BlockingIOError:
            continue


def darwin_devices(end):
    remaining = end - time.monotonic()
    if remaining <= 0:
        raise Fallback("Index timeout")
    try:
        result = subprocess.run(["/sbin/mount"], env={"LC_ALL": "C"}, timeout=remaining, check=True,
                                capture_output=True, encoding="utf-8")
    except subprocess.SubprocessError as error:
        raise Fallback("Cannot establish local storage") from error
    devices = set()
    for line in result.stdout.splitlines():
        source, _, rest = line.partition(" on ")
        mount, _, flags = rest.rpartition(" (")
        options = flags.removesuffix(")").split(", ")
        if (source.startswith("/dev/disk") and mount.startswith("/") and flags.endswith(")")
                and options[0] in ("apfs", "hfs") and "local" in options):
            try:
                devices.add(os.stat(mount).st_dev)
            except OSError:
                continue
    return devices


def local(path, devices):
    if sys.platform == "darwin":
        return os.stat(path).st_dev in devices
    if sys.platform != "linux":
        return False
    device = os.stat(path).st_dev
    identity = f"{os.major(device)}:{os.minor(device)}"
    with open("/proc/self/mountinfo", encoding="utf-8") as mounts:
        return any(line.split()[2] == identity and line.split(" - ")[1].split()[0] in
                   ("ext4", "xfs", "btrfs", "tmpfs", "zfs") for line in mounts)


def directory(store, end):
    devices = darwin_devices(end) if sys.platform == "darwin" else set()
    base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    if not base.is_absolute() or not local(Path(store.path).parent, devices):
        raise Fallback("Unsupported storage")
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    if base.is_symlink() or base.stat().st_uid != os.getuid() or base.stat().st_mode & 0o022 or not local(base, devices):
        raise Fallback("Unsafe cache root")
    for part in ("agent-orchestration", "ledger", hashlib.sha256(store.path.encode()).hexdigest(), "v1"):
        base = base / part
        base.mkdir(mode=0o700, exist_ok=True)
        info = base.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise Fallback("Unsafe cache")
    return base


def number(value):
    if type(value) is not int or not 0 <= value <= 2**53 - 1:
        raise Fallback("Invalid count")
    return value


def materialize(store, files, rows, query):
    if not isinstance(rows, list) or len(rows) > 16384:
        raise Fallback("Invalid candidates")
    result = []
    for row in rows:
        if set(row) != {"index", "start", "bytes", "position"}:
            raise Fallback("Invalid row")
        source = files[number(row["index"])]
        start, position = number(row["start"]), number(row["position"])
        data = base64.b64decode(row["bytes"], validate=True)
        if (start + len(data) > source["size"] or source["suffix"].startswith((".order", ".usage"))
                or (result and result[-1][0] >= position)):
            raise Fallback("Invalid range")
        with open(store.path + source["suffix"], "rb") as stream:
            stream.seek(start)
            if stream.read(len(data)) != data:
                raise Fallback("Stale row")
        entry = json.loads(data.decode())
        if not isinstance(entry, dict) or entry.get("event") in ("usage", "quota-sample"):
            raise Fallback("Invalid decision")
        if query["kind"] == "ref" and store.ledger._ledger_ref_key(entry.get("ref")) != query["key"]:
            raise Fallback("Invalid ref")
        if query["kind"] == "attempt":
            if store.ordered() and data.startswith(b'{"_ledger_order":'):
                entry = json.loads(re.sub(r'^\{"_ledger_order":\d{1,20},', '{', data.decode()))
        else:
            entry.pop("_ledger_order", None)
        result.append((position, entry))
    return result


def verify(store, current, files, reply, query):
    if (reply["generation"] != current["generation"] or manifest(store) != files
            or reply["revision"] != hashlib.sha256(packet_bytes(files)).hexdigest()):
        raise Fallback("Stale candidates")
    for key in ("scanned", "bytes", "total"):
        number(reply[key])
    if query["kind"] == "usage":
        for field, keys in (("recorded", "keys"), ("identities", "identities")):
            if not isinstance(reply[field], list) or not set(reply[field]) <= set(query[keys]):
                raise Fallback("Invalid usage candidates")
    elif query["kind"] == "identity":
        if type(reply["found"]) is not bool:
            raise Fallback("Invalid identity")
    else:
        reply["rows"] = materialize(store, files, reply["rows"], query)


ERRORS = (Fallback, OSError, ValueError, TypeError, KeyError, IndexError, OverflowError, RecursionError)


class Session:
    def __init__(self, projection, store, write):
        self.store = store
        self.cmd = projection.cmd
        self.options = projection.options
        self.end = time.monotonic() + self.options["index_timeout_ms"] / 1000
        self.cache = directory(store, self.end)
        self.write = write
        self.mode = None

    def remaining(self):
        ms = int((self.end - time.monotonic()) * 1000)
        if ms <= 0:
            raise Fallback("Index timeout")
        return dict(timeout=ms, min=self.options["index_retry_min_us"], max=self.options["index_retry_max_us"])

    def lock(self, stack, wire):
        for path in (self.store.path, self.store.usage):
            if not stack.enter_context(self.store.ledger._file_lock(path + ".lock", blocking=False)):
                raise Fallback("Ledger busy")
        stack.callback(wire.close)
        if self.write:
            self.mode = self.store._switch_locked(b"S" if self.store.settings().layout == "split" else b"M")

    def build(self, expected):
        name = uuid.uuid4().hex
        with ExitStack() as stack:
            wire = Wire(self)
            stack.callback(wire.close)
            wire.send("build", generation=name, settings=self.remaining())
            wire.expect("elected")
            if pointer(self.cache) != expected:
                return
            reclaim(self.cache)
            stack.enter_context(lease(self.cache, name))
            stack.callback(wire.close)
            wire.send("snapshot", files=manifest(self.store))
            wire.expect("lock")
            self.lock(stack, wire)
            wire.send("validate", files=manifest(self.store))
            ready = wire.expect("ready")
            if (ready["generation"] != name or pointer(self.cache) != expected
                    or not isinstance(ready["boot"], dict) or set(ready["boot"]) != {"kind", "value"}
                    or not all(isinstance(v, str) and 0 < len(v) <= 128 for v in ready["boot"].values())):
                raise Fallback("Generation changed")
            path = self.cache / (name+".tmp")
            with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as out:
                out.write(packet_bytes(dict(schema=1, generation=name, boot=ready["boot"])))
            os.replace(path, self.cache / "current")
            wire.send("published")
            wire.expect("done")

    def prepare(self, stack, current, query):
        wire = Wire(self)
        stack.callback(wire.close)
        self.lock(stack, wire)
        stack.enter_context(lease(self.cache, current["generation"]))
        stack.callback(wire.close)
        if pointer(self.cache) != current:
            raise Fallback("Stale lease")
        files = manifest(self.store)
        wire.send("prepare", generation=current["generation"], boot=current["boot"], files=files,
                  settings=self.remaining(), query=query)
        reply = wire.expect("candidates")
        verify(self.store, current, files, reply, query)
        self.remaining()
        return wire, reply

    def admit(self, stack, query):
        failures = 0
        while time.monotonic() < self.end:
            current = pointer(self.cache)
            if current:
                try:
                    return self.prepare(stack, current, query)
                except Rebuild:
                    stack.close()
            try:
                self.build(current)
            except SnapshotChanged:
                continue
            except Rebuild:
                failures += 1
                if failures >= self.options["index_rebuild_attempts"]:
                    raise Fallback("Repeated index build failure") from None
        raise Fallback("Index timeout")


class LedgerProjection:
    def __init__(self, cmd, options, *, native):
        self.cmd, self.options, self.native = cmd, options, native
        self.hits = self.scanned = self.bytes = 0
        self.warning = None
        self.fallback_rows = self.fallback_bytes = 0

    def count_fallback(self, lines):
        for item in lines:
            self.fallback_rows += 1
            self.fallback_bytes += len(item[2].encode())
            yield item

    def warn(self, error):
        if not self.warning:
            self.warning = str(error) if isinstance(error, Fallback) else "Invalid index session"
            print(f"warning: {self.warning}. Set AO_LEDGER_INDEX=0 to scan", file=sys.stderr)

    def execute(self, store, query, commit=None):
        if self.warning or (commit and (not store.ledger.WRITES_ENABLED or not self.native)) or (not self.native and query["kind"] != "ref"):
            return None
        with ExitStack() as stack:
            try:
                session = Session(self, store, commit is not None)
                wire, reply = session.admit(stack, query)
            except ERRORS as error:
                self.warn(error)
                return None
            self.hits += 1
            self.scanned += reply["scanned"]
            self.bytes += reply["bytes"]
            changed, result = commit(reply, session.mode) if commit else (False, reply["rows"])
            try:
                if changed:
                    wire.send("finish", files=manifest(store))
                else:
                    wire.send("cancel")
                wire.expect("done")
            except ERRORS as error:
                self.warn(error)
            return result
