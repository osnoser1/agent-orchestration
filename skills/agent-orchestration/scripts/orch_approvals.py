"""Approval targets, quota windows and expiry."""


def _emergency_efforts(catalog):
    return set((catalog or {}).get("emergency_efforts", ["max", "ultra"]))


def _parse_approval(core, entry, key, models, emergency_efforts):
    if isinstance(entry, dict):
        extra = entry.keys() - {"target", "until"}
        if extra:
            raise ValueError("unknown field(s) " + ", ".join(sorted(extra)))
        target, until = entry.get("target"), entry.get("until")
        if "until" in entry and not (isinstance(until, str) and core.APPROVAL_RESET.fullmatch(until)):
            stamp = until[:-1] + "+00:00" if isinstance(until, str) and until.endswith("Z") else until
            try:
                until = core.datetime.fromisoformat(stamp)
            except (TypeError, ValueError):
                until = None
            if until is None or until.tzinfo is None:
                raise ValueError("until must be an ISO 8601 timestamp with offset, reset, or reset:<window>")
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
                yield pool
                yield from groups
            continue
        group = core.model_group(pool, model["id"], model)
        if group is not None and not core._is_lock_carrier(group):
            yield group
            if not core.partitions_quota(pool):
                yield pool
        elif not core.partitions_quota(pool) and core._provider_inferred_family(pool) in (None, model.get("family")):
            yield pool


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


def _active_approvals(core, catalog, assets, key, now):
    # Probe must persist a reset deadline before a grant can authorize dispatch.
    return {
        target for _, target, until, _ in _approval_entries(core, catalog, key, _approval_lists(core, assets)[key])
        if target is not None and (until is None or now is not None and isinstance(until, core.datetime) and now < until)
    }
