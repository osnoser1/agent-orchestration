"""Approval targets, quota windows and expiry."""

from ast import literal_eval
from collections import Counter
from copy import copy
from datetime import timedelta


_RESET_JITTER = timedelta(seconds=60)


def _emergency_efforts(catalog):
    return set((catalog or {}).get("emergency_efforts", ["max", "ultra"]))


def _timestamp(core, value, field):
    stamp = value[:-1] + "+00:00" if isinstance(value, str) and value.endswith("Z") else value
    try:
        parsed = core.datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        parsed = None
    if parsed is None or parsed.tzinfo is None:
        raise ValueError(f"{field} must be an ISO 8601 timestamp with offset")
    return parsed


def _valid_percent(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= 100


def _scope_key(core, value):
    # Persisted scope keys use repr((provider ID, group name, window key)).
    try:
        key = literal_eval(value) if isinstance(value, str) and len(value) <= 4096 else None
    except (SyntaxError, TypeError, ValueError, RecursionError):
        key = None
    if (not isinstance(key, tuple) or len(key) != 3 or repr(key) != value
            or not isinstance(key[0], str) or not core.POOL_ID.fullmatch(key[0])
            or not (key[1] is None or isinstance(key[1], str))
            or not (isinstance(key[2], str) or type(key[2]) is int and key[2] > 0)):
        raise ValueError("invalid bound scope")
    return key


def _validate_binding(core, bound):
    if not isinstance(bound, list) or not bound:
        raise ValueError("bound must contain probe readings")
    seen = set()
    for row in bound:
        if (not isinstance(row, dict) or row.keys() - {"scope", "resets_at", "used_percent"}
                or len(row) < 2):
            raise ValueError("invalid bound reading")
        scope = _scope_key(core, row.get("scope"))
        if scope in seen:
            raise ValueError("duplicate bound scope")
        seen.add(scope)
        if "resets_at" in row:
            _timestamp(core, row["resets_at"], "bound.resets_at")
        if "used_percent" in row and not _valid_percent(row["used_percent"]):
            raise ValueError("invalid bound.used_percent")


def _validate_when(core, when):
    if not isinstance(when, dict):
        raise ValueError(f"when: expected a map, got {when!r}")
    choices = {"complexity": core.TIER, "risk": core.TIER["standard"], "role": core.VALID_ROLES}
    for field, value in when.items():
        if field == "min_headroom":
            if not _valid_percent(value):
                raise ValueError(f"when.{field}: expected a percent from 0 to 100, got {value!r}")
        elif field not in choices:
            raise ValueError(f"when.{field}: unknown condition with value {value!r}")
        elif not isinstance(value, list):
            raise ValueError(f"when.{field}: expected a list, got {value!r}")
        elif not value:
            raise ValueError(f"when.{field}: empty list")
        else:
            for item in value:
                if not isinstance(item, str) or item not in choices[field]:
                    raise ValueError(f"when.{field}: invalid value {item!r}; expected {'|'.join(choices[field])}")


def _parse_approval(core, entry, key, models, emergency_efforts):
    if isinstance(entry, dict):
        target, until = entry.get("target"), entry.get("until")
        allowed = {"target", "until", "when"}
        if "when" in entry:
            _validate_when(core, entry["when"])
        if key == "approved_fast":
            allowed.add("tier")
            if entry.get("tier", "fast") not in ("fast", "ultrafast"):
                raise ValueError("tier must be fast or ultrafast")
        if until == "next-reset":
            allowed.update(("bound", "backstop"))
            if "bound" in entry:
                try:
                    _validate_binding(core, entry["bound"])
                except ValueError as exc:
                    raise ValueError(f"invalid binding: {exc}") from exc
            if "backstop" in entry:
                _timestamp(core, entry["backstop"], "backstop")
        elif "until" in entry and not (isinstance(until, str) and core.APPROVAL_RESET.fullmatch(until)):
            until = _timestamp(core, until, "until")
        if extra := entry.keys() - allowed:
            raise ValueError("unknown field(s) " + ", ".join(sorted(extra)))
    else:
        target, until = entry, None
    if not isinstance(target, str):
        raise ValueError("expected a string target")
    if key == "approved_fast":
        if not core.POOL_ID.fullmatch(target):
            raise ValueError("expected a provider instance ID")
    else:
        mid, _, effort = target.rpartition("@")
        if not (target in models or (mid in models and effort in emergency_efforts)
                or (target.endswith(":*") and core.POOL_ID.fullmatch(target[:-2]))):
            raise ValueError("expected a catalog model-id, model-id@emergency-effort, or provider-id:*")
    return target, until


def _approval_lists(core, assets):
    return {
        "approved_emergency": core._preference(assets, "approved_emergency", []),
        "approved_fast": core._preference(assets, "approved_fast", []),
    }


def _approval_entries(core, catalog, key, entries, *, assets=None):
    if not isinstance(entries, list):
        yield None, None, None, "must be a list of targets or maps with target and optional until and when"
        return
    if not entries:
        return
    models = {m["id"]: m for m in (catalog or {}).get("models") or [] if isinstance(m, dict) and m.get("id")}
    emergency = _emergency_efforts(catalog)
    for entry in entries:
        try:
            target, until = _parse_approval(core, entry, key, models, emergency)
        except ValueError as exc:
            yield entry, None, None, f"invalid {entry!r} ({exc})"
            continue
        model = models.get(target.rsplit("@", 1)[0]) if key == "approved_emergency" else None
        if assets is not None and until == "next-reset" and "bound" in entry:
            scopes = {row["scope"] for row in entry["bound"]}
            if scopes.isdisjoint(repr(scope) for scope, _ in _reading_samples(core, assets, target, model)):
                yield entry, None, None, f"invalid {target!r} (invalid binding: no matching quota scope)"
                continue
        yield entry, target, until, model


def _approval_scopes(core, assets, target, model):
    for _, scope in _approval_scope_pairs(core, assets, target, model):
        yield scope


def _approval_scope_pairs(core, assets, target, model):
    for pool in (assets or {}).get("providers") or []:
        if not isinstance(pool, dict):
            continue
        groups = [g for g in pool.get("groups") or [] if isinstance(g, dict) and not g.get("unprobed") and not core._is_lock_carrier(g)]
        if model is None:
            if pool.get("id") == core._pool_id(assets, target.removesuffix(":*")):
                yield pool, pool
                for group in groups:
                    yield pool, group
            continue
        group = core.model_group(pool, model["id"], model)
        if group is not None and not core._is_lock_carrier(group):
            yield pool, group
            if not core.partitions_quota(pool):
                yield pool, pool
        elif not core.partitions_quota(pool) and core._provider_inferred_family(pool) in (None, model.get("family")):
            yield pool, pool


def _approval_window_key(core, window):
    return core._window_seconds(window, None) or core._window_label(window)


def _approval_samples(core, assets, target, model):
    for scope in _approval_scopes(core, assets, target, model):
        yield scope
        yield from core._sampled_windows(scope)


def _known_approval_window(core, assets, target, model, window):
    if core._window_label(window) in {*core._WINDOW_ALIAS.values(), *core.WINDOW_DURATIONS.values(), "monthly"}:
        return True
    key = _approval_window_key(core, window)
    return any(_approval_window_key(core, sample.get("window")) == key for sample in _approval_samples(core, assets, target, model))


def _approval_reset(core, assets, target, model, window, now):
    """Find the next observed reset of a grant that probe has yet to bind."""
    label = _approval_window_key(core, window)
    return min(
        (dt for sample in _approval_samples(core, assets, target, model)
         if (not label or _approval_window_key(core, sample.get("window")) == label)
         and (dt := core.parse_time(sample.get("resets_at"), now)) is not None and dt > now),
        default=None,
    )


def _reading_samples(core, assets, target, model, observed=None):
    for pool, scope in _approval_scope_pairs(core, assets, target, model):
        if observed is not None and pool.get("id") not in observed:
            continue
        if scope is pool and core.partitions_quota(pool):
            continue  # The provider summary can switch between groups.
        group = scope.get("name") if scope is not pool else None
        samples = [(_approval_window_key(core, sample.get("window")), sample)
                   for sample in core._sampled_windows(scope) or [scope] if not sample.get("informational")]
        counts = Counter(key for key, _ in samples)
        for key, sample in samples:
            # Keep aliases interchangeable unless the provider reports both at once.
            window = str(sample.get("window") or "") if counts[key] > 1 else key
            yield (pool.get("id"), group, window), sample


def _reset_readings(core, assets, target, model, now, observed):
    for scope, sample in _reading_samples(core, assets, target, model, observed):
        row = {"scope": repr(scope)}
        if (reset := core.parse_time(sample.get("resets_at"), now)) is not None:
            row["resets_at"] = reset.isoformat()
        if _valid_percent(sample.get("used_percent")):
            row["used_percent"] = sample["used_percent"]
        if len(row) > 1:
            yield row


def _reset_margin(core, assets):
    margin = core._preference(assets, "approvals.reset_drop_margin", 20)
    return margin if _valid_percent(margin) and margin > 0 else None


def _window_reset(core, old, current, now, margin):
    deadline = core.parse_time(old.get("resets_at"), now)
    if current is None:
        return deadline is not None and now >= deadline
    reset = core.parse_time(current.get("resets_at"), now)
    if deadline and reset and reset - deadline > _RESET_JITTER:
        return True
    drop = old["used_percent"] - current["used_percent"] if "used_percent" in old and "used_percent" in current else 0
    if deadline and now >= deadline and (reset is None or drop > 0):
        return True
    return margin is not None and drop >= margin


def _observed_reset(core, bound, readings, observed, now, margin):
    current = {_scope_key(core, row["scope"]): row for row in readings}
    baseline = {_scope_key(core, row["scope"]): row for row in bound}
    if current and baseline.keys().isdisjoint(current):
        return True
    for pool in {key[0] for key in baseline}:
        if pool not in observed:
            continue
        keys = {key for key in baseline if key[0] == pool}
        if keys.isdisjoint(current):
            return True  # No surviving scope can attest to this grant.
        for key in keys:
            old = baseline[key]
            if _window_reset(core, old, current.get(key), now, margin):
                return True
            deadline = core.parse_time(old.get("resets_at"), now)
            if deadline and now >= deadline and (pool, key[1], "reset") in current:
                return True
    return False


def _refresh_next_reset(core, assets, entry, target, model, now, bind, observed):
    if "backstop" in entry and now >= _timestamp(core, entry["backstop"], "backstop"):
        return None, f"advisory: grant {target} ended at backstop {entry['backstop']}"
    if not bind:
        return entry, None
    readings = list(_reset_readings(core, assets, target, model, now, observed))
    if "bound" not in entry:
        return ({**entry, "bound": readings} if readings else entry), None
    if observed is None:
        observed = {pool.get("id") for pool, _ in _approval_scope_pairs(core, assets, target, model)}
    if _observed_reset(core, entry["bound"], readings, observed, now, _reset_margin(core, assets)):
        return None, f"advisory: grant {target} ended at observed reset {now.isoformat(timespec='seconds')}"
    return entry, None


def _approval_context(core, assets, *, role, complexity, risk, notes=None, historical_usage=None):
    if not any(isinstance(entry, dict) and "when" in entry
               for entries in _approval_lists(core, assets).values() if isinstance(entries, list)
               for entry in entries):
        return assets
    scoped = copy(assets) if hasattr(assets, "canonical_provider") else core._harness_config().effective_assets(assets, None)
    scoped.approval_context = {"role": role, "complexity": complexity, "risk": risk}
    scoped.approval_notes = notes
    scoped.historical_usage = historical_usage
    return scoped


def _grant_mismatch(core, assets, when, provider, allow_unknown_context):
    context = getattr(assets, "approval_context", {})
    for field in ("complexity", "risk", "role"):
        value = context.get(field)
        if field in when and value not in when[field] and not (value is None and allow_unknown_context):
            return f"{field} {value or 'unknown'} not in [{', '.join(when[field])}]"
    if "min_headroom" in when:
        minimum = when["min_headroom"]
        historical_usage = getattr(assets, "historical_usage", None)
        if historical_usage is not None:
            tightest = historical_usage(core._pool_id(assets, provider))
            if tightest is None and allow_unknown_context:
                return None
        else:
            pool = core._provider_config(assets, provider)
            readings = _reading_samples(core, assets, f"{pool['id']}:*", None) if pool else ()
            used = [sample.get("used_percent") for _, sample in readings]
            tightest = max(used) if used and all(map(_valid_percent, used)) else None
        if tightest is None:
            return f"min_headroom {minimum:g}% requires known quota usage"
        if tightest + minimum > 100:
            return f"min_headroom {100 - tightest:g}% below {minimum:g}%"
    return None


def _active_grants(core, catalog, assets, key, now, *, provider=None, matches=None, allow_unknown_context=False):
    entries = _approval_lists(core, assets)[key]
    for entry, target, until, _ in _approval_entries(core, catalog, key, entries, assets=assets):
        if target is None or (matches is not None and not matches(target)):
            continue
        if until == "next-reset":
            if now is None or "bound" not in entry or _reset_margin(core, assets) is None:
                continue
            if "backstop" in entry and now >= _timestamp(core, entry["backstop"], "backstop"):
                continue
        elif until is not None and not (now is not None and isinstance(until, core.datetime) and now < until):
            continue
        when = core._map(entry).get("when", {})
        if reason := _grant_mismatch(core, assets, when, provider, allow_unknown_context):
            if (notes := getattr(assets, "approval_notes", None)) is not None:
                notes[f"note: grant for {target} skipped: {reason}"] = None
            continue
        yield target, core._map(entry).get("tier", "fast")


def _active_approvals(core, catalog, assets, key, now, **scope):
    return {target for target, _ in _active_grants(core, catalog, assets, key, now, **scope)}
