"""Recovery of ledger segments after a layout change or interrupted cleanup."""

from collections import Counter
from contextlib import ExitStack
import glob
import hashlib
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


def _archive_fingerprint(paths):
    """Frame each file by length so the digest survives moves and copies."""
    digest = hashlib.sha256()
    for path in paths:
        with open(path, "rb") as source:
            digest.update(os.fstat(source.fileno()).st_size.to_bytes(8, "big"))
            while block := source.read(64 * 1024):
                digest.update(block)
    return [len(paths), digest.hexdigest()]


def _interrupted(conflict, source, start, end):
    prefix = source[:-16]
    action = "preserve the current files and restore the whole ledger family from one consistent snapshot"
    advice = (f"Interrupted repair or changed files. A shifted archive may already contain the rows from "
              f"{shlex.quote(f'{prefix}{start:016d}')}. Do not restore individual archives. Instead, {action}.")
    if end - start <= 100:
        placeholders = "\n".join(f": >> {shlex.quote(f'{prefix}{n:016d}')}" for n in range(start, end))
        advice += (" Alternatively, after verifying the surviving rows and accepting any loss, "
                   f"fill only the empty slots with placeholders:\n{placeholders}")
        action += " or follow the verified placeholder option above"
    raise conflict(advice, action=action)


def first_gap(index, names, newer, conflict):
    """A completed prefix of reverse moves leaves holes but preserves the ordered files."""
    start = int(index["through"]) + 1
    for number, source in enumerate(newer, start):
        if int(source[-16:]) == number:
            continue
        marker = index.get("repair")
        if isinstance(marker, list) and len(marker) == 2 and isinstance(marker[0], int) and marker[0] > 0:
            paths = names + newer
            if marker == _archive_fingerprint(paths[:marker[0]]):
                for n, name in enumerate(paths[marker[0]:], start + marker[0]):
                    if int(name[-16:]) != n:
                        return n
                return None
        end = int(source[-16:])
        filled = len(names) - (end - number)
        offset = number - start
        if marker is not None or (0 <= filled <= offset and all(
                os.lstat(p).st_size == 0 for p in newer[offset - filled:offset])):
            _interrupted(conflict, source, number, end)
        return number
    return None


def layout_plan(path, names, index, archives, conflict, *, pending):
    """Move the newest first so every interruption preserves the sorted sequence."""
    reason = "changed pending source" if pending else "old-layout conflict"
    message = (f"{reason}: {shlex.join(names)}. Stop writers, upgrade all clients, "
               f"back up the ledger family outside the ledger folder and inspect with orch.py history --ledger {shlex.quote(names[0])}")
    if any(name.startswith(path + ".rollup-") for name in names):
        return conflict(message + f". Restore the matching {shlex.quote(path + '.rollup')} index from the same backup")
    through = int(index["through"])
    newer = [p for p in archives if int(p[-16:]) > through]
    if through + len(names) + len(newer) >= 10**16:
        return conflict(message + ". Restore the ledger family from a backup with space for 16-digit archive numbers")
    missing = first_gap(index, names, newer, conflict)
    for a, b in zip(names, names[1:]):
        if not pending and int(b[-16:]) != int(a[-16:]) + 1:
            return conflict.gap(message, path, int(a[-16:]) + 1)
    if missing is not None:
        return conflict.gap(message, path, missing)
    edits = []
    for number, source in enumerate(names + newer, through + 1):
        target = f"{path}.archive-{number:016d}"
        if source > target:
            return conflict.gap(message, path, number)
        if source != target:
            edits.append((source, target))
    return conflict(message, edits[::-1], order=names + newer)


def _line_key(line):
    return hashlib.sha256(line.removesuffix(b"\n").removesuffix(b"\r")).digest()


def _check_published(ledger, path, moves):
    index = ledger._rollup(path)
    if not index:
        return
    published = path + ".rollup-" + index["through"]
    if not os.path.exists(published):
        published = next((src for src, dst in moves if dst == published), published)
    candidates = set()
    for source, _ in moves:
        if source != published:
            ledger._retention_stamp(source)
            with open(source, "rb") as segment:
                candidates.update(_line_key(line) for line in segment)
    if not candidates:
        return
    with open(published, "rb") as data:
        candidates.intersection_update(_line_key(line) for line in data)
    if not candidates:
        return
    for source, _ in moves:
        if source == published:
            continue
        hits = []
        count = 0
        with open(source, "rb") as segment:
            for n, line in enumerate(segment, 1):
                if _line_key(line) in candidates:
                    count += 1
                    if len(hits) < 20:
                        hits.append(str(n))
        if hits:
            more = f" and {count - len(hits)} more" if count > len(hits) else ""
            raise ledger._MixedLayout(
                f"Rows already published in {shlex.quote(published)} match {shlex.quote(source)} lines {', '.join(hits)}{more}. "
                "Back up the ledger family outside its folder. For a wrong-generation restore, replace the file "
                "from the same backup as its neighbours. Otherwise remove only the listed lines, keep all other rows "
                "and rerun to check for further matches.")


def _apply_plans(ledger, plans):
    for path, conflict in plans:
        if not conflict.moves:
            raise conflict
        _check_published(ledger, path, conflict.moves)
    for path, conflict in plans:
        _move(ledger, path, conflict)


def _move(ledger, path, conflict):
    if conflict.order:
        index = ledger._rollup(path)
        index["repair"] = _archive_fingerprint(conflict.order)
        ledger._replace_index(path, index)
    for source, target in conflict.moves:
        ledger._retention_stamp(source)
        if os.path.lexists(target):
            raise ValueError(f"Repair target {shlex.quote(target)} exists. Stop external edits and inspect both segments")
        os.rename(source, target)
        ledger._sync_directory(os.path.dirname(path))
    if conflict.order:
        del index["repair"]
        ledger._replace_index(path, index)


def repair(ledger, store):
    """Take retention locks before stream locks, matching rollup publication."""
    streams = (store.path, store.usage)
    with ExitStack() as stack:
        for path in streams:
            stack.enter_context(ledger._file_lock(path + ".retention.lock"))
        stack.enter_context(store.both_locks())
        _apply_plans(ledger, [(path, issue) for path in streams if (issue := segment_names(path, ledger._MixedLayout))])
        plans = []
        for path in streams:
            try:
                ledger._inspect_segments(path, os.path.dirname(path), repair=True)
            except ledger._MixedLayout as conflict:
                plans.append((path, conflict))
        _apply_plans(ledger, plans)
        for path, _ in plans:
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
