"""Compact, ordered ledger summaries for selection ranking."""

import json
import os
from contextlib import suppress
from datetime import timezone
from hashlib import sha256
from time import time_ns


_COMMON_FIELDS = ("event", "repo", "ref", "ref_identity", "ts", "exact_run")
_FIELDS = {
    "capacity": ("provider", "model", "step", "until", "run_id"),
    "select": ("provider", "model", "effort", "effective", "complexity", "risk", "run_id", "worker_run", "executed_model", "verified"),
    "review-round": ("run_id", "patch_id", "preserved_from", "delta_from", "implementer", "implementer_run", "implementer_effort",
                     "role", "model", "provider", "effort", "dirty",
                     "complexity", "risk", "result", "finding_classes", "scope", "base", "head", "red_ci", "cap_decision", "full_rebase"),
    "review-cap": ("decision", "base", "head", "worker_run", "selection", "cycle", "repair", "implementer"),
    "escalate": ("from", "to", "run_id", "cause"),
    "complete": ("outcome", "effective", "run_id", "provider", "model", "effort",
                 "complexity", "risk", "failure_class"),
    "friction": ("failure_class", "run_id"),
    "stalled-tick": ("classification", "run_id"),
    # Outcome consumers own these payloads. Keep their evidence intact across schema additions.
    "select-receipt": None,
    "dispatch-check": None,
    "revert": None,
    "quota-sample": None,
}
# Bump when parsing, summarization, or the cached entry layout changes.
_SUMMARY_FORMAT = 16
BACKLOG_EVENTS = ("friction", "failure", "complete", "select", "filing", "retro-upstream", "review-round",
                  "escalate", "gate", "dispatch", "dispatch-exempt", "dispatch-hold")
_BACKLOG_BYTES = tuple(f'"{event}"'.encode("ascii") for event in BACKLOG_EVENTS)
_ANCHOR_BYTES = 4096
_VERIFY_EVERY_READS = 32
_VERIFY_MAX_AGE_NS = 24 * 60 * 60 * 10**9
_EVENT_BYTES = tuple(f'"{event}"'.encode("ascii") for event in _FIELDS)


def _parsed_rows(stream, pending=None, *, include_usage=False):
    for line in stream:
        if pending is not None and not line.endswith(b"\n"):
            pending.append(line)
            break
        # Validate UTF-8 even on skipped rows so malformed files can use the legacy reader.
        text = None if line.isascii() else line.decode("utf-8")
        if (b"\\u" not in line and not (include_usage and b'"run_key"' in line and b'"usage"' in line)
                and not any(event in line for event in _EVENT_BYTES)):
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
    return isinstance(event, str) and (event in _FIELDS or event == "capacity-success")


def _compact(core, row):
    if not isinstance(row, dict) or not _is_ranking_event(event := row.get("event")):
        return None
    if event == "capacity-success" or (event == "select" and row.get("base") and row.get("role") == "reviewer"):
        return row
    fields = _FIELDS[event]
    if fields is None:
        return row
    if event == "complete" and core._entry_role(row) != "implementer":
        return {key: row[key] for key in ("event", "ts", "provider", "model", "outcome") if key in row} | {"event": "capacity-success"}
    if event not in ("review-round", "capacity") and core._entry_role(row) != "implementer":
        return None
    if (event == "complete" and row.get("outcome") not in core.VALID_OUTCOMES
            or event == "friction" and row.get("failure_class") != "context-cap"
            or event == "stalled-tick" and row.get("classification") != "stalled"):
        return None
    compact = {key: row[key] for key in (*_COMMON_FIELDS, *fields) if key in row}
    corrections = core._sibling_module("orch_identity_corrections")
    if row.get("ref") and corrections.uncertain(core, row):
        # Only an uncertain row can be bound, so only it keeps the full-row digest.
        compact["_source_digest"] = corrections.digest(row)
    return compact


def _restore_projection(core, row):
    # Only trust metadata produced by the field whitelist above, never raw payloads.
    if ("_source_digest" in row and _FIELDS.get(row["event"]) is not None
            and not (row["event"] == "select" and row.get("base") and row.get("role") == "reviewer")):
        projection = core._sibling_module("orch_identity_corrections").RowProjection(row, row["_source_digest"])
        del projection["_source_digest"]
        return projection
    return row


def _utc_key(stamp):
    return stamp.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _latest_usage(entries, key, observation):
    prior = entries.get(key)
    if prior is None or observation[0] >= prior[0]:
        entries[key] = observation


class _LedgerSummary:
    def __init__(self, usage_until, backlog=False):
        self.rows = []
        self.backlog = backlog
        self.line_count = 0
        self.segments = []
        self.usage_until = usage_until
        self.usage = {} if usage_until is not None else None
        self.next_usage = None

    def add(self, core, row):
        if self.usage is not None and isinstance(row, dict) and row.get("event") == "usage":
            self.add_usage(core, row)
        elif (compact := _compact(core, row)) is not None:
            self.rows.append(compact)

    def add_usage(self, core, row):
        key = row.get("run_key")
        if not isinstance(key, str) or not key or core._entry_role(row) != "implementer":
            return
        stamp = core._ts({"ts": row.get("observed_at") or row.get("ts")})
        if stamp is None:
            return
        time_key = _utc_key(stamp)
        if time_key > self.usage_until:
            self.next_usage = min(self.next_usage or time_key, time_key)
        else:
            model = row.get("model")
            value = core._usage_module()._value
            usage = core._map(row.get("usage"))
            counts = [value(usage, field) for field in ("input_tokens", "output_tokens")]
            tokens = sum(counts) if None not in counts else None
            _latest_usage(self.usage, key, (time_key, model if isinstance(model, str) else None, tokens))

    def extend(self, entry):
        if self.backlog:
            self.rows.extend((self.line_count + pos, row) for pos, row in entry["rows"])
            self.line_count += entry["line_count"]
        else:
            self.rows.extend(entry["rows"])
        self.segments.append((len(entry["rows"]), entry.get("evidence_digest")))
        if self.usage is not None:
            for key, observation in entry["usage"].items():
                _latest_usage(self.usage, key, observation)
            if next_usage := entry.get("next_usage"):
                self.next_usage = min(self.next_usage or next_usage, next_usage)

    def payload(self, resumed_digest=None):
        fields = {"rows": self.rows}
        if self.backlog:
            fields["line_count"] = self.line_count
        elif self.usage is None:
            fields["evidence_digest"] = resumed_digest or sha256(json.dumps(self.rows, separators=(",", ":")).encode()).hexdigest()
        else:
            fields.update(usage=self.usage, next_usage=self.next_usage)
        return fields


def _summarize_backlog(stream, summary, pending):
    for line in stream:
        if pending is not None and not line.endswith(b"\n"):
            pending.append(line)
            break
        if not line.isascii():
            line.decode("utf-8")
        for raw in line.splitlines() if b"\r" in line else (line,):
            pos = summary.line_count
            summary.line_count += 1
            if b"\\u" not in raw and not any(event in raw for event in _BACKLOG_BYTES):
                continue
            try:
                row = json.loads(raw)
            except (ValueError, RecursionError):
                continue
            if isinstance(row, dict) and row.get("event") in BACKLOG_EVENTS:
                summary.rows.append((pos, row))


def _summarize(core, stream, summary, *, pending=None):
    """Keep only the evidence requested by the active reader."""
    if summary.backlog:
        return _summarize_backlog(stream, summary, pending)
    for row in _parsed_rows(stream, pending, include_usage=summary.usage is not None):
        summary.add(core, row)


def _cache_version(core, *, backlog=False):
    rules = (
        _SUMMARY_FORMAT, _COMMON_FIELDS, _FIELDS, core.HANDBACK_OUTCOMES,
        core._ledger.VALID_ROLES, core._ledger.MEASURED_FINISH_OUTCOMES, core.VALID_OUTCOMES,
    )
    if backlog:
        rules += ("backlog-1", BACKLOG_EVENTS)
    return sha256(json.dumps(rules, sort_keys=True).encode("utf-8")).hexdigest()


def _read_cache(path, version, usage_until):
    try:
        with open(path, encoding="utf-8") as stream:
            cache = json.load(stream)
        if cache["version"] != version or not isinstance(cache["archives"], dict):
            return {}
        if usage_until is not None:
            previous = cache.get("usage_until")
            next_usage = cache.get("next_usage")
            if (not isinstance(previous, str) or usage_until < previous
                    or (next_usage is not None and (not isinstance(next_usage, str) or usage_until >= next_usage))):
                return {}
        return cache
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        pass
    return {}


def _archive_identity(stat):
    return [stat.st_size, stat.st_dev, stat.st_ino, stat.st_mtime_ns]


def _valid_cached_entry(entry, include_usage, backlog=False):
    if not isinstance(entry, dict):
        return False
    rows = entry.get("rows")
    if backlog:
        count = entry.get("line_count")
        return (type(count) is int and count >= 0 and isinstance(rows, list)
                and all(isinstance(pair, list) and len(pair) == 2 and type(pair[0]) is int and 0 <= pair[0] < count
                        and isinstance(pair[1], dict) and pair[1].get("event") in BACKLOG_EVENTS for pair in rows))
    if not include_usage and not isinstance(entry.get("evidence_digest"), str):
        return False
    if not isinstance(rows, list) or not all(isinstance(row, dict) and _is_ranking_event(row.get("event")) for row in rows):
        return False
    if not include_usage:
        return True
    usage = entry.get("usage")
    next_usage = entry.get("next_usage")
    return (
        (next_usage is None or isinstance(next_usage, str))
        and isinstance(usage, dict)
        and all(isinstance(value, list) and len(value) == 3 and isinstance(value[0], str)
                and isinstance(value[1], (str, type(None)))
                and (value[2] is None or type(value[2]) is int and value[2] >= 0) for value in usage.values())
    )


def _archive_summary(core, path, previous, summary):
    identity = _archive_identity(os.stat(path))
    if _valid_cached_entry(previous, summary.usage is not None, summary.backlog) and previous.get("identity") == identity:
        summary.extend(previous)
        return previous

    segment = _LedgerSummary(summary.usage_until, summary.backlog)
    with open(path, "rb") as stream:
        identity = _archive_identity(os.fstat(stream.fileno()))
        _summarize(core, stream, segment)
        entry = {"identity": identity, **segment.payload()}
        summary.extend(entry)
        if _archive_identity(os.fstat(stream.fileno())) == identity:
            return entry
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
    valid = _valid_cached_entry(previous, summary.usage is not None, summary.backlog)
    offset = _resume_offset(stream, previous, identity, now) if valid else None
    verification = {"verified_at_ns": now, "read_at_ns": now, "reads_since_verification": 0}
    if offset is not None:
        verification.update(verified_at_ns=previous["verified_at_ns"],
                            reads_since_verification=previous["reads_since_verification"] + 1)

    pending = []
    if offset == identity[0]:
        entry = {**previous, **verification}
    else:
        segment = _LedgerSummary(summary.usage_until, summary.backlog)
        if offset is not None:
            segment.extend(previous)
        stream.seek(offset or 0)
        _summarize(core, stream, segment, pending=pending)
        next_offset = stream.tell() - sum(map(len, pending))
        unchanged = offset is not None and len(segment.rows) == len(previous["rows"])
        entry = {
            "identity": identity,
            "offset": next_offset,
            "anchor": _anchor(stream, next_offset),
            **segment.payload(previous.get("evidence_digest") if unchanged else None),
            **verification,
        }
    summary.extend(entry)
    if pending:
        _summarize(core, pending, summary)

    return entry if _active_identity(stream) == identity else previous


def _within_window(core, rows, since):
    if since is None:
        return list(rows)
    return [(pos, row) for pos, row in rows if (stamp := core._ts(row)) is not None and stamp >= since]


class _RankingRows(list):
    """Rows and the ordered digests of the complete segments that produced them."""

    def __init__(self, rows, summary):
        super().__init__(rows)
        segments = summary.segments
        self.fingerprint = (tuple(digest for count, digest in segments if count)
                            if segments and len(self) == sum(count for count, _ in segments) else None)


def _ledger_read_result(core, rows, summary, since, usage, *, legacy=False):
    if legacy:
        def compact_rows():
            for pos, row in rows:
                if summary.usage is not None and row.get("event") == "usage":
                    summary.add_usage(core, row)
                elif (compact := _compact(core, row)) is not None:
                    yield pos, _restore_projection(core, compact)
        rows = _within_window(core, compact_rows(), since)
    else:
        rows = ((pos, _restore_projection(core, row) if "_source_digest" in row else row) for pos, row in rows)
        rows = _RankingRows(rows, summary) if since is None and usage is None else _within_window(core, rows, since)
    if usage is not None:
        usage.update(summary.usage)
    return rows


def ranking_rows(core, path, *, since=None, usage=None, usage_until=None, backlog=False, cache_writes=True, strict=False):
    """Read ordered evidence. Comparisons can also request the latest usage by run key."""
    path = os.path.realpath(path)
    usage_until = _utc_key(usage_until) if usage is not None else None
    suffix = ".backlog-cache.json" if backlog else ".compare-cache.json" if usage is not None else ".selection-cache.json"
    cache_path = path + suffix
    enabled = os.getenv("AO_LEDGER_CACHE") != "0"
    version = _cache_version(core, backlog=backlog) if enabled else None
    previous = _read_cache(cache_path, version, usage_until) if enabled else {}
    archives_before = previous.get("archives", {})
    active_before = previous.get("active")
    archives_after, active_after = {}, None
    summary = _LedgerSummary(usage_until, backlog)
    try:
        store = core._ledger.backend(path)
        if store.ordered():
            _summarize(core, (line.encode("utf-8") for _, _, line in store.lines()), summary)
            if backlog:
                return _within_window(core, summary.rows, since)
            return _ledger_read_result(core, enumerate(summary.rows), summary, since, usage)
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
        if backlog:
            raise
        summary = _LedgerSummary(usage_until, backlog)
        return _ledger_read_result(core, core._ledger.backend(path).iter_entries(strict=strict), summary, since, usage, legacy=True)
    except OSError:
        if backlog or strict:
            raise
        # Keep rows already read, as the general ledger reader does.
        return _ledger_read_result(core, enumerate(summary.rows), summary, since, usage)
    if enabled and cache_writes and (active_after is not active_before or archives_after != archives_before):
        with suppress(OSError, ValueError, RecursionError):
            payload = {"version": version, "archives": archives_after, "active": active_after}
            if usage is not None:
                payload.update(usage_until=usage_until, next_usage=summary.next_usage)
            data = json.dumps(payload, separators=(",", ":"))
            core._atomic_text(cache_path, data + "\n", mode=0o600)
    if backlog:
        return _within_window(core, summary.rows, since)
    return _ledger_read_result(core, enumerate(summary.rows), summary, since, usage)
