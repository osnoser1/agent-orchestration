"""Compact, ordered ledger summaries for selection ranking."""

import json
import os
from contextlib import suppress
from hashlib import sha256


_COMMON_FIELDS = ("event", "repo", "ref")
_FIELDS = {
    "select": ("provider", "model", "effort", "effective", "complexity"),
    "review-round": ("run_id",),
    "escalate": ("ts", "from"),
    "complete": ("ts", "outcome", "effective", "run_id", "provider", "model", "effort"),
}
_EVENT_BYTES = tuple(f'"{event}"'.encode("ascii") for event in _FIELDS)


def _parsed_rows(stream):
    for line in stream:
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


def _summarize(core, stream, summary):
    """Keep only the fields needed to replay joins across segment boundaries."""
    complete_outcomes = (*core.HANDBACK_OUTCOMES, *core._ledger.MEASURED_FINISH_OUTCOMES)
    for row in _parsed_rows(stream):
        if not isinstance(row, dict) or not _is_ranking_event(event := row.get("event")):
            continue
        if event != "review-round" and core._entry_role(row) != "implementer":
            continue
        if event == "complete" and row.get("outcome") not in complete_outcomes:
            continue
        fields = (*_COMMON_FIELDS, *_FIELDS[event])
        summary.append({key: row[key] for key in fields if key in row})


def _cache_version(core):
    rules = (_COMMON_FIELDS, _FIELDS, core.HANDBACK_OUTCOMES, core._ledger.VALID_ROLES, core._ledger.MEASURED_FINISH_OUTCOMES)
    return sha256(json.dumps(rules, sort_keys=True).encode("utf-8")).hexdigest()


def _read_cache(path, version):
    try:
        with open(path, encoding="utf-8") as stream:
            cache = json.load(stream)
        if cache["version"] == version and isinstance(cache["archives"], dict):
            return cache["archives"]
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        pass
    return {}


def _archive_identity(stat):
    return [stat.st_size, stat.st_dev, stat.st_ino, stat.st_mtime_ns]


def _cached_rows(entry, identity):
    if not isinstance(entry, dict) or entry.get("identity") != identity:
        return None
    rows = entry.get("rows")
    if isinstance(rows, list) and all(isinstance(row, dict) and _is_ranking_event(row.get("event")) for row in rows):
        return rows
    return None


def _archive_summary(core, path, previous, summary):
    identity = _archive_identity(os.stat(path))
    rows = _cached_rows(previous, identity)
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


def ranking_rows(core, path):
    """Read the active tail once and reuse immutable archive summaries when available."""
    path = os.path.realpath(path)
    cache_path = path + ".selection-cache.json"
    enabled = os.getenv("AO_LEDGER_CACHE") != "0"
    version = _cache_version(core) if enabled else None
    previous = _read_cache(cache_path, version) if enabled else {}
    updated, summary = {}, []
    try:
        with core._ledger._ledger_snapshot(path, binary=True) as (archives, active):
            for archive in archives:
                entry = _archive_summary(core, archive, previous.get(archive), summary)
                if entry is not None:
                    updated[archive] = entry
            if active is not None:
                _summarize(core, active, summary)
    except UnicodeError:
        return [(pos, row) for pos, row in core._ledger_entries(path) if _is_ranking_event(row.get("event"))]
    except OSError:
        # Keep rows already read, as the general ledger reader does.
        return list(enumerate(summary))
    if enabled and updated != previous:
        with suppress(OSError, ValueError, RecursionError):
            data = json.dumps({"version": version, "archives": updated}, separators=(",", ":"))
            core._atomic_text(cache_path, data + "\n", mode=0o600)
    return list(enumerate(summary))
