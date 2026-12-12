"""Model-scoped transient capacity cooldowns, derived from the decision ledger."""

import copy
import json
import os
import re
from datetime import timedelta

DEFAULT_PATTERNS = ("at capacity", "overloaded", "temporarily unavailable", "high load")
QUOTA = re.compile(r"\b(?:usage limit|weekly limit|quota|rate limit)\b", re.I)
HTTP = re.compile(r"\b(?:503|529)\b")


def is_capacity(core, assets, message):
    if QUOTA.search(message):
        return False
    extra = core._preference(assets, "capacity.patterns")
    patterns = [*DEFAULT_PATTERNS, *(x for x in extra if isinstance(x, str) and x.strip())] if isinstance(extra, list) else DEFAULT_PATTERNS
    return bool(HTTP.search(message) or any(p.casefold() in message.casefold() for p in patterns))


def capacity_preference_fields(core, assets):
    return (
        ("capacity.patterns", core._preference(assets, "capacity.patterns"),
         lambda v: isinstance(v, list) and all(isinstance(x, str) and bool(x.strip()) for x in v), "list of non-empty strings"),
        ("capacity.backoff_minutes", core._preference(assets, "capacity.backoff_minutes"),
         lambda v: isinstance(v, list) and bool(v) and all(type(x) is int and 0 < x <= 10080 for x in v), "non-empty list of positive minutes up to 10080"),
    )


def steps(core, assets):
    values = core._preference(assets, "capacity.backoff_minutes")
    if isinstance(values, list) and values and all(type(v) is int and 0 < v <= 10080 for v in values):
        return values
    return [5, 10, 20]


def identity(core, assets, catalog, provider, model):
    provider = core._pool_id(assets, provider)
    raw = model.partition(":")[2] if ":" in model else model
    resolved, ambiguous = core._catalog_model_resolver(catalog)(raw)
    return core.norm(provider), core.norm(resolved["id"] if resolved and not ambiguous else raw)


def state(core, assets, catalog, path, now, *, strict=False):
    result = {}
    ordered = []
    for pos, row in core._ledger_entries(path, strict=strict):
        if row.get("event") not in ("capacity", "complete"):
            continue
        ts = core.parse_time(row.get("ts"), now)
        if ts and ts <= now:
            ordered.append((ts, pos, row))
    for ts, _, row in sorted(ordered, key=lambda item: (item[0], item[1])):
        provider, model = row.get("provider"), row.get("model")
        if not isinstance(provider, str) or not isinstance(model, str):
            continue
        key = identity(core, assets, catalog, provider, model)
        previous = result.get(key)
        prior_ts = core.parse_time(previous.get("ts"), now) if previous else None
        if prior_ts and ts < prior_ts:
            continue
        if row.get("event") == "capacity":
            result[key] = row
        elif row.get("event") == "complete" and row.get("outcome") in ("ok", "rework"):
            result.pop(key, None)
    return result


def record_capacity(core, path, assets, catalog, provider, model, now):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with core._ledger._file_lock(os.path.realpath(path) + ".lock"):
        previous = state(core, assets, catalog, path, now, strict=True).get(identity(core, assets, catalog, provider, model), {})
        durations = steps(core, assets)
        prior_step = previous.get("step", -1)
        prior_step = prior_step if type(prior_step) is int and prior_step >= 0 else -1
        index = min(prior_step + 1, len(durations) - 1)
        until = now + timedelta(minutes=durations[index])
        row = {"event": "capacity", "ts": now.isoformat(timespec="seconds"), "provider": provider,
               "model": model, "step": index, "until": until.isoformat(timespec="seconds")}
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, separators=(",", ":")) + "\n")
    return until


def overlay(core, assets, catalog, path, now):
    active = state(core, assets, catalog, path, now)
    if not active:
        return assets
    assets = copy.deepcopy(assets) if assets is not None else {"providers": []}
    resolve = core._catalog_model_resolver(catalog)
    for row in active.values():
        until = core.parse_time(row.get("until"), now)
        if not until or until <= now:
            continue
        provider = core._provider_config(assets, row["provider"])
        if not provider:
            provider = {"id": row["provider"], "status": "ok"}
            assets.setdefault("providers", []).append(provider)
        model, ambiguous = resolve(row["model"])
        if ambiguous:
            continue
        group = core.model_group(provider, row["model"], model)
        if group is None:
            group = {"name": row["model"], "models": [row["model"]]}
            provider.setdefault("groups", []).append(group)
        locks = group.setdefault("exhausted_models", {})
        key = model["id"] if model else row["model"]
        old = core.parse_time(locks.get(key), now)
        if old is None or old < until:
            locks[key] = until.isoformat(timespec="seconds")
        group.setdefault("_capacity_models", {})[key] = until.isoformat(timespec="seconds")
    return assets


def remaining(core, assets, catalog, pair, now):
    provider, sep, mid = pair.partition(":")
    if not sep:
        return None
    pool = core._provider_config(assets, provider)
    model, _, _ = core._resolve_offer_model(core._catalog_model_resolver(catalog), mid, pool)
    group = core.model_group(pool, mid, model)
    matches = core._model_keys(mid, model)
    ends = [core.parse_time(value, now) for key, value in (group or {}).get("_capacity_models", {}).items()
            if core.norm(key) in matches]
    ends = [end for end in ends if end and end > now]
    return max(ends) if ends else None


def capacity_lock_note(core, group, mid, model, now, until):
    matches = core._model_keys(mid, model)
    ends = [core.parse_time(value, now) for key, value in (group.get("_capacity_models") or {}).items()
            if core.norm(key) in matches]
    end = next((value for value in ends if value and value > now), None)
    if end:
        minutes = (int((end - now).total_seconds()) + 59) // 60
        return f"capacity backoff ({minutes}m remaining)"
    return f"model individually exhausted (until {until.isoformat(timespec='seconds')})"
