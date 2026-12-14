"""Disposable integration driver. Only the reference store can append."""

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
import time
import uuid
from unittest.mock import patch

if os.name == "posix":
    import fcntl

from tests._orch_test_support import orch

ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / "engine"
NODE = ENGINE / "node_modules/.bin/node"
NATIVE = ENGINE / "node_modules/.bin/scriptc"
NAME = re.compile("[0-9a-f]{32}")
SETTINGS = dict(timeout=5000, min=50, max=500)
ledger = orch._ledger


class Fallback(Exception):
    pass


class SnapshotChanged(Fallback):
    pass


class Rebuild(Fallback):
    pass


def compile_helper(binary, entry="entry"):
    subprocess.run([NATIVE, "build", f"src/index-store/{entry}.ts", "--node-islands", "off",
                    "--strip", "--no-keep-llvm", "-o", binary], cwd=ENGINE, check=True)


def manifest(store):
    files = []
    for stream in (store.path, store.usage, store.order):
        archives = [] if stream == store.order else ledger._ledger_archives(stream)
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


def encode(obj):
    return json.dumps(obj, separators=(",", ":")).encode()


class Wire:
    def __init__(self, driver):
        self.id = uuid.uuid4().hex
        self.turn = 0
        self.driver = driver
        try:
            self.process = subprocess.Popen([*driver.cmd, driver.store.path, driver.cache, self.id],
                                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, umask=0o077,
                                            env=driver.env, bufsize=0)
        except OSError as exc:
            raise Fallback("Helper unavailable") from exc
        self.pending = b""
        self.deadline = driver.end
        os.set_blocking(self.process.stdin.fileno(), False)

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
        raw = encode(dict(op=op, **data))
        if len(raw) > 12000000:
            raise Fallback("Frame limit")
        for seq, start in enumerate(range(0, len(raw), 12000)):
            chunk = base64.b64encode(raw[start:start+12000]).decode()
            packet = encode(dict(version=1, request=request, sequence=seq, count=(len(raw)+11999)//12000,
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
        if not 0 < size <= 12000000:
            raise Fallback("Bad size")
        count = (size+11999)//12000
        for seq in range(count):
            frame = self.line() if seq else first
            if frame != dict(version=1, request=request, sequence=seq, count=count, size=size, data=frame["data"]):
                raise Fallback("Bad frame")
            payload = base64.b64decode(frame["data"], validate=True)
            if len(payload) != min(size-len(raw), 12000):
                raise Fallback("Bad payload")
            raw.extend(payload)
        if self.pending:
            raise Fallback("Extra frame")
        return json.loads(raw)

    def expect(self, op):
        try:
            return self._expect(op)
        except (KeyError, TypeError, ValueError, OSError) as exc:
            raise Fallback("Invalid response") from exc

    def _expect(self, op):
        reply = self.receive()
        if reply["op"] == "pause":
            self.driver.phase(reply["name"], self.process)
            self.send("resume")
            reply = self.receive()
        if reply["op"] == "retry":
            raise SnapshotChanged(reply)
        if reply["op"] == "rebuild":
            raise Rebuild(reply)
        if reply["op"] != op:
            raise Fallback(reply)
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
            self.process.wait(timeout=max(0, self.deadline-time.monotonic()))
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        finally:
            self.process.stdout.close()


def pointer(cache):
    path = cache / "current"
    try:
        s = path.lstat()
        if not stat.S_ISREG(s.st_mode) or s.st_size > 1024 or s.st_uid != os.getuid() or s.st_mode & 0o077:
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
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB if exclusive else fcntl.LOCK_SH)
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


class Driver:
    def __init__(self, path, cmd=None, **env):
        self.store = ledger.backend(os.path.realpath(path))
        self.cmd = cmd or [NODE, ENGINE / "src/index-store/entry.ts"]
        self.env = dict(os.environ, **env)
        self.cache = Path(self.store.path + ".cache")
        self.cache.mkdir(mode=0o700, exist_ok=True)
        self.rebuild_attempts = 2
        self.settings = SETTINGS.copy()
        self.friction = []
        self.mode = b"M"
        self.phase = lambda name, proc: None
        self.publications = 0
        self.warning = None
        self.failures = 0

    def build(self, expected):
        name = uuid.uuid4().hex
        with ExitStack() as stack:
            wire = Wire(self)
            stack.callback(wire.close)
            wire.send("build", generation=name, settings=self.remaining)
            wire.expect("elected")
            self.phase("elected",wire.process)
            if pointer(self.cache) != expected:
                return
            reclaim(self.cache)
            stack.enter_context(lease(self.cache, name))
            stack.callback(wire.close)
            wire.send("snapshot", files=manifest(self.store))
            wire.expect("lock")
            with self.store.both_locks():
                try:
                    self.store._switch_locked(self.mode)
                    wire.send("validate", files=manifest(self.store))
                    ready = wire.expect("ready")
                    if ready["generation"] != name or pointer(self.cache) != expected:
                        raise Fallback("Generation changed")
                    path = self.cache / (name+".tmp")
                    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as out:
                        out.write(encode(dict(schema=1, generation=name, boot=ready["boot"])))
                    self.phase("before", wire.process)
                    os.replace(path, self.cache / "current")
                    self.publications += 1
                    self.phase("after", wire.process)
                    wire.send("published")
                    wire.expect("done")
                finally:
                    wire.close()

    def append(self, key, mode, proc):
        store = self.store
        reserve = store._reserve

        def reserved(value):
            order = reserve(value)
            self.phase("reserved", proc)
            return order

        store._reserve = reserved
        try:
            store._write(store.path, [dict(event="select", ref=key, idempotency_key=key)], mode, 0, False)
        finally:
            store._reserve = reserve
        self.phase("appended", proc)

    def scan(self, key, write):
        with self.store.both_locks():
            mode = self.store._switch_locked(self.mode)
            lines = self.store.lines
            stats = dict(scanned=0, bytes=0)

            def counted():
                for segment, number, line in lines():
                    stats["scanned"] += 1
                    stats["bytes"] += len(line.encode())
                    yield segment, number, line

            with patch.object(self.store, "lines", counted):
                found = self.store.has_idempotency_key(key)
            if write and not found:
                self.append(key, mode, None)
            return dict(backend="scanner", found=found, **stats)

    def indexed(self, current, key, write, query):
        with ExitStack() as stack:
            wire = Wire(self)
            stack.callback(wire.close)
            stack.enter_context(self.store.both_locks())
            mode = self.store._switch_locked(self.mode)
            stack.enter_context(lease(self.cache, current["generation"]))
            if pointer(self.cache) != current:
                raise Fallback("Stale lease")
            stack.callback(wire.close)
            files = manifest(self.store)
            wire.send("prepare", generation=current["generation"], boot=current["boot"], files=files,
                      settings=self.remaining, query=query or dict(kind="identity", key=key))
            result = wire.expect("candidates")
            if (result["generation"] != current["generation"] or manifest(self.store) != files
                    or result["revision"] != hashlib.sha256(encode(files)).hexdigest()):
                raise Fallback("Stale candidates")
            for row in result.get("rows", []):
                data = base64.b64decode(row["bytes"], validate=True)
                with open(self.store.path + files[row["index"]]["suffix"], "rb") as stream:
                    stream.seek(row["start"])
                    if stream.read(len(data)) != data:
                        raise Fallback("Stale row")
            if write and not result["found"]:
                self.append(key, mode, wire.process)
                try:
                    wire.send("finish", files=manifest(self.store))
                    wire.expect("done")
                except (OSError, Fallback, ValueError) as exc:
                    self.warning = str(exc)
            else:
                wire.send("cancel")
                wire.expect("done")
            return dict(backend="sqlite", **result)

    def run(self, key="", write=False, query=None):
        if write and query is not None:
            raise ValueError("The driver writes only by explicit identity")
        self.store._host_id()
        self.failures = 0
        self.warning = None
        cache = self.cache.lstat()
        if not stat.S_ISDIR(cache.st_mode) or cache.st_mode & 0o077 or cache.st_uid != os.getuid():
            return self.scan(key, write)
        timeout = self.settings["timeout"]
        self.end = end = time.monotonic() + timeout/1000
        while time.monotonic() < end:
            try:
                current = pointer(self.cache)
                self.remaining = dict(self.settings, timeout=max(1, int((end-time.monotonic())*1000)))
                if current:
                    try:
                        return self.indexed(current, key, write, query)
                    except Rebuild:
                        pass
                if time.monotonic() >= end:
                    break
                self.build(current)
            except SnapshotChanged:
                continue
            except Rebuild:
                self.failures += 1
                if self.failures >= self.rebuild_attempts:
                    self.warning = "Repeated index build failure. Set AO_LEDGER_INDEX=0"
                    self.friction.append(self.warning)
                    break
            except Fallback as exc:
                self.warning = str(exc)
                break
        return self.scan(key, write)


def worker(connection, binary):
    connection.send(True)
    while request := connection.recv():
        path, index, delay, legacy = request
        driver = Driver(path, [binary])
        connection.send(True)
        start = connection.recv()
        if delay:
            time.sleep(max(0, start + delay - time.monotonic()))
        key = str(index)
        if legacy:
            driver.scan(key, True)
        else:
            result = driver.run(key, True)
            if result["backend"] != "sqlite" or result["found"] or driver.warning:
                raise AssertionError((result, driver.warning))
        connection.send(time.monotonic())


@contextmanager
def workers(binary):
    import multiprocessing

    ctx = multiprocessing.get_context("spawn" if os.uname().sysname == "Darwin" else "fork")
    children = []
    pipes = []
    try:
        for _ in range(128):
            parent, child = ctx.Pipe()
            process = ctx.Process(target=worker, args=(child, binary))
            process.start()
            child.close()
            children.append(process)
            pipes.append(parent)
        for pipe in pipes:
            pipe.recv()
        yield pipes
    finally:
        for pipe in pipes:
            try:
                pipe.send(None)
            except BrokenPipeError:
                pass
            pipe.close()
        for process in children:
            process.join(10)
            if process.is_alive():
                process.kill()
                process.join()
            process.close()


def arm(root, binary, pipes, kind, rng):
    path = str(root / kind)
    driver = Driver(path, [binary])
    driver.scan("seed", True)
    if driver.run("seed").get("backend") != "sqlite":
        raise AssertionError(driver.warning)
    delay = 0
    for index, pipe in enumerate(pipes):
        if kind == "poisson":
            delay += rng.expovariate(500)
        pipe.send((path, index, delay, kind == "mixed" and index % 2))
    for pipe in pipes:
        pipe.recv()
    start = time.monotonic()
    if kind == "sequential":
        for pipe in pipes:
            pipe.send(start)
            end = pipe.recv()
    else:
        for pipe in pipes:
            pipe.send(start)
        end = max(pipe.recv() for pipe in pipes)
    keys = [row["idempotency_key"] for _, row in driver.store.iter_entries(strict=True)]
    if sorted(keys) != sorted(["seed", *map(str, range(128))]):
        raise AssertionError("Lost or duplicate write")
    return (end-start)*1000


def benchmark():
    import random
    import tempfile

    rng = random.Random(601)
    with tempfile.TemporaryDirectory() as scratch, patch.dict(os.environ) as env:
        env.update(HOME=scratch, XDG_CACHE_HOME=scratch+"/cache", XDG_STATE_HOME=scratch+"/state",
                   XDG_CONFIG_HOME=scratch+"/config")
        binary = Path(scratch) / "helper"
        compile_helper(binary)
        with workers(binary) as pipes:
            for i in range(-3, 31):
                with tempfile.TemporaryDirectory(dir=scratch) as root:
                    result = {kind: arm(Path(root), binary, pipes, kind, rng)
                              for kind in ("sequential", "burst", "poisson", "mixed")}
                    if i >= 0:
                        print(json.dumps(result), flush=True)


if __name__ == "__main__":
    benchmark()
