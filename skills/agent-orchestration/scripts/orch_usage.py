"""Normalize numeric run observations and compare recorded context refreshes."""

from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict, deque
from contextlib import closing
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from io import BytesIO
import json
import math
import os
from pathlib import Path, PureWindowsPath
import re
from tempfile import TemporaryFile
from typing import NamedTuple


SINGLE_RUN_SOURCES = ("codex", "manual", "t3")
DIRECTORY_SOURCES = ("claude", "codex")
SOURCES = ("claude", *SINGLE_RUN_SOURCES)
TERMINAL_T3 = ("completed", "failed", "interrupted", "cancelled", "rolled_back")
RUN_ID = re.compile(r"[A-Za-z0-9._:-]{1,200}")
PROVIDER_ID = re.compile(r"[A-Za-z0-9._/-]{1,200}")
TIER_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/+-]{0,199}")


class Observation(NamedTuple):
    run_id: str
    thread_id: str
    ended: str
    metrics: dict
    model: str
    window: int
    requested_model: str = None
    sidechain: bool = False
    service_tier: str = None
    provider: str = None
    started: str = None
    provider_driver: str = None


class SessionWindow(NamedTuple):
    thread: str
    cwd: str
    model: str
    start: datetime
    end: datetime


TOTAL_AND_CACHE = (("input_tokens", "cached_input_tokens"), ("context_input_tokens", "context_cached_input_tokens"))
T3_FIELDS = {
    "input_tokens": "inputTokens",
    "output_tokens": "outputTokens",
    "cached_input_tokens": "cachedInputTokens",
    "cache_write_input_tokens": "cacheWriteInputTokens",
    "duration_ms": "durationMs",
    "context_input_tokens": "contextInputTokens",
    "context_cached_input_tokens": "contextCachedInputTokens",
}
COUNTERS = ("input_tokens", "output_tokens", "cached_input_tokens", "cache_write_input_tokens")
METRICS = tuple(T3_FIELDS)
QUALITY = {"rework": "rework", "stall": "stall", "missed_notice": "missed notice"}
QUALITY_WINDOW_MINUTES = 30
QUALITY_MIN_TURNS = 5
SESSION_EXPORT_SKIP_RATIO = 0.1
QUALITY_EVENT_FIELDS = {
    "review-round": ("result",),
    "friction": ("category", "severity", "failure_class"),
    "escalate": ("cause",),
    "complete": ("outcome",),
    "stalled-tick": ("classification",),
    "board-nudge": ("reason",),
}
QUALITY_SIGNALS = {
    "review-round.result.findings": "rework",
    "review-round.result.regression": "rework",
    "review-round.result.design-gap": "rework",
    "escalate.cause.rework": "rework",
    "escalate.cause.findings": "rework",
    "complete.outcome.rework": "rework",
    "complete.outcome.stall": "stall",
    "friction.failure_class.context-cap": "stall",
    "stalled-tick.classification.stalled": "missed_notice",
    "board-nudge.reason.lag": "missed_notice",
    "board-nudge.reason.stale": "missed_notice",
}
_QUALITY_VALUE = re.compile(r"[A-Za-z0-9_-]+")
MAX_INTEGER = 2**63 - 1
PRICES = ("uncached_input_tokens", "cached_input_tokens", "output_tokens")
CACHE_WRITE = "cache_write_input_tokens"


class UsageError(ValueError):
    """A safe diagnostic that does not interpolate input data."""


class OversizedSource(UsageError):
    """An otherwise readable source exceeds the configured byte limit."""


def _map(value):
    return value if isinstance(value, dict) else {}


def _metric(value, positive=False):
    return value if type(value) is int and int(positive) <= value <= MAX_INTEGER else None


def _field(value, provenance="observed", **metadata):
    return {"provenance": "unknown"} if value is None else {"value": value, "provenance": provenance, **metadata}


def _run_key(source, run_id):
    if source not in SOURCES or not RUN_ID.fullmatch(run_id):
        raise UsageError("pass a harness run or turn ID of 1–200 letters, digits, dots, underscores, colons or dashes")
    return sha256(json.dumps([source, run_id]).encode()).hexdigest()


def thread_key(thread):
    if isinstance(thread, str) and thread.isprintable() and thread.strip():
        return sha256(thread.encode()).hexdigest()
    return None


def valid_quality_signals(mapping):
    if not isinstance(mapping, dict):
        return False
    for selector, signal in mapping.items():
        parts = selector.split(".")
        event, *fields = parts
        if not isinstance(signal, str) or signal not in QUALITY or event not in QUALITY_EVENT_FIELDS or not fields or len(fields) % 2:
            return False
        if any(field not in QUALITY_EVENT_FIELDS[event] or not _QUALITY_VALUE.fullmatch(value)
               for field, value in zip(fields[::2], fields[1::2])):
            return False
    return True


def _assignments(items, fields, flag):
    result = {}
    for item in items or ():
        name, _, raw = item.partition("=")
        value = int(raw) if re.fullmatch(r"[0-9]{1,19}", raw) else None
        if name not in fields or name in result or _metric(value) is None:
            raise UsageError(f"pass each field at most once with {flag} FIELD=N ({', '.join(fields)})")
        result[name] = value
    return result


def _read_source(path, limit, flag="--input"):
    return _source_snapshot(path, limit, flag)[0]


def _source_snapshot(path, limit, flag="--input"):
    try:
        path = os.path.expanduser(path)
        if not os.path.isfile(path):
            raise OSError
        with open(path, "rb") as stream:
            snapshot = os.fstat(stream.fileno())
            if snapshot.st_size > limit:
                raise OversizedSource("use a smaller source file or adjust preferences.ledger.usage_source_bytes")
            return stream.read(snapshot.st_size), snapshot.st_mtime
    except (OSError, OverflowError):
        raise UsageError(f"pass an accessible regular local source file with {flag}") from None


def _stamp(value):
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None
    return stamp if stamp.tzinfo is not None else None


def _duration(start, end):
    start, end = _stamp(start), _stamp(end)
    if start is None or end is None:
        return None
    return _metric((end - start) // timedelta(milliseconds=1))


def _t3_rows(data):
    payload = _map(json.loads(data))
    payload = _map(payload.get("structuredContent", payload))
    threads = payload.get("threads", [])
    if not (isinstance(payload.get("recentRuns"), list) or isinstance(payload.get("threads"), list)):
        raise UsageError("pass a T3 thread read or a thread list with --input")
    for node in [payload, *(threads if isinstance(threads, list) else [])]:
        node = _map(node)
        runs = node.get("recentRuns")
        if not isinstance(runs, list):
            continue
        thread = node.get("threadId") or _map(node.get("thread")).get("threadId")
        for run in runs:
            if isinstance(run, dict):
                yield thread, run


def _t3_observation(thread, run):
    usage = _map(run.get("usage"))
    values = {name: _metric(usage.get(key)) for name, key in T3_FIELDS.items()}
    if values["duration_ms"] is None:
        values["duration_ms"] = _duration(run.get("startedAt"), run.get("completedAt"))
    return Observation(run.get("runId"), run.get("threadId") or thread, run.get("completedAt"), values,
                       run.get("executedModel"), _metric(usage.get("contextWindow"), positive=True), run.get("model"),
                       service_tier=run.get("effectiveServiceTier") or usage.get("serviceTier") or run.get("serviceTier"),
                       provider=run.get("providerInstanceId"), started=run.get("startedAt"),
                       provider_driver=run.get("providerDriverKind") or run.get("driverKind"))


def _t3(data, run_id):
    matches = [(thread, run) for thread, run in _t3_rows(data) if run.get("runId") == run_id]
    if len(matches) != 1:
        raise UsageError("pass a T3 thread read with exactly one matching recentRuns entry")
    thread, run = matches[0]
    if run.get("status") not in TERMINAL_T3:
        raise UsageError("capture usage after the T3 run reaches a terminal state")
    return _t3_observation(thread, run)


def t3_session_export(database):
    import sqlite3

    table = "orchestration_v2_projection_provider_threads"
    pairs = set()
    valid, skipped = 0, 0
    try:
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as con:
            columns = {column[1] for column in con.execute(f"PRAGMA table_info({table})")}
            if not {"thread_id", "payload_json"} <= columns:
                raise UsageError("T3 state is missing the provider-thread projection or required columns")
            for thread, raw in con.execute(f"SELECT thread_id, payload_json FROM {table}"):
                try:
                    payload = _map(json.loads(raw))
                except (TypeError, ValueError, RecursionError):
                    skipped += 1
                    continue
                ref = payload.get("nativeThreadRef", {})
                if ref is None:
                    continue
                native = _map(ref).get("nativeId")
                if not (isinstance(thread, str) and thread.isprintable() and thread.strip()
                        and isinstance(native, str) and RUN_ID.fullmatch(native)):
                    skipped += 1
                    continue
                valid += 1
                pairs.add((thread, native))
    except sqlite3.Error:
        raise UsageError("could not read the T3 state database") from None
    if not pairs:
        detail = f" ({skipped} invalid row(s) skipped)" if skipped else ""
        raise UsageError("T3 provider-thread projection has no native sessions" + detail)
    rows = [{"threadId": thread, "providerThreadId": native} for thread, native in sorted(pairs)]
    return rows, skipped, valid + skipped


def _t3_session_evidence(data):
    payload = _map(json.loads(data))
    payload = _map(payload.get("structuredContent", payload))
    if isinstance(payload.get("threads"), list):
        nodes = payload["threads"]
    elif isinstance(payload.get("thread"), dict):
        nodes = [payload]
    else:
        raise UsageError("save T3 thread reads or listing pages as JSON for --map-from t3")
    for node in map(_map, nodes):
        thread = _map(node.get("thread", node))
        tid = thread.get("threadId")
        if not isinstance(tid, str) or not tid:
            continue
        provider_id = thread.get("providerThreadId")
        cwd = thread.get("worktreePath")
        runs = node.get("recentRuns")
        windows = []
        fallback = None
        bounded_runs = isinstance(runs, list)
        if isinstance(cwd, str) and cwd and (cwd.startswith("/") or PureWindowsPath(cwd).is_absolute()):
            if bounded_runs:
                for run in map(_map, runs):
                    window = _session_window(tid, cwd, run.get("executedModel") or run.get("model"),
                                             run.get("startedAt"), run.get("completedAt"))
                    if window:
                        windows.append(window)
            else:
                fallback = _session_window(tid, cwd, thread.get("model"),
                                           thread.get("createdAt"), thread.get("updatedAt"))
        yield tid, provider_id, bounded_runs, windows, fallback


def _session_window(tid, cwd, model, start, end):
    start, end = _stamp(start), _stamp(end)
    if start is not None and end is not None and start <= end and isinstance(model, str) and model:
        return SessionWindow(tid, cwd, model, start, end)
    return None


def _session_aliases(mapping, limit, scan, attribution):
    if len(mapping) < 2 or mapping[0] != "t3":
        raise UsageError("pass --map-from t3 FILE [FILE ...] with a T3 session export or thread reads")
    explicit, runs, broad = defaultdict(set), defaultdict(set), defaultdict(set)
    for path in mapping[1:]:
        try:
            for tid, provider_id, bounded_runs, windows, fallback in _t3_session_evidence(
                _read_source(path, limit, "--map-from")
            ):
                if isinstance(provider_id, str) and RUN_ID.fullmatch(provider_id):
                    explicit[provider_id].add(tid)
                if bounded_runs:
                    runs[tid].update(windows)
                if fallback:
                    broad[tid].add(fallback)
        except UsageError:
            raise
        except (ValueError, RecursionError):
            raise UsageError("save valid T3 thread JSON for --map-from t3") from None
    windows_by_thread = {tid: runs.get(tid, broad.get(tid, ())) for tid in runs.keys() | broad.keys()}
    windows_by_key = defaultdict(set)
    for windows in windows_by_thread.values():
        for window in windows:
            windows_by_key[window.cwd, window.model].add(window)
    if not (explicit or windows_by_key):
        raise UsageError("export T3 sessions or save t3_thread_read results with worktreePath and timestamps")

    exact = {}
    for session, threads in explicit.items():
        known = [tid for tid in threads if attribution(tid)[:2] != ("unknown", None)]
        if len(known) == 1:
            exact[session] = known[0]
    matches = defaultdict(dict)
    occupied = set()

    def record(session, cwd, model, when, damaged=False):
        if not (isinstance(session, str) and RUN_ID.fullmatch(session)):
            return
        owners = explicit.get(session)
        if not owners and not (isinstance(cwd, str) and isinstance(model, str)):
            return
        if not (stamp := _stamp(when)):
            return
        if owners:
            for tid in owners:
                for window in windows_by_thread.get(tid, ()):
                    if window.start <= stamp <= window.end:
                        occupied.add(window)
        else:
            for window in windows_by_key.get((cwd, model), ()):
                if window.start <= stamp <= window.end:
                    matches[window][session] = matches[window].get(session, False) or not damaged

    if not scan(record if windows_by_key else None):
        return exact
    candidates = defaultdict(set)
    supported = set()
    for window in matches.keys() - occupied:
        for session, usable in matches[window].items():
            candidates[window.thread].add(session)
            if usable:
                supported.add((session, window.thread))
    inferred = {session: tid for session, tid in _unique_aliases(candidates).items()
                if (session, tid) in supported}
    return {**inferred, **exact}


def _unique_aliases(candidates):
    threads = defaultdict(set)
    for tid, sessions in candidates.items():
        for session in sessions:
            threads[session].add(tid)
    return {session: tid for session, ids in threads.items() if len(ids) == 1
            for tid in ids if len(candidates[tid]) == 1}


def _delta(current, previous, last):
    if current is None:
        return None
    if previous is not None and current >= previous:
        return current - previous
    return current if current == last else None


def _codex_turns(data, record=None, *, damaged=False):
    previous = {}
    values, latest = {}, {}
    active, thread, started, model, window, cwd = None, None, None, None, None, None
    subagent = False
    thread_tier = turn_tier = None
    for row in _jsonl_rows(data, skip_invalid=damaged):
        payload = _map(row.get("payload"))
        if row.get("type") == "session_meta":
            thread = payload.get("id")
            cwd = payload.get("cwd")
            subagent = "subagent" in _map(payload.get("source"))
        if row.get("type") == "turn_context" and active and payload.get("turn_id") == active:
            model = payload.get("model")
            if record is not None and not subagent:
                record(thread, cwd, model, started, damaged=damaged)
        if row.get("type") != "event_msg":
            continue
        kind = payload.get("type")
        if kind == "thread_settings_applied":
            thread_tier = _map(payload.get("thread_settings")).get("service_tier")
        elif kind in ("task_started", "turn_started"):
            turn_tier = thread_tier
            active = payload.get("turn_id")
            values, latest = {}, {}
            started, model = row.get("timestamp"), None
            window = _metric(payload.get("model_context_window"), positive=True)
            if active and record is not None and not subagent:
                # An exact session can reserve its window before model evidence arrives.
                record(thread, cwd, None, started, damaged=damaged)
        elif kind == "token_count":
            info = _map(payload.get("info"))
            if not info:
                continue
            last = _map(info.get("last_token_usage"))
            total = _map(info.get("total_token_usage"))
            counters = {name: _metric(total.get(name)) for name in COUNTERS}
            if active:
                window = _metric(info.get("model_context_window"), positive=True) or window
                if not previous or counters != previous or not total:
                    latest = last
                    # A new accumulator starts at the last request. Deduplicate quota-only repeats
                    # above before considering a reset on a resumed turn.
                    fresh = not values and all(counters[name] == _metric(last.get(name)) for name in COUNTERS)
                    baseline = {} if fresh else previous
                    for name, value in counters.items():
                        delta = _delta(value, baseline.get(name), _metric(last.get(name)))
                        accumulated = values.get(name, 0)
                        values[name] = _metric(accumulated + delta) if accumulated is not None and delta is not None else None
            if total:
                previous = counters
        elif kind in ("task_complete", "turn_complete", "turn_aborted") and active and payload.get("turn_id") == active:
            duration = _metric(payload.get("duration_ms"))
            values.update(context_input_tokens=_metric(latest.get("input_tokens")),
                          context_cached_input_tokens=_metric(latest.get("cached_input_tokens")),
                          duration_ms=duration if duration is not None else _duration(started, row.get("timestamp")))
            yield Observation(active, thread, row.get("timestamp"), values, model, window,
                              sidechain=subagent, service_tier=turn_tier, started=started)
            active = None


def _jsonl_rows(data, *, skip_invalid=False):
    for line in BytesIO(data):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            if not skip_invalid:
                raise
        else:
            yield _map(row)


def _claude_requests(data, record=None, *, damaged=False):
    seen = set()
    for row in _jsonl_rows(data, skip_invalid=damaged):
        if row.get("type") != "assistant":
            continue
        message = _map(row.get("message"))
        model = message.get("model")
        if model == "<synthetic>":
            continue
        session = row.get("sessionId")
        sidechain = row.get("isSidechain") is True
        if record is not None and not sidechain:
            record(session, row.get("cwd"), model, row.get("timestamp"), damaged=damaged)
        usage = _map(message.get("usage"))
        fresh, cache_read, cache_write, output = (_metric(usage.get(key)) for key in (
            "input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens",
        ))
        if all(value is None for value in (fresh, cache_read, cache_write, output)):
            continue
        kind, request = "request", row.get("requestId")
        if request is None:
            kind, request = "message", message.get("id")
        run = None
        if isinstance(request, str) and RUN_ID.fullmatch(request):
            run = sha256(json.dumps([kind, request]).encode()).hexdigest()
            if run in seen:
                continue
            seen.add(run)
        total = _metric(fresh + cache_read + cache_write) if None not in (fresh, cache_read, cache_write) else None
        metrics = {"input_tokens": total, "cached_input_tokens": cache_read, "cache_write_input_tokens": cache_write,
                   "output_tokens": output, "context_input_tokens": total, "context_cached_input_tokens": cache_read}
        thread = row.get("agentId") if sidechain else session
        if not isinstance(model, str) or "/" in model:
            model = None
        yield Observation(run, thread, row.get("timestamp"), metrics, model, None, sidechain=sidechain,
                          service_tier=usage.get("speed"))


def _codex(data, run_id):
    for observation in _codex_turns(data):
        if observation.run_id == run_id:
            return observation
    raise UsageError("pass a Codex rollout with both the start and terminal events for the requested turn")


def _rate(value):
    return type(value) in (int, float) and 0 <= value <= MAX_INTEGER and math.isfinite(value)


def valid_prices(value):
    return (isinstance(value, dict) and set(PRICES) <= value.keys() <= {*PRICES, CACHE_WRITE}
            and all(_rate(rate) for rate in value.values()))


def _value(usage, key):
    number = _map(usage.get(key)).get("value")
    return number if key == "usd" and _rate(number) else _metric(number)


def _cost(usage, prices):
    if not valid_prices(prices):
        return None
    values = {key: _value(usage, key) for key in prices}
    total = _value(usage, "input_tokens")
    cached = values["cached_input_tokens"]
    if total is None or cached is None or cached > total:
        return None
    values["uncached_input_tokens"] = total - cached
    if any(value is None for value in values.values()):
        return None
    usd = sum((values[key] / 1000000) * prices[key] for key in prices)
    return round(usd, 12) if _rate(usd) else None


def _entry(source, observation, role, ref, resolve_model, estimates=None, model=None, *, repo=None, thread=None):
    values = observation.metrics
    for total, cached in TOTAL_AND_CACHE:
        if values.get(total) is not None and values.get(cached) is not None and values[cached] > values[total]:
            values[cached] = None
    estimates = estimates or {}
    usage = {key: _field(values[key]) if values.get(key) is not None else _field(estimates.get(key), "estimated")
             for key in METRICS}
    for total, cached in TOTAL_AND_CACHE:
        amount, hit = _value(usage, total), _value(usage, cached)
        if amount is not None and hit is not None and hit > amount:
            raise UsageError("pass compatible estimates: cached input must fit within total input")
    if isinstance(observation.model, str) and MODEL_ID.fullmatch(observation.model):
        model = observation.model
    catalog_model = resolve_model(model) if model else {}
    catalog_window = _metric(catalog_model.get("context_window"), positive=True)
    usage["context_window"] = _field(observation.window or catalog_window,
                                     source="harness" if observation.window else "catalog")
    usage["usd"] = _field(_cost(usage, catalog_model.get("usage_usd_per_million")), "estimated")
    entry = {"event": "usage", "run_key": _run_key(source, observation.run_id), "source": source,
             "role": role, "usage": usage}
    tier = observation.service_tier
    if isinstance(tier, str) and (tier := tier.strip()):
        entry["service_tier"] = tier if len(tier) <= 200 else tier[:199] + "…"
        if started := _stamp(observation.started):
            entry["tier_observed_at"] = started.isoformat()
        # A local routing identifier lets supervision act on the affected thread.
        identity = thread or observation.thread_id
        if isinstance(identity, str) and RUN_ID.fullmatch(identity):
            entry["tier_thread"] = identity
        if isinstance(observation.provider, str) and PROVIDER_ID.fullmatch(observation.provider):
            entry["provider"] = observation.provider
        if isinstance(observation.provider_driver, str) and TIER_ID.fullmatch(observation.provider_driver):
            entry["provider_driver"] = observation.provider_driver
    if role == "orchestrator":
        if key := thread_key(thread or observation.thread_id):
            entry["thread_key"] = key
        if repo:
            entry["repo"] = repo
    if ref:
        entry["ref"] = ref
    if model:
        entry["model"] = model
    if isinstance(observation.requested_model, str) and MODEL_ID.fullmatch(observation.requested_model):
        entry["requested_model"] = observation.requested_model
    if stamp := _stamp(observation.ended):
        entry["observed_at"] = stamp.isoformat()
    return entry


def prepare(a, limit, resolve_model, attribution, repo):
    if not a.run_id or not a.role:
        raise UsageError("pass --run-id and --role for a single run, --sessions for bulk Claude or Codex, or --input without --run-id for bulk T3")
    run = _run_key(a.source, a.run_id)
    previous = None
    if a.refresh_from is not None:
        source, _, run_id = a.refresh_from.partition(":")
        if not run_id:
            raise UsageError("pass --refresh-from SOURCE:ID with the preceding turn ID")
        if source not in SINGLE_RUN_SOURCES:
            raise UsageError("--refresh-from source must be codex, manual, or t3 (use SOURCE:ID)")
        try:
            previous = _run_key(source, run_id)
        except UsageError:
            raise UsageError("pass --refresh-from SOURCE:ID with a valid preceding turn ID") from None
        if previous == run:
            raise UsageError("link the refresh to a different run")
    quality = _assignments(a.quality, QUALITY, "--quality")
    estimates = _assignments(a.estimate, METRICS, "--estimate")
    if a.role != "orchestrator" and (a.refresh or previous or quality):
        raise UsageError("use refresh and quality flags with --role orchestrator")
    if bool(a.input) == (a.source == "manual"):
        raise UsageError("pass --input for codex or t3; use manual for estimates or unknown fields")
    if a.model and not MODEL_ID.fullmatch(a.model):
        raise UsageError("pass a model ID with --model")
    observation = Observation(a.run_id, None, None, {}, None, None)
    if a.input:
        data = _read_source(a.input, limit)
        try:
            observation = (_codex if a.source == "codex" else _t3)(data, a.run_id)
        except UsageError:
            raise
        except (ValueError, RecursionError):
            raise UsageError("pass a valid T3 JSON thread read or Codex JSONL rollout for the selected source") from None

    _, ref, plan_repo = attribution(observation.thread_id)
    entry = _entry(a.source, observation, a.role, a.ref or ref, resolve_model, estimates, a.model,
                   repo=repo or plan_repo)
    if a.refresh or previous:
        entry["refresh"] = True
    if previous:
        entry["refresh_from"] = previous
    if quality:
        entry["quality"] = quality
    return entry


def bulk_entries(a, limit, resolve_model, attribution, counts, mapped_attribution, *, clock, live_seconds):
    if any((a.run_id is not None, a.role, a.ref, a.model, a.estimate, a.quality, a.refresh, a.refresh_from is not None)):
        raise UsageError("omit --run-id, --role, --ref, --model, --estimate, --quality and refresh flags for bulk capture")
    since = _stamp(a.since)
    if a.since is not None and (a.source not in DIRECTORY_SOURCES or since is None):
        raise UsageError("pass an ISO timestamp with a UTC offset to --since for bulk Claude or Codex")
    if a.map_from and (a.source not in DIRECTORY_SOURCES or a.input is not None):
        raise UsageError("use --map-from only with bulk Claude or Codex session capture")

    def native_attribute(observation):
        role, ref, repo = attribution(observation.thread_id)
        if a.source == "codex" and observation.sidechain and role == "orchestrator":
            return "unknown", None, None, None
        return role, ref, repo, None

    if a.source == "t3" and a.input and a.sessions is None:
        try:
            runs = [(thread, run) for thread, run in _t3_rows(_read_source(a.input, limit))
                    if run.get("status") in TERMINAL_T3]
        except UsageError:
            raise
        except (ValueError, RecursionError):
            raise UsageError("pass valid T3 JSON with --input") from None
        observations = (_t3_observation(thread, run) for thread, run in runs)
        yield from _bulk_rows(observations, a.source, since, resolve_model, native_attribute, counts)
        return
    if a.source not in DIRECTORY_SOURCES or a.input is not None:
        raise UsageError("use --from claude or codex with --sessions DIR, or --from t3 --input FILE for bulk capture")
    claude = a.source == "claude"
    sessions = a.sessions
    if claude and sessions is None:
        sessions = os.path.join(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude", "projects")
    if not sessions or not (root := Path(sessions).expanduser()).is_dir():
        raise UsageError("pass a readable sessions directory with --sessions")

    def observations(record=None):
        parse = _claude_requests if claude else _codex_turns
        for data, modified in _session_files(root, limit, claude, counts):
            live_tail = (live_seconds and data and not data.endswith(b"\n")
                         and 0 <= clock() - modified <= live_seconds)
            yield from _bulk_jsonl(parse, data, record, counts, live_tail, a.skip_incomplete)

    if not a.map_from:
        yield from _bulk_rows(observations(), a.source, since, resolve_model, native_attribute, counts)
        return

    with TemporaryFile(mode="w+t", encoding="utf-8") as spool:
        def scan(record):
            for observation in observations(record):
                spool.write(json.dumps(observation) + "\n")
            return not (counts["oversized"] or (counts["files"] and not a.skip_incomplete))

        aliases = _session_aliases(a.map_from, limit, scan, mapped_attribution)

        def attribute(observation):
            role, ref, repo, _ = native_attribute(observation)
            alias = aliases.get(observation.thread_id) if isinstance(observation.thread_id, str) else None
            if observation.sidechain or not alias:
                return role, ref, repo, None
            if (role, ref) != ("unknown", None):
                return role, ref, repo, None
            role, ref, repo = mapped_attribution(alias)
            return role, ref, repo, alias if (role, ref) != ("unknown", None) else None

        spool.seek(0)
        buffered = (Observation(*json.loads(line)) for line in spool)
        yield from _bulk_rows(buffered, a.source, since, resolve_model, attribute, counts)


def _session_files(root, limit, claude, counts):
    def raise_error(error):
        raise error

    for folder, directories, files in os.walk(root, onerror=raise_error):
        directories.sort()
        for file in sorted(files):
            if not (file.endswith(".jsonl") and (claude or file.startswith("rollout-"))):
                continue
            try:
                data, modified = _source_snapshot(os.path.join(folder, file), limit)
            except OversizedSource:
                counts["oversized"] += 1
                continue
            except UsageError:
                counts["files"] += 1
                continue
            yield data, modified


def _bulk_jsonl(parse, data, record, counts, live_tail, skip_incomplete):
    live = False
    try:
        if live_tail:
            tail = data.rfind(b"\n") + 1
            try:
                deque(_jsonl_rows(data[tail:]), maxlen=0)
            except (ValueError, RecursionError):
                data, live = data[:tail], True
        if skip_incomplete:
            # Validate before emitting usage. Recover only evidence if validation fails.
            try:
                deque(_jsonl_rows(data), maxlen=0)
            except (ValueError, RecursionError):
                if record is not None:
                    deque(parse(data, record, damaged=True), maxlen=0)
                raise
        yield from parse(data, record)
    except (ValueError, RecursionError):
        counts["files"] += 1
    else:
        counts["live"] += live


def _bulk_rows(observations, source, since, resolve_model, attribution, counts):
    for observation in observations:
        if not isinstance(observation.run_id, str) or not RUN_ID.fullmatch(observation.run_id):
            counts["invalid"] += 1
            continue
        if since is not None:
            stamp = _stamp(observation.ended)
            if stamp is None:
                counts["undated"] += 1
                continue
            if stamp < since:
                continue
        role, ref, repo, alias = attribution(observation)
        yield _entry(source, observation, role, ref, resolve_model, repo=repo, thread=alias), alias is not None


def _uncached(usage):
    total, cached = (_value(usage, key) for key in ("input_tokens", "cached_input_tokens"))
    return total - cached if total is not None and cached is not None and cached <= total else None


def _average(values):
    return f"{sum(values) / len(values):.6g}"


def _format_usage(rows, hide):
    for key in (*METRICS, "context_window", "usd"):
        fields = [_map(_map(row.get("usage")).get(key)) for row in rows]
        observed = sum(field.get("provenance") == "observed" for field in fields)
        estimated = sum(field.get("provenance") == "estimated" for field in fields)
        values = [value for row in rows if (value := _value(_map(row.get("usage")), key)) is not None]
        average = f"; mean {_average(values)}" if values and not hide else ""
        yield f"{key}: {observed} observed, {estimated} estimated, {len(rows) - observed - estimated} unknown{average}"


def _context_bucket(row, window):
    usage = _map(row.get("usage"))
    tokens = _value(usage, "context_input_tokens")
    if tokens is None:
        return (2, 0), "unknown context"
    if not window:
        return (1, 0), "unknown window"
    quartile = min(4, tokens * 4 // window)
    label = f"{quartile * 25}–<{(quartile + 1) * 25}%" if quartile < 4 else "≥100%"
    return (0, quartile), label


def _identity(row, key):
    value = row.get(key)
    return value if isinstance(value, str) and value else None


def quality_events(ledger, mapping):
    selectors, configured = defaultdict(list), defaultdict(set)
    for selector, signal in mapping.items():
        event, *fields = selector.split(".")
        selectors[event].append((tuple(zip(fields[::2], fields[1::2])), signal))
        configured[event].add(signal)
    for row in ledger:
        event = _identity(row, "event")
        if event not in selectors or not (stamp := _stamp(row.get("ts"))):
            continue
        matches = {signal for fields, signal in selectors[event]
                   if all(row.get(field) == value for field, value in fields)}
        yield (stamp.timestamp(), _identity(row, "thread_key"), _identity(row, "repo"),
               _identity(row, "ref"), configured[event], matches)


def _thread_scopes(thread, ref):
    return [("thread", thread, ref), ("any-item", thread)]


def _quality_index(events, now, canonical_repo, owners):
    # Every configured type can establish coverage for its signal, including clean outcomes.
    recorded, positives = defaultdict(list), defaultdict(list)
    for event_id, (stamp, thread, repo, ref, configured, matches) in enumerate(events):
        if stamp > now:
            continue
        repo = canonical_repo(repo)
        if thread:
            scopes = _thread_scopes(thread, ref)
        elif ref and repo:
            scopes = [("item", repo, ref)]
            if owner := owners.get((repo, ref)):
                scopes.extend(_thread_scopes(owner, ref))
        else:
            continue
        for scope in scopes:
            for signal in configured:
                recorded[scope, signal].append((stamp, event_id, signal in matches))
            for signal in matches:
                positives[scope, signal].append(stamp)
    for index in (recorded, positives):
        for stamps in index.values():
            stamps.sort()
    return recorded, positives


def _derived_quality(rows, windows, events, now, window_minutes, canonical_repo, ref_repos, owners, event_view):
    recorded, positives = _quality_index(events, now, canonical_repo, owners)
    coverage_start, in_range, unlinked = {}, set(), 0
    derived = []
    intervals = defaultdict(set)
    window_seconds = window_minutes * 60
    for row, window in zip(rows, windows):
        when = _stamp(row.get("observed_at"))
        thread, ref = _identity(row, "thread_key"), _identity(row, "ref")
        repo = canonical_repo(_identity(row, "repo"))
        scopes = []
        if thread:
            scopes.extend((("thread", thread, ref), ("thread", thread, None)) if ref else (("any-item", thread),))
        if ref and not repo:
            candidates = ref_repos.get(ref, ())
            if len(candidates) == 1:
                repo = next(iter(candidates))
        if ref and repo:
            scopes.append(("item", repo, ref))
        signals = {}
        derived.append(signals)
        if not scopes:
            unlinked += 1
        if when is None or not scopes:
            continue
        start = when.timestamp()
        if window_seconds > now - start:
            continue
        end = start + window_seconds
        bucket = _context_bucket(row, window) if event_view else None
        for signal in QUALITY:
            for scope in scopes:
                key = scope, signal
                if not (timestamps := recorded.get(key)):
                    continue
                since = timestamps[0][0]
                pos = bisect_left(timestamps, (start,))
                has_event = pos < len(timestamps) and timestamps[pos][0] <= end
                if has_event:
                    in_range.add(signal)
                coverage_start[signal] = min(coverage_start.get(signal, since), since)
                if start < since:
                    continue
                if event_view and has_event:
                    intervals[bucket, key].add((start, end))
                stamps = positives.get(key, ())
                pos = bisect_left(stamps, start)
                signals[signal] = signals.get(signal, False) or (pos < len(stamps) and stamps[pos] <= end)
    by_bucket = defaultdict(dict)
    for (bucket, key), ranges in intervals.items():
        timestamps = recorded[key]
        matched = by_bucket[bucket].setdefault(key[1], {})
        # Traverse the union of the join windows once per scope and bucket.
        stop = 0
        for start, end in sorted(ranges):
            begin = max(stop, bisect_left(timestamps, (start,)))
            stop = bisect_right(timestamps, (end, len(events)))
            for _, event_id, positive in timestamps[begin:stop]:
                matched[event_id] = positive
    return derived, coverage_start, in_range, unlinked, by_bucket


def _format_quality_events(rows, windows, event_rates):
    for bucket in sorted({_context_bucket(row, window) for row, window in zip(rows, windows)}):
        rates = []
        for key, name in QUALITY.items():
            matched = event_rates[bucket].get(key, {})
            rate = f"{sum(matched.values())}/{len(matched)}" if matched else "n/a"
            rates.append(f"{name} {rate}")
        yield f"{bucket[1]}: " + ", ".join(rates)


def _format_quality(rows, windows, derived, hide, minimum):
    buckets = defaultdict(list)
    for row, window, signals in zip(rows, windows, derived):
        buckets[_context_bucket(row, window)].append((row, signals))
    coverage = defaultdict(list)
    assessed = Counter()
    lines = []
    for ((kind, _), label), group in sorted(buckets.items()):
        metrics = []
        for key, name in QUALITY.items():
            eligible = sum(key in signals for _, signals in group)
            assessed[key] += eligible
            known = [value for row, _ in group
                     if (value := _metric(_map(row.get("quality")).get(key))) is not None]
            observed = sum(value > 0 for value in known)
            inferred = sum(signals.get(key, False) for _, signals in group)
            if kind == 0:
                coverage[key, "observed"].append((observed, len(known)))
                coverage[key, "derived"].append((inferred, eligible))
            derived_rate = f"{inferred}/{eligible}" if eligible else "n/a"
            metrics.append(f"{name} observed {observed}/{len(known)} derived {derived_rate}")
        usages = [_map(row.get("usage")) for row, _ in group]
        contexts = [value for usage in usages if (value := _value(usage, "context_input_tokens")) is not None]
        estimated = sum(_map(usage.get("context_input_tokens")).get("provenance") == "estimated" for usage in usages)
        size = f"; mean context {_average(contexts)} tokens ({estimated} estimated)" if contexts and not hide else ""
        lines.append(f"{label}: {len(group)} turn(s){size}; " + ", ".join(metrics))

    def comparable(rates):
        positives = [positive for positive, total in rates if total >= minimum]
        return len(positives) >= 2 and sum(positives) >= minimum

    sparse = [key for key in QUALITY
              if not any(comparable(coverage[key, provenance]) for provenance in ("observed", "derived"))]
    return lines, sparse, assessed


def _format_comparison(pairs, hide):
    metrics = (
        ("total input", lambda usage: _value(usage, "input_tokens")),
        ("uncached input", _uncached),
        ("cached input", lambda usage: _value(usage, "cached_input_tokens")),
        ("cache write", lambda usage: _value(usage, CACHE_WRITE)),
        ("output", lambda usage: _value(usage, "output_tokens")),
        ("estimated USD", lambda usage: _value(usage, "usd")),
    )
    for name, metric in metrics:
        samples = [(metric(_map(before.get("usage"))), metric(_map(after.get("usage")))) for before, after in pairs]
        known = [(before, after) for before, after in samples if before is not None and after is not None]
        if known:
            before, after = zip(*known)
            change = f": {_average(before)} -> {_average(after)}" if not hide else ""
            yield f"{name}{change} ({len(known)}/{len(samples)} pair(s))"
        else:
            yield f"{name}: unknown (0/{len(samples)} pair(s))"


def _format_models(rows, hide):
    groups = defaultdict(list)
    for row in rows:
        model = row.get("model")
        groups[model if isinstance(model, str) and MODEL_ID.fullmatch(model) else None].append(_map(row.get("usage")))
    for model, usages in sorted(groups.items(), key=lambda group: (group[0] is None, group[0] or "")):
        parts = [f"{model or 'unknown model'}: {len(usages)} run(s)"]
        for key in ("input_tokens", "output_tokens", "usd"):
            values = [value for usage in usages if (value := _value(usage, key)) is not None]
            summary = f", mean {_average(values)}" if values and not hide else ""
            parts.append(f"{key} {len(values)}/{len(usages)} known{summary}")
        yield "; ".join(parts)


def context_report(rows, hide, cap, resolve_model, unknown_ratio, *, events, now, window_minutes,
                   minimum, canonical_repo, ref_repos, owners, enabled, event_view=False):
    windows, unknown = [], Counter()
    for row in rows:
        model = row.get("model")
        model = model if isinstance(model, str) and MODEL_ID.fullmatch(model) else None
        window = _value(_map(row.get("usage")), "context_window")
        if not window and model:
            window = _metric(resolve_model(model).get("context_window"), positive=True)
        windows.append(window)
        if not window:
            unknown[model] += 1
    named = [model for model in unknown if model is not None]
    model = min(named, key=lambda name: (-unknown[name], name)) if named else None
    derived, starts, in_range, unlinked, event_rates = _derived_quality(
        rows, windows, events, now.timestamp(), window_minutes, canonical_repo, ref_repos, owners, event_view)
    lines, sparse, assessed = _report_context(rows, windows, derived, hide, cap, minimum)
    if event_view:
        lines.extend(["quality events by context window share (positive / matching configured events):",
                      *cap(_format_quality_events(rows, windows, event_rates))])
    dates = ", ".join(f"{name} {datetime.fromtimestamp(starts[key], timezone.utc).date() if key in starts else 'n/a'}"
                      for key, name in QUALITY.items())
    lines.append(f"quality coverage from (UTC): {dates}")
    if sparse:
        names = ", ".join(QUALITY[key] for key in sparse)
        lines.append(f"quality coverage: sparse {names} (minimum {minimum} turns in each of two buckets "
                     f"and {minimum} positives across covered buckets)")
    lines.append(f"ok: {len(rows)} orchestrator turn(s)")
    missing = [QUALITY[key] for key in sparse if key in enabled and (not assessed[key] or key not in in_range)]
    return lines, sum(unknown.values()) > len(rows) * unknown_ratio, model, missing, unlinked


def report(rows, hide, cap, by=None):
    if not rows:
        return ["ok: no matching usage rows"]
    return [*cap(_format_models(rows, hide) if by == "model" else _format_usage(rows, hide)),
            f"ok: {len(rows)} usage row(s)"]


def _report_context(rows, windows, derived, hide, cap, minimum):
    by_run = {row["run_key"]: row for row in rows if isinstance(row.get("run_key"), str)}
    refreshed = [row for row in rows if row.get("refresh") is True]
    pairs = [(by_run[key], row) for row in refreshed if isinstance(key := row.get("refresh_from"), str) and key in by_run]
    lines = [f"refreshes: {len(refreshed)}; matched pairs: {len(pairs)}"]
    if pairs:
        parts = list(_format_comparison(pairs, hide))
        lines.extend(["mean cost per turn (before -> after; tokens unless USD):", *cap(parts)])
    quality, sparse, assessed = _format_quality(rows, windows, derived, hide, minimum)
    lines.extend(["quality by context window share (positive turns / observed assessments or eligible turns):",
                  *cap(quality)])
    return lines, sparse, assessed
