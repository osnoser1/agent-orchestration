"""Quota windows and eligibility for dispatch offers."""

import re
from datetime import timedelta


PACE_MIN_USED = 25


PACE_MARGIN = 1.5


SHORT_RESET_WAIT = timedelta(minutes=90)


WINDOW_RESET_TOLERANCE = timedelta(minutes=2)


STATUS_RANK = {"ok": 0, "low": 1, "exhausted": 2}


_WINDOW_ALIAS = {"weekly": "7d", "seven_day": "7d", "five_hour": "5h", "5h": "5h", "7d": "7d"}


WINDOW_DURATIONS = {"session": "5h", "daily": "1d"}


def _window_label(label):
    label = str(label or "").strip().lower()
    return _WINDOW_ALIAS.get(label, WINDOW_DURATIONS.get(label, label))


def _window_seconds(label, reset):
    label = _window_label(label)
    if label == "monthly":
        if reset is None or (reset.year == 1 and reset.month == 1):
            return None
        previous = reset.replace(day=1) - timedelta(days=1)
        start = previous.replace(day=min(reset.day, previous.day))
        return reset.timestamp() - start.timestamp()
    match = re.fullmatch(r"([1-9][0-9]{0,5})([mhdw])", label)
    if not match:
        return None
    count, unit = match.groups()
    return int(count) * {"m": 60, "h": 3600, "d": 86400, "w": 604800}[unit]


def _sampled_windows(scope):
    windows = scope.get("windows")
    return [w for w in windows if isinstance(w, dict)] if isinstance(windows, list) else []


def _window_active(core, window, now):
    reset = core.parse_time(window.get("resets_at"), now)
    return reset is None or reset > now


def _window_usage(window):
    used = window.get("used_percent")
    return used if isinstance(used, (float, int)) and not isinstance(used, bool) and 0 <= used <= 100 else None


def _window_at_reset(core, windows, reset, now, relative_lag_minutes=None):
    if reset is None or reset <= now:
        return None
    if relative_lag_minutes:
        matches = [
            window for window in windows
            if (recorded := core.parse_time(window.get("resets_at"), now)) is not None and recorded > now
            and -relative_lag_minutes * 60 <= (recorded - reset).total_seconds() <= WINDOW_RESET_TOLERANCE.total_seconds()
        ]
        return matches[0] if len(matches) == 1 else None
    closest, closest_gap = None, WINDOW_RESET_TOLERANCE
    for window in windows:
        recorded = core.parse_time(window.get("resets_at"), now)
        if recorded is None or recorded <= now:
            continue
        gap = abs(recorded - reset)
        if gap < closest_gap or (closest is None and gap == closest_gap):
            closest, closest_gap = window, gap
    return closest


def _confirm_exhausted_window(core, scope, reset, now, relative_lag_minutes):
    windows = _sampled_windows(scope)
    recorded = windows or ([scope] if scope.get("window") else [])
    matched = _window_at_reset(core, recorded, reset, now, relative_lag_minutes)
    if matched is None:
        return None, reset
    matched["status"] = "exhausted"
    if relative_lag_minutes is not None:
        reset = core.parse_time(matched["resets_at"], now)
    return windows, reset


def _scope_exhausted_until(core, scope, now):
    windows = [w for w in _sampled_windows(scope) if w.get("status") == "exhausted"]
    resets = [core.parse_time(w.get("resets_at"), now) for w in windows]
    if None in resets:
        return None
    lock = core.parse_time(scope.get("exhausted_until") or (None if windows else scope.get("resets_at")), now)
    return max(resets + ([lock] if lock else []), default=None)


def _scope_state(core, scope, now):
    st = scope.get("status", "ok")
    if st == "exhausted":
        until = _scope_exhausted_until(core, scope, now)
        if until and until <= now:
            low = any(w.get("status") == "low" and _window_active(core, w, now) for w in _sampled_windows(scope))
            return ("low" if low else "ok"), True
    return st, False


def provider_next_reset(core, p, now):
    if not p:
        return None
    if core.model_policy(p) == "ending" and p.get("renews"):
        dt = core.parse_cadence_or_time(p.get("renews"), now)
        if dt and dt > now:
            return dt
    times = []
    for k in ("resets_at", "resets", "renews"):
        dt = core.parse_cadence_or_time(p.get(k), now)
        if dt and dt > now:
            times.append(dt)
    return min(times) if times else None


def provider_state(core, assets, pid, now):
    p = core._provider_config(assets, pid)
    st, expired = _scope_state(core, p, now)
    return p, st, expired


def partitions_quota(core, p):
    """True when the provider's groups split one account into separate pools (Antigravity probe groups).

    Other providers' groups are per-model caps layered on the account-level status
    (seeded by `exhaust --model`), so provider status stays independent of them.
    """
    p = p or {}
    if ((core._infer_probe(p) or {}).get("kind")) == "antigravity":
        return True
    return any(isinstance(g, dict) and (g.get("window") or _sampled_windows(g)) for g in (p.get("groups") or []))


def group_state(core, g, now):
    return _scope_state(core, g, now)


def model_lock(core, g, mid, model_obj, now):
    """`(until, expired)` of the model's own lock in group `g` (`exhaust` on an "individual quota" message), else None."""
    locks = (g or {}).get("exhausted_models")
    if not isinstance(locks, dict):
        return None
    keys = core._model_keys(mid, model_obj)
    matches = [core.parse_time(v, now) for k, v in locks.items() if core.norm(k) in keys]
    if not matches:
        return None
    valid = [dt for dt in matches if dt is not None]
    until = max(valid) if valid else None
    return until, until is None or until <= now


def _is_lock_carrier(g):
    """A group entry holding only individual-quota locks (no pool data): seeded by `exhaust`, kept by `probe`, never a pool."""
    return isinstance(g, dict) and bool(g.get("exhausted_models")) and not any(
        k in g for k in ("status", "used_percent", "window", "windows", "exhausted_until", "resets_at"))


def _locked(core, g, mid, model_obj, now):
    """The unexpired individual lock's end time, else None."""
    lock = model_lock(core, g, mid, model_obj, now) if g is not None else None
    return lock[0] if lock and not lock[1] else None


def candidate_next_reset(core, p, g, now):
    if not p:
        return None
    if core.model_policy(p, group=g) == "ending" and p.get("renews"):
        dt = core.parse_cadence_or_time(p.get("renews"), now)
        if dt and dt > now:
            return dt
    if g is None:
        return provider_next_reset(core, p, now)
    times = []
    for val in (g.get("resets_at"), p.get("resets"), p.get("renews")):
        dt = core.parse_cadence_or_time(val, now)
        if dt and dt > now:
            times.append(dt)
    return min(times) if times else None


def _pacing_windows(core, p, g):
    scopes = (g,) if g and partitions_quota(core, p) and not _sampled_windows(p) else (p, g)
    for scope in filter(None, scopes):
        for window in _sampled_windows(scope) or [scope]:
            if not window.get("informational"):
                yield scope, window


def _quota_pace(core, p, g, now):
    if p.get("manual_reset") is True:
        return None, None
    over_pace = []
    complete = False
    for scope, w in _pacing_windows(core, p, g):
        used = _window_usage(w)
        label = w.get("window")
        reset = core.parse_time(w.get("resets_at"), now)
        duration = _window_seconds(label, reset)
        observed = core.parse_time(w.get("observed_at", scope.get("observed_at")), now)
        if not duration or not reset or not observed or used is None:
            continue
        remaining = reset.timestamp() - now.timestamp()
        window_start = reset.timestamp() - duration
        if remaining <= 0 or not window_start <= observed.timestamp() <= now.timestamp():
            continue
        complete = True
        elapsed = 100 * (duration - remaining) / duration
        excess = used - PACE_MARGIN * elapsed
        if used >= PACE_MIN_USED and excess > 0:
            over_pace.append((excess, f"over pace: {core._fmt_pct(used)}% used, {elapsed:.0f}% of {label} elapsed"))
    if over_pace:
        return max(over_pace)[1], None
    if not complete and (p or g):
        return None, "pace unavailable"
    return None, None


def _known_window_blocker(core, scope, now):
    windows = _sampled_windows(scope) or [scope]
    blocking = [w for w in windows if w.get("status") == "exhausted" and _window_active(core, w, now)]
    until = core.parse_time(scope.get("exhausted_until"), now)
    if until and until > now and core._is_error_exhaustion(scope):
        matched = _window_at_reset(core, windows, until, now)
        if scope.get("unparsed") or matched is None or matched not in blocking:
            return False
    for window in blocking:
        reset = core.parse_time(window.get("resets_at"), now)
        if not reset or not _window_seconds(window.get("window"), reset) or _window_usage(window) is None:
            return False
    return bool(blocking)


def _confirmed_short_blocker(core, scope, reset, now):
    return (core._is_error_exhaustion(scope) and not scope.get("unparsed")
            and core.parse_time(scope.get("exhausted_until"), now) == reset)


def _short_reset_target(core, catalog, assets, avail, meet, pick, tier, floor, now, *, ui=False, prefer_family=None,
                        implementer=None, allow_unknown_pace=False):
    """An equivalent tier-meeting spend-first offer whose current window limits clear soon."""
    family = core.review_family(pick["model"])
    unknown = allow_unknown_pace and len(meet) == 1 and pick["pace_missing"]
    if not meet or any(c["policy"] != "preserve" or core.review_family(c["model"]) != family for c in meet):
        return None
    if (ui and not core._model_matches_need(m=pick["model"], need="ui-ux-review")) or (prefer_family and not core._model_matches_need(m=pick["model"], need=prefer_family, emerg=pick.get("blocked_efforts"))):
        return None
    _, _, _, blocked = core.exhausted_tier_candidates(
        catalog=catalog, assets=assets, available=avail, tier=tier, floor=floor, now=now,
    )
    for c in blocked:
        reset, model = c["reset_dt"], c["model"]
        if core.review_family(model) != family or not reset or reset - now > SHORT_RESET_WAIT:
            continue
        if ui and not core._model_matches_need(m=model, need="ui-ux-review"):
            continue
        if implementer:
            review_policy = core._sibling_module("orch_review_policy")
            check = review_policy.independent if review_policy.independent(implementer, pick["model"]) else review_policy.fresh_context_eligible
            if not check(implementer, model):
                continue
        p, st, _ = provider_state(core, assets, c["provider"], now)
        g = core.model_group(p, model["id"], model)
        if p.get("manual_reset") is True or _locked(core, g, model["id"], model, now):
            continue
        scopes = []
        if g is not None and group_state(core, g, now)[0] == "exhausted":
            scopes.append(g)
        mirrors_group = scopes and partitions_quota(core, p) and not _sampled_windows(p) and not core._is_error_exhaustion(p)
        if st == "exhausted" and not mirrors_group:
            scopes.append(p)
        if (scopes and all(x["over_pace"] or x["pace_missing"] for x in meet)
                and all(_confirmed_short_blocker(core, scope, reset, now) for scope in scopes)):
            return {**c, "confirmed_short_reset": True}
        if (scopes and c["policy"] == "spend-first"
                and all(x["over_pace"] or unknown for x in meet)
                and all(_confirmed_short_blocker(core, scope, reset, now) or _known_window_blocker(core, scope, now) for scope in scopes)):
            return c
    return None


def _concrete_reset(core, now, *vals):
    """Earliest future concrete timestamp/date among `vals` (ignores rolling cadences like `5h` or `weekly`)."""
    dts = [dt for v in vals if (dt := core.parse_time(v, now)) and dt > now]
    return min(dts) if dts else None


def _cand_reset_dt(core, *, p, prov_st, g, mid, m, now, fail_on_low=False, allow_cadence=False):
    """When every binding limit on a candidate clears, or None when a reset is unknown."""
    gst = group_state(core, g, now)[0] if g is not None else "ok"
    dts = [u] if (u := _locked(core, g, mid, m, now)) else []
    p_vals = (p.get("exhausted_until"), p.get("resets_at"), p.get("resets"), p.get("renews"))
    if g is not None and gst == "exhausted":
        dt = _scope_exhausted_until(core, g, now)
        if not dt and not _sampled_windows(g):
            dt = candidate_next_reset(core, p, g, now) if allow_cadence else _concrete_reset(core, now, g.get("resets_at"), p.get("resets"), p.get("renews"))
        if dt and dt > now:
            dts.append(dt)
        elif not allow_cadence or _sampled_windows(g):
            return None
    if prov_st == "exhausted":
        dt = _scope_exhausted_until(core, p, now)
        if not dt and not _sampled_windows(p):
            dt = provider_next_reset(core, p, now) if allow_cadence else _concrete_reset(core, now, *p_vals)
        if dt and dt > now:
            dts.append(dt)
        elif _sampled_windows(p) or (not allow_cadence and not (g is not None and gst == "exhausted" and partitions_quota(core, p))):
            return None
    if not dts and fail_on_low and (prov_st == "low" or gst == "low"):
        dt = _concrete_reset(core, now, *([g.get("resets_at")] if g is not None else []), *p_vals)
        if dt and dt > now:
            dts.append(dt)
    return max(dts) if dts else None


def find_usable_in_available(core, *, catalog, assets, now, need, available, fail_on_low=False):
    if not need or not available:
        return []
    resolve = core._catalog_model_resolver(catalog)
    avoid = core._assets.model_avoid_match(assets, resolve)
    floors = {**core.FLOORS, **(core._preference(assets, "tier_floors") or {})}
    usable = []
    seen = set()

    def _add(label):
        if label not in seen:
            seen.add(label)
            usable.append(label)

    for pair in available:
        prov, _, mid = pair.partition(":")
        p, prov_st, _ = core.provider_state(assets, prov, now)
        m, _, _ = core._resolve_offer_model(resolve, mid, p)
        allowed, emerg = core._emergency_access(catalog, assets, m, prov, now)
        if not allowed or m.get("rating") == "unrated":
            continue
        blocked = ("exhausted", "low") if fail_on_low else ("exhausted",)
        if p.get("pay_per_use") or core.model_policy(p, mid, m, avoid=avoid) == "avoid" or prov_st in blocked:
            continue
        g = core.model_group(p, mid, m)
        real_g = g if isinstance(g, dict) and not core._is_lock_carrier(g) else None
        gname = real_g.get("name") if real_g is not None else None
        if not core._model_matches_need(m, core._pool_need(assets, need), floors=floors, emerg=core._sibling_module("orch_dispatch_candidates")._instance_blocked(core, p, emerg),
                                   provider_id=core._pool_id(assets, prov), group_name=gname):
            continue
        if g is not None:
            gst, _ = core.group_state(g, now)
            if gst in blocked or core._locked(g, mid, m, now):
                continue
            _add(f"{prov} ({real_g.get('name') or 'group'})" if real_g is not None else prov)
        else:
            _add(prov)

    return usable


def find_usable_in_assets(core, catalog, assets, now, need, fail_on_low=False):
    if not need:
        return []
    resolve = core._catalog_model_resolver(catalog)
    avoid = core._assets.model_avoid_match(assets, resolve)
    floors = {**core.FLOORS, **(core._preference(assets, "tier_floors") or {})}
    usable = []
    seen = set()

    def _add(label):
        if label not in seen:
            seen.add(label)
            usable.append(label)

    for p in (assets or {}).get("providers") or []:
        if not isinstance(p, dict) or not p.get("id"):
            continue
        if p.get("pay_per_use"):
            continue
        pid = p["id"]
        _, prov_st, _ = core.provider_state(assets, pid, now)
        blocked = ("exhausted", "low") if fail_on_low else ("exhausted",)
        if prov_st in blocked:
            continue
        groups = p.get("groups")
        real_groups = [g for g in groups if isinstance(g, dict) and not g.get("unprobed") and not core._is_lock_carrier(g)] if isinstance(groups, list) else []
        if real_groups and core.partitions_quota(p):
            for g in real_groups:
                if core.model_policy(p, group=g) == "avoid":
                    continue
                gst, _ = core.group_state(g, now)
                if gst in blocked:
                    continue
                for mid in g.get("models") or []:
                    m, _ = resolve(mid)
                    if core.model_policy(p, mid, m, g, avoid=avoid) == "avoid":
                        continue
                    allowed, emerg = core._emergency_access(catalog, assets, m, pid, now)
                    if (
                        allowed
                        and m.get("rating") != "unrated"
                        and not core._locked(g, mid, m, now)
                        and core._model_matches_need(
                            m, need, floors=floors, emerg=core._sibling_module("orch_dispatch_candidates")._instance_blocked(core, p, emerg), provider_id=pid, group_name=g.get("name")
                        )
                    ):
                        _add(f"{pid} ({g.get('name') or 'group'})")
                        break
        else:
            fam = core._provider_inferred_family(p)
            if fam:
                for m in (catalog or {}).get("models") or []:
                    allowed, emerg = core._emergency_access(catalog, assets, m, pid, now)
                    cap = core.model_group(p, m["id"], m)
                    if core.model_policy(p, m["id"], m, cap, avoid=avoid) == "avoid":
                        continue
                    if cap is not None and (core.group_state(cap, now)[0] in blocked or core._locked(cap, m["id"], m, now)):
                        continue
                    if (
                        str(m.get("family") or "").lower() == fam
                        and allowed
                        and m.get("rating") != "unrated"
                        and core._model_matches_need(
                            m,
                            need,
                            floors=floors,
                            emerg=core._sibling_module("orch_dispatch_candidates")._instance_blocked(core, p, emerg),
                            provider_id=pid,
                            group_name=cap.get("name") if cap is not None and not core._is_lock_carrier(cap) else None,
                        )
                    ):
                        _add(pid)
                        break

    return usable
