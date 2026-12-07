"""Summarize usage metrics and compare recorded context refreshes."""

from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from datetime import datetime, timezone
import math
import re


MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/+-]{0,199}")

T3_FIELDS = {
    "input_tokens": "inputTokens",
    "output_tokens": "outputTokens",
    "cached_input_tokens": "cachedInputTokens",
    "cache_write_input_tokens": "cacheWriteInputTokens",
    "duration_ms": "durationMs",
    "context_input_tokens": "contextInputTokens",
    "context_cached_input_tokens": "contextCachedInputTokens",
}

METRICS = tuple(T3_FIELDS)

QUALITY = {"rework": "rework", "stall": "stall", "missed_notice": "missed notice"}

MAX_INTEGER = 2**63 - 1

PRICES = ("uncached_input_tokens", "cached_input_tokens", "output_tokens")

CACHE_WRITE = "cache_write_input_tokens"

def _map(value):
    return value if isinstance(value, dict) else {}

def _metric(value, positive=False):
    return value if type(value) is int and int(positive) <= value <= MAX_INTEGER else None

def _stamp(value):
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None
    return stamp if stamp.tzinfo is not None else None

def _rate(value):
    return type(value) in (int, float) and 0 <= value <= MAX_INTEGER and math.isfinite(value)

def valid_prices(value):
    return (isinstance(value, dict) and set(PRICES) <= value.keys() <= {*PRICES, CACHE_WRITE}
            and all(_rate(rate) for rate in value.values()))

def _value(usage, key):
    number = _map(usage.get(key)).get("value")
    return number if key == "usd" and _rate(number) else _metric(number)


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
