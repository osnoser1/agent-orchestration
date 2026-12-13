"""Single-shard JSONL storage. The ordered reader also accepts pre-split ledgers."""

from contextlib import contextmanager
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
    def query_window(self, since, until, *, shard=None): ...
    def has_idempotency_key(self, key, *, shard=None): ...


TELEMETRY = ("usage", "quota-sample")
_RECHECK_BYTES = 64 * 1024
_HOST_WARNED = set()
_ORDER = re.compile(r'^\{"_ledger_order":(\d{1,20}),')


def _local(shard):
    if shard is not None:
        raise ValueError("omit shard for local JSONL storage")


def _segment_stamp(path):
    try:
        stat = os.stat(path)
    except FileNotFoundError:
        return None
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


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


class JsonlStore(StorageBackend):
    def __init__(self, ledger, path, settings):
        self.ledger = ledger
        self.path = os.path.realpath(path)
        self.usage = self.path + ".usage.jsonl"
        self.order = self.path + ".order"
        self.settings = settings

    def ordered(self):
        return os.path.exists(self.order) or os.path.exists(self.usage)

    def lines(self):
        if not self.ordered():
            yield from self.ledger._ledger_lines(self.path)
            return
        streams = (_ordered(self.ledger._ledger_lines(path)) for path in (self.path, self.usage))
        for _, line in merge(*streams, key=lambda item: item[0]):
            yield line

    def iter_entries(self, *, shard=None, strict=False, validate=False):
        _local(shard)
        yield from self.ledger._decode_lines(self.lines(), strict, validate)

    def iter_decisions(self, *, shard=None):
        _local(shard)
        for pos, row in self.ledger._decode_lines(self.ledger._ledger_lines(self.path), True, False):
            if row.get("event") not in TELEMETRY:
                row.pop("_ledger_order", None)
                yield pos, row

    def query_ref(self, ref, *, shard=None):
        for pos, row in self.iter_decisions(shard=shard):
            if self.ledger._ledger_ref_key(row.get("ref")) == ref:
                yield pos, row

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
                            stream.truncate(end)
                        return mode
                    end -= 1
                if size and not os.path.exists(self.usage):
                    stream.truncate(0)
                return None
        except FileNotFoundError:
            return None

    def _reserve(self, mode):
        """O_APPEND assigns a unique batch number even across independent stream locks.

        A killed writer leaves an unused number. The rows carry the order themselves.
        Each byte also identifies the layout, so switches survive interrupted writes.
        """
        with open(self.order, "ab", buffering=0) as stream:
            if stream.write(mode) != 1:
                raise OSError("could not reserve ledger batch")
            return stream.tell()

    @contextmanager
    def both_locks(self):
        with self.ledger._file_lock(self.path + ".lock"), self.ledger._file_lock(self.usage + ".lock"):
            yield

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

    def revision(self, paths, *, usage_only=False):
        return tuple((name, _segment_stamp(name)) for path in paths
                     if not (usage_only and path == self.path)
                     for name in (*self.ledger._ledger_archives(path), path))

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
        keyed = False
        for _ in range(settings.optimistic_attempts):
            self._prepare(desired)
            revision = self.revision(paths) if scan else None
            rows, result = prepare()
            identity_present = explicit_identity() if callable(explicit_identity) else explicit_identity
            if scan and split_usage and not identity_present:
                revision = tuple((name, stamp) for name, stamp in revision
                                 if name != self.path and not name.startswith(self.path + ".archive-"))
            keyed = identity_present and any(row.get("idempotency_key") for row in rows)
            locks = self.both_locks() if keyed else self.ledger._file_lock(target + ".lock")
            with locks:
                mode = self._mode()
                if (mode or b"M") != desired:
                    continue
                current = self.revision(paths, usage_only=split_usage and not identity_present) if scan else None
                if scan and (revision != current if keyed else not self._unaffected(revision, current, target, invalidates)):
                    continue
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
                source, backup = shlex.quote(path), shlex.quote(path + ".invalid")
                print(f"warning: host identity unavailable at {path}; restore access or move the invalid "
                      f"file aside with mv -- {source} {backup}; or set an override with "
                      "export AO_HOST_ID=\"$(python3 -c 'import uuid; print(uuid.uuid4().hex)')\"", file=sys.stderr)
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
            lines = (item for item in self.ledger._ledger_lines(path) if needle in item[2] or "\\" in item[2])
            for _, candidate in self.ledger._decode_lines(lines, True, False):
                yield candidate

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

        if key := row.get("idempotency_key"):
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
            for item in self.ledger._ledger_lines(path):
                lines += 1
                if key in item[2] or "\\" in item[2]:
                    for _, row in self.ledger._decode_lines((item,), True, False):
                        if row.get("event") == "usage" and row.get("run_key") == key:
                            return {key}
        return set() if lines < limit else None

    def append_usage(self, entries, limit, timestamp, *, shard=None):
        _local(shard)
        wanted = {entry["run_key"] for entry, _ in entries} if isinstance(entries, (list, tuple)) else None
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
