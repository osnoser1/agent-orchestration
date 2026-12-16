"""Single-shard JSONL storage. The ordered reader also accepts pre-split ledgers."""

from contextlib import ExitStack, contextmanager
from heapq import merge
from itertools import tee
import os
import re
import shlex
import sys
import tempfile
import uuid
from typing import Protocol


class StorageBackend(Protocol):
    def append_decision(self, row, *, shard=None, **options): ...
    def append_usage(self, entries, limit, timestamp, *, shard=None): ...
    def iter_entries(self, *, shard=None, strict=False, validate=False): ...
    def iter_decisions(self, *, shard=None): ...
    def query_ref(self, ref, *, shard=None): ...
    def attempt_rows(self, ref, role, *, strict): ...
    def query_window(self, since, until, *, shard=None): ...
    def has_idempotency_key(self, key, *, shard=None): ...


TELEMETRY = ("usage", "quota-sample")
_RECHECK_BYTES = 64 * 1024
_HOST_WARNED = set()
_ORDER = re.compile(r'^\{"_ledger_order":(\d{1,20}),')


def _local(shard):
    if shard is not None:
        raise ValueError("omit shard for local JSONL storage")


def _segment_stat_tuple(stat):
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _segment_stamp(path):
    try:
        return _segment_stat_tuple(os.stat(path))
    except FileNotFoundError:
        return None


def _ordered(lines):
    order = 0
    for path, number, line in lines:
        if match := _ORDER.match(line):
            order = int(match[1])
            line = "{" + line[match.end():]
        yield order, (path, number, line)


def _usage_batch(entries, recorded, available, timestamp, has_identity=lambda key: False):
    rows, new_keys, new_identities = [], set(), set()
    already_recorded, input_duplicates, matched, unknown, over_limit = 0, 0, 0, 0, False
    for entry, used_mapping in entries:
        key = entry["run_key"]
        identity = entry.get("idempotency_key")
        if key in recorded or (identity and has_identity(identity)):
            already_recorded += 1
            continue
        if key in new_keys or (identity and identity in new_identities):
            input_duplicates += 1
            continue
        if len(rows) >= available:
            over_limit = True
            break
        new_keys.add(key)
        if identity:
            new_identities.add(identity)
        rows.append({**entry, "ts": timestamp})
        matched += used_mapping
        unknown += entry["role"] == "unknown" and "ref" not in entry
    return rows, (len(rows), already_recorded, input_duplicates, matched, unknown, over_limit)


def _decision_fold(row, companion, matches, latest_field):
    def projected(reply):
        if reply.get("found"):
            print("warning: ledger row dropped because its idempotency_key already exists; "
                  "remove the key from copied rows or use a new key", file=sys.stderr)
            return [], False
        latest = None
        for _, existing in reply.get("rows", ()):
            if matches(existing):
                latest = existing
        if latest is not None and (latest_field is None or latest.get(latest_field) == row[latest_field]):
            return [], False
        return [row, companion] if companion else [row], True
    return projected


def _decision_query(row, key, decisions_only, dedup_keys, latest_field):
    query = None
    if isinstance(key, str) and key and not dedup_keys:
        query = dict(kind="identity", key=key)
    elif not key and decisions_only and "_ledger_order" not in (*dedup_keys, latest_field):
        if "ref" in dedup_keys and isinstance(row.get("ref"), str):
            query = dict(kind="raw", ref=row["ref"])
        elif "event" in dedup_keys and isinstance(row.get("event"), str) and row["event"] not in TELEMETRY:
            query = dict(kind="event", event=row["event"])
    return query


def _open_optional(stack, path):
    try:
        return stack.enter_context(open(path, "rb"))
    except FileNotFoundError:
        return None


def _stat(stream):
    return os.fstat(stream.fileno()) if stream else None


def _record_start(stream, offset):
    while offset:
        start = max(0, offset - _RECHECK_BYTES)
        stream.seek(start)
        newline = stream.read(offset - start).rfind(b"\n")
        if newline >= 0:
            return start + newline + 1
        offset = start
    return 0


def _complete_lines(stream, start, end):
    stream.seek(start)
    while start < end:
        line = stream.readline(end - start)
        if not line:
            raise OSError("ledger segment shrank during validation")
        if not line.endswith(b"\n"):
            break
        start += len(line)
        yield stream.name, start, line.decode("utf-8")


class _UsageRevision:
    def __init__(self, store, stack, desired):
        self.store = store
        self.desired = desired
        self.order = _open_optional(stack, store.order)
        self.history = _stat(self.order)
        self.offset = self.history.st_size if self.history else 0
        if self.offset:
            self.order.seek(self.offset - 1)
            self.valid = self.order.read(1) == desired
        else:
            self.valid = desired == b"M" and not os.path.exists(store.usage)
        archives, self.active = stack.enter_context(store.ledger._ledger_snapshot(store.path, binary=True))
        self.original = _stat(self.active)
        self.boundary = self.original.st_size if self.original else 0
        if self.boundary:
            self.active.seek(self.boundary - 1)
            if self.active.read(1) != b"\n":
                self.boundary = _record_start(self.active, self.boundary)
        self.archives = {path: _segment_stamp(path) for path in archives}
        self.usage = store.stream_revision(store.usage)
        if os.name == "nt":
            stack.close()
            self.active = self.order = None

    def full_revision(self):
        stamp = _segment_stat_tuple(self.original) if self.original else None
        return (*self.archives.items(), (self.store.path, stamp), *self.usage)

    def _same_layout(self):
        with ExitStack() as stack:
            current = _open_optional(stack, self.store.order)
            if not current:
                return self.history is None and not os.path.exists(self.store.usage)
            stamp = _stat(current)
            if self.history and not os.path.samestat(_stat(self.order) or self.history, stamp):
                return False
            left = stamp.st_size - self.offset
            if left < 0 or (not stamp.st_size and os.path.exists(self.store.usage)):
                return False
            current.seek(self.offset)
            while left:
                chunk = current.read(min(left, _RECHECK_BYTES))
                if not chunk or chunk.count(self.desired) != len(chunk):
                    return False
                left -= len(chunk)
            return True

    def _decisions_only(self, stream, original, invalidates):
        stamp = _stat(stream)
        start = 0
        if original:
            start = self.original.st_size
            if stamp.st_size < start:
                return False
            if stamp.st_size == start:
                return stamp.st_mtime_ns == self.original.st_mtime_ns
            start = self.boundary
        lines = _complete_lines(stream, start, stamp.st_size)
        for _, row in self.store.ledger._decode_lines(lines, True, False):
            if row.get("event") in TELEMETRY or (invalidates and invalidates(row)):
                return False
        return True

    def _unchanged_decisions(self, invalidates):
        with self.store.ledger._ledger_snapshot(self.store.path, binary=True) as (archives, active):
            if not self.archives.keys() <= set(archives):
                return False
            found = False
            for path in archives:
                if path in self.archives:
                    if not self.archives[path] or self.archives[path] != _segment_stamp(path):
                        return False
                    continue
                with open(path, "rb") as stream:
                    original = self.original and os.path.samestat(self.original, _stat(stream))
                    if original and not self.active:
                        return False
                    found |= bool(original)
                    if not self._decisions_only(self.active if original else stream, original, invalidates):
                        return False
            if active:
                original = self.original and os.path.samestat(self.original, _stat(active))
                found |= bool(original)
                if not self._decisions_only(self.active if original and self.active else active, original, invalidates):
                    return False
            return not self.original or found

    def accepts(self, invalidates, keyed):
        try:
            if not self.valid or not self._same_layout():
                return False
            if keyed:
                return self.full_revision() == self.store.revision((self.store.path, self.store.usage))
            usage = self.store.stream_revision(self.store.usage)
            if self.desired == b"M":
                if usage != self.usage:
                    return False
            elif not self.store._unaffected(self.usage, usage, self.store.usage, invalidates):
                return False
            return self._unchanged_decisions(invalidates)
        except (OSError, UnicodeError):
            return False


class JsonlStore(StorageBackend):
    def __init__(self, ledger, path, settings):
        self.ledger = ledger
        self.path = os.path.realpath(path)
        self.usage = self.path + ".usage.jsonl"
        self.order = self.path + ".order"
        self.settings = settings
        self._locked_scan = self._fallback = None

    def projection(self):
        resolve = self.settings().index
        return resolve() if resolve else None

    def _source_lines(self, path):
        lines = self.ledger._ledger_lines(path)
        return self._locked_scan.count_fallback(lines) if self._locked_scan else lines

    def ordered(self):
        return os.path.exists(self.order) or os.path.exists(self.usage)

    def lines(self):
        if not self.ordered():
            yield from self._source_lines(self.path)
            return
        streams = (_ordered(self._source_lines(path)) for path in (self.path, self.usage))
        for _, line in merge(*streams, key=lambda item: item[0]):
            yield line

    def iter_entries(self, *, shard=None, strict=False, validate=False):
        _local(shard)
        yield from self.ledger._decode_lines(self.lines(), strict, validate)

    def iter_decisions(self, *, shard=None):
        _local(shard)
        for pos, row in self.ledger._decode_lines(self._source_lines(self.path), True, False):
            if row.get("event") not in TELEMETRY:
                row.pop("_ledger_order", None)
                yield pos, row

    def query_ref(self, ref, *, shard=None):
        _local(shard)
        projection = self.projection()
        rows = projection.execute(self, dict(kind="ref", key=ref)) if projection else None
        if rows is not None:
            yield from rows
            return
        for pos, row in self.iter_decisions(shard=shard):
            if self.ledger._ledger_ref_key(row.get("ref")) == ref:
                yield pos, row

    def attempt_rows(self, ref, role, *, strict):
        projection = self.projection()
        rows = projection.execute(self, dict(kind="attempt", ref=ref, role=role)) if projection else None
        return rows if rows is not None else self.iter_entries(strict=strict)

    def query_window(self, since, until, *, shard=None):
        for pos, row in self.iter_entries(shard=shard, strict=True):
            if (stamp := self.ledger._ts(row)) and since <= stamp < until:
                yield pos, row

    def has_idempotency_key(self, key, *, shard=None):
        return any(row.get("idempotency_key") == key for _, row in self.iter_entries(shard=shard, strict=True))

    def _mode(self, *, repair=False):
        try:
            with open(self.order, "r+b" if repair else "rb") as stream:
                end = size = stream.seek(0, os.SEEK_END)
                while end:
                    stream.seek(end - 1)
                    mode = stream.read(1)
                    if not repair or mode in (b"S", b"M"):
                        if end < size:
                            self._repair_order(stream, end)
                        return mode
                    end -= 1
                if size and not os.path.exists(self.usage):
                    self._repair_order(stream, 0)
                return None
        except FileNotFoundError:
            return None

    def _repair_order(self, stream, size):
        stream.truncate(size)
        if self.ledger._group is not None:
            self.ledger._group.touch(self.order, stream.fileno())

    def _reserve(self, mode):
        """O_APPEND assigns a unique batch number even across independent stream locks.

        A killed writer leaves an unused number. The rows carry the order themselves.
        Each byte also identifies the layout, so switches survive interrupted writes.
        """
        with open(self.order, "ab", buffering=0) as stream:
            if stream.write(mode) != 1:
                raise OSError("could not reserve ledger batch")
            if self.ledger._group is not None:
                self.ledger._group.touch(self.order, stream.fileno())
            return stream.tell()

    @contextmanager
    def both_locks(self):
        with self.ledger._file_lock(self.path + ".lock"), self.ledger._file_lock(self.usage + ".lock"):
            try:
                self._locked_scan = self._fallback
                yield
            finally:
                self._locked_scan = None

    def _switch_locked(self, desired):
        # Both locks exclude even reservations on the other stream during repair.
        mode = self._mode(repair=True)
        if mode is None and os.path.exists(self.usage):
            raise OSError(f"restore {self.order} from the same backup as {self.usage}")
        if (mode or b"M") != desired:
            self.ledger._rotate_locked(self.path, 1)
            self._reserve(desired)
            return desired
        return mode

    def _prepare(self, desired):
        mode = self._mode()
        if (mode or b"M") != desired or (mode is None and os.path.exists(self.usage)):
            with self.both_locks():
                self._switch_locked(desired)

    def stream_revision(self, path):
        return tuple((name, _segment_stamp(name)) for name in (*self.ledger._ledger_archives(path), path))

    def revision(self, paths):
        return tuple(segment for path in paths for segment in self.stream_revision(path))

    def _unaffected(self, before, after, target, invalidates):
        """A small append to the locked file can leave a prepared result valid."""
        if before == after:
            return True
        if invalidates is None or len(before) != len(after):
            return False
        for (name, old), (current, new) in zip(before, after):
            if name != current:
                return False
            if old == new:
                continue
            if name != target or not new or (old and old[:2] != new[:2]):
                return False
            offset = old[2] if old else 0
            if not 0 < new[2] - offset <= _RECHECK_BYTES:
                return False
            with open(target, "rb") as stream:
                if offset:
                    stream.seek(offset - 1)
                    if stream.read(1) != b"\n":
                        return False
                lines = ((target, i, line.decode("utf-8")) for i, line in enumerate(stream, 1))
                if any(invalidates(row) for _, row in self.ledger._decode_lines(lines, True, False)):
                    return False
        return True

    def commit(self, telemetry, prepare, *, scan=True, decisions_only=False, paired=False, invalidates=None,
               explicit_identity=False):
        """Try optimistic scans first. Serialize one final attempt even if the layout keeps changing."""
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self._host_id()
        settings = self.settings()
        desired = b"S" if settings.layout == "split" else b"M"
        split_usage = telemetry and desired == b"S"
        target = self.usage if split_usage else self.path
        limit = settings.usage_rotate_bytes if split_usage else settings.rotate_bytes
        paths = (self.path,) if decisions_only else (self.path, self.usage)
        for _ in range(settings.optimistic_attempts):
            self._prepare(desired)
            with ExitStack() as stack:
                snapshot = _UsageRevision(self, stack, desired) if telemetry and scan else None
                revision = self.revision(paths) if scan and not snapshot else None
                rows, result = prepare()
                keyed = explicit_identity() if callable(explicit_identity) else explicit_identity
                locks = self.both_locks() if keyed else self.ledger._file_lock(target + ".lock")
                with locks:
                    mode = self._mode()
                    if (mode or b"M") != desired:
                        continue
                    if snapshot:
                        if not snapshot.accepts(invalidates, keyed):
                            continue
                    elif scan and not self._unaffected(revision, self.revision(paths), target, invalidates):
                        continue
                    stack.close()
                    if rows:
                        self._write(target, rows, mode, limit, paired)
                    return result
        with self.both_locks():
            mode = self._switch_locked(desired)
            rows, result = prepare()
            if rows:
                self._write(target, rows, mode, limit, paired)
            return result

    def _write(self, target, rows, mode, limit, paired):
        order = self._reserve(mode) if mode else None
        host = self._host_id()
        lines = (self.ledger._encode_event({**({k: v for k, v in row.items() if k != "host_id"} if host is None else row),
                 **({"host_id": host} if host else {}),
                 "idempotency_key": row.get("idempotency_key") or uuid.uuid4().hex}, order) for row in rows)
        if paired:
            if limit:
                self.ledger._rotate_locked(target, limit)
            with self.ledger._ledger_writer(target) as stream:
                stream.write("".join(lines))
            return
        for first in lines:
            if limit:
                self.ledger._rotate_locked(target, limit)
            with self.ledger._ledger_writer(target) as stream:
                stream.write(first)
                if not limit:
                    stream.writelines(lines)
                    return
                size = stream.tell()
                while size < limit:
                    line = next(lines, None)
                    if line is None:
                        return
                    stream.write(line)
                    size += len(line)

    def _host_id(self):
        root = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
        path = os.path.join(root, "agent-orchestration", "host-id")
        try:
            return self._read_host_id()
        except (OSError, ValueError, UnicodeError):
            if path not in _HOST_WARNED:
                _HOST_WARNED.add(path)
                action = f"restore access to {os.path.dirname(path)}"
                if os.path.isfile(path):
                    action += f" or move the invalid file aside with mv -- {shlex.quote(path)} {shlex.quote(path + '.invalid')}"
                print(f"warning: host identity unavailable at {path}. {action}. "
                      f"To override, save this fixed value: export AO_HOST_ID={uuid.uuid4().hex}", file=sys.stderr)
            return None

    def _read_host_id(self):
        override = os.environ.get("AO_HOST_ID")
        if override:
            return override
        root = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
        path = os.path.join(root, "agent-orchestration", "host-id")
        try:
            with open(path, encoding="utf-8") as stream:
                value = stream.read().strip()
            if not value:
                raise ValueError(f"restore the host identity in {path}")
            return value
        except FileNotFoundError:
            pass
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        with self.ledger._file_lock(path + ".lock"):
            try:
                with open(path, encoding="utf-8") as stream:
                    value = stream.read().strip()
            except FileNotFoundError:
                value = uuid.uuid4().hex
                fd, temporary = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".host-id-")
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as stream:
                        stream.write(value + "\n")
                        stream.flush()
                        os.fsync(stream.fileno())
                    os.replace(temporary, path)
                    if self.ledger._group is not None:
                        self.ledger._group.directory(os.path.dirname(path))
                finally:
                    if os.path.exists(temporary):
                        os.unlink(temporary)
            if not value:
                raise ValueError(f"restore the host identity in {path}")
            return value

    def _recent(self, decisions_only=False):
        for path in ((self.path,) if decisions_only else (self.path, self.usage)):
            yield from self.ledger._tail_rows(path, 16384)

    def _candidates(self, row, keys, decisions_only):
        """An exact string match must occur literally or use JSON escapes."""
        needle = max((row[k] for k in keys if isinstance(row[k], str)), key=len, default="")
        for path in ((self.path,) if decisions_only else (self.path, self.usage)):
            lines = (item for item in self._source_lines(path) if needle in item[2] or "\\" in item[2])
            for _, candidate in self.ledger._decode_lines(lines, True, False):
                yield candidate

    def _indexed(self, query, telemetry, prepare, paired=False):
        settings = self.settings()
        projection = self.projection()
        if not projection or not projection.native:
            return None
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self._host_id()
        split = telemetry and settings.layout == "split"
        target = self.usage if split else self.path
        limit = settings.usage_rotate_bytes if split else settings.rotate_bytes

        def commit(reply, mode):
            rows, result = prepare(reply)
            if rows:
                self._write(target, rows, mode, limit, paired)
            return bool(rows), result

        result = projection.execute(self, query, commit)
        if result is None:
            self._fallback = projection
        return result

    def append_decision(self, row, *, shard=None, dedup_keys=(), latest_field=None, dedup_events=None, companion=None):
        _local(shard)
        telemetry = row.get("event") in TELEMETRY
        events = dedup_events if dedup_events is not None else ((row.get("event"),) if "event" in dedup_keys else None)
        decisions_only = events is not None and all(event not in TELEMETRY for event in events)

        def matches(existing):
            return ((events is None or existing.get("event") in events)
                    and all(existing.get(key) == row[key] for key in dedup_keys))

        def prepare():
            if dedup_keys and latest_field is None:
                if (any(matches(item) for item in self._recent(decisions_only))
                        or any(matches(item) for item in self._candidates(row, dedup_keys, decisions_only))):
                    return [], False
            elif dedup_keys:
                entries = self.iter_decisions() if decisions_only else self.iter_entries(strict=True)
                latest = None
                for _, existing in entries:
                    if matches(existing):
                        latest = existing
                if latest is not None and latest.get(latest_field) == row[latest_field]:
                    return [], False
            return [row, companion] if companion else [row], True

        key = row.get("idempotency_key")
        query = self.ledger.WRITES_ENABLED and _decision_query(row, key, decisions_only, dedup_keys, latest_field)
        if query:
            fold = _decision_fold(row, companion, matches, latest_field)
            result = self._indexed(query, telemetry, fold, bool(companion))
            if result is not None:
                return result

        if key:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            self._host_id()
            settings = self.settings()
            paths = (self.path, self.usage)
            for _ in range(settings.optimistic_attempts + 1):
                revision = self.revision(paths)
                if self.has_idempotency_key(key):
                    print("warning: ledger row dropped because its idempotency_key already exists; "
                          "remove the key from copied rows or use a new key", file=sys.stderr)
                    return False
                rows, result = prepare()
                with self.both_locks():
                    if revision != self.revision(paths):
                        continue
                    mode = self._switch_locked(b"S" if settings.layout == "split" else b"M")
                    target = self.usage if telemetry and settings.layout == "split" else self.path
                    limit = settings.usage_rotate_bytes if target == self.usage else settings.rotate_bytes
                    if rows:
                        self._write(target, rows, mode, limit, bool(companion))
                    return result
            with self.both_locks():
                if self.has_idempotency_key(key):
                    print("warning: ledger row dropped because its idempotency_key already exists; "
                          "remove the key from copied rows or use a new key", file=sys.stderr)
                    return False
                rows, result = prepare()
                mode = self._switch_locked(b"S" if settings.layout == "split" else b"M")
                target = self.usage if telemetry and settings.layout == "split" else self.path
                limit = settings.usage_rotate_bytes if target == self.usage else settings.rotate_bytes
                if rows:
                    self._write(target, rows, mode, limit, bool(companion))
                return result
        return self.commit(telemetry, prepare, scan=bool(dedup_keys), decisions_only=decisions_only,
                           paired=bool(companion), invalidates=matches)

    def _single_key(self, key, limit):
        """Each physical line accounts for at most one usage row.

        If even that upper bound leaves room, only possible key matches need
        decoding. Near the cap, fall back to an exact count before declining.
        """
        lines = 0
        for path in (self.path, self.usage):
            for item in self._source_lines(path):
                lines += 1
                if key in item[2] or "\\" in item[2]:
                    for _, row in self.ledger._decode_lines((item,), True, False):
                        if row.get("event") == "usage" and row.get("run_key") == key:
                            return {key}
        return set() if lines < limit else None

    def append_usage(self, entries, limit, timestamp, *, shard=None):
        _local(shard)
        wanted = {entry["run_key"] for entry, _ in entries} if isinstance(entries, (list, tuple)) else None
        if self.ledger.WRITES_ENABLED and wanted and all(isinstance(key, str) for key in wanted):
            identities = [row["idempotency_key"] for row, _ in entries if row.get("idempotency_key")]

            def projected(reply):
                recent = {row.get("run_key") for row in self._recent()
                          if row.get("event") == "usage" and isinstance(row.get("run_key"), str)}
                if wanted <= recent:
                    return [], (0, len(entries), 0, 0, 0, False)
                return _usage_batch(entries, set(reply["recorded"]), limit - reply["total"], timestamp,
                                    set(reply["identities"]).__contains__)

            projection = self.projection()
            if projection and projection.native and all(isinstance(key, str) for key in identities):
                query = dict(kind="usage", keys=list(wanted), identities=identities)
                result = self._indexed(query, True, projected)
                if result is not None:
                    return result
        explicit_identity = False

        def observe():
            nonlocal explicit_identity
            for entry, used_mapping in entries:
                explicit_identity |= bool(entry.get("idempotency_key"))
                yield entry, used_mapping

        replay = iter(observe())

        def prepare():
            nonlocal replay
            replay, attempt = tee(replay)
            identities = None

            def has_identity(key):
                nonlocal identities
                if identities is None:
                    identities = {row.get("idempotency_key") for _, row in self.iter_entries(strict=True)}
                return key in identities

            recent = {row["run_key"] for row in self._recent()
                      if row.get("event") == "usage" and isinstance(row.get("run_key"), str)}
            if wanted is not None and wanted <= recent:
                return [], (0, len(entries), 0, 0, 0, False)
            if wanted is not None and len(wanted) == 1:
                matching = self._single_key(next(iter(wanted)), limit)
                if matching is not None:
                    return _usage_batch(attempt, matching, 1, timestamp, has_identity)
            count, recorded = 0, set()
            for _, row in self.iter_entries(strict=True):
                if row.get("event") == "usage":
                    count += 1
                    key = row.get("run_key")
                    if isinstance(key, str) and (wanted is None or key in wanted):
                        recorded.add(key)
            return _usage_batch(attempt, recorded, limit - count, timestamp, has_identity)

        return self.commit(True, prepare, invalidates=lambda row: row.get("event") == "usage", explicit_identity=lambda: explicit_identity)
