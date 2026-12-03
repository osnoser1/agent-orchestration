"""Normalize numeric run observations and compare recorded context refreshes."""

from collections import defaultdict
from datetime import datetime, timedelta
from hashlib import sha256
from io import BytesIO
import json
import math
import os
import re


SOURCES = ("codex", "manual", "t3")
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
MAX_INTEGER = 2**63 - 1
PRICES = ("uncached_input_tokens", "cached_input_tokens", "output_tokens")
CACHE_WRITE = "cache_write_input_tokens"


class UsageError(ValueError):
    """A safe diagnostic that does not interpolate input data."""


def _map(value):
    return value if isinstance(value, dict) else {}


def _metric(value, positive=False):
    return value if type(value) is int and int(positive) <= value <= MAX_INTEGER else None


def _field(value, provenance="observed", **metadata):
    return {"provenance": "unknown"} if value is None else {"value": value, "provenance": provenance, **metadata}


def _run_key(source, run_id):
    if source not in SOURCES or not re.fullmatch(r"[A-Za-z0-9._:-]{1,200}", run_id):
        raise UsageError("pass a harness run or turn ID of 1–200 letters, digits, dots, underscores, colons or dashes")
    return sha256(json.dumps([source, run_id]).encode()).hexdigest()


def _assignments(items, fields, flag):
    result = {}
    for item in items or ():
        name, _, raw = item.partition("=")
        value = int(raw) if re.fullmatch(r"[0-9]{1,19}", raw) else None
        if name not in fields or name in result or _metric(value) is None:
            raise UsageError(f"pass each field at most once with {flag} FIELD=N ({', '.join(fields)})")
        result[name] = value
    return result


def _read_source(path, limit):
    try:
        path = os.path.expanduser(path)
        if not os.path.isfile(path):
            raise OSError
        with open(path, "rb") as stream:
            size = os.fstat(stream.fileno()).st_size
            if size > limit:
                raise UsageError("use a smaller source file or adjust preferences.ledger.usage_source_bytes")
            return stream.read(size)
    except (OSError, OverflowError):
        raise UsageError("pass an accessible regular local source file with --input") from None


def _duration(start, end):
    try:
        stamps = [datetime.fromisoformat(s.replace("Z", "+00:00")) for s in (start, end)]
    except (AttributeError, ValueError):
        return None
    if any(stamp.tzinfo is None for stamp in stamps):
        return None
    elapsed = stamps[1] - stamps[0]
    return _metric(elapsed // timedelta(milliseconds=1)) if elapsed.days >= 0 else None


def _t3(data, run_id):
    payload = _map(json.loads(data))
    runs = _map(payload.get("structuredContent", payload)).get("recentRuns")
    matches = [run for run in runs if isinstance(run, dict) and run.get("runId") == run_id] if isinstance(runs, list) else []
    if len(matches) != 1:
        raise UsageError("pass a T3 thread read with exactly one matching recentRuns entry")
    run = matches[0]
    if run.get("status") not in ("completed", "failed", "interrupted", "cancelled", "rolled_back"):
        raise UsageError("capture usage after the T3 run reaches a terminal state")
    usage = _map(run.get("usage"))
    values = {name: _metric(usage.get(key)) for name, key in T3_FIELDS.items()}
    if values["duration_ms"] is None:
        values["duration_ms"] = _duration(run.get("startedAt"), run.get("completedAt"))
    return values, run.get("executedModel") or run.get("model"), _metric(usage.get("contextWindow"), positive=True)


def _delta(current, previous, last):
    if current is None:
        return None
    if previous is not None and current >= previous:
        return current - previous
    return current if current == last else None


def _codex(data, run_id):
    previous = {}
    values, latest = {}, {}
    active, started, model, window = False, None, None, None
    for line in BytesIO(data):
        if not line.strip():
            continue
        row = _map(json.loads(line))
        payload = _map(row.get("payload"))
        if row.get("type") == "turn_context" and active and payload.get("turn_id") == run_id:
            model = payload.get("model")
        if row.get("type") != "event_msg":
            continue
        kind = payload.get("type")
        if kind in ("task_started", "turn_started"):
            if active:
                break
            active = payload.get("turn_id") == run_id
            if active:
                started = row.get("timestamp")
                window = _metric(payload.get("model_context_window"), positive=True)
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
        elif kind in ("task_complete", "turn_complete", "turn_aborted") and active and payload.get("turn_id") == run_id:
            duration = _metric(payload.get("duration_ms"))
            values.update(context_input_tokens=_metric(latest.get("input_tokens")),
                          context_cached_input_tokens=_metric(latest.get("cached_input_tokens")),
                          duration_ms=duration if duration is not None else _duration(started, row.get("timestamp")))
            return values, model, window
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


def prepare(a, limit, resolve_model):
    run = _run_key(a.source, a.run_id)
    previous = None
    if a.refresh_from:
        source, _, run_id = a.refresh_from.partition(":")
        previous = _run_key(source, run_id)
        if previous == run:
            raise UsageError("link the refresh to a different run")
    quality = _assignments(a.quality, QUALITY, "--quality")
    estimates = _assignments(a.estimate, METRICS, "--estimate")
    if a.role != "orchestrator" and (a.refresh or previous or quality):
        raise UsageError("use refresh and quality flags with --role orchestrator")
    if bool(a.input) == (a.source == "manual"):
        raise UsageError("pass --input for codex or t3; use manual for estimates or unknown fields")
    values, model, window = {}, None, None
    if a.input:
        data = _read_source(a.input, limit)
        try:
            values, model, window = (_codex if a.source == "codex" else _t3)(data, a.run_id)
        except UsageError:
            raise
        except (ValueError, RecursionError):
            raise UsageError("pass a valid T3 JSON thread read or Codex JSONL rollout for the selected source") from None

    for total, cached in TOTAL_AND_CACHE:
        if values.get(total) is not None and values.get(cached) is not None and values[cached] > values[total]:
            values[cached] = None
    usage = {key: _field(values[key]) if values.get(key) is not None else _field(estimates.get(key), "estimated")
             for key in METRICS}
    for total, cached in TOTAL_AND_CACHE:
        amount, hit = _value(usage, total), _value(usage, cached)
        if amount is not None and hit is not None and hit > amount:
            raise UsageError("pass compatible estimates: cached input must fit within total input")
    model = model if isinstance(model, str) and model else a.model
    catalog_model = resolve_model(model) if model else {}
    catalog_window = _metric(catalog_model.get("context_window"), positive=True)
    usage["context_window"] = _field(catalog_window or window, source="catalog" if catalog_window else "harness")
    usage["usd"] = _field(_cost(usage, catalog_model.get("usage_usd_per_million")), "estimated")
    entry = {"event": "usage", "run_key": run, "source": a.source, "role": a.role, "usage": usage}
    if a.refresh or previous:
        entry["refresh"] = True
    if previous:
        entry["refresh_from"] = previous
    if quality:
        entry["quality"] = quality
    return entry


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


def _context_bucket(row):
    usage = _map(row.get("usage"))
    tokens = _value(usage, "context_input_tokens")
    window = _value(usage, "context_window")
    if tokens is None:
        return (2, 0), "unknown context"
    if not window:
        return (1, 0), "unknown window"
    quartile = min(4, tokens * 4 // window)
    label = f"{quartile * 25}–<{(quartile + 1) * 25}%" if quartile < 4 else "≥100%"
    return (0, quartile), label


def _format_quality(rows, hide):
    buckets = defaultdict(list)
    for row in rows:
        buckets[_context_bucket(row)].append(row)
    for (_, label), group in sorted(buckets.items()):
        metrics = []
        for key, name in QUALITY.items():
            values = [_metric(_map(row.get("quality")).get(key)) for row in group]
            known = [value for value in values if value is not None]
            metrics.append(f"{name} {sum(value > 0 for value in known)}/{len(known)}" if known else f"{name} unknown")
        usages = [_map(row.get("usage")) for row in group]
        contexts = [value for usage in usages if (value := _value(usage, "context_input_tokens")) is not None]
        estimated = sum(_map(usage.get("context_input_tokens")).get("provenance") == "estimated" for usage in usages)
        size = f"; mean context {_average(contexts)} tokens ({estimated} estimated)" if contexts and not hide else ""
        yield f"{label}: {len(group)} turn(s){size}; " + ", ".join(metrics)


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


def report(rows, context, hide, cap):
    if not rows:
        return ["ok: no matching usage rows"]
    if not context:
        return [*cap(_format_usage(rows, hide)), f"ok: {len(rows)} usage row(s)"]
    by_run = {row["run_key"]: row for row in rows if isinstance(row.get("run_key"), str)}
    refreshed = [row for row in rows if row.get("refresh") is True]
    pairs = [(by_run[key], row) for row in refreshed if isinstance(key := row.get("refresh_from"), str) and key in by_run]
    lines = [f"refreshes: {len(refreshed)}; matched pairs: {len(pairs)}"]
    if pairs:
        parts = list(_format_comparison(pairs, hide))
        lines.extend(["mean cost per turn (before -> after; tokens unless USD):", *cap(parts)])
    lines.extend(["quality by context window share (turns with signal / turns assessed):",
                  *cap(_format_quality(rows, hide)), f"ok: {len(rows)} orchestrator turn(s)"])
    return lines
