"""Approval targets, quota windows and expiry."""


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


def _validate_binding(core, bound):
    if not isinstance(bound, list) or not bound:
        raise ValueError("bound must contain probe readings")
    for row in bound:
        if (not isinstance(row, dict) or row.keys() - {"scope", "resets_at", "used_percent"}
                or not isinstance(row.get("scope"), str) or not row["scope"] or len(row) < 2):
            raise ValueError("invalid bound reading; remove bound and run orch.py probe")
        if "resets_at" in row:
            _timestamp(core, row["resets_at"], "bound.resets_at")
        if "used_percent" in row and not _valid_percent(row["used_percent"]):
            raise ValueError("invalid bound.used_percent")


def _parse_approval(core, entry, key, models, emergency_efforts):
    if isinstance(entry, dict):
        target, until = entry.get("target"), entry.get("until")
        allowed = {"target", "until"}
        if key == "approved_fast":
            allowed.add("tier")
            if entry.get("tier", "fast") not in ("fast", "ultrafast"):
                raise ValueError("tier must be fast or ultrafast")
        if until == "next-reset":
            allowed.update(("bound", "backstop"))
            if "bound" in entry:
                _validate_binding(core, entry["bound"])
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


def _approval_entries(core, catalog, key, entries):
    if not isinstance(entries, list):
        yield None, None, None, "must be a list of targets or maps with target and optional until"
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
        yield entry, target, until, model


def _approval_scopes(core, assets, target, model):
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
    for _, scope in _approval_scopes(core, assets, target, model):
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


def _reset_readings(core, assets, target, model, now, observed):
    for pool, scope in _approval_scopes(core, assets, target, model):
        if observed is not None and pool.get("id") not in observed:
            continue
        if scope is pool and core.partitions_quota(pool):
            continue  # The provider summary can switch between groups.
        for sample in core._sampled_windows(scope) or [scope]:
            window = _approval_window_key(core, sample.get("window"))
            group = scope.get("name") if scope is not pool else None
            row = {"scope": repr((pool.get("id"), group, window))}
            if (reset := core.parse_time(sample.get("resets_at"), now)) is not None:
                row["resets_at"] = reset.isoformat()
            if _valid_percent(sample.get("used_percent")):
                row["used_percent"] = sample["used_percent"]
            if len(row) > 1:
                yield row


def _reset_margin(core, assets):
    margin = core._preference(assets, "approvals.reset_drop_margin", 20)
    return margin if _valid_percent(margin) and margin > 0 else None


def _refresh_next_reset(core, assets, entry, target, model, now, bind, observed):
    if "backstop" in entry and now >= _timestamp(core, entry["backstop"], "backstop"):
        return None, f"advisory: grant {target} ended at backstop {entry['backstop']}"
    if not bind:
        return entry, None
    readings = list(_reset_readings(core, assets, target, model, now, observed))
    if "bound" not in entry:
        return ({**entry, "bound": readings} if readings else entry), None
    baseline = {row["scope"]: row for row in entry["bound"]}
    margin = _reset_margin(core, assets)
    for row in readings:
        old = baseline.get(row["scope"], {})
        moved = ("resets_at" in old and "resets_at" in row
                 and core.parse_time(row["resets_at"], now) > core.parse_time(old["resets_at"], now))
        dropped = ("used_percent" in old and "used_percent" in row and margin is not None
                   and old["used_percent"] - row["used_percent"] >= margin)
        if moved or dropped:
            return None, f"advisory: grant {target} ended at observed reset {now.isoformat(timespec='seconds')}"
    return entry, None


def _active_grants(core, catalog, assets, key, now):
    for entry, target, until, _ in _approval_entries(core, catalog, key, _approval_lists(core, assets)[key]):
        if target is None:
            continue
        if until == "next-reset":
            if now is None or "bound" not in entry or _reset_margin(core, assets) is None:
                continue
            if "backstop" in entry and now >= _timestamp(core, entry["backstop"], "backstop"):
                continue
        elif until is not None and not (now is not None and isinstance(until, core.datetime) and now < until):
            continue
        yield target, core._map(entry).get("tier", "fast")


def _active_approvals(core, catalog, assets, key, now):
    return {target for target, _ in _active_grants(core, catalog, assets, key, now)}
