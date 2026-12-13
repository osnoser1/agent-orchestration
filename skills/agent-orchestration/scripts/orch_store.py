"""Single-shard JSONL storage. The ordered reader also accepts pre-split ledgers."""

from contextlib import contextmanager
from heapq import merge
from itertools import tee
import os
import re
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


def _usage_batch(entries, recorded, available, timestamp):
    rows, new_keys = [], set()
    already_recorded, input_duplicates, matched, unknown, over_limit = 0, 0, 0, 0, False
    for entry, used_mapping in entries:
        key = entry["run_key"]
        if key in recorded:
            already_recorded += 1
            continue
        if key in new_keys:
            input_duplicates += 1
            continue
        if len(rows) >= available:
            over_limit = True
            break
        new_keys.add(key)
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
                     for name in (*self.ledger._ledger_archives(path), path)
                     if not (usage_only and name == self.path))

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

    def commit(self, telemetry, prepare, *, scan=True, decisions_only=False, paired=False, invalidates=None):
        """Try optimistic scans first. Serialize one final attempt even if the layout keeps changing."""
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        settings = self.settings()
        desired = b"S" if settings.layout == "split" else b"M"
        split_usage = telemetry and desired == b"S"
        target = self.usage if split_usage else self.path
        limit = settings.usage_rotate_bytes if split_usage else settings.rotate_bytes
        paths = (self.path,) if decisions_only else (self.path, self.usage)
        for _ in range(settings.optimistic_attempts):
            self._prepare(desired)
            revision = self.revision(paths, usage_only=split_usage) if scan else None
            rows, result = prepare()
            with self.ledger._file_lock(target + ".lock"):
                mode = self._mode()
                if (mode or b"M") != desired:
                    continue
                if scan and not self._unaffected(revision, self.revision(paths, usage_only=split_usage), target, invalidates):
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
        lines = (self.ledger._encode_event(row, order) for row in rows)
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
        replay = iter(entries)

        def prepare():
            nonlocal replay
            replay, attempt = tee(replay)
            recent = {row["run_key"] for row in self._recent()
                      if row.get("event") == "usage" and isinstance(row.get("run_key"), str)}
            if wanted is not None and wanted <= recent:
                return [], (0, len(entries), 0, 0, 0, False)
            if wanted is not None and len(wanted) == 1:
                matching = self._single_key(next(iter(wanted)), limit)
                if matching is not None:
                    return _usage_batch(attempt, matching, 1, timestamp)
            count, recorded = 0, set()
            for _, row in self.iter_entries(strict=True):
                if row.get("event") == "usage":
                    count += 1
                    key = row.get("run_key")
                    if isinstance(key, str) and (wanted is None or key in wanted):
                        recorded.add(key)
            return _usage_batch(attempt, recorded, limit - count, timestamp)

        return self.commit(True, prepare, invalidates=lambda row: row.get("event") == "usage")
