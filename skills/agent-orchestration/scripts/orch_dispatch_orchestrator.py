"""Rubric classification and orchestrator model ladders."""

import os


RUBRIC_KEYS = ("size", "uncertainty", "deps", "consequences", "verification", "coordination")


def _parse_rubric(val):
    """Parse `size=N,uncertainty=N,deps=N,consequences=N,verification=N,coordination=N` -> dict or None."""
    if not isinstance(val, str) or not val.strip():
        return None
    found = {}
    for part in val.split(","):
        k, sep, v = part.partition("=")
        k, v = k.strip(), v.strip()
        if not sep or k not in RUBRIC_KEYS or k in found or v not in ("0", "1", "2"):
            return None
        found[k] = int(v)
    if len(found) != len(RUBRIC_KEYS):
        return None
    return {k: found[k] for k in RUBRIC_KEYS}


def _classify_rubric(core, rubric, assets=None):
    """Pure rubric math shared by `classify` and `launch`: `(complexity, risk, orch_tier, total, rubric_str)`."""
    oprefs, _ = core._orchestrator_prefs(assets)
    total = rubric["size"] + rubric["uncertainty"] + rubric["deps"] + rubric["verification"]
    complexity = "trivial" if total <= 1 else "standard" if total <= 3 else "hard" if total <= 6 else "frontier"
    risk = ("low", "medium", "high")[rubric["consequences"]]
    orch_tier = oprefs["tiers"][rubric["coordination"]]
    rubric_str = ",".join(f"{k}={rubric[k]}" for k in RUBRIC_KEYS)
    return complexity, risk, orch_tier, total, rubric_str


def classify_cmd(core, a):
    core._begin(a)
    ap = core._opt_str(a, "assets") or core.def_assets()
    assets = core._assets_at(ap) if os.path.exists(ap) else None
    rubric = {k: getattr(a, k) for k in RUBRIC_KEYS}
    complexity, risk, orch_tier, total, rubric_str = _classify_rubric(core, rubric, assets)
    print(f"complexity: {complexity} (size {a.size} + uncertainty {a.uncertainty} + deps {a.deps} + verification {a.verification} = {total})")
    print(f"risk: {risk} (consequences {a.consequences})")
    print(f"orchestrator: {orch_tier} (coordination {a.coordination})")
    print(f"rubric: {rubric_str}")
    core._action(
        f"select --complexity {complexity} --risk {risk} for workers and "
        f"select --role orchestrator --coordination {a.coordination} for the orchestrator; "
        "pass --rubric <rubric> to log"
    )
    return 0


def _eval_explicit_ladder(core, *, ladder_items, catalog, assets, avail, tier, floor, floors, max_effort, now, fail_on_low=False, ctx=None,
                          emergency="approved"):
    """Filter explicit `provider:model@effort` ladder entries with the shared offer filter and effort/floor checks."""
    resolve = core._catalog_model_resolver(catalog)
    ctx = ctx or core.RankingContext(catalog, assets, now, role="orchestrator")

    usable, cnotes, _ = core.rank_candidates(
        avail, ctx, floor=0, floors=floors, task_tier=tier,
        fail_on_low=fail_on_low, pick_top=True, max_effort=max_effort, exclude_coordinator=True, order="discovery",
        emergency=emergency,
    )
    by_pair = {c["pair"]: c for c in usable}
    reason_by_pair = {}
    for n in cnotes:
        p, sep, r = n.partition(": ")
        if sep and p not in reason_by_pair:
            reason_by_pair[p] = r

    surviving, notes = [], []
    for item in ladder_items:
        parsed = core._parse_pme(item)
        if not parsed:
            notes.append("invalid configured provider:model@effort rung")
            continue
        prov, mid, eff = parsed
        pair, ambiguous = core._match_catalog_offer(avail, resolve, prov, mid)
        if not pair:
            notes.append("configured rung is ambiguous" if ambiguous else "configured rung is not in --available")
            continue
        c = by_pair.get(pair)
        if not c:
            notes.append(f"{item}: {reason_by_pair.get(pair, 'not usable')}")
            continue
        emerg = c["blocked_efforts"]
        if eff in emerg or core.EFFORT_ORDER.get(eff, 99) > core.EFFORT_ORDER[max_effort]:
            notes.append(f"{item}: effort {eff} exceeds max_effort {max_effort}")
            continue
        sc = (c["model"].get("scores") or {}).get(eff)
        if not isinstance(sc, (int, float)) or isinstance(sc, bool):
            notes.append(f"{item}: effort {eff} is not rated")
            continue
        if sc < floor:
            notes.append(f"{item}: score {sc} below {tier} floor {floor}")
            continue
        surviving.append({**c, "effort": eff, "score": sc})
    return surviving, notes


def _auto_ladder_rungs(core, cands, oprefs, floor, max_effort, switch_rung, extra_notes):
    start_c = cands[0]
    start_prov, start_e, start_sc = start_c["provider"], start_c["effort"], start_c["score"]
    rated_start = core._rated_efforts(start_c["model"], start_c["blocked_efforts"], max_effort=max_effort)
    rated_map = dict(rated_start)
    def_e = oprefs["defaults"].get(start_prov) or next((v for k, v in oprefs["defaults"].items() if core.norm(k) == core.norm(start_prov)), None)
    if def_e and def_e in rated_map and core.EFFORT_ORDER[def_e] > core.EFFORT_ORDER[start_e] and rated_map[def_e] >= floor:
        start_e, start_sc = def_e, rated_map[def_e]

    same_rungs, cur_max = [{**start_c, "effort": start_e, "score": start_sc}], start_sc
    for e, sc in rated_start:
        if core.EFFORT_ORDER[e] > core.EFFORT_ORDER[start_e] and sc > cur_max:
            same_rungs.append({**start_c, "effort": e, "score": sc})
            cur_max = sc
    for c in cands[1:]:
        if c["provider"] != start_prov or c["pair"] == start_c["pair"]:
            continue
        emerg = c["blocked_efforts"]
        for e, sc in core._rated_efforts(c["model"], emerg, max_effort=max_effort):
            if sc > cur_max:
                same_rungs.append({**c, "effort": e, "score": sc})
                cur_max = sc
    same_rungs = same_rungs[: oprefs["max_escalations"] + 1]

    ladder_top = max(r["score"] for r in same_rungs)
    others = [c for c in cands if c["provider"] != start_prov]
    for c in others:
        emerg = c["blocked_efforts"]
        hit = next(((e, sc) for e, sc in core._rated_efforts(c["model"], emerg, max_effort=max_effort) if sc > ladder_top), None)
        if hit:
            switch_rung = {**c, "effort": hit[0], "score": hit[1]}
            break
    if not switch_rung and others:
        scored = [
            (te[1], -idx, c, te[0]) for idx, c in enumerate(others)
            for te in [core.top_effort(c["model"], c["blocked_efforts"], max_effort=max_effort)]
            if te
        ]
        if scored:
            sc, _, c, e = max(scored)
            switch_rung = {**c, "effort": e, "score": sc}
            extra_notes.append(f"provider switch is not an escalation (score {sc} <= ladder top {ladder_top})")
    return same_rungs, switch_rung


def _compute_orchestrator_ladder(
    core,
    catalog, assets, avail, floors, coord, now, fail_on_low=False, ladder_override=None, max_escalations_override=None, *, ctx=None
):
    """Pure orchestrator ladder solver -> `(start_rung, same_rungs, switch_rung, notes, stop)`."""
    ctx = ctx or core.RankingContext(catalog, assets, now, role="orchestrator")
    oprefs, pref_notes = core._orchestrator_prefs(assets)
    if ladder_override is not None:
        oprefs = {**oprefs, "ladder": ladder_override}
    if max_escalations_override is not None:
        oprefs = {**oprefs, "max_escalations": max_escalations_override}
    tier, max_effort = oprefs["tiers"][coord], oprefs["max_effort"]
    floor = floors[tier]

    same_rungs, switch_rung, extra_notes = [], None, list(pref_notes)
    if oprefs["ladder"] != "auto":
        surviving, exp_notes = _eval_explicit_ladder(
            core=core, ladder_items=oprefs["ladder"], catalog=catalog, assets=assets, avail=avail, tier=tier,
            floor=floor, floors=floors, max_effort=max_effort, now=now, fail_on_low=fail_on_low, ctx=ctx,
        )
        extra_notes.extend(exp_notes)
        if surviving:
            start_prov = surviving[0]["provider"]
            same_rungs = [r for r in surviving if r["provider"] == start_prov][: oprefs["max_escalations"] + 1]
            switch_rung = next((r for r in surviving if r["provider"] != start_prov), None)
        else:
            extra_notes.append("explicit orchestrator ladder had no usable entry; falling back to auto")

    if not same_rungs:
        cands, notes, reasons = core.rank_candidates(
            avail, ctx, floor=floor, floors=floors, task_tier=tier,
            fail_on_low=fail_on_low, max_effort=max_effort, exclude_coordinator=True,
        )
        extra_notes.extend(notes)
        if not cands:
            saw_ex_tier, earliest_dt, resume_needs, ex_cands = core.exhausted_tier_candidates(
                catalog=catalog, assets=assets, available=avail, tier=tier, floor=floor, now=now,
                max_effort=max_effort, exclude_coordinator=True,
            )
            if saw_ex_tier and reasons["threshold"] == 0:
                if not resume_needs.lower().startswith("provider:") and ex_cands:
                    resume_needs = f"provider:{ex_cands[0]['provider']}/{ex_cands[0]['model']['id']}"
                return None, [], None, extra_notes, {"rc": 4, "tier": tier, "floor": floor, "earliest_dt": earliest_dt, "resume_needs": resume_needs, "cause": ""}
            if reasons["threshold"] > 0 or (reasons["gated"] > 0 and reasons["tier"] == 0 and reasons["exhausted"] == 0):
                return None, [], None, extra_notes, {"rc": 3, "tier": tier, "floor": floor, "earliest_dt": None, "resume_needs": None, "cause": core._gate_cause(reasons)}
            return None, [], None, extra_notes, {"rc": 2, "tier": tier, "floor": floor, "earliest_dt": None, "resume_needs": None, "cause": ""}

        same_rungs, switch_rung = _auto_ladder_rungs(
            core=core, cands=cands, oprefs=oprefs, floor=floor, max_effort=max_effort, switch_rung=switch_rung,
            extra_notes=extra_notes,
        )

    return same_rungs[0], same_rungs, switch_rung, extra_notes, {"rc": 0, "tier": tier, "floor": floor, "max_escalations": oprefs["max_escalations"]}


def _orch_action_suffix(core, switch_rung, name_rung=False, target=None):
    """Suffixes of select's orchestrator `action:` line, reused by `defer` refusals and `exhaust --self`; those pass
    `name_rung` so the clause names the phase-boundary provider-switch rung and is not read as a gate on the self-switch."""
    if switch_rung and target:
        detail = f" to {core._cand_ref(switch_rung)}" if name_rung else ""
        sw = "; " + core._sibling_module("orch_coordinator_routing").approval(target, "approve provider switch" + detail, "stay on the current provider")
    elif switch_rung and name_rung:
        sw = f"; ask the user before the phase-boundary provider switch to {core._cand_ref(switch_rung)}"
    else:
        sw = "; ask the user before the provider switch" if switch_rung else ""
    return sw + "; log it with --role orchestrator --rubric <rubric>"


def _eval_select_orchestrator(core, a, catalog, assets, avail, floors, now, ap=None, assets_exists=False, record_followups=True):
    """Evaluate orchestrator effort/model ladder and optional cross-provider switch without printing."""
    lines = []
    target = core._sibling_module("orch_coordinator_routing").coordinator(core, a) if core._opt_bool(a, "_route_approvals") else None
    detail = lambda s: lines.append(s) if core._FULL else None

    def _stop(rc, kind, action, resume_iso=None):
        return {
            "rc": rc,
            "kind": kind,
            "lines": lines,
            "action": action,
            "candidate": None,
            "provider": None,
            "reviewer_stage": None,
            "provisional": False,
            "resume_iso": resume_iso,
        }

    if core._opt_str(a, "implementer"):
        lines.append("error: --implementer cannot be used with --role orchestrator")
        return _stop(1, "error", "fix select arguments (drop --implementer for --role orchestrator) and rerun select")
    coord = core._opt_int(a, "coordination")
    if coord is None or coord not in (0, 1, 2):
        lines.append("error: --coordination 0|1|2 is required for --role orchestrator")
        return _stop(1, "error", "fix --coordination (0|1|2 required for --role orchestrator) and rerun select")
    phase, cur_raw = core._opt_str(a, "phase"), core._opt_str(a, "current")
    cur = core._parse_pme(cur_raw, allow_slash=True) if cur_raw else None
    if bool(phase) != bool(cur_raw) or (cur_raw and not cur):
        lines.append("error: --phase plan|review|supervise and --current provider:model@effort go together for --role orchestrator")
        return _stop(1, "error", "fix --phase/--current (pass both; --current is the orchestrator's base rung) and rerun select")
    if cur and not core._match_catalog_offer(avail, core._catalog_model_resolver(catalog), cur[0], cur[1])[0]:
        return _stop(1, "error", "fix --current using the current harness discovery and rerun select")
    fail_on_low, ref_arg = bool(a.fail_on_low), core._opt_str(a, "ref")
    ignored = [
        flag for flag, present in (
            ("--complexity", bool(core._opt_str(a, "complexity")) and not hasattr(assets, "approval_context")),
            ("--risk", bool(core._opt_str(a, "risk")) and not hasattr(assets, "approval_context")),
            ("--ui", core._opt_bool(a, "ui")),
            ("--prefer-family", bool(core._opt_str(a, "prefer_family"))),
            ("--fallback", bool(core._opt_str(a, "fallback"))),
            ("--below-tier", bool(core._opt_str(a, "below_tier"))),
        ) if present
    ]
    ignored_line = f"note: ignored for --role orchestrator: {', '.join(ignored)}" if ignored else None

    ctx = core.RankingContext(catalog, assets, now, role="orchestrator",
                              complexity=core._opt_str(a, "complexity"), risk=core._opt_str(a, "risk"))
    _, same_rungs, switch_rung, extra_notes, info = _compute_orchestrator_ladder(
        core=core,
        catalog=catalog, assets=assets, avail=avail, floors=floors, coord=coord, now=now, fail_on_low=fail_on_low, ctx=ctx,
    )
    tier, floor, stop_rc = info["tier"], info["floor"], info["rc"]
    if stop_rc != 0:
        if ignored_line:
            lines.append(ignored_line)
        if core._FULL:
            lines.append("NO CANDIDATE:" + "".join("\n  " + n for n in extra_notes))
        else:
            lines.extend(core._note_lines(extra_notes))
        if stop_rc == 4:
            sched_iso, sched_line = core._schedule_resume_line(f"orchestrator {tier} candidates", info["earliest_dt"])
            if sched_line:
                lines.append(sched_line)
            rec = False
            if record_followups:
                rec, rline = core._record_resume_lines(
                    ap=ap, ref=core._resume_ref(ref_arg, assets_exists), needs=info["resume_needs"],
                    after_iso=sched_iso, now=now, fail_on_low=fail_on_low,
                )
                lines.append(rline)
            return _stop(4, "hold", core._stop_action_text(
                rc=4, resume_iso=sched_iso, recorded=rec,
            ), resume_iso=sched_iso)
        if stop_rc == 3:
            cause = info["cause"]
            result = _stop(3, "ask" if cause == "ask" else "stop", core._stop_action_text(
                rc=3, resume_iso=None, who="", cause=cause,
            ))
            result["approval_kind"] = "spend" if cause == "ask" else None
            return result
        result = _stop(2, "stop", core._stop_action_text(rc=2, resume_iso=None, notes=extra_notes))
        result["approval_kind"] = "no-tier"
        return result

    lines.append(f"orchestrator tier {tier} (>= {floor}; coordination {coord})")
    lines.append("ladder: " + " -> ".join(core._cand_ref(r) for r in same_rungs))
    if switch_rung:
        lines.append(f"provider switch (phase boundary, ask coordinator {target} first): {core._cand_ref(switch_rung)}" if target else
                     f"provider switch (phase boundary, ask the user first): {core._cand_ref(switch_rung)}")
    if core._FULL:
        for r in same_rungs:
            detail(f"  rung: {core._fmt_cand(r)}")
        if switch_rung:
            detail(f"  switch: {core._fmt_cand(switch_rung)}")
    if ignored_line:
        lines.append(ignored_line)
    if not phase:
        lines.extend(core._picked_pace_notes(same_rungs[0], len(same_rungs) + bool(switch_rung)))
    lines.extend(core._note_lines(extra_notes))
    phase_act = None
    if phase:
        line, phase_act = _phase_effort(
            core=core, catalog=catalog, assets=assets, oprefs=core._orchestrator_prefs(assets)[0], phase=phase,
            cur=cur, now=now,
        )
        lines.append(line)
    act = phase_act or (
        f"launch the orchestrator on {core._dispatch_ref(same_rungs[0])}; "
        "climb the ladder only on an escalation trigger (references/escalation.md)"
        + _orch_action_suffix(core, switch_rung, target=target)
    )
    return {
        "rc": 0,
        "kind": "dispatch_orchestrator",
        "in_place": phase_act is not None,
        "lines": lines,
        "action": act,
        "candidate": same_rungs[0],
        "same_rungs": same_rungs,
        "switch_rung": switch_rung,
        "tier": tier,
        "provider": same_rungs[0]["provider"],
        "reviewer_stage": None,
        "provisional": False,
        "resume_iso": None,
    }


def _phase_effort(core, catalog, assets, oprefs, phase, cur, now):
    """`(line, action)` for the orchestrator's effort at a phase boundary: plan keeps the base rung `cur`, review takes the
    next higher rated effort (<= max_effort), supervise the next lower one (never below low); same model and provider.
    `action` is None while `preferences.orchestrator.phase_effort` is off (the line is then a note)."""
    prov, mid, eff = cur
    m = core._rung_model(catalog, mid)
    here = core._offer_ref(prov, mid, eff)
    pool = core._provider_config(assets, prov)
    avoid = core._assets.model_avoid_match(assets, core._catalog_model_resolver(catalog))
    if core.model_policy(pool, mid, m, avoid=avoid) == "avoid":
        return f"note: {here} is excluded by policy", None
    if oprefs["phase_effort"] != "on":
        return f"note: phase effort is off (preferences.orchestrator.phase_effort); stay on {here}", None
    allowed, emerg = core._emergency_access(catalog, assets, m, prov, now)
    emerg = core._sibling_module("orch_dispatch_candidates")._instance_blocked(
        core, pool, emerg,
    )
    rated = core._rated_efforts(m, emerg, max_effort=oprefs["max_effort"]) if allowed else []
    rank, cur_sc = core.EFFORT_ORDER.get(eff, 99), core._rung_score(m, eff)
    new = eff
    if phase == "review":
        new = next((e for e, v in rated if core.EFFORT_ORDER.get(e, 99) > rank and (cur_sc is None or v > cur_sc)), eff)
    elif phase == "supervise":
        new = next((e for e, _ in reversed(rated) if core.EFFORT_ORDER["low"] <= core.EFFORT_ORDER.get(e, 99) < rank), eff)
    to = core._offer_ref(prov, mid, new)
    return f"phase effort: {phase} -> {to}", (f"at this phase boundary switch the orchestrator in place to {to}" if new != eff else f"stay on {here}")


def select_orchestrator(core, a, catalog, assets, avail, floors, now, ap=None, assets_exists=False):
    """Select an orchestrator effort/model ladder and optional cross-provider switch."""
    res = _eval_select_orchestrator(
        core=core, a=a, catalog=catalog, assets=assets, avail=avail, floors=floors, now=now, ap=ap,
        assets_exists=assets_exists,
    )
    for line in res["lines"]:
        print(line)
    core._action(res["action"])
    return res["rc"]
