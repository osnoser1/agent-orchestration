"""Record quota exhaustion and route the next action."""

import argparse, os, re, uuid
from datetime import timedelta


def _find_provider_group(core, p, group_arg=None, model_arg=None, catalog=None):
    groups = [g for g in ((p or {}).get("groups") or []) if isinstance(g, dict) and not g.get("unprobed")]
    if not groups:
        return None
    resolve = core._catalog_model_resolver(catalog)
    if group_arg:
        gn = core.norm(group_arg)
        exact = next((g for g in groups if core.norm(g.get("name")) == gn), None)
        if exact is not None:
            return exact
        low = group_arg.strip().lower()
        sub = next((g for g in groups if low in str(g.get("name") or "").lower()), None)
        if sub is not None:
            return sub
        model, _ = resolve(group_arg)
        return core.model_group(p, group_arg, model)
    if model_arg:
        pid = (p or {}).get("id") or ""
        raw_mid = model_arg.partition(":")[2] if ":" in model_arg and core.norm(model_arg.partition(":")[0]) == core.norm(pid) else model_arg
        model, _ = resolve(raw_mid)
        return core.model_group(p, raw_mid, model)
    return None


def _exhaust_next_action(core, a, ap, scoped=False, capacity=False):
    """Print the follow-on action line for `exhaust` (selection args, `--self`, or default guidance)."""
    is_self = core._opt_bool(a, "is_self") or core._opt_bool(a, "self")
    comp = core._opt_str(a, "complexity")
    risk = core._opt_str(a, "risk")
    coord = core._opt_int(a, "coordination")
    avail = core._opt_str(a, "available")
    role = core._opt_str(a, "role")
    impl = core._opt_str(a, "implementer")
    has_sel = any((comp, risk, coord is not None, avail, role, impl, core._opt_bool(a, "ui"), core._opt_str(a, "below_tier")))

    assets = core._assets_at(ap)
    p, _, _ = core.provider_state(assets, a.provider, core.get_now(core._opt_str(a, "now")))
    reset = p.get("manual_reset") is True and not capacity

    if is_self:
        self_ref = core._opt_str(a, "ref") or "orchestrator-self"
        sel_a = argparse.Namespace(
            role="orchestrator",
            complexity=None,
            risk=None,
            coordination=coord,
            available=avail,
            ui=False,
            prefer_family=None,
            fallback=None,
            below_tier=None,
            ref=self_ref,
            fail_on_low=False,
            implementer=None,
            catalog=core._opt_str(a, "catalog"),
            assets=ap,
            ledger=core._opt_str(a, "ledger"),
            repo=core._opt_str(a, "repo"),
            now=core._opt_str(a, "now"),
            full=core._FULL,
        )
        res = core._eval_select(sel_a, record_followups=not reset)
        if reset:
            res = core._manual_reset_selection(res, a.provider, scoped=scoped)
        for line in res["lines"]:
            print(line)
        if res["kind"] == "error":
            core._action(res["action"])
            return 1
        if res["kind"] == "dispatch_orchestrator":
            core._action(
                f'switch this conversation to {core._cand_ref(res["candidate"])} in place, or hand off with orch.py launch <spec> '
                '(references/orchestrator.md "Orchestrator\'s own quota")' + core._orch_action_suffix(res.get("switch_rung"), name_rung=True)
            )
            return 0
        if res["kind"] == "hold":
            when = res["resume_iso"] or "the earliest reset (time unknown)"
            sched = core._opt_str(a, "schedule")
            core._action(
                f"hold until {when}; schedule this conversation's resume, then pause supervision schedule {sched} (enabled: false) "
                f"once it is scheduled, and re-enable {sched} on resume"
                if sched
                else f"hold until {when}; schedule this conversation's resume and pause any supervision schedule until then"
            )
            return res["rc"]
        core._action(res["action"])
        return res["rc"]

    if has_sel:
        eff_role = role or ("reviewer" if impl else "implementer")
        sel_a = argparse.Namespace(
            role=eff_role,
            complexity=comp,
            risk=risk,
            coordination=coord if eff_role == "orchestrator" else None,
            available=avail,
            ui=core._opt_bool(a, "ui"),
            prefer_family=None,
            fallback=None,
            below_tier=core._opt_str(a, "below_tier"),
            ref=core._opt_str(a, "ref"),
            fail_on_low=False,
            implementer=impl if eff_role == "reviewer" else None,
            catalog=core._opt_str(a, "catalog"),
            assets=ap,
            ledger=core._opt_str(a, "ledger"),
            repo=core._opt_str(a, "repo"),
            now=core._opt_str(a, "now"),
            full=core._FULL,
        )
        res = core._eval_select(sel_a, record_followups=not reset)
        if reset:
            res = core._manual_reset_selection(res, a.provider, scoped=scoped)
        for line in res["lines"]:
            print(line)
        core._action(res["action"])
        return res["rc"]

    if reset:
        core._action(core._manual_reset_action(a.provider, scoped=scoped))
        return 3
    core._action("run select (or defer) and follow its action: line" if capacity else "run select (or defer) with the exhausted model removed and follow its action: line")
    return 0


def _validate_exhaust(core, a):
    is_self = core._opt_bool(a, "is_self") or core._opt_bool(a, "self")
    comp = core._opt_str(a, "complexity")
    risk = core._opt_str(a, "risk")
    coord = core._opt_int(a, "coordination")
    avail = core._opt_str(a, "available")
    role = core._opt_str(a, "role")
    impl = core._opt_str(a, "implementer")
    extra_sel = any((core._opt_bool(a, "ui"), core._opt_str(a, "below_tier")))
    has_sel = any((comp, risk, coord is not None, avail, role, impl)) or extra_sel
    if core._opt_str(a, "schedule") and not is_self:
        print("error: --schedule only applies with --self (the orchestrator's own supervision schedule)")
        core._action("rerun exhaust with --self --coordination 0|1|2 --available ... --schedule <id>, or omit --schedule")
        return 1
    if is_self:
        if any((comp, risk, role, impl, core._opt_bool(a, "ui"), core._opt_str(a, "below_tier"))):
            print("error: exhaust --self uses the orchestrator ladder (--coordination 0|1|2); omit worker flags")
            core._action("rerun exhaust --self with --coordination 0|1|2 and --available")
            return 1
        if coord is None or coord not in (0, 1, 2) or not avail:
            print("error: exhaust --self requires --coordination 0|1|2 and --available")
            core._action("rerun exhaust --self with --coordination 0|1|2 and --available")
            return 1
    elif has_sel:
        if role == "orchestrator":
            if any((comp, risk, impl, core._opt_bool(a, "ui"), core._opt_str(a, "below_tier"))):
                print("error: exhaust --role orchestrator does not accept worker flags")
                core._action("rerun exhaust --role orchestrator with --coordination 0|1|2 and --available")
                return 1
            if coord is None or coord not in (0, 1, 2) or not avail:
                print("error: exhaust --role orchestrator requires --coordination 0|1|2 and --available")
                core._action("rerun exhaust --role orchestrator with --coordination 0|1|2 and --available")
                return 1
        else:
            if coord is not None:
                print("error: --coordination only applies with --self or --role orchestrator")
                core._action("rerun exhaust with --self --coordination 0|1|2 (or omit --coordination)")
                return 1
            if not (comp and risk and avail):
                print("error: exhaust selection arguments require --complexity, --risk, and --available")
                core._action("rerun exhaust with --complexity, --risk, and --available (or omit all selection flags to only record the lockout)")
                return 1
            if role == "reviewer" and not impl:
                print("error: exhaust --role reviewer requires --implementer <model-id>")
                core._action("rerun exhaust --role reviewer with --implementer <model-id>")
                return 1
            if role == "implementer" and impl:
                print("error: --implementer only applies with --role reviewer")
                core._action("rerun exhaust with --role reviewer --implementer <model-id> (or omit --implementer)")
                return 1
    if avail:
        bad_ap = core._opt_str(a, "assets") or core.def_assets()
        bad_cat_path = core._opt_str(a, "catalog") or core.DEF_CATALOG
        bad_cat = core.load_catalog_with_local(bad_cat_path, bad_ap) if os.path.exists(bad_cat_path) else {"models": []}
        bad = core.bad_available_entries([x.strip() for x in avail.split(",") if x.strip()], bad_cat)
        if bad:
            print("error: --available entries are not provider:model: " + ", ".join(core._capped([core._show_entry(x) for x in bad])))
            core._action("fix --available (comma-separated <provider>:<model-id> pairs as discovery lists them) and rerun exhaust; nothing was recorded")
            return 1
    return None


def _exhaust_signal(core, a, assets, now, kind, scope):
    friction = core._sibling_module("orch_friction_signal")
    repo = core._log_repo(a, core._repo_aliases(assets))
    pool = core._pool_id(assets, a.provider)
    return friction.signal(core, "exhaust", (kind, pool, scope), now.isoformat(timespec="seconds"),
                           repo=repo, ref=core._opt_str(a, "ref"), run_id=core._opt_str(a, "signal_run_id") or core._opt_str(a, "run_id"))


def _quota_action(core, a, ap, assets, now, scope=None):
    friction = core._sibling_module("orch_friction_signal")
    path = core._opt_str(a, "ledger") or core.def_ledger(ap)
    friction.append_signal(core, path, _exhaust_signal(core, a, assets, now, "quota", scope or "provider"))
    if core._opt_bool(a, "generated_signal_id"):
        print(f"run-id: {a.signal_run_id}")
    return _exhaust_next_action(core, a, ap, scoped=bool(scope))


def _exhaust_group(core, a, *, ap, now, group_arg, model_arg, individual, until, unparsed_txt, t, relative_lag, raw_note):
    catalog_path = core._opt_str(a, "catalog") or core.DEF_CATALOG
    catalog = core.load_catalog_with_local(catalog_path, ap) if os.path.exists(catalog_path) else {"models": []}
    raw_mid = (model_arg.partition(":")[2] if ":" in model_arg and core.norm(model_arg.partition(":")[0]) == core.norm(a.provider) else model_arg) if model_arg else None
    model, ambiguous = core._catalog_model_resolver(catalog)(raw_mid or "")
    if ambiguous and not group_arg:
        core._action("fix --model (ambiguous catalog model); pass an unambiguous model id or --group and rerun exhaust")
        return 1
    cid = model["id"] if model else raw_mid
    core.ensure_assets(ap, now)
    assets = core._assets_at(ap)
    p = core._provider_config(assets, a.provider)
    groups = [g for g in ((p or {}).get("groups") or []) if isinstance(g, dict)]
    if groups:
        target_g = _find_provider_group(core, p, group_arg=group_arg, model_arg=model_arg, catalog=catalog)
        if target_g is None and model_arg and not group_arg and (individual or not core.partitions_quota(p)):
            # Another per-model cap on an ungrouped account, or an individual-quota carrier for a model not in any group yet.
            target_g = {"name": cid, "models": [cid]}
            groups.append(target_g)
        if target_g is None:
            print(f"error: {a.provider}: no matching quota group for {group_arg or model_arg}")
            core._action("rerun exhaust with a --group name or --model id listed in the provider's groups in assets.yaml")
            return 1
        if individual:
            same = core._model_keys(raw_mid, model)
            old = {k: v for k, v in (target_g.get("exhausted_models") or {}).items() if core.norm(k) not in same}
            target_g["exhausted_models"] = {**old, cid: until}
            core.edit_provider(ap, a.provider, {"groups": groups}, now=now)
            print(f"{a.provider} ({cid} in {target_g.get('name')}): individually exhausted until {until}{unparsed_txt}")
            return _quota_action(core, a, ap, assets, now, group_arg or cid)
        _, confirmed = core._confirm_exhausted_window(target_g, t, now, relative_lag)
        if confirmed:
            until = confirmed.isoformat(timespec="seconds")
        target_g["status"] = "exhausted"
        target_g["exhausted_until"] = until
        target_g["status_note"] = raw_note
        if not t:
            target_g["unparsed"] = True
        else:
            target_g.pop("unparsed", None)
        if core.partitions_quota(p):
            best = core._summarize_groups(groups, now) or p
            st = best.get("status", "ok")
            fields = {"status": st, "groups": groups}
            clear = []
            if st == "exhausted":
                reset = best.get("exhausted_until") or best.get("resets_at") or until
                fields.update(exhausted_until=reset, resets_at=reset)
                clear.extend(["status_note", "unparsed"])
            else:
                clear.extend(["exhausted_until", "status_note", "unparsed"])
            core.edit_provider(ap, a.provider, fields, now=now, clear_keys=clear)
        else:
            core.edit_provider(ap, a.provider, {"groups": groups}, now=now)
        print(
            f"{a.provider} ({target_g.get('name')}): exhausted until {until}"
            + ("" if t else " (unparsed, +1h default)")
        )
        return _quota_action(core, a, ap, assets, now, target_g.get("name") if group_arg else cid)

    # Provider has no groups block yet; seed the targeted group entry so subsequent probe merges it.
    gname = group_arg or cid or "default"
    if individual:  # the first probe moves this lock into the pool that lists the model
        seeded = {"name": gname, "models": [cid], "exhausted_models": {cid: until}}
    else:
        seeded = {
            "name": gname,
            "models": [cid] if cid else [],
            "status": "exhausted",
            "exhausted_until": until,
            "status_note": raw_note,
        }
        if not t:
            seeded["unparsed"] = True
    prov_st = (p or {}).get("status", "ok")
    core.edit_provider(ap, a.provider, {"status": prov_st, "groups": [seeded]}, now=now)
    print(f"{a.provider} ({gname}): {'individually ' if individual else ''}exhausted until {until}{unparsed_txt}")
    return _quota_action(core, a, ap, assets, now, group_arg or cid)


def exhaust(core, a):
    core._begin(a)
    if (invalid := _validate_exhaust(core, a)) is not None:
        return invalid

    ap = core._opt_str(a, "assets") or core.def_assets()
    assets = core._assets_at(ap)
    core._assets.require_model_preferences(assets, ap)
    if not core._opt_str(a, "run_id"):
        limit = core._board_options(assets, {})["thread_id_max_chars"]
        thread = core._harness_thread_id(limit)
        a.signal_run_id = thread or uuid.uuid4().hex
        a.generated_signal_id = thread is None
    if (core._opt_bool(a, "is_self") or core._opt_bool(a, "self")) and not core._opt_str(a, "ref"):
        a.ref = f"orchestrator-self-{core._opt_str(a, 'run_id') or a.signal_run_id}"

    now = core.get_now(core._opt_str(a, "now"))
    capacity = core._sibling_module("orch_capacity")
    if capacity.is_capacity(core, assets, a.message):
        model_arg = core._opt_str(a, "model")
        if not model_arg:
            print("error: capacity failure requires the affected model")
            core._action("rerun exhaust with --model <id> to hold only that model")
            return 1
        provider, separator, suffix = model_arg.partition(":")
        if separator and core.norm(provider) != core.norm(a.provider):
            core._action("pass a --model belonging to the specified provider and rerun exhaust")
            return 1
        raw_mid = suffix if separator else model_arg
        catalog_path = core._opt_str(a, "catalog") or core.DEF_CATALOG
        catalog = core.load_catalog_with_local(catalog_path, ap)
        model, ambiguous = core._catalog_model_resolver(catalog)(raw_mid)
        if ambiguous:
            core._action("pass an unambiguous --model id and rerun exhaust")
            return 1
        mid = model["id"] if model else raw_mid
        path = core._opt_str(a, "ledger") or core.def_ledger(ap)
        try:
            signal = _exhaust_signal(core, a, assets, now, "capacity", mid)
            until = capacity.record_capacity(core, path, assets, catalog, a.provider, mid, now,
                                             core._opt_str(a, "run_id"), signal=signal)
        except (OSError, UnicodeError, ValueError):
            core._action(f"restore access to the ledger at {path} and rerun exhaust")
            return 1
        print(f"{a.provider} ({mid}): capacity backoff until {until.isoformat(timespec='seconds')}")
        if core._opt_bool(a, "generated_signal_id"):
            print(f"run-id: {a.signal_run_id}")
        return _exhaust_next_action(core, a, ap, scoped=True, capacity=True)
    relative = core._relative_reset(a.message, now)
    t = relative or core._absolute_reset(a.message, now, time_zone=core._preference(assets, "quota_reset_timezone"))
    raw_note = " ".join(a.message.splitlines()).replace('"', "'")[:200]
    quoted_note = '"' + raw_note + '"'
    until = (t or now + timedelta(hours=1)).isoformat(timespec="seconds")
    group_arg = core._opt_str(a, "group")
    model_arg = core._opt_str(a, "model")
    # A per-model quota inside a shared pool (Antigravity "Individual quota reached"): lock only that model.
    individual = bool(model_arg and not group_arg and re.search(r"individual quota", a.message, re.IGNORECASE))
    unparsed_txt = "" if t else " (unparsed, +1h default)"

    lag = core._preference(assets, "relative_reset_lag_minutes")
    relative_lag = (lag if core._NONNEGATIVE_INT(lag) else core.DEFAULT_RELATIVE_RESET_LAG_MINUTES) if relative else None
    p = None
    if not group_arg and not model_arg:
        p = core._provider_config(assets, a.provider)
        cur_groups = [g for g in ((p or {}).get("groups") or []) if isinstance(g, dict)]
        if cur_groups and core.partitions_quota(p):
            names = ", ".join(str(g.get("name")) for g in cur_groups)
            print(
                f"error: {a.provider}: quota is split into groups ({names}); pass --model <id> for the model that hit "
                "the limit (or --group <name>) so the other groups stay usable"
            )
            core._action("rerun exhaust with --model <id> (or --group <name>)")
            return 1

    if group_arg or model_arg:
        return _exhaust_group(
            core, a, ap=ap, now=now, group_arg=group_arg, model_arg=model_arg,
            individual=individual, until=until, unparsed_txt=unparsed_txt, t=t,
            relative_lag=relative_lag, raw_note=raw_note,
        )
    windows, confirmed = core._confirm_exhausted_window(p or {}, t, now, relative_lag)
    if confirmed:
        until = confirmed.isoformat(timespec="seconds")
    f = {"status": "exhausted", "exhausted_until": until, "status_note": quoted_note}
    if windows:
        f["windows"] = windows
    clear = [] if not t else ["unparsed"]
    if not t:
        f["unparsed"] = "true"
    core.edit_provider(ap, a.provider, f, now=now, clear_keys=clear)
    print(f"{a.provider}: exhausted until {until}" + ("" if t else " (unparsed, +1h default)"))
    return _quota_action(core, a, ap, assets, now)


def _earliest_need_reset(core, catalog, assets, now, need, available=None, fail_on_low=False):
    """Return `(matched, earliest_dt)` for blocked models matching `need`."""
    models = (catalog or {}).get("models") or []
    resolve = core._catalog_model_resolver(catalog)
    avoid = core._assets.model_avoid_match(assets, resolve)
    floors = {**core.FLOORS, **(core._preference(assets, "tier_floors") or {})}
    matched, dts = False, []

    def _check(p, prov_st, g, pid, mid, m):
        nonlocal matched
        if core.model_policy(p, mid, m, g, avoid=avoid) == "avoid":
            return
        gname = g.get("name") if isinstance(g, dict) and not core._is_lock_carrier(g) else None
        allowed, emerg = core._emergency_access(catalog, assets, m, pid, now)
        if not allowed or m.get("rating") == "unrated":
            return
        if not core._model_matches_need(m, core._pool_need(assets, need), floors=floors, emerg=core._sibling_module("orch_dispatch_candidates")._instance_blocked(core, p, emerg),
                                   provider_id=core._pool_id(assets, pid), group_name=gname):
            return
        matched = True
        dt = core._cand_reset_dt(p=p, prov_st=prov_st, g=g, mid=mid, m=m, now=now, fail_on_low=fail_on_low)
        if dt and dt > now:
            dts.append(dt)

    if available is not None:
        for pair in available:
            prov, _, mid = pair.partition(":")
            p, prov_st, _ = core.provider_state(assets, prov, now)
            m, _, _ = core._resolve_offer_model(resolve, mid, p)
            if not p.get("pay_per_use"):
                _check(p, prov_st, core.model_group(p, mid, m), prov, mid, m)
    else:
        for p in (assets or {}).get("providers") or []:
            if not isinstance(p, dict) or not p.get("id") or p.get("pay_per_use"):
                continue
            pid, (_, prov_st, _) = p["id"], core.provider_state(assets, p["id"], now)
            real_g = [g for g in (p.get("groups") or []) if isinstance(g, dict) and not g.get("unprobed") and not core._is_lock_carrier(g)]
            if real_g and core.partitions_quota(p):
                for g in real_g:
                    for mid in g.get("models") or []:
                        _check(p, prov_st, g, pid, mid, resolve(mid)[0])
            elif (fam := core._provider_inferred_family(p)):
                for m in models:
                    if str(m.get("family") or "").lower() == fam:
                        _check(p, prov_st, core.model_group(p, m["id"], m), pid, m["id"], m)
    return matched, (min(dts) if dts else None)
