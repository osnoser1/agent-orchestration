"""Defer gate decisions and quota or owner holds."""

import argparse
import os
import re


def _selection_gate_inputs(a, assets, catalog):
    return {
        "request": {name: getattr(a, name, None) for name in (
            "role", "complexity", "risk", "coordination", "available", "review_discovery",
            "implementer", "ui", "prefer_family", "fallback", "below_tier", "current",
            "phase", "ladder", "max_escalations", "fail_on_low", "exclude_provider",
            "exclude_model", "no_queue", "pool_busy", "pool_cap")},
        "assets": {key: value for key, value in (assets or {}).items() if key in ("providers", "preferences")},
        "models": catalog.get("models"),
    }


def _gate_resume_entries(core, path, ref, retry_after, *, needs=None):
    if not retry_after and not needs:
        return []
    return [entry for entry in (core._assets_at(path) or {}).get("followups") or []
            if isinstance(entry, dict) and entry.get("kind") == "resume"
            and entry.get("ref") == (ref or "current-task") and entry.get("after") == retry_after
            and (needs is None or entry.get("needs") == needs)]


def _parse_pool_busy(raw):
    """Parse `pool=N[,pool/group=N]` entries -> list of `(prov_raw, grp_raw_or_none, count)` or raise ValueError."""
    entries = []
    for tok in (raw or "").split(","):
        tok = tok.strip()
        if not tok:
            continue
        key, sep, cnt_s = tok.partition("=")
        key, cnt_s = key.strip(), cnt_s.strip()
        if not sep or not key or not re.fullmatch(r"\d+", cnt_s):
            raise ValueError(f"invalid --pool-busy entry {tok!r} (expected <provider>=<N> or <provider>/<group>=<N>)")
        if "/" in key:
            prov_r, _, grp_r = key.partition("/")
            prov_r, grp_r = prov_r.strip(), grp_r.strip()
            if not prov_r or not grp_r:
                raise ValueError(f"invalid --pool-busy entry {tok!r} (expected <provider>/<group>=<N>)")
            entries.append((prov_r, grp_r, int(cnt_s)))
        else:
            entries.append((key, None, int(cnt_s)))
    if not entries:
        raise ValueError("--pool-busy must list at least one <provider>=<N> entry")
    return entries


def _canon_needs_target(core, target, catalog):
    """Return canonical target string matching `_model_matches_need` (tier, family, strength, or canonical model id), or None."""
    s = target.strip()
    n = s.lower()
    if not n:
        return None
    t_key = n[len("tier:"):].upper() if n.startswith("tier:") else n.upper()
    if t_key in core.FLOORS:
        return f"tier:{t_key}" if n.startswith("tier:") else t_key
    models = (catalog or {}).get("models") or []
    families = {str(m.get("family") or "").lower() for m in models if m.get("family")}
    if n.startswith("family:"):
        fam = n[len("family:"):]
        return f"family:{fam}" if fam in families else None
    if n in families:
        return n
    strengths = {str(st).lower() for m in models for st in (m.get("strengths") or []) if st}
    if n in strengths:
        return n
    canon_id = core._catalog_name_map(catalog).get(core.norm(n))
    return canon_id


def _match_group_by_name(core, p, grp_raw):
    """Match a provider group by exact normalized name or case-insensitive substring of its name (not model ids)."""
    groups = [g for g in ((p or {}).get("groups") or []) if isinstance(g, dict) and g.get("name")]
    if not groups:
        return None
    gn = core.norm(grp_raw)
    exact = next((g for g in groups if core.norm(g["name"]) == gn), None)
    if exact is not None:
        return exact
    low = grp_raw.strip().lower()
    return next((g for g in groups if low in str(g["name"]).lower()), None)


def _never_due_note(core, target, catalog):
    """A `--needs` target with no score never becomes due. Rated emergency targets need approval."""
    m = next((x for x in (catalog or {}).get("models") or [] if isinstance(x, dict) and core.norm(x.get("id") or "") == core.norm(target)), None)
    if m and m.get("cost") == "emergency" and m.get("rating") != "unrated":
        return f"note: --needs {target} requires an active emergency approval"
    why = None if not m else "an emergency model" if m.get("cost") == "emergency" else "unrated" if m.get("rating") == "unrated" else None
    if not why:
        return None
    return f"note: --needs {target} is {why}, so this follow-up never becomes due; name a tier or a rated model instead"


def _validate_defer_needs(core, needs, catalog, assets, has_after=False):
    """Validate and canonicalize `--needs` for `defer --user-hold` so it matches `_model_matches_need`.

    Returns `(canonical_needs, notes, error_msg)`. Unlisted providers emit a `note:` instead of an error.
    """
    s = needs.strip()
    low = s.lower()
    notes = []
    if low in ("any", "*"):
        if has_after:
            return s, notes, None
        return None, notes, "--needs 'any' requires --after <ISO> (otherwise the hold is immediately due)"
    if low.startswith("provider:"):
        parts = [p.strip() for p in s[len("provider:"):].split("/") if p.strip()]
        if len(parts) not in (2, 3):
            return None, notes, f"invalid --needs {s!r} (expected provider:<id>/<tier|model> or provider:<id>/<group>/<tier>)"
        pid_raw = parts[0]
        providers = [p for p in ((assets or {}).get("providers") or []) if isinstance(p, dict) and p.get("id")]
        by_norm = {core.norm(p["id"]): p for p in providers}
        p = by_norm.get(core.norm(pid_raw))
        if p is not None:
            canon_pid = p["id"]
        else:
            canon_pid = pid_raw
            notes.append(f"note: provider {pid_raw} is not in assets.yaml (unlisted providers default to ok)")
        if len(parts) == 3:
            grp_raw, raw_target = parts[1], parts[2]
            if p is not None:
                matched_g = _match_group_by_name(core, p, grp_raw)
                if matched_g is None:
                    return None, notes, f"unknown quota group {grp_raw!r} for provider {canon_pid!r} in --needs"
                canon_grp = matched_g["name"]
            else:
                canon_grp = grp_raw
        else:
            canon_grp, raw_target = None, parts[1]
        canon_target = _canon_needs_target(core, raw_target, catalog)
        if canon_target is None:
            return None, notes, f"unknown target {raw_target!r} in --needs (expected a tier T1-T4, model id, family, or strength)"
        canon = f"provider:{canon_pid}/{canon_grp}/{canon_target}" if canon_grp else f"provider:{canon_pid}/{canon_target}"
        notes.extend(n for n in [_never_due_note(core, canon_target, catalog)] if n)
        return canon, notes, None
    canon_target = _canon_needs_target(core, s, catalog)
    if canon_target is None:
        return None, notes, f"unknown --needs {s!r} (expected provider:<id>/<tier>, tier T1-T4, family, strength, or catalog model id)"
    notes.extend(n for n in [_never_due_note(core, canon_target, catalog)] if n)
    return canon_target, notes, None


def _pool_cap_filter(core, avail, busy_entries, pool_cap, catalog, assets):
    """Validate `--pool-busy` entries and return `(uncapped_avail, capped_lookup, capped_labels)`.

    Raises ValueError when a `--pool-busy` provider has no entry in `avail` or a `<provider>/<group>` does not resolve.
    """
    avail_providers = {core.norm(core._pool_id(assets, pair.partition(":")[0])): pair.partition(":")[0].strip()
                       for pair in avail if ":" in pair}
    providers_by_norm = {
        core.norm(p["id"]): p for p in ((assets or {}).get("providers") or []) if isinstance(p, dict) and p.get("id")
    }
    resolve = core._catalog_model_resolver(catalog)
    capped_lookup = {}
    capped_labels = {}
    for prov_r, grp_r, cnt in busy_entries:
        np = core.norm(core._pool_id(assets, prov_r))
        if np not in avail_providers:
            raise ValueError(f"--pool-busy provider {prov_r!r} has no entry in --available")
        disp_prov = avail_providers[np]
        if grp_r is not None:
            p = providers_by_norm.get(np)
            matched_g = core._find_provider_group(p, group_arg=grp_r, catalog=catalog) if p else None
            if matched_g is None or not matched_g.get("name"):
                raise ValueError(f"--pool-busy group '{prov_r}/{grp_r}' does not match any quota group for {prov_r} in assets.yaml")
            if cnt >= pool_cap:
                gn = core.norm(matched_g["name"])
                capped_lookup[(np, gn)] = max(capped_lookup.get((np, gn), 0), cnt)
                capped_labels[(np, gn)] = (f"{disp_prov}/{matched_g['name']}", capped_lookup[(np, gn)])
        elif cnt >= pool_cap:
            capped_lookup[(np, None)] = max(capped_lookup.get((np, None), 0), cnt)
            capped_labels[(np, None)] = (disp_prov, capped_lookup[(np, None)])

    if not capped_lookup:
        return list(avail), capped_lookup, []

    uncapped = []
    for pair in avail:
        prov, _, mid = pair.partition(":")
        np = core.norm(core._pool_id(assets, prov))
        p = providers_by_norm.get(np)
        m, _ = resolve(mid)
        g = core.model_group(p, mid, m) if p else None
        gn = core.norm(g["name"]) if (isinstance(g, dict) and g.get("name")) else None
        if (np, None) in capped_lookup or (gn is not None and (np, gn) in capped_lookup):
            continue
        uncapped.append(pair)
    return uncapped, capped_lookup, list(capped_labels.values())


def _cand_cap_match(core, cand, capped_lookup):
    """Return `(pool_label, busy_n)` if `cand`'s pool is in `capped_lookup`, else None.

    A provider-level cap is labelled `<provider>` (never `<provider>/<group>`);
    a group-level cap is labelled `<provider>/<group>`.
    """
    prov = cand["provider"]
    grp = cand.get("group")
    np = core.norm(prov)
    gn = core.norm(grp) if grp else None
    if gn is not None and (np, gn) in capped_lookup:
        return f"{prov}/{grp}", capped_lookup[(np, gn)]
    if (np, None) in capped_lookup:
        return prov, capped_lookup[(np, None)]
    return None


def _free_result_is_no_worse(res_all, res_free):
    """True when `res_free` keeps the same action kind, adds no newly unmet preference or provisional degradation,
    and (for reviewers) stays at the same or better fallback stage."""
    if res_free["kind"] != res_all["kind"]:
        return False
    if res_free["provisional"] and not res_all["provisional"]:
        return False
    if res_free.get("pref_need") and not res_all.get("pref_need"):
        return False
    if res_all["kind"] == "dispatch_reviewer" and res_free["reviewer_stage"] > res_all["reviewer_stage"]:
        return False
    return True


def _defer_refuse(core, res, ref, *, emit, target=None):
    """Print refusal lines and action for a `defer` call where `select` would dispatch or stage; return exit 5."""
    for line in res["lines"]:
        print(line)
    if res["kind"] == "dispatch":
        act = f"dispatch {core._dispatch_ref(res['candidate'])} now; do not defer {ref}"
        if res["provisional"]:
            act += "; mark it provisional (log --provisional)"
    elif res["kind"] == "dispatch_reviewer":
        act = f"dispatch reviewer {core._dispatch_ref(res['candidate'])} now; do not defer {ref}"
        act += res["reviewer_suffix"]
        act += res.get("followup_suffix") or ""
    elif res["kind"] == "dispatch_orchestrator":
        act = f"launch the orchestrator on {core._dispatch_ref(res['candidate'])}; do not defer {ref}" + core._orch_action_suffix(res.get("switch_rung"), name_rung=True, target=target)
    else:
        act = res["action"] + f"; do not defer {ref}"
    (emit if res["kind"] == "stage" else core._action)(act)
    return 5


def _defer_hold_or_stop(core, res, ap, ref, now, gate, *, extra_lines=(), emit):
    """Print hold/ask/stop output for `defer`, recording a `resume` follow-up for `ui_fallback: defer`; return 0."""
    gate.retry_after = res.get("resume_iso")
    if res["kind"] == "hold" and res.get("pref_need"):
        pref_need = res["pref_need"]
        when = res["resume_iso"]
        status, rline = core._record_resume_lines(ap, ref, pref_need, when, now, on_recovery=True)
        for line in res["lines"]:
            print(line)
        for line in extra_lines:
            print(line)
        print(rline)
        fu_msg = "follow-up in place: schedule its wakeup" if status == "in_place" else "follow-up recorded: schedule its wakeup"
        gate.hold("preferred-model", followups=_gate_resume_entries(core, ap, ref, when, needs=pref_need))
        emit(f"hold until {when or 'the preferred model renews (time unknown)'} (preferred {pref_need} exhausted); {fu_msg}")
        return 0
    for line in res["lines"]:
        print(line)
    for line in extra_lines:
        print(line)
    gate.hold(res["kind"], followups=_gate_resume_entries(core, ap, ref, gate.retry_after))
    emit(res["action"])
    return 0


def _defer_owner_hold(*, core, a, now, ap, ref, needs, after, on_rec, comp, risk, coord,
                      avail, impl, pool_busy_raw, emit):
    if any((comp, risk, coord is not None, avail, impl, core._opt_bool(a, "ui"), core._opt_str(a, "prefer_family"), core._opt_str(a, "below_tier"), pool_busy_raw)):
        print("error: defer --user-hold does not accept selection or --pool-busy flags")
        core._action("rerun defer --user-hold with --ref, --needs (and optional --after / --on-recovery)")
        return 1
    if not needs or not needs.strip():
        print("error: defer --user-hold requires --needs (e.g. provider:<id>/<tier>)")
        core._action("rerun defer --user-hold with --needs provider:<id>/<tier> (and optional --after <ISO>)")
        return 1
    needs = needs.strip()
    if after is not None and core.parse_time(after, now) is None:
        print(f"error: invalid --after timestamp {after!r} (expected ISO date or datetime)")
        core._action("rerun defer --user-hold with an ISO --after timestamp (e.g. 2026-11-23T08:02:00+00:00)")
        return 1
    catalog = core.load_catalog_with_local(core.DEF_CATALOG if not core._opt_str(a, "catalog") else core._opt_str(a, "catalog"), ap)
    assets = core._assets_at(ap, validate="shape") if os.path.exists(ap) else None
    canon_needs, needs_notes, needs_err = _validate_defer_needs(core, needs, catalog, assets, has_after=bool(after))
    if needs_err:
        print(f"error: {needs_err}")
        core._action("rerun defer --user-hold with a valid --needs (e.g. provider:<id>/<tier>, tier T1-T4, family, or model id)")
        return 1
    for note in needs_notes:
        print(note)
    status, line = core._record_resume_lines(ap, ref, canon_needs, after, now, on_recovery=on_rec)
    print(line)
    core._sibling_module("orch_instance_limits").release_owner_hold(core, a, assets, ap, now)
    fu_msg = "follow-up in place: schedule its wakeup" if status == "in_place" else "follow-up recorded: schedule its wakeup"
    core._Gate(a, "defer", ref, assets=assets, now=now).passed(manual="override")
    work_gate = core._Gate(a, "defer-work", ref, assets=assets, now=now)
    work_gate.hold("owner-hold", followups=_gate_resume_entries(core, ap, ref, after, needs=canon_needs))
    emit(f"hold {ref} as the user asked; {fu_msg}")
    return 0


def _evaluate_defer_gate(*, core, a, now, ap, ref, catalog, assets, sel_a, uncapped_pairs,
                         capped_lookup, capped_labels, pool_cap, instance_caps, emit):
    gate = core._Gate(a, "defer", ref, assets=assets, now=now)
    work_gate = core._Gate(a, "defer-work", ref, assets=assets, now=now)
    gate.inputs = work_gate.inputs = lambda: _selection_gate_inputs(a, assets, catalog)

    def refuse(result):
        work_gate.passed()
        gate.hold("usable-selection")
        return _defer_refuse(core, result, ref, emit=emit, target=core._sibling_module("orch_coordinator_routing").coordinator(core, a))

    limits = core._sibling_module("orch_instance_limits")

    def select(args=sel_a, record=True):
        result = core._eval_select(args, record_followups=record, instance_limits=False)
        return core._sibling_module("orch_coordinator_routing").selection(core, a, result)

    if not (capped_lookup or instance_caps):
        res = select()
        if res["kind"] == "error":
            for line in res["lines"]:
                print(line)
            core._action(res["action"])
            return 1
        if res["kind"] in limits.DISPATCH_KINDS:
            return refuse(res)
        gate.passed()
        return _defer_hold_or_stop(core, res, ap, ref, now, work_gate, emit=emit)

    # Evaluate the full set before applying caps or writing any follow-up.
    res_all = select(record=False)
    if res_all["kind"] == "error":
        for line in res_all["lines"]:
            print(line)
        core._action(res_all["action"])
        return 1
    if res_all["kind"] not in limits.DISPATCH_KINDS:
        # Even with capped pools included, nothing dispatches: genuine quota/policy hold or ask.
        res_real = select()
        cap_notes = ()
        if res_real["kind"] == "ask" and capped_labels:
            cap_txt = ", ".join(f"{lbl} ({cnt}/{pool_cap})" for lbl, cnt in capped_labels)
            cap_notes = (f"note: pool(s) at cap: {cap_txt}",)
        gate.passed()
        return _defer_hold_or_stop(core, res_real, ap, ref, now, work_gate, extra_lines=cap_notes, emit=emit)

    # If the selected candidate has capacity, keep that exact result.
    cap_hit = _cand_cap_match(core, res_all["candidate"], capped_lookup)
    instance_hit = limits.instance_cap_match(core, assets, res_all, instance_caps)
    if cap_hit is None and instance_hit is None:
        return refuse(select())

    # A replacement must clear both caps and preserve the selection's quality.
    if instance_caps:
        uncapped_pairs = limits.without_capped_instances(core, assets, uncapped_pairs, instance_caps)
    if uncapped_pairs:
        free_a = argparse.Namespace(**{**vars(sel_a), "available": ",".join(uncapped_pairs)})
        res_free_dry = select(free_a, record=False)
        if _free_result_is_no_worse(res_all, res_free_dry):
            res_free = select(free_a)
            return refuse(res_free)

    if instance_hit:
        gate.passed()
        work_gate.hold("instance-cap")
        emit(limits.queue_action(core, a, instance_hit))
        return 0
    pool_label, busy_n = cap_hit
    for line in res_all["lines"]:
        print(line)
    gate.passed()
    work_gate.hold("pool-cap")
    emit(f"queue {ref} for the next batch (pool {pool_label} at cap {busy_n}/{pool_cap}); treat as a batch cap, not a quota wait")
    return 0


def _defer_pool_limits(core, a, pool_busy_raw):
    pool_cap = core._opt_int(a, "pool_cap")
    if pool_cap is None:
        pool_cap = 2
    if pool_cap < 1:
        print(f"error: --pool-cap must be >= 1 (got {pool_cap})")
        core._action("rerun defer with --pool-cap >= 1")
        return None

    busy_entries = []
    if pool_busy_raw is not None:
        try:
            busy_entries = _parse_pool_busy(pool_busy_raw)
        except ValueError as exc:
            print(f"error: {exc}")
            core._action("rerun defer with --pool-busy <provider>=<N>[,<provider>/<group>=<N>]")
            return None
    return pool_cap, busy_entries


def defer_cmd(core, a):
    """Gate before deferring work over quota or reviewer family: refuses when select would dispatch or stage."""
    core._begin(a)
    now = core.get_now(core._opt_str(a, "now"))
    ap = core._opt_str(a, "assets") or core.def_assets()
    ref = core._opt_str(a, "ref")
    if not ref:
        print("error: defer requires --ref <item>")
        core._action("rerun defer with --ref <item>")
        return 1

    try:
        plan = core._selection_plan(a)
    except (OSError, ValueError) as exc:
        core._action(str(exc) if type(exc) is ValueError else "restore the selection plan and its receipts")
        return 1

    def emit(decision):
        core._selection_action(a, plan, decision)

    user_hold = core._opt_bool(a, "user_hold")
    needs = core._opt_str(a, "needs")
    after = core._opt_str(a, "after")
    on_rec = core._opt_bool(a, "on_recovery")
    comp = core._opt_str(a, "complexity")
    risk = core._opt_str(a, "risk")
    coord = core._opt_int(a, "coordination")
    avail = core._opt_str(a, "available")
    role = core._opt_str(a, "role")
    impl = core._opt_str(a, "implementer")
    pool_busy_raw = core._opt_str(a, "pool_busy")
    raw_pb = getattr(a, "pool_busy", None)
    if pool_busy_raw is None and isinstance(raw_pb, (int, float)) and not isinstance(raw_pb, bool):
        pool_busy_raw = str(raw_pb)

    if user_hold:
        return _defer_owner_hold(
            core=core, a=a, now=now, ap=ap, ref=ref, needs=needs, after=after, on_rec=on_rec,
            comp=comp, risk=risk, coord=coord, avail=avail, impl=impl, pool_busy_raw=pool_busy_raw, emit=emit,
        )

    if needs or after or on_rec:
        print("error: --needs, --after, and --on-recovery require --user-hold")
        core._action("rerun defer with --user-hold (or omit --needs/--after/--on-recovery)")
        return 1

    eff_role = role or ("reviewer" if impl else "implementer")
    if eff_role == "orchestrator":
        if any((comp, risk, impl, core._opt_bool(a, "ui"), core._opt_str(a, "prefer_family"), core._opt_str(a, "below_tier"))):
            print("error: defer --role orchestrator does not accept worker flags (--complexity/--risk/--implementer/--ui/--prefer-family/--below-tier)")
            core._action("rerun defer --role orchestrator with --coordination 0|1|2 and --available")
            return 1
        if coord is None or coord not in (0, 1, 2) or not avail:
            print("error: defer --role orchestrator requires --coordination 0|1|2 and --available")
            core._action("rerun defer --role orchestrator with --coordination 0|1|2 and --available")
            return 1
    else:
        if coord is not None:
            print(f"error: --coordination only applies with --role orchestrator (got --role {eff_role})")
            core._action("rerun defer with --role orchestrator --coordination 0|1|2 (or omit --coordination)")
            return 1
        if not (comp and risk and avail):
            print("error: defer requires --complexity, --risk, and --available (or --user-hold)")
            core._action("rerun defer with --complexity, --risk, and --available (or pass --user-hold)")
            return 1
        if eff_role == "reviewer" and not impl:
            print("error: defer --role reviewer requires --implementer <model-id>")
            core._action("rerun defer --role reviewer with --implementer <model-id>")
            return 1
        if role == "implementer" and impl:
            print("error: --implementer only applies with --role reviewer")
            core._action("rerun defer with --role reviewer --implementer <model-id> (or omit --implementer)")
            return 1

    pool_limits = _defer_pool_limits(core, a, pool_busy_raw)
    if pool_limits is None:
        return 1
    pool_cap, busy_entries = pool_limits

    sel_a = argparse.Namespace(
        role=eff_role,
        complexity=comp,
        risk=risk,
        coordination=coord if eff_role == "orchestrator" else None,
        available=avail,
        review_discovery=avail,
        ui=core._opt_bool(a, "ui"),
        prefer_family=core._opt_str(a, "prefer_family"),
        fallback=None,
        below_tier=core._opt_str(a, "below_tier"),
        ref=ref,
        fail_on_low=False,
        implementer=impl if eff_role == "reviewer" else None,
        catalog=core._opt_str(a, "catalog"),
        assets=ap,
        now=core._opt_str(a, "now"),
        full=core._FULL,
        _route_approvals=True, plans_dir=core._opt_str(a, "plans_dir"), plan=core._opt_str(a, "plan"),
    )

    catalog = core.load_catalog_with_local(core.DEF_CATALOG if not core._opt_str(a, "catalog") else core._opt_str(a, "catalog"), ap)
    assets = core._assets_at(ap, validate=True) if os.path.exists(ap) else None
    avail_pairs = [x.strip() for x in avail.split(",") if x.strip()]
    bad_avail = core.bad_available_entries(avail_pairs, catalog)
    if bad_avail:
        res_err = core._eval_select(sel_a, record_followups=False)
        for line in res_err["lines"]:
            print(line)
        core._action(res_err["action"])
        return 1

    try:
        uncapped_pairs, capped_lookup, capped_labels = _pool_cap_filter(core, avail_pairs, busy_entries, pool_cap, catalog, assets)
    except ValueError as exc:
        print(f"error: {exc}")
        core._action("rerun defer with valid --pool-busy <provider>=<N>[,<provider>/<group>=<N>] matching --available and assets.yaml")
        return 1

    return _evaluate_defer_gate(
        core=core, a=a, now=now, ap=ap, ref=ref, catalog=catalog, assets=assets, sel_a=sel_a,
        uncapped_pairs=uncapped_pairs, capped_lookup=capped_lookup, capped_labels=capped_labels,
        pool_cap=pool_cap, emit=emit,
        instance_caps=core._sibling_module("orch_instance_limits").capped_instances(core, a, assets, ap, now),
    )
