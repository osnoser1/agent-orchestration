"""Merge provider quota observations and report recoveries."""

import os, shutil, tempfile
from functools import partial


DEFAULT_QUOTA_SAMPLE_MIN_MINUTES = 15


def _probe_output(core):
    lines, policy_notices = [], []

    def emit(text, compact=True, short=None, *, policy_change=False):
        if policy_change:
            policy_notices.append(text)
        else:
            lines.append((text, compact, short))

    def report():
        for notice in policy_notices:
            print(notice)
        for text in core._capped([t if core._FULL or not short else short
                                  for t, compact, short in lines if core._FULL or compact]):
            print(text)

    return emit, report


def _probe_window_statuses(core, sample, low, exhausted, manual_reset):
    windows = [{**w, "status": "ok" if w.get("informational") else "exhausted" if w.get("status") == "exhausted" else core._quota_status(w["used_percent"], low, exhausted)} for w in core._sampled_windows(sample)]
    blocking = [w for w in windows if w["status"] == "exhausted"]
    # The last binding reset determines when the pool can resume. An unknown reset takes precedence.
    summary = max(blocking, key=lambda w: (not w.get("resets_at"), w.get("resets_at") or ""), default=sample)
    if manual_reset:
        for w in blocking:
            if not any(s.get("window") == w.get("window") and s.get("status") == "exhausted" for s in core._sampled_windows(sample)):
                w["status"] = "low"
    return summary, windows


def _summarize_groups(core, groups, now):
    def _sort_key(g):
        st_rank = core.STATUS_RANK.get(g.get("status", "ok"), 0)
        r_dt = core.parse_time(g.get("exhausted_until") or g.get("resets_at"), now)
        r_ts = r_dt.timestamp() if r_dt else float("inf")
        pct = float(g.get("used_percent") or 0)
        if st_rank == core.STATUS_RANK["exhausted"]:
            return (st_rank, r_ts, pct)
        return (st_rank, pct, r_ts)

    observed = [g for g in groups if not g.get("unprobed")]
    return min([g for g in observed if not core._is_lock_carrier(g)] or observed, key=_sort_key, default={})


def _is_error_exhaustion(entry):
    if not isinstance(entry, dict) or entry.get("status") != "exhausted":
        return False
    if not entry.get("exhausted_until"):
        return False
    return bool(
        entry.get("status_note")
        or entry.get("unparsed")
        or entry.get("exhausted_until") != entry.get("resets_at")
    )


def _scope_recovered_in_probe(core, prev, probed_status, probed_pct, probed_window, probed_resets_at, now):
    if probed_status == "exhausted":
        return False
    if probed_window == "reset" or float(probed_pct) == 0.0:
        return True
    prev_pct = prev.get("used_percent")
    if isinstance(prev_pct, (int, float)) and not isinstance(prev_pct, bool):
        if float(probed_pct) < float(prev_pct):
            return True
    prev_win = prev.get("window")
    prev_reset = core.parse_time(prev.get("resets_at"), now)
    new_reset = core.parse_time(probed_resets_at, now)
    if prev_win and prev_win == probed_window and prev_reset and new_reset and new_reset > prev_reset:
        return True
    return False


def _keep_error_exhaustion(core, prev, probed_status, probed_pct, probed_window, probed_resets_at, now):
    if not _is_error_exhaustion(prev):
        return False
    until = core.parse_time(prev.get("exhausted_until"), now)
    if not until or until <= now:
        return False
    return not _scope_recovered_in_probe(core, prev, probed_status, probed_pct, probed_window, probed_resets_at, now)


def probe(core, a):
    core._begin(a)
    ap = a.assets or core.def_assets()
    if os.path.exists(ap) or core._opt_bool(a, "init"):
        return core._probe(a, ap)
    print(f"[note] no assets file at {ap}: probing with defaults without saving (pass --init to create it)")
    tmp_dir = tempfile.mkdtemp(prefix="orch-probe-")
    try:
        return core._probe(a, os.path.join(tmp_dir, "assets.yaml"), cache_home=ap, unsaved=True)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _probe(core, a, ap, cache_home=None, unsaved=False):
    now = core.get_now(a.now)
    catalog_path = a.catalog or core.DEF_CATALOG
    catalog = core.load_catalog_with_local(catalog_path, ap) if os.path.exists(catalog_path) else {"models": []}
    existed = os.path.exists(ap)
    core.ensure_assets(ap, now)
    assets = core._assets_at(ap)
    providers = list(assets.get("providers") or [])

    # Seed defaults when probing against a brand-new empty assets file.
    if not existed and not providers:
        if os.path.isdir(os.path.expanduser(os.environ.get("CODEX_HOME") or "~/.codex")):
            providers.append({"id": "codex", "probe": {"kind": "codex"}})
        cdir = os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude"
        if os.path.isfile(os.path.expanduser(os.path.join(cdir, ".credentials.json"))):
            providers.append({"id": "claude", "probe": {"kind": "claude", "config_dir": cdir}})
        if shutil.which("agy"):
            providers.append({"id": "antigravity", "probe": {"kind": "antigravity"}})

    exposed = getattr(assets, "provider_ids", None)
    avail_text = core._opt_str(a, "available")
    if avail_text is not None:
        discovered = {core._pool_id(assets, pair.partition(":")[0]) for pair in avail_text.split(",") if ":" in pair}
        exposed = discovered if exposed is None else exposed & discovered
    if exposed is not None:
        providers = [p for p in providers if core._map(p).get("id") in exposed]
    elif core._CURRENT_HARNESS == "codex":
        providers = [p for p in providers if core._map(core._infer_probe(p)).get("kind") == "codex"]

    errors = [error for p in providers for error in core._assets_check._provider_group_value_errors(p)]
    if errors:
        for error in errors:
            print(f"error: {error}")
        core._action(f"correct the listed provider group fields in {ap}, then rerun probe")
        return 1

    low_arg = core._opt_num(a, "low_threshold")
    threshold = low_arg if low_arg is not None else core._preference(assets, "low_threshold", core.DEFAULT_LOW_THRESHOLD)
    ex_arg = core._opt_num(a, "exhausted_threshold")
    exhausted_threshold = (
        ex_arg if ex_arg is not None else core._preference(assets, "exhausted_threshold", core.DEFAULT_EXHAUSTED_THRESHOLD)
    )

    emit, report = _probe_output(core)
    tally = {}

    fast_defaults = list(core._fast_provider_defaults(catalog, assets))
    # Keep the expiry available to check and tick while the fast default is still configured.
    preserve_fast = {core._pool_id(assets, provider) for provider, *_ in fast_defaults}
    for line in core._refresh_approvals(ap, catalog, now, preserve_fast=preserve_fast):
        emit(line)

    # 1. Auto-clear expired exhausted entries (provider and group level) and persist them once per scope.
    _clear_expired_providers(core, providers, ap, now, emit)

    # 2. Run probes.
    target = core._pool_id(assets, a.provider) if a.provider else None
    targets = [p for p in providers if not target or p.get("id") == target]
    if target and not targets and (exposed is None or target in exposed):
        fallback = {"id": target}
        if core._CURRENT_HARNESS != "codex" or core._map(core._infer_probe(fallback)).get("kind") == "codex":
            targets = [fallback]

    worst, observed, samples = _sample_providers(
        core, a, targets=targets, assets=assets, now=now, ap=ap, cache_home=cache_home,
        catalog=catalog, threshold=threshold, exhausted_threshold=exhausted_threshold, emit=emit, tally=tally,
    )

    if samples and not unsaved and core._ledger_writes().may_write(a):
        ledger = core._opt_str(a, "ledger") or core.def_ledger(ap)
        fallback = DEFAULT_QUOTA_SAMPLE_MIN_MINUTES
        minutes = core._preference(assets, "ledger.quota_sample_min_minutes", fallback)
        try:
            core._ledger.append_quota_samples(
                core, ledger, samples, now, minutes if core._NONNEGATIVE_INT(minutes) else fallback,
            )
        except (OSError, UnicodeError):
            emit("advisory: quota history could not be saved; restore ledger access and rerun probe")

    for line in core._refresh_approvals(ap, catalog, now, bind_resets=True, preserve_fast=preserve_fast, observed=observed):
        emit(line)
    report()
    updated_assets = core._observe_followups(ap, core._assets_at(ap), now)
    avail_str = core._opt_str(a, "available")
    avail = [x.strip() for x in avail_str.split(",") if x.strip()] if avail_str else None
    holds = []
    n_due = (core.print_followups_status(catalog, updated_assets, now, available=avail, due_only=True, a=a, ap=ap, holds=holds)
             if avail or (core._CURRENT_HARNESS is None and avail_str is None) else 0)
    total = sum(tally.values())
    summary = ", ".join(f"{tally[k]} {k}" for k in ("ok", "low", "exhausted", "unverified") if tally.get(k))
    decision = (
        (f"probed {total} provider(s) ({summary}); " if total else "no provider was probed; ")
        + ("results not saved (no assets file): offer probe --init to the user, then run select" if unsaved else "run select to apply them")
        + (f"; {n_due} follow-up(s) due above" if n_due else "")
    )

    if holds:
        decision = "; ".join([*holds, *([decision] if n_due else [])])
    if restore_actions := core._fast_default_actions(catalog, updated_assets, now, fast_defaults):
        core._print_tier_actions(restore_actions, then=decision)
    else:
        core._action(decision)
    return worst


def _clear_expired_groups(core, groups, *, has_groups, ap, pid, now, emit):
    cleared_names = []
    for g in (groups if has_groups else []):
        if not isinstance(g, dict) or g.get("status") != "exhausted":
            continue
        g_status, g_expired = core.group_state(g, now)
        if g_expired:
            g["status"] = g_status
            g.pop("exhausted_until", None)
            g.pop("status_note", None)
            g.pop("unparsed", None)
            g_reset = core.parse_time(g.get("resets_at"), now)
            if g_reset and g_reset <= now:
                g.pop("resets_at", None)
            cleared_names.append(g.get("name") or "group")
    cleared_locks = []
    for g in list(groups if has_groups else []):
        locks = g.get("exhausted_models") if isinstance(g, dict) else None
        if isinstance(locks, dict) and locks:
            carrier = core._is_lock_carrier(g)
            live = {k: v for k, v in locks.items() if (core.parse_time(v, now) or now) > now}
            cleared_locks.extend(k for k in locks if k not in live)
            if live:
                g["exhausted_models"] = live
            else:
                g.pop("exhausted_models", None)
                if carrier:
                    if "policy" in g:
                        g["unprobed"] = True
                    else:
                        groups.remove(g)
    if cleared_locks:
        has_groups = bool(groups)
        core.edit_provider(ap, pid, {"groups": groups} if groups else {}, now=now, clear_keys=() if groups else ("groups",))
        for mid in cleared_locks:
            emit(f"{pid} ({mid}): expired individual lockout cleared -> ok")
    return cleared_names, has_groups


def _clear_expired_providers(core, providers, ap, now, emit):
    for p in providers:
        pid = p.get("id")
        if not pid:
            continue
        groups = p.get("groups")
        has_groups = isinstance(groups, list) and bool(groups)
        cleared_names, has_groups = _clear_expired_groups(
            core, groups, has_groups=has_groups, ap=ap, pid=pid, now=now, emit=emit,
        )

        p_status, p_expired = core._scope_state(p, now)
        # A provider lock that only mirrored an expiring group needs no separate recovery line.
        report_p = p_expired and (bool(p.get("status_note") or p.get("unparsed")) or not cleared_names)
        if has_groups and core.partitions_quota(p):
            # Provider status summarizes its groups; a live provider-level error lockout is kept until it expires.
            if cleared_names or p_expired:
                best = _summarize_groups(core, [g for g in groups if isinstance(g, dict)], now) or p
                keep_p_err = _is_error_exhaustion(p) and not p_expired
                fields = {"groups": groups}
                clear = []
                if keep_p_err:
                    st_after = "exhausted"
                else:
                    st_after = best.get("status", "ok")
                    clear.extend(["status_note", "unparsed"])
                    best_until = best.get("exhausted_until") or best.get("resets_at")
                    if st_after == "exhausted" and best_until:
                        fields["exhausted_until"] = best_until
                    else:
                        clear.append("exhausted_until")
                fields["status"] = st_after
                p_reset = core.parse_time(p.get("resets_at"), now)
                if p_reset and p_reset <= now:
                    clear.append("resets_at")
                core.edit_provider(ap, pid, fields, now=now, clear_keys=clear)
                p.update(fields)
                for ck in clear:
                    if ck not in fields:
                        p.pop(ck, None)
                if report_p:
                    emit(f"{pid}: expired lockout cleared -> {st_after}")
                for gname in cleared_names:
                    emit(f"{pid} ({gname}): expired lockout cleared -> ok")
            continue

        # Ungrouped account, or per-model cap groups layered on the account-level status.
        if cleared_names:
            core.edit_provider(ap, pid, {"groups": groups}, now=now)
            for gname in cleared_names:
                emit(f"{pid} ({gname}): expired lockout cleared -> ok")
        if p_expired:
            clear = ["exhausted_until", "status_note", "unparsed"]
            p_reset = core.parse_time(p.get("resets_at"), now)
            if p_reset and p_reset <= now:
                clear.append("resets_at")
            core.edit_provider(ap, pid, {"status": p_status}, now=now, clear_keys=clear)
            p["status"] = p_status
            for ck in clear:
                p.pop(ck, None)
            if report_p:
                emit(f"{pid}: expired lockout cleared -> {p_status}")


def _sample_providers(core, a, *, targets, assets, now, ap, cache_home, catalog, threshold, exhausted_threshold, emit, tally):
    worst = 0
    observed = set()
    samples = []
    probers = {"codex": core.probe_codex, "claude": core.probe_claude, "antigravity": core.probe_antigravity}
    for p in targets:
        pid = p.get("id")
        cfg = core._infer_probe(p)
        if not cfg:
            observed.add(pid)  # Manually recorded readings.
            continue
        kind = cfg.get("kind")
        fn = probers.get(kind)
        if not fn:
            emit(f"{pid}: unverified (unknown probe kind {kind})")
            tally["unverified"] = tally.get("unverified", 0) + 1
            continue
        if kind == "claude":
            ttl = core._preference(assets, "usage_cache_ttl_seconds")
            ttl = ttl if isinstance(ttl, (int, float)) and not isinstance(ttl, bool) and ttl >= 0 else core.USAGE_CACHE_TTL
            cache_dir = os.path.join(os.path.dirname(os.path.abspath(cache_home or ap)), "usage-cache")
            cfg = {**cfg, "_cache_dir": cache_dir, "_fresh": core._opt_bool(a, "fresh"), "_cache_ttl": ttl}
        result, err = fn(cfg, now, catalog) if kind == "antigravity" else fn(cfg, now)
        if err:
            emit(f"{pid}: {err}")
            tally["unverified"] = tally.get("unverified", 0) + 1
            continue

        observed.add(pid)
        samples.extend(_quota_samples(core, pid, result))
        # Keep the sampled threshold for recovery checks, but cap threshold-only exhaustion on resettable pools.
        manual_reset = p.get("manual_reset") is True
        if "groups" in result:
            worst = _merge_group_sample(
                core, p, result, cfg=cfg, ap=ap, pid=pid, now=now, threshold=threshold,
                exhausted_threshold=exhausted_threshold, manual_reset=manual_reset, worst=worst, emit=emit, tally=tally,
            )
            continue

        worst = _merge_account_sample(
            core, p, result, ap=ap, pid=pid, now=now, threshold=threshold,
            exhausted_threshold=exhausted_threshold, manual_reset=manual_reset, worst=worst, emit=emit, tally=tally,
        )
    return worst, observed, samples


def _quota_samples(core, provider, result):
    grouped = "groups" in result
    for scope in result["groups"] if grouped else (result,):
        for reading in core._sampled_windows(scope) or (scope,):
            percent = core._dispatch_quota_module._window_usage(reading)
            if percent is None:
                continue
            row = {"provider": provider, "window": reading.get("window"), "used_percent": percent,
                   "resets_at": reading.get("resets_at")}
            if reading.get("informational"):
                row["informational"] = True
            if grouped:
                row["group"] = scope["name"]
            yield row


def _keep_unprobed_policies(core, existing_groups, persisted_groups, notice):
    # Keep policy for models absent from every retained or sampled group, without stale quota data.
    present = {core.norm(mid) for g in persisted_groups for mid in g.get("models") or []}
    names = {core.norm(g.get("name")) for g in persisted_groups}
    kept = {}
    for eg in existing_groups:
        if "policy" not in eg:
            continue
        models = [mid for mid in (eg.get("models") or ([eg["name"]] if eg.get("name") else [])) if core.norm(mid) not in present]
        if not models:
            continue
        key = frozenset(core.norm(mid) for mid in models)
        if key in kept:
            previous = kept[key]
            new = core._harness_config().restrictive_policy([previous["policy"], eg["policy"]])
            notice(previous["name"], previous["policy"], new, [eg])
            previous["policy"] = new
            continue
        name = eg.get("name") or models[0]
        if core.norm(name) in names:
            base = name + " (unprobed)"
            name = base
            suffix = 2
            while core.norm(name) in names:
                name = f"{base} {suffix}"
                suffix += 1
        entry = {"name": name, "models": models, "policy": eg["policy"], "unprobed": True}
        persisted_groups.append(entry)
        kept[key] = entry
        names.add(core.norm(name))

def _notice_policy_change(core, ap, pid, emit, name, old, new, sources):
    if old == new:
        return
    cause = ", ".join(dict.fromkeys(
        f"{'policy-only group' if core._assets.policy_only_group(g) else 'group'} {g.get('name')!r}"
        for g in sources if core._harness_config().restrictive_policy([g["policy"]]) == new
    ))
    emit(f"warning: {pid} group {name!r} policy changed from {old} to {new} after merging overlapping {cause}; "
         f"to revert, set providers[{pid}].groups[{name!r}].policy: {old} in {ap} "
         "and remove the overlapping policy before the next probe if its source group is still listed", policy_change=True)


def _merge_group_sample(core, p, result, *, cfg, ap, pid, now, threshold, exhausted_threshold, manual_reset, worst, emit, tally):
    notice = partial(_notice_policy_change, core, ap, pid, emit)
    all_groups = [eg for eg in (p.get("groups") or []) if isinstance(eg, dict)]
    existing_groups = [eg for eg in all_groups if not core._is_lock_carrier(eg)]
    matched_ids, persisted_groups = _match_sample_groups(
        core, existing_groups, result, threshold=threshold, exhausted_threshold=exhausted_threshold,
        manual_reset=manual_reset, now=now, policy_groups=all_groups, notice=notice,
    )

    if cfg.get("group"):
        for eg in existing_groups:
            if id(eg) not in matched_ids and not eg.get("unprobed"):
                eg.setdefault("status", "ok")
                persisted_groups.append(eg)
    _keep_unprobed_policies(core, all_groups, persisted_groups, notice)
    # Individual-quota model locks outlive the probe until they expire: each moves to the pool that lists its model,
    # else to a one-model carrier entry that the provider summary ignores.
    carriers = []
    for eg in all_groups:
        for mid, until in (eg.get("exhausted_models") or {}).items():
            if not core._locked(eg, mid, None, now):
                continue
            tgt = next((g for g in persisted_groups if not g.get("unprobed") and core.norm(mid) in {core.norm(x) for x in g.get("models") or []}), None)
            if tgt is None:
                tgt = {"name": mid, "models": [mid]}
                if "policy" in eg:
                    tgt["policy"] = eg["policy"]
                carriers.append(tgt)
            tgt["exhausted_models"] = {**(tgt.get("exhausted_models") or {}), mid: until}

    best = _summarize_groups(core, persisted_groups, now)
    st = best.get("status", "ok")
    r_at = best.get("exhausted_until") or best.get("resets_at")

    keep_prov_err, st = _preserve_provider_lock(
        core, p, existing_groups, persisted_groups, st, manual_reset=manual_reset,
        exhausted_threshold=exhausted_threshold, now=now,
    )

    if st == "exhausted":
        worst = max(worst, 4)
    elif st == "low":
        worst = max(worst, 3)

    # Carriers precede policy-only groups so model lookup still finds individual locks.
    fields = {"status": st, "groups": ([g for g in persisted_groups if not g.get("unprobed")]
                                      + carriers + [g for g in persisted_groups if g.get("unprobed")])}
    clear = []
    for key in ("used_percent", "window"):
        if best.get(key) is None:
            clear.append(key)
        else:
            fields[key] = best[key]
    if best.get("resets_at"):
        fields["resets_at"] = best["resets_at"]
    else:
        clear.append("resets_at")
    if keep_prov_err:
        fields["exhausted_until"] = p["exhausted_until"]
    elif st == "exhausted" and r_at:
        fields["exhausted_until"] = r_at
        clear.extend(["status_note", "unparsed"])
    else:
        clear.extend(["exhausted_until", "status_note", "unparsed"])

    core.edit_provider(ap, pid, fields, now=now, clear_keys=clear)
    observed_groups = [g for g in persisted_groups if not g.get("unprobed")]
    usable = sum(1 for g in observed_groups if g.get("status") != "exhausted")
    eff_reset = p["exhausted_until"] if keep_prov_err else r_at
    reset_msg = f", resets {eff_reset}" if (st == "exhausted" and eff_reset) else ""
    bad = [g["name"] for g in observed_groups if g.get("status") != "ok"]
    head = f"{pid}: {st} ({usable}/{len(observed_groups)} groups usable{reset_msg})"
    emit(head, st != "ok" or bool(bad), head + (f" [not ok: {', '.join(bad)}]" if bad else ""))
    tally[st] = tally.get(st, 0) + 1
    for g in observed_groups:
        g_eff_reset = g.get("exhausted_until") or g.get("resets_at")
        details = []
        if g.get("used_percent") is not None and g.get("window") is not None:
            details.append(f"{g['used_percent']}% of {g['window']}")
        if g_eff_reset:
            details.append(f"resets {g_eff_reset}")
        detail = " (" + ", ".join(details) + ")" if details else ""
        ms = ", ".join(g.get("models") or [])
        emit(f"  group {g['name']}: {g.get('status', 'ok')}{detail} [{ms}]", False)
    unmatched = result.get("unmatched") or []
    if unmatched:
        emit(f"  note: unmatched model names kept as-is: {', '.join(unmatched)}", False)
    return worst


def _merge_account_sample(core, p, result, *, ap, pid, now, threshold, exhausted_threshold, manual_reset, worst, emit, tally):
    sample, windows = _probe_window_statuses(core, result, threshold, exhausted_threshold, manual_reset)
    pct, win, r_at = sample["used_percent"], sample["window"], sample.get("resets_at")
    st = "exhausted" if sample.get("status") == "exhausted" else core._quota_status(pct, threshold, exhausted_threshold)
    keep_err = _keep_error_exhaustion(core, p, st, pct, win, r_at, now)
    if keep_err:
        st = "exhausted"
    elif manual_reset and st == "exhausted" and sample.get("status") != "exhausted":
        st = "low"
    if st == "exhausted":
        worst = max(worst, 4)
    elif st == "low":
        worst = max(worst, 3)

    fields = {"status": st, "used_percent": pct, "window": win}
    clear = []
    if windows:
        fields["windows"] = windows
    else:
        clear.extend(("windows", "observed_at"))
    if r_at:
        fields["resets_at"] = r_at
    else:
        clear.append("resets_at")
    if keep_err:
        fields["exhausted_until"] = p["exhausted_until"]
    elif st == "exhausted" and r_at:
        fields["exhausted_until"] = r_at
        clear.extend(["status_note", "unparsed"])
    else:
        clear.extend(["exhausted_until", "status_note", "unparsed"])

    if result.get("spend_observed"):
        note = result.get("status_note", "")
        day = p.get("resets_day")
        if isinstance(day, int) and not isinstance(day, bool) and 1 <= day <= 31:
            note = (note + "; " if note else "") + f"monthly reset day {day} (time unknown)"
        if note:
            fields["spend_note"] = note
        else:
            clear.append("spend_note")
    else:
        clear.append("spend_note")

    core.edit_provider(ap, pid, fields, now=now, clear_keys=clear)
    eff_reset = p["exhausted_until"] if keep_err else r_at
    reset_msg = f", resets {eff_reset}" if eff_reset else ""
    emit(f"{pid}: {st} ({pct}% of {win}{reset_msg})", st != "ok")
    if len(windows) > 1:
        for w in windows:
            reset = f", resets {w['resets_at']}" if w.get("resets_at") else ""
            note = ", informational" if w.get("informational") else ""
            emit(f"  window {w['window']}: {w['status']} ({w['used_percent']}% used{reset}{note})", False)
    tally[st] = tally.get(st, 0) + 1
    return worst


def _match_sample_groups(core, existing_groups, result, *, threshold, exhausted_threshold, manual_reset, now,
                         policy_groups=None, notice=None):
    g_model_map = {}
    for eg in existing_groups:
        for em in eg.get("models") or []:
            g_model_map[core.norm(em)] = eg
    matched_ids = set()
    persisted_groups = []
    for g in result["groups"]:
        prev_g = next(
            (eg for eg in existing_groups if not eg.get("unprobed") and core.norm(eg.get("name")) == core.norm(g["name"])),
            None,
        )
        if prev_g is None:
            for gm in g.get("models") or []:
                cand_eg = g_model_map.get(core.norm(gm))
                if cand_eg is not None and id(cand_eg) not in matched_ids:
                    prev_g = cand_eg
                    break
        if prev_g is not None:
            matched_ids.add(id(prev_g))

        sample, windows = _probe_window_statuses(core, g, threshold, exhausted_threshold, manual_reset)
        pct, win, reset = sample["used_percent"], sample["window"], sample.get("resets_at")
        gst = core._quota_status(pct, threshold, exhausted_threshold)
        keep_g_err = prev_g is not None and _keep_error_exhaustion(
            core, prev_g, gst, pct, win, reset, now
        )
        if keep_g_err:
            gst = "exhausted"
        elif manual_reset and gst == "exhausted":
            gst = "low"
        entry = {
            "name": g["name"],
            "models": g["models"],
            "status": gst,
            "used_percent": pct,
            "window": win,
        }
        model_keys = {core.norm(model) for model in g.get("models") or []}
        overlaps = [old for old in (policy_groups if policy_groups is not None else existing_groups) if "policy" in old
                    and model_keys.intersection(core.norm(model) for model in core._assets.group_model_names(old))]
        if prev_g is not None and "policy" in prev_g and prev_g not in overlaps:
            overlaps.append(prev_g)
        if overlaps:
            entry["policy"] = core._harness_config().restrictive_policy(old["policy"] for old in overlaps)
            prior = prev_g or {}
            if core._assets.policy_only_group(prior):
                prior = {}
            if notice:
                notice(g["name"], prior.get("policy", "normal"), entry["policy"], overlaps)
        if windows:
            entry["windows"] = windows
        if reset:
            entry["resets_at"] = reset
        if keep_g_err:
            entry["exhausted_until"] = prev_g["exhausted_until"]
            if prev_g.get("status_note"):
                entry["status_note"] = prev_g["status_note"]
            if prev_g.get("unparsed"):
                entry["unparsed"] = True
        persisted_groups.append(entry)
    return matched_ids, persisted_groups


def _preserve_provider_lock(core, p, existing_groups, persisted_groups, st, *, manual_reset, exhausted_threshold, now):
    keep_prov_err = False
    existing_groups = [g for g in existing_groups if not g.get("unprobed")]
    persisted_groups = [g for g in persisted_groups if not g.get("unprobed")]
    if _is_error_exhaustion(p):
        p_until = core.parse_time(p.get("exhausted_until"), now)
        if p_until and p_until > now:
            prev_by_name = {core.norm(eg.get("name")): eg for eg in existing_groups if eg.get("name")}
            all_zero = all(
                g.get("status") != "exhausted" and (
                    g.get("window") == "reset" or (
                        g.get("used_percent") is not None and float(g["used_percent"]) == 0.0
                    )
                )
                for g in persisted_groups
            )
            def _group_recovered(g):
                prev_g = prev_by_name.get(core.norm(g["name"]))
                pct = g.get("used_percent")
                if (prev_g is None or g.get("status") == "exhausted" or pct is None
                        or (manual_reset and float(pct) >= exhausted_threshold)):
                    return False
                if prev_g.get("used_percent") is None:
                    # A group locked without usage data that the probe now shows usable has recovered.
                    return prev_g.get("status") == "exhausted"
                return float(prev_g.get("used_percent") or 0) > 0 and _scope_recovered_in_probe(
                    core, prev_g, g.get("status", "ok"), pct, g.get("window"), g.get("resets_at"), now
                )

            any_group_recovered = any(_group_recovered(g) for g in persisted_groups)
            if not (all_zero or any_group_recovered):
                keep_prov_err = True
                st = "exhausted"
    return keep_prov_err, st
