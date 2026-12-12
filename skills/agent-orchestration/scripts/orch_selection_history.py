"""Compact, ordered ledger summaries for selection ranking."""

import json
import os
from contextlib import suppress
from hashlib import sha256
from time import time_ns


_COMMON_FIELDS = ("event", "repo", "ref", "ts")
_FIELDS = {
    "select": ("provider", "model", "effort", "effective", "complexity"),
    "review-round": ("run_id",),
    "escalate": ("from",),
    "complete": ("outcome", "effective", "run_id", "provider", "model", "effort"),
    # Outcome consumers own these payloads. Keep their evidence intact across schema additions.
    "select-receipt": None,
    "dispatch-check": None,
    "revert": None,
    "quota-sample": None,
}
# Bump when parsing, summarization, or the cached entry layout changes.
_SUMMARY_FORMAT = 1
_ANCHOR_BYTES = 4096
_VERIFY_EVERY_READS = 32
_VERIFY_MAX_AGE_NS = 24 * 60 * 60 * 10**9
_EVENT_BYTES = tuple(f'"{event}"'.encode("ascii") for event in _FIELDS)


def _parsed_rows(stream, pending=None):
    for line in stream:
        if pending is not None and not line.endswith(b"\n"):
            pending.append(line)
            break
        # Validate UTF-8 even on skipped rows so malformed files can use the legacy reader.
        text = None if line.isascii() else line.decode("utf-8")
        if not any(event in line for event in _EVENT_BYTES) and b"\\u" not in line:
            continue
        # Binary iteration keeps CRLF intact and can also contain legacy CR-separated rows.
        if b"\r" in line:
            lines = (text if text is not None else line.decode("ascii")).split("\r")
        else:
            lines = (text if text is not None else line,)
        for raw in lines:
            try:
                yield json.loads(raw)
            except (ValueError, RecursionError):
                continue


def _is_ranking_event(event):
    return isinstance(event, str) and event in _FIELDS


def _summarize(core, stream, summary, *, pending=None):
    """Keep only the fields needed to replay joins across segment boundaries."""
    complete_outcomes = (*core.HANDBACK_OUTCOMES, *core._ledger.MEASURED_FINISH_OUTCOMES)
    for row in _parsed_rows(stream, pending):
        if not isinstance(row, dict) or not _is_ranking_event(event := row.get("event")):
            continue
        fields = _FIELDS[event]
        if fields is None:
            summary.append(row)
            continue
        if event != "review-round" and core._entry_role(row) != "implementer":
            continue
        if event == "complete" and row.get("outcome") not in complete_outcomes:
            continue
        summary.append({key: row[key] for key in (*_COMMON_FIELDS, *fields) if key in row})


def _cache_version(core):
    rules = (
        _SUMMARY_FORMAT, _COMMON_FIELDS, _FIELDS, core.HANDBACK_OUTCOMES,
        core._ledger.VALID_ROLES, core._ledger.MEASURED_FINISH_OUTCOMES,
    )
    return sha256(json.dumps(rules, sort_keys=True).encode("utf-8")).hexdigest()


def _read_cache(path, version):
    try:
        with open(path, encoding="utf-8") as stream:
            cache = json.load(stream)
        if cache["version"] == version and isinstance(cache["archives"], dict):
            return cache
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        pass
    return {}


def _archive_identity(stat):
    return [stat.st_size, stat.st_dev, stat.st_ino, stat.st_mtime_ns]


def _cached_rows(entry):
    if not isinstance(entry, dict):
        return None
    rows = entry.get("rows")
    if isinstance(rows, list) and all(isinstance(row, dict) and _is_ranking_event(row.get("event")) for row in rows):
        return rows
    return None


def _archive_summary(core, path, previous, summary):
    identity = _archive_identity(os.stat(path))
    rows = _cached_rows(previous) if isinstance(previous, dict) and previous.get("identity") == identity else None
    if rows is not None:
        summary.extend(rows)
        return previous

    start = len(summary)
    with open(path, "rb") as stream:
        identity = _archive_identity(os.fstat(stream.fileno()))
        _summarize(core, stream, summary)
        if _archive_identity(os.fstat(stream.fileno())) == identity:
            return {"identity": identity, "rows": summary[start:]}
    return None


def _active_identity(stream):
    stat = os.fstat(stream.fileno())
    return [*_archive_identity(stat), stat.st_ctime_ns]


def _anchor(stream, offset):
    length = min(_ANCHOR_BYTES, offset)
    stream.seek(0)
    head = stream.read(length)
    stream.seek(offset - length)
    tail = stream.read(length)
    return sha256(head + tail).hexdigest()


def _verification_due(previous, now):
    reads = previous.get("reads_since_verification")
    verified = previous.get("verified_at_ns")
    last_read = previous.get("read_at_ns")
    return (
        type(reads) is not int or not 0 <= reads < _VERIFY_EVERY_READS - 1
        or type(verified) is not int or type(last_read) is not int
        or not verified <= last_read <= now
        or now - verified > _VERIFY_MAX_AGE_NS
    )


def _resume_offset(stream, previous, identity, now):
    if _verification_due(previous, now):
        return None
    old = previous.get("identity")
    offset = previous.get("offset")
    if not isinstance(old, list) or len(old) != len(identity) or type(offset) is not int:
        return None
    size = identity[0]
    if type(old[0]) is not int or not 0 <= offset <= old[0] <= size or old[1:3] != identity[1:3]:
        return None
    if size == old[0] and old != identity:
        return None
    return offset if _anchor(stream, offset) == previous.get("anchor") else None


def _active_summary(core, stream, previous, summary):
    identity = _active_identity(stream)
    now = time_ns()
    start = len(summary)
    rows = _cached_rows(previous)
    offset = _resume_offset(stream, previous, identity, now) if rows is not None else None
    verification = {"verified_at_ns": now, "read_at_ns": now, "reads_since_verification": 0}
    if offset is not None:
        summary.extend(rows)
        verification.update(verified_at_ns=previous["verified_at_ns"],
                            reads_since_verification=previous["reads_since_verification"] + 1)

    if offset == identity[0]:
        entry = {**previous, **verification}
    else:
        stream.seek(offset or 0)
        pending = []
        _summarize(core, stream, summary, pending=pending)
        next_offset = stream.tell() - sum(map(len, pending))
        entry = {
            "identity": identity,
            "offset": next_offset,
            "anchor": _anchor(stream, next_offset),
            "rows": summary[start:],
            **verification,
        }
        if pending:
            _summarize(core, pending, summary)

    return entry if _active_identity(stream) == identity else previous


def _within_window(core, rows, since):
    if since is None:
        return list(rows)
    return [(pos, row) for pos, row in rows if (stamp := core._ts(row)) is not None and stamp >= since]


def ranking_rows(core, path, *, since=None):
    """Read ordered evidence, optionally returning only rows dated at or after since."""
    path = os.path.realpath(path)
    cache_path = path + ".selection-cache.json"
    enabled = os.getenv("AO_LEDGER_CACHE") != "0"
    version = _cache_version(core) if enabled else None
    previous = _read_cache(cache_path, version) if enabled else {}
    archives_before = previous.get("archives", {})
    active_before = previous.get("active")
    archives_after, summary = {}, []
    active_after = None
    try:
        with core._ledger._ledger_snapshot(path, binary=True) as (archives, active):
            for archive in archives:
                entry = _archive_summary(core, archive, archives_before.get(archive), summary)
                if entry is not None:
                    archives_after[archive] = entry
            if active is not None:
                if enabled:
                    active_after = _active_summary(core, active, active_before, summary)
                else:
                    _summarize(core, active, summary)
    except UnicodeError:
        rows = ((pos, row) for pos, row in core._ledger_entries(path) if _is_ranking_event(row.get("event")))
        return _within_window(core, rows, since)
    except OSError:
        # Keep rows already read, as the general ledger reader does.
        return _within_window(core, enumerate(summary), since)
    if enabled and (active_after is not active_before or archives_after != archives_before):
        with suppress(OSError, ValueError, RecursionError):
            data = json.dumps({"version": version, "archives": archives_after, "active": active_after}, separators=(",", ":"))
            core._atomic_text(cache_path, data + "\n", mode=0o600)
    return _within_window(core, enumerate(summary), since)
