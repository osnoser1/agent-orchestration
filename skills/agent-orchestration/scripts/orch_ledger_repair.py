"""Recovery of ledger segments after a layout change or interrupted cleanup."""

from collections import Counter
from contextlib import ExitStack
import glob
import os
import re
import shlex


def segment_names(path, conflict):
    """Ignore conventional backup suffixes even after the original rotates away."""
    invalid = {}
    for kind in (".archive-", ".rollup-"):
        prefix = path + kind
        for name in sorted(glob.glob(glob.escape(prefix) + "*")):
            suffix = name[len(prefix):]
            if re.fullmatch(r"[0-9]{16}", suffix) or suffix.lower().endswith((".bak", ".orig", "~")):
                continue
            digits = suffix.rstrip(".,; ")
            invalid[name] = prefix + digits.zfill(16) if re.fullmatch(r"[0-9]{1,16}", digits) else None
    if not invalid:
        return None
    targets = Counter(invalid.values())
    moves = []
    problems = ["Stop writers and back up the ledger family outside the ledger folder before repairing names"]
    for name, target in invalid.items():
        problems.append(f"Invalid segment name {shlex.quote(name)}")
        if target and targets[target] == 1 and not os.path.lexists(target):
            moves.append((name, target))
        else:
            problems.append("Move backups outside the ledger folder. For a missing segment only, use the "
                            f"backup inventory to recover the original 16-digit suffix of {shlex.quote(name)}")
    if len(moves) == len(invalid):
        problems.append("Run ledger-check --repair to restore these segment names")
        return conflict("\n".join(problems), moves)
    return conflict("\n".join(problems))


def _equal(data, source, length):
    while length:
        block = source.read(min(length, 256 * 1024))
        if not block or data.read(len(block)) != block:
            return False
        length -= len(block)
    return True


def _overlap(data, source, size, actual):
    """Return None for a published fragment. A larger copy needs an explicit edit."""
    if not size or not actual:
        return None if not actual else False
    offset = data.tell()
    length = min(size, actual)
    for edge in ("first", "last"):
        data.seek(offset + (size - length if edge == "last" else 0))
        source.seek(actual - length if edge == "last" else 0)
        if _equal(data, source, length):
            if actual < size:
                return None
            raise ValueError(f"Back up {shlex.quote(source.name)} outside the ledger folder, then remove only "
                             f"the {edge} {size} bytes from that file (already published). Keep the other "
                             f"{actual - size} bytes for repair")
    return False


def matches_span(path, index, suffix):
    """Locate the original span, including separators added after unterminated sources."""
    with open(path + ".rollup-" + index["through"], "rb") as data, open(path + suffix, "rb") as source:
        for key, stamp in index["sources"].items():
            if not isinstance(stamp, list) or len(stamp) < 4 or not isinstance(stamp[2], int) or stamp[2] < 0:
                raise OSError("invalid ledger rollup source stamp")
            size = stamp[2]
            if key == suffix:
                actual = os.fstat(source.fileno()).st_size
                if actual != size:
                    return _overlap(data, source, size, actual)
                return _equal(data, source, size)
            if size:
                data.seek(size - 1, os.SEEK_CUR)
                if data.read(1) != b"\n" and data.read(1) != b"\n":
                    raise OSError("restore the published rollup before deleting sources")
    raise OSError("invalid ledger rollup source")


def _move(ledger, path, conflict):
    if not conflict.moves:
        raise conflict
    for source, target in conflict.moves:
        ledger._retention_stamp(source)
        if os.path.lexists(target):
            raise ValueError(f"Repair target {shlex.quote(target)} exists. Stop external edits and inspect both segments")
        os.rename(source, target)
        ledger._sync_directory(os.path.dirname(path))


def repair(ledger, store):
    """Take retention locks before stream locks, matching rollup publication."""
    streams = (store.path, store.usage)
    with ExitStack() as stack:
        for path in streams:
            stack.enter_context(ledger._file_lock(path + ".retention.lock"))
        stack.enter_context(store.both_locks())
        for path in streams:
            problems = segment_names(path, ledger._MixedLayout)
            if problems:
                _move(ledger, path, problems)
            try:
                ledger._inspect_segments(path, os.path.dirname(path), repair=True)
            except ledger._MixedLayout as conflict:
                _move(ledger, path, conflict)
                ledger._inspect_segments(path, os.path.dirname(path), repair=True)


def check_segments(ledger, store, cutoff, *, requested):
    if requested:
        try:
            repair(ledger, store)
        except ledger._MixedLayout as exc:
            return [exc]
    conflicts = []
    for stream in (store.path, store.usage):
        try:
            ledger._retain(stream, None if conflicts else cutoff)
        except ledger._MixedLayout as exc:
            conflicts.append(exc)
    return conflicts
