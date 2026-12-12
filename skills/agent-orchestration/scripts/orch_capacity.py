"""Model-scoped transient capacity cooldowns, derived from the decision ledger."""

import copy
import json
import os
import re
from datetime import timedelta

DEFAULT_PATTERNS = ("at capacity", "overloaded", "temporarily unavailable", "high load")
QUOTA = re.compile(r"(?<![A-Za-z0-9])(?:usage[ _-]+limits?|weekly[ _-]+limits?|quotas?|rate[ _-]?limits?|\d+[ -]hour[ -]+limits?)(?![A-Za-z0-9])", re.I)
HTTP = re.compile(r"\b(?:(?:http|status|error)(?:[ _:-]*code)?[ _:=/-]*(?:503|529)|(?:503|529)[ _:=/-]*(?:http|status|error))\b", re.I)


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
        ("capacity.decay_minutes", core._preference(assets, "capacity.decay_minutes"),
         lambda v: type(v) is int and 0 < v <= 10080, "positive minutes up to 10080"),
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


def state(core, assets, catalog, path, now, *, strict=False, rows=None):
    result = {}
    ordered = []
    rows = core._sibling_module("orch_selection_history").ranking_rows(core, path) if rows is None else rows
    first = next((i for i, (_, row) in enumerate(rows) if row.get("event") == "capacity"), None)
    if first is None:
        return result
    for pos, row in rows:
        if row.get("event") not in ("capacity", "complete", "capacity-success"):
            continue
        if not isinstance(row.get("provider"), str) or not isinstance(row.get("model"), str):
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
        elif row.get("event") in ("complete", "capacity-success") and row.get("outcome") in ("ok", "rework"):
            result.pop(key, None)
    return result


def record_capacity(core, path, assets, catalog, provider, model, now, run_id=None):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with core._ledger._file_lock(os.path.realpath(path) + ".lock"):
        key = identity(core, assets, catalog, provider, model)
        rows = core._sibling_module("orch_selection_history").ranking_rows(core, path)
        if run_id:
            for _, existing in rows:
                if (existing.get("event") == "capacity" and existing.get("run_id") == run_id
                        and identity(core, assets, catalog, existing.get("provider", ""), existing.get("model", "")) == key):
                    return core.parse_time(existing.get("until"), now)
        previous = state(core, assets, catalog, path, now, strict=True).get(key, {})
        durations = steps(core, assets)
        prior_step = previous.get("step", -1)
        prior_step = prior_step if type(prior_step) is int and prior_step >= 0 else -1
        prior_ts = core.parse_time(previous.get("ts"), now)
        prior_until = core.parse_time(previous.get("until"), now)
        decay = core._preference(assets, "capacity.decay_minutes")
        decay = decay if type(decay) is int and 0 < decay <= 10080 else 60
        if prior_ts and now - prior_ts > timedelta(minutes=decay):
            prior_step = -1
        if prior_until and prior_until > now:
            index, until = prior_step, prior_until
        else:
            index = min(prior_step + 1, len(durations) - 1)
            until = now + timedelta(minutes=durations[index])
        row = {"event": "capacity", "ts": now.isoformat(timespec="seconds"), "provider": provider,
               "model": model, "step": index, "until": until.isoformat(timespec="seconds")}
        if run_id:
            row["run_id"] = run_id
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, separators=(",", ":")) + "\n")
    return until


def overlay(core, assets, catalog, path, now, rows=None):
    active = state(core, assets, catalog, path, now, rows=rows)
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
