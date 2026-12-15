"""Model-scoped transient capacity cooldowns, derived from the decision ledger."""

import copy
import re
from datetime import timedelta

DEFAULT_PATTERNS = ("at capacity", "overloaded", "temporarily unavailable", "service unavailable", "high load")
_STATE_EVENTS = ("capacity", "complete", "capacity-success")
QUOTA = re.compile(r"(?<![A-Za-z0-9])(?:usage[ _-]+limits?|weekly[ _-]+limits?|quotas?|rate[ _-]?limits?|\d+[ -]hour[ -]+limits?)(?![A-Za-z0-9])", re.I)
BARE_HTTP = re.compile(r"^\s*(?:503|529)(?:\s+service\s+unavailable)?\s*$", re.I)
HTTP = re.compile(r"\b(?:(?:http(?:/\d(?:\.\d)?)?|status|error)(?:[ _:-]*code)?[ _:=/-]*(?:503|529)|(?:503|529)[ _:=/-]*(?:http|status|error))\b", re.I)


def is_capacity(core, assets, message):
    if QUOTA.search(message):
        return False
    extra = core._preference(assets, "capacity.patterns")
    patterns = [*DEFAULT_PATTERNS, *(x for x in extra if isinstance(x, str) and x.strip())] if isinstance(extra, list) else DEFAULT_PATTERNS
    return bool(BARE_HTTP.search(message) or HTTP.search(message) or any(p.casefold() in message.casefold() for p in patterns))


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


def identity(core, assets, catalog, provider, model, resolve=None):
    provider = core._pool_id(assets, provider)
    raw = model.partition(":")[2] if ":" in model else model
    resolved, ambiguous = (resolve or core._catalog_model_resolver(catalog))(raw)
    return core.norm(provider), core.norm(resolved["id"] if resolved and not ambiguous else raw)


def _live_capacity(core, assets, catalog, rows, now, resolver):
    capacities = [(pos, row, core.parse_time(row.get("ts"), now), core.parse_time(row.get("until"), now))
                  for pos, row in rows if row.get("event") == "capacity"]
    if not any(ts and ts <= now and until and until > now for _, _, ts, until in capacities):
        return {}
    resolve = core._catalog_model_resolver(catalog)
    if resolver is not None:
        resolver.append(resolve)
    latest = {}
    identities = {}

    def model_key(provider, model):
        pair = (provider, model)
        if pair not in identities:
            identities[pair] = identity(core, assets, catalog, provider, model, resolve=resolve)
        return identities[pair]

    for pos, row, ts, until in capacities:
        provider, model = row.get("provider"), row.get("model")
        if not ts or ts > now or not isinstance(provider, str) or not isinstance(model, str):
            continue
        key = model_key(provider, model)
        if key not in latest or (ts, pos) > latest[key][:2]:
            latest[key] = (ts, pos, until, row)
    live = {key: value for key, value in latest.items() if value[2] and value[2] > now}
    if not live:
        return {}
    spellings = {}
    for (provider, _), (_, _, _, row) in live.items():
        model, _ = resolve(row["model"])
        spellings.setdefault(provider, set()).update(core._model_keys(row["model"], model))
    first = next(i for i, (_, row) in enumerate(rows) if row.get("event") == "capacity")
    # A late-appended event can precede an earlier row in time: inspect the prefix too.
    for pos, row in (*rows[first:], *rows[:first]):
        if row.get("event") not in ("complete", "capacity-success") or row.get("outcome") not in ("ok", "rework"):
            continue
        provider, model = row.get("provider"), row.get("model")
        if not isinstance(provider, str) or not isinstance(model, str):
            continue
        pool = core.norm(core._pool_id(assets, provider))
        keys = spellings.get(pool)
        head = model.partition(":")[2] if ":" in model else model
        candidates = (head, *(head[i + 1:] for i, c in enumerate(head) if c == "/"))
        if not keys or not any(core.norm(candidate) in keys for candidate in candidates):
            continue
        key = model_key(provider, model)
        ts = core.parse_time(row.get("ts"), now)
        if key in live and ts and ts <= now and (ts, pos) >= live[key][:2]:
            del live[key]
    return {key: value[3] for key, value in live.items()}


def state(core, assets, catalog, path, now, *, strict=False, rows=None, active_only=False, resolver=None):
    result = {}
    ordered = []
    if rows is None:
        if strict:
            rows = [(pos, row) for pos, row in core._ledger.backend(path).iter_entries(strict=True)
                    if row.get("event") in _STATE_EVENTS]
        else:
            rows = core._sibling_module("orch_selection_history").ranking_rows(core, path)
    if active_only:
        return _live_capacity(core, assets, catalog, rows, now, resolver)
    if not any(row.get("event") == "capacity" for _, row in rows):
        return result
    resolve = core._catalog_model_resolver(catalog)
    if resolver is not None:
        resolver.append(resolve)
    identities = {}
    for pos, row in rows:
        if row.get("event") not in _STATE_EVENTS:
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
        raw = (provider, model)
        if raw not in identities:
            identities[raw] = identity(core, assets, catalog, provider, model, resolve=resolve)
        key = identities[raw]
        previous = result.get(key)
        prior_ts = core.parse_time(previous.get("ts"), now) if previous else None
        if prior_ts and ts < prior_ts:
            continue
        if row.get("event") == "capacity":
            result[key] = row
        elif row.get("event") in ("complete", "capacity-success") and row.get("outcome") in ("ok", "rework"):
            result.pop(key, None)
    return result


def record_capacity(core, path, assets, catalog, provider, model, now, run_id=None, *, signal=None):
    store = core._ledger.backend(path)

    def prepare():
        key = identity(core, assets, catalog, provider, model)
        rows = list(store.iter_decisions())
        if run_id:
            for _, existing in rows:
                if (existing.get("event") == "capacity" and core._runs.same(existing.get("run_id"), run_id)
                        and identity(core, assets, catalog, existing.get("provider", ""), existing.get("model", "")) == key):
                    until = core.parse_time(existing.get("until"), now)
                    if until and until > now:
                        return [], until
        previous = state(core, assets, catalog, path, now, rows=rows).get(key, {})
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
        return [item for item in (row, signal) if item], until

    return store.commit(False, prepare, decisions_only=True, paired=bool(signal),
                        invalidates=lambda row: row.get("event") in _STATE_EVENTS)


def overlay(core, assets, catalog, path, now, rows=None):
    resolver = []
    active = state(core, assets, catalog, path, now, rows=rows, active_only=True, resolver=resolver)
    if not active:
        return assets
    assets = copy.deepcopy(assets) if assets is not None else {"providers": []}
    resolve = resolver[0]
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
