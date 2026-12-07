"""Selection policy, fallbacks and command output."""

import os


DEFAULT_SELECT_ROLE = "implementer"


EARLY_HANDBACK_LIMIT = 2


EARLY_HANDBACK_WINDOW_HOURS = 24


def _gate_cause(reasons):
    """Why a `select` exit `3` dispatched nothing: `low` (--fail-on-low), `ask` (emergency or pay-per-use under `ask`), or `excluded`."""
    return "low" if reasons["threshold"] > 0 else "ask" if reasons["askable"] > 0 else "excluded"


def _stop_action_text(rc, resume_iso, who="", cause="", notes=(), recorded=True):
    """`action:` text for a `select` exit that dispatches nothing (2, 3 or 4); `who` names a held step such as the review."""
    if rc == 2:
        research = any("research-unrated" in n for n in notes)
        return "no tier match: " + ("run references/research-unrated.md or ask the user" if research else "ask the user")
    if rc == 4:
        fu_msg = (
            "follow-up in place: schedule its wakeup"
            if recorded == "in_place"
            else "follow-up recorded: schedule its wakeup"
            if recorded
            else "no follow-up was recorded (no --ref): add one with followups --add --kind resume"
        )
        return f"hold {who + ' ' if who else ''}until {resume_iso or 'the earliest reset (time unknown)'}; {fu_msg}"
    if cause == "low":
        return (
            "rerun select without --fail-on-low and dispatch its " + ("reviewer" if who else "candidate")
            + " (hold only if the user asked to preserve this pool)"
        )
    if cause == "ask":
        return "ask the user once (only emergency or pay-per-use models remain, and spending them needs approval)"
    return "no usable model: report to the user (pay-per-use under `never` and `policy: avoid` stay excluded)"


def _stop_action(core, rc, resume_iso, who="", cause="", notes=(), recorded=True):
    """Print the `action:` line for a `select` exit that dispatches nothing (2, 3 or 4)."""
    core._action(_stop_action_text(rc=rc, resume_iso=resume_iso, who=who, cause=cause, notes=notes, recorded=recorded))


def _queue_short_reset(core, target, lines, ap, ref, now, record):
    when = (target["reset_dt"] + core.RESUME_MARGIN).isoformat(timespec="seconds")
    provider = target["provider"]
    if record:
        _, line = core._record_resume_lines(ap=ap, ref=ref, needs=f"provider:{provider}/{target['model']['id']}", after_iso=when, now=now)
        lines.append(line)
    return {
        "rc": 0,
        "kind": "queue_step",
        "lines": lines,
        "action": f"queue only this step until {when} (short quota reset for {provider}); schedule a retry and continue other work",
        "candidate": None,
        "provider": None,
        "reviewer_stage": None,
        "provisional": False,
        "resume_iso": when,
    }


def _select_manual_reset(core, a, catalog, assets, avail, tier, floors, now, max_effort=None, exclude_coordinator=False):
    """Preview recovery with the normal selector and ask only if a restored offer wins."""
    providers = (assets or {}).get("providers") or []
    restored = {}
    floor = floors[tier]
    for p in providers:
        if p.get("manual_reset") is not True:
            continue
        pid = p["id"]
        offered = [pair for pair in avail if core._pool_id(assets, pair.partition(":")[0]) == pid]
        saw, _, _, _ = core.exhausted_tier_candidates(
            catalog=catalog, assets=assets, available=offered, tier=tier, floor=floor, now=now,
            max_effort=max_effort, exclude_coordinator=exclude_coordinator,
        )
        if not saw:
            continue
        usable, _, _ = core.candidates(
            catalog=catalog, assets=assets, available=offered, floor=floor, floors=floors, now=now,
            max_effort=max_effort, exclude_coordinator=exclude_coordinator,
        )
        if usable:
            continue

        pool = {**p, "status": "ok"}
        if isinstance(p.get("groups"), list):
            pool["groups"] = [
                {**g, "status": "ok" if core.group_state(g, now)[0] == "exhausted" else g.get("status", "ok"),
                 "exhausted_models": {}}
                if isinstance(g, dict) else g for g in p["groups"]
            ]
        restored[pid] = pool

    if not restored:
        return None

    simulated = {**assets, "providers": [restored.get(p.get("id"), p) for p in providers]}
    preview = _eval_select(core=core, a=a, record_followups=False, assets_override=simulated)
    winner = preview["candidate"]
    if winner is None or core._pool_id(assets, winner["provider"]) not in restored or winner["score"] < floor:
        return None

    pid = winner["provider"]
    p, _, _ = core.provider_state(assets, pid, now)
    mid = winner["pair"].partition(":")[2]
    model = winner["model"]
    group = core.model_group(p, mid, model)
    scoped = group is not None and (core.group_state(group, now)[0] == "exhausted" or bool(core._locked(group, mid, model, now)))
    fallback = _eval_select(core=core, a=a, record_followups=False, assets_override=assets)
    return _manual_reset_selection(fallback, pid, scoped=scoped)


def _manual_reset_action(provider, fallback=None, scoped=False):
    confirm = f"orch.py status {provider} ok"
    if scoped:
        confirm += " and clear the reset group's or model's exhaustion in assets.yaml"
    if not fallback:
        fallback = "run select with the exhausted model removed to find a fallback"
    return (
        f"ask the user once to apply the manual reset for {provider}; "
        f"after confirmation run {confirm} and rerun select; if the user declines or does not respond, {fallback}"
    )


def _manual_reset_selection(res, provider, scoped=False):
    if res["kind"] == "error":
        return res
    return {**res, "rc": 3, "kind": "ask", "candidate": None, "provider": None, "resume_iso": None,
            "action": _manual_reset_action(provider, res["action"], scoped=scoped)}


def _eval_select(core, a, record_followups=True, manual_reset=False, assets_override=None, note_pending=False, gate=None):
    """Run select's exact filtering, ranking, fallback, and reviewer logic without printing."""
    now = core.get_now(core._opt_str(a, "now"))
    ap = core._opt_str(a, "assets") or core.def_assets()
    catalog = core.load_catalog_with_local(core.DEF_CATALOG if not core._opt_str(a, "catalog") else core._opt_str(a, "catalog"), ap)
    assets_exists = os.path.exists(ap)
    assets = core._asset_view(assets_override) if assets_override is not None else core._assets_at(ap, validate=True) if assets_exists else None
    if note_pending:
        assets = core._observe_followups(ap, assets, now)

    def evaluate(snapshot, record):
        return _eval_selection(
            core=core, a=a, catalog=catalog, assets=snapshot, now=now, ap=ap, assets_exists=assets_exists, record_followups=record,
            manual_reset=manual_reset,
        )

    if gate is not None:
        gate.inputs = lambda: core._selection_gate_inputs(a, assets, catalog)
        gate.assets, gate.now = assets, now
    result = evaluate(assets, record_followups)
    if note_pending and result["kind"] != "error":
        stale = sum(core._expired_followup(fu, assets, now)
                    for fu in (assets or {}).get("followups") or [] if isinstance(fu, dict))
        if stale:
            result["lines"].append(f"note: {stale} stale follow-up(s); run orch.py followups --stale")
    if note_pending and result["kind"] != "error":
        result["lines"].extend(_pending_approval_notes(core, catalog, assets, evaluate, core._review_discovery(a)))
    return result


def _pending_approval_notes(core, catalog, assets, evaluate, available=None):
    approvals = core._approval_lists(assets)
    pending = dict.fromkeys(
        (key, target, until) for key, entries in approvals.items()
        for _, target, until, _ in core._approval_entries(catalog, key, entries)
        if target is not None and isinstance(until, str)
    )
    if not pending:
        return []

    baseline = evaluate(assets, False)
    effects, notes = {}, []
    for key, target, until in pending:
        if (key, target) not in effects:
            snapshot = {
                name: ({**value, key: [*approvals[key], target]} if name == "preferences" else value)
                for name, value in assets.items()
            }
            alternative = evaluate(snapshot, False)
            effects[key, target] = (alternative["rc"], alternative["action"]) != (baseline["rc"], baseline["action"])
        if effects[key, target]:
            shown = target
            if available is not None:
                offered = {part.strip() for pair in available for part in (pair.partition(":")[0], pair.partition(":")[2])}
                base = target.removesuffix(":*").partition("@")[0]
                if base not in offered:
                    shown = "for a discovered offer"
            notes.append(f"note: {key} {shown} ({until}) is pending; run probe to pin its reset, then rerun select")
    return core._capped(dict.fromkeys(notes))


def _handback_rung(core, resolve, value):
    parsed = core._parse_pme(value, allow_slash=True)
    if parsed:
        provider, model, effort = parsed
        entry, _ = resolve(model)
        return provider, entry["id"] if entry else core.norm(model), effort
    return None


def _early_handbacks(core, path, resolve, now, hours, *, repo=None, ref=None):
    counts = {}
    for _, row in core._ledger_entries(path):
        if row.get("event") != "complete" or row.get("outcome") != "incomplete" or core._entry_role(row) != "implementer":
            continue
        if ref is not None and (row.get("repo"), core._ledger_ref_key(row.get("ref"))) != (repo, ref):
            continue
        stamp = core._ts(row)
        if stamp is None or not 0 <= (now - stamp).total_seconds() <= hours * 3600:
            continue
        if rung := _handback_rung(core, resolve, row.get("effective")):
            counts.setdefault(rung, set()).add((row.get("repo"), core._ledger_ref_key(row.get("ref")), row.get("run_id")))
    return {rung: len(runs) for rung, runs in counts.items()}


def _rank_handbacks(core, a, catalog, assets, ap, now):
    limit = core._process_option({}, "early_handback_limit", core._preference(assets, "select.early_handback_limit"),
                            EARLY_HANDBACK_LIMIT, core._NONNEGATIVE_INT)
    hours = core._process_option({}, "early_handback_window_hours", core._preference(assets, "select.early_handback_window_hours"),
                            EARLY_HANDBACK_WINDOW_HOURS)
    counts = (
        _early_handbacks(
            core=core, path=core._opt_str(a, "ledger") or core.def_ledger(ap),
            resolve=core._catalog_model_resolver(catalog), now=now, hours=hours,
        )
        if limit else {}
    )

    def rank(rows, key):
        demoted = {}
        for row in rows:
            rung = (row["provider"], row["model"]["id"], row["effort"])
            if (count := counts.get(rung, 0)) and count >= limit:
                demoted[rung] = count
        rows.sort(key=lambda row: ((row["provider"], row["model"]["id"], row["effort"]) in demoted, key(row)))
        return core._capped(f"note: demoted {provider}:{model}@{effort} ({count} early handbacks in {hours}h)"
                       for (provider, model, effort), count in sorted(demoted.items()))

    return rank


def _select_available_implementer(core, a, catalog, assets, now, ap, assets_exists, record_followups, lines, detail, floors, avail, tier, prefer_family, fallback_mode, below_tier_mode, ref_arg, cands, notes, native_review):
    impl = cands[0]
    fmt = core._fmt_cand
    target = None
    if not a.fail_on_low:
        target = core._short_reset_target(
            catalog=catalog, assets=assets, avail=avail, meet=cands, pick=impl, tier=tier, floor=floors[tier], now=now, ui=a.ui,
            prefer_family=prefer_family, allow_unknown_pace=True,
        )
        if target and (target.get("confirmed_short_reset") or all(c["over_pace"] for c in cands)):
            lines.extend(core._note_lines(notes))
            return _queue_short_reset(
                core=core, target=target, lines=lines, ap=ap, ref=core._resume_ref(ref_arg, assets_exists), now=now, record=record_followups,
            )

    pref_need = None
    pref_kind = None
    provisional = False
    skipped_followup = False
    if a.ui and "ui-ux-review" not in (impl["model"].get("strengths") or []):
        pref_need = "ui-ux-review"
        pref_kind = "ui-review"
    elif prefer_family and not core._model_matches_need(m=impl["model"], need=prefer_family):
        pref_need = prefer_family.strip().lower()
        pref_kind = "preferred-review"

    if pref_need:
        pref_state, earliest = core.classify_unmet_preference(
            catalog=catalog, assets=assets, available=avail, need=pref_need, floor=floors[tier], now=now, fail_on_low=bool(a.fail_on_low)
        )
        if pref_state == "not-offered":
            lines.append(
                "[note] preferred option unavailable in this harness; "
                f"using best available model ({fmt(impl)})"
            )
        else:
            reset_txt = earliest or "unknown"
            if fallback_mode == "defer":
                detail(
                    f"DEFER: preferred {pref_need} exhausted (earliest reset: {reset_txt}). "
                    "Recommend waiting for reset (non-urgent work)."
                )
                detail(f"  fallback if urgent: {fmt(impl)}")
                lines.extend(core._note_lines(notes))
                when = core._plus_margin(earliest)
                return {
                    "rc": 3,
                    "kind": "hold",
                    "lines": lines,
                    "action": (
                        f"hold until {when or 'the preferred model renews (time unknown)'} "
                        f"(preferred {pref_need} exhausted); record a resume follow-up"
                    ),
                    "candidate": None,
                    "provider": None,
                    "reviewer_stage": None,
                    "provisional": False,
                    "resume_iso": when,
                    "pref_need": pref_need,
                }
            if fallback_mode == "ask":
                detail(
                    f"ASK: preferred {pref_need} exhausted (earliest reset: {reset_txt}). "
                    f"Ask the user once: proceed provisionally with {fmt(impl)} (and queue follow-up review) or wait for reset?"
                )
                lines.extend(core._note_lines(notes))
                return {
                    "rc": 3,
                    "kind": "ask",
                    "lines": lines,
                    "action": (
                        f"ask the user once (preferred {pref_need} exhausted: proceed provisionally with "
                        f"{core._dispatch_ref(impl)} and queue a follow-up review, or wait until {core._plus_margin(earliest) or 'it renews'})"
                    ),
                    "candidate": None,
                    "provider": None,
                    "reviewer_stage": None,
                    "provisional": False,
                    "resume_iso": core._plus_margin(earliest),
                }
            # proceed (default)
            provisional = True
            detail(
                f"[provisional] preferred {pref_need} exhausted (earliest reset: {reset_txt}); "
                "proceeding with fallback model — follow-up review required"
            )
            if assets_exists or ref_arg:
                if record_followups:
                    fu_entry = {
                        "kind": pref_kind,
                        "ref": ref_arg or "current-task",
                        "needs": pref_need,
                    }
                    if earliest:
                        fu_entry["after"] = earliest
                    core.record_followup(ap, fu_entry, now=now)
                    lines.append(f"followup recorded: [{fu_entry['kind']}] {fu_entry['ref']} (needs {pref_need}, after {reset_txt})")
                    assets = core._assets_at(ap)
            else:
                skipped_followup = True

    detail(f"implementer: {fmt(impl)}")

    rt = core.reviewer_tier(tier, a.risk)
    pick, wait, *_ = core.choose_reviewer(
        catalog=catalog, assets=assets, avail=avail, floors=floors, rt=rt, now=now, impl_model=impl["model"], fail_on_low=bool(a.fail_on_low),
        risk=a.risk, below_tier_mode=below_tier_mode, impl_effort=impl["effort"],
    )
    if pick:
        lines.extend(core._reviewer_lines(rt=rt, pick=pick, impl_model=impl["model"], floor=floors[rt], native_review=native_review))
    elif wait:
        detail(
            f"reviewer ({rt}): high-risk work under {below_tier_mode} takes a reviewer meeting {rt} (>= {floors[rt]}); "
            f"wait for one to renew (needs {wait[1]})"
        )
    lines.extend(core._picked_pace_notes(impl, len(cands), short_reset=bool(target)))
    lines.extend(core._note_lines(notes))
    lines.extend(core._due_lines(core.due_followups(catalog, assets, now, available=avail), catalog, assets, avail))
    act = (
        f"dispatch {core._dispatch_ref(impl)} now; choose the reviewer when its step starts"
        + ("; mark it provisional (log --provisional)" if provisional else "")
        + ("; no assets file, so no follow-up was recorded: queue the preferred-model review yourself" if skipped_followup else "")
    )
    return {
        "rc": 0,
        "kind": "dispatch",
        "lines": lines,
        "action": act,
        "candidate": impl,
        "provider": impl["provider"],
        "reviewer_stage": None,
        "provisional": provisional,
        "resume_iso": None,
        "pref_need": pref_need,
    }


def _stage_below_tier(core, a, catalog, assets, now, ap, record_followups, lines, detail, floors, avail, tier, below_cands, ex_cands, ref_val, earliest_iso, resume_iso, resume_needs, fmt, rt, notes):
    impl = below_cands[0]
    target = ex_cands[0] if ex_cands else None
    reset_txt = earliest_iso or "unknown"
    resume_txt = resume_iso or "reset + 2m"
    resume_sched_txt = f"; schedule phase 2 resume at {resume_iso}" if resume_iso else ""
    target_txt = (
        f"{target['provider']} / {target['model']['id']} @ {target['effort']} "
        f"(score {target['score']}, policy {target['policy']})"
        if target
        else f"first usable {tier} (>= {floors[tier]}) model"
    )
    detail(
        f"STAGE (below_tier=stage): no usable candidate meets {tier} (>= {floors[tier]}); "
        f"starting phase 1 below tier (earliest {tier} reset: {reset_txt}{resume_sched_txt})."
    )
    detail(f"implementer (phase 1, low-risk only — read, plan, failing tests/red; below {tier}): {fmt(impl)}")
    detail(
        f"phase 2 (risky change, destructive steps, review; requires {tier} >= {floors[tier]}): "
        f"at the phase 1 boundary switch same child in place to {target_txt} immediately. "
        "Send one continue message only for a verified or observed (harness, provider) pair that resumes "
        f"own-provider quota stops (references/harnesses.md); otherwise wait for the scheduled resume at {resume_txt}, "
        "a double check that re-reads the child and acts only while it is idle. "
        f"A harness that cannot switch in place should defer the new Phase 2 child until {resume_txt}; "
        f"on a harness without a scheduler, report the reset time ({reset_txt}) to the user."
    )
    if record_followups:
        _, rline = core._record_resume_lines(
            ap=ap, ref=ref_val, needs=resume_needs, after_iso=resume_iso, now=now, fail_on_low=bool(a.fail_on_low),
        )
        lines.append(rline)
        if ref_val:
            assets = core._assets_at(ap)
    if a.risk == "high":
        detail(f"reviewer ({rt}): high-risk work under stage takes a reviewer meeting {rt} (>= {floors[rt]}); select it when the review step starts in phase 2")
    else:
        detail(f"reviewer ({rt}): select when the review step starts in phase 2 (fallback order)")
    lines.extend(core._picked_pace_notes(impl, len(below_cands)))
    lines.extend(core._note_lines(notes))
    lines.extend(core._due_lines(core.due_followups(catalog, assets, now, available=avail), catalog, assets, avail))
    act = (
        f"stage: dispatch Phase 1 {core._dispatch_ref(impl)} now; switch to "
        + (core._cand_ref(target) if target else f"the first usable {tier} model")
        + f" at the Phase 1 boundary (earliest reset {reset_txt}), with a resume double check at {resume_iso or 'reset + 2m'}"
    )
    return {
        "rc": 0,
        "kind": "stage",
        "lines": lines,
        "action": act,
        "candidate": impl,
        "target": target,
        "tier": tier,
        "provider": impl["provider"],
        "reviewer_stage": None,
        "provisional": False,
        "resume_iso": resume_iso,
    }


def _select_below_tier(core, a, catalog, assets, now, ap, assets_exists, record_followups, lines, detail, floors, avail, tier, prefer_family, below_tier_mode, ref_arg, rank, notes, reasons, native_review):
    below_cands, _, _ = core.candidates(
        catalog=catalog, assets=assets, available=avail,
        floor=0, floors=floors, now=now,
        ui_primary=bool(a.ui),
        prefer_family=prefer_family,
        fail_on_low=bool(a.fail_on_low),
        pick_top=True,
        task_floor=floors[tier],
    )
    lines.extend(rank(below_cands, lambda c: (-c["score"], c["key"])))
    saw_ex_tier, earliest_dt, resume_needs, ex_cands = core.exhausted_tier_candidates(
        catalog=catalog, assets=assets, available=avail,
        tier=tier, floor=floors[tier], now=now,
        ui_primary=bool(a.ui),
        prefer_family=prefer_family,
    )
    fmt = core._fmt_cand
    rt = core.reviewer_tier(tier, a.risk)

    # Staging/proceeding below tier only makes sense while a tier-meeting model waits on quota renewal.
    can_stage = bool(below_cands) and saw_ex_tier
    ref_val = core._resume_ref(ref_arg, assets_exists)
    earliest_iso = earliest_dt.isoformat(timespec="seconds") if earliest_dt else None
    resume_iso = (earliest_dt + core.RESUME_MARGIN).isoformat(timespec="seconds") if earliest_dt else None
    if can_stage and below_tier_mode == "stage":
        return _stage_below_tier(
            core=core, a=a, catalog=catalog, assets=assets, now=now, ap=ap, record_followups=record_followups, lines=lines, detail=detail,
            floors=floors, avail=avail, tier=tier, below_cands=below_cands, ex_cands=ex_cands, ref_val=ref_val, earliest_iso=earliest_iso,
            resume_iso=resume_iso, resume_needs=resume_needs, fmt=fmt, rt=rt, notes=notes,
        )

    if can_stage and below_tier_mode == "proceed":
        impl = below_cands[0]
        reset_txt = earliest_iso or "unknown"
        detail(
            f"[provisional] (below_tier=proceed): no usable candidate meets {tier} (>= {floors[tier]}, "
            f"earliest reset: {reset_txt}); proceeding with best available below-tier model for all phases "
            f"— tier-meeting ({tier}) re-review follow-up required"
        )
        if record_followups:
            _, rline = core._record_resume_lines(
                ap=ap, ref=ref_val, needs=resume_needs, after_iso=resume_iso, now=now, fail_on_low=bool(a.fail_on_low),
            )
            lines.append(rline)
            if ref_val:
                assets = core._assets_at(ap)
        detail(f"implementer: {fmt(impl)}")
        pick, wait, *_ = core.choose_reviewer(
            catalog=catalog, assets=assets, avail=avail, floors=floors, rt=rt, now=now, impl_model=impl["model"],
            fail_on_low=bool(a.fail_on_low), risk=a.risk, below_tier_mode=below_tier_mode, impl_below_tier=True, impl_effort=impl["effort"],
        )
        if pick:
            lines.extend(core._reviewer_lines(rt=rt, pick=pick, impl_model=impl["model"], floor=floors[rt], native_review=native_review))
        elif wait:
            detail(
                f"reviewer ({rt}): high-risk work under {below_tier_mode} takes a reviewer meeting {rt} (>= {floors[rt]}); "
                f"wait for one to renew (needs {wait[1]})"
            )
        lines.extend(core._picked_pace_notes(impl, len(below_cands)))
        lines.extend(core._note_lines(notes))
        lines.extend(core._due_lines(core.due_followups(catalog, assets, now, available=avail), catalog, assets, avail))
        act = (
            f"dispatch {core._dispatch_ref(impl)} now (below {tier}); choose the reviewer when its step starts; "
            "mark it provisional (log --provisional)"
        )
        return {
            "rc": 0,
            "kind": "dispatch",
            "lines": lines,
            "action": act,
            "candidate": impl,
            "provider": impl["provider"],
            "reviewer_stage": None,
            "provisional": True,
            "resume_iso": resume_iso,
        }

    if core._FULL:
        lines.append("NO CANDIDATE:" + ("".join("\n  " + n for n in notes)))
    else:
        lines.extend(core._note_lines(notes))
    if saw_ex_tier and reasons["threshold"] == 0:
        sched_iso, sched_line = core._schedule_resume_line(f"{tier} candidates", earliest_dt)
        if sched_line:
            lines.append(sched_line)
        rec = False
        if record_followups:
            rec, rline = core._record_resume_lines(
                ap=ap, ref=ref_val, needs=resume_needs, after_iso=sched_iso, now=now, fail_on_low=bool(a.fail_on_low),
            )
            lines.append(rline)
        return {
            "rc": 4,
            "kind": "hold",
            "lines": lines,
            "action": _stop_action_text(rc=4, resume_iso=sched_iso, recorded=rec),
            "candidate": None,
            "provider": None,
            "reviewer_stage": None,
            "provisional": False,
            "resume_iso": sched_iso,
        }
    if reasons["threshold"] > 0 or (reasons["gated"] > 0 and reasons["tier"] == 0 and reasons["exhausted"] == 0):
        cause = _gate_cause(reasons)
        return {
            "rc": 3,
            "kind": "ask" if cause == "ask" else "stop",
            "lines": lines,
            "action": _stop_action_text(rc=3, resume_iso=None, who="", cause=cause),
            "candidate": None,
            "provider": None,
            "reviewer_stage": None,
            "provisional": False,
            "resume_iso": None,
        }
    return {
        "rc": 2,
        "kind": "stop",
        "lines": lines,
        "action": _stop_action_text(rc=2, resume_iso=None, notes=notes),
        "candidate": None,
        "provider": None,
        "reviewer_stage": None,
        "provisional": False,
        "resume_iso": None,
    }


def _eval_selection(core, a, catalog, assets, now, ap, assets_exists, record_followups, manual_reset):
    lines = []
    detail = lambda s: lines.append(s) if core._FULL else None
    if assets is None:
        detail(f"[note] no assets file at {ap}: defaults (all providers ok, policy normal)")
    floors = {**core.FLOORS, **(core._preference(assets, "tier_floors") or {})}
    avail = [x.strip() for x in a.available.split(",") if x.strip()]
    bad = core.bad_available_entries(avail, catalog)
    if bad:
        lines.append("note: --available entries are not provider:model: " + ", ".join(core._capped([core._show_entry(x) for x in bad])))
        return {
            "rc": 1,
            "kind": "error",
            "lines": lines,
            "action": "fix --available (comma-separated <provider>:<model-id> pairs as discovery lists them) and rerun select; dispatch only the model its action line names",
            "candidate": None,
            "provider": None,
            "reviewer_stage": None,
            "provisional": False,
            "resume_iso": None,
        }
    excluded = set(core._opt_list(a, "exclude_provider"))
    if avail and excluded and all(pair.partition(":")[0] in excluded for pair in avail):
        item = core._opt_str(a, "ref") or "this item"
        return {"rc": 2, "kind": "stop", "lines": lines, "candidate": None, "provider": None, "reviewer_stage": None,
                "provisional": False, "resume_iso": None,
                "action": f"all candidates refused {item}; report to the owner with each refusal's provider and excerpt"}
    avail = [pair for pair in avail if pair.partition(":")[0] not in excluded]
    raw_role = core._opt_str(a, "role")
    impl_id = core._opt_str(a, "implementer")
    if raw_role == "orchestrator":
        coord = core._opt_int(a, "coordination")
        if manual_reset and coord in (0, 1, 2) and not core._opt_str(a, "phase"):
            oprefs, _ = core._orchestrator_prefs(assets)
            reset = _select_manual_reset(
                core=core, a=a, catalog=catalog, assets=assets, avail=avail, tier=oprefs["tiers"][coord], floors=floors, now=now,
                max_effort=oprefs["max_effort"], exclude_coordinator=True,
            )
            if reset:
                return reset
        res = core._eval_select_orchestrator(
            a=a, catalog=catalog, assets=assets, avail=avail, floors=floors, now=now, ap=ap, assets_exists=assets_exists,
            record_followups=record_followups,
        )
        res["lines"] = lines + res["lines"]
        return res
    if raw_role == "implementer" and impl_id:
        lines.append("error: --implementer cannot be used with --role implementer")
        return {
            "rc": 1,
            "kind": "error",
            "lines": lines,
            "action": "fix select arguments (use --role reviewer with --implementer, or drop --implementer) and rerun select",
            "candidate": None,
            "provider": None,
            "reviewer_stage": None,
            "provisional": False,
            "resume_iso": None,
        }
    if raw_role == "reviewer" and not impl_id:
        lines.append("error: --implementer is required for --role reviewer")
        return {
            "rc": 1,
            "kind": "error",
            "lines": lines,
            "action": "fix --implementer (required for --role reviewer) and rerun select",
            "candidate": None,
            "provider": None,
            "reviewer_stage": None,
            "provisional": False,
            "resume_iso": None,
        }
    eff_role = raw_role or ("reviewer" if impl_id else DEFAULT_SELECT_ROLE)
    complexity = core._opt_str(a, "complexity")
    risk = core._opt_str(a, "risk")
    if not complexity or not risk:
        lines.append(f"error: --complexity and --risk are required for --role {eff_role}")
        return {
            "rc": 1,
            "kind": "error",
            "lines": lines,
            "action": f"fill --complexity and --risk from classify for --role {eff_role}, then rerun select",
            "candidate": None,
            "provider": None,
            "reviewer_stage": None,
            "provisional": False,
            "resume_iso": None,
        }
    tier = core.TIER[complexity][risk]
    if manual_reset:
        reset_tier = core.reviewer_tier(tier, risk) if impl_id else tier
        reset = _select_manual_reset(core=core, a=a, catalog=catalog, assets=assets, avail=avail, tier=reset_tier, floors=floors, now=now)
        if reset:
            return reset
    prefer_family = core._opt_str(a, "prefer_family")
    fallback_mode = core._opt_str(a, "fallback") or core._preference(assets, "ui_fallback") or "proceed"
    below_tier_mode = core._opt_str(a, "below_tier") or core._preference(assets, "below_tier") or "stage"
    ref_arg = core._opt_str(a, "ref")
    ignored = [f for f, on in (("--coordination", core._opt_int(a, "coordination") is not None), ("--phase", bool(core._opt_str(a, "phase"))),
                               ("--current", bool(core._opt_str(a, "current")))) if on]
    if ignored:
        lines.append(f"note: ignored for --role {eff_role}: {', '.join(ignored)}")

    if impl_id:
        res = core._eval_select_reviewer(
            a=a, catalog=catalog, assets=assets,
            avail=avail, floors=floors, tier=tier,
            impl_id=impl_id,
            now=now,
            ap=ap,
            below_tier_mode=below_tier_mode,
            assets_exists=assets_exists,
            record_followups=record_followups,
        )
        res["lines"] = lines + res["lines"]
        return res

    rank_family = prefer_family or (None if a.ui else core._catalog_family(catalog, core._preference(assets, "implementer_family")))
    cands, notes, reasons = core.candidates(
        catalog=catalog, assets=assets, available=avail,
        floor=floors[tier], floors=floors, now=now,
        ui_primary=bool(a.ui),
        prefer_family=rank_family,
        fail_on_low=bool(a.fail_on_low),
    )
    rank = _rank_handbacks(core=core, a=a, catalog=catalog, assets=assets, ap=ap, now=now)
    lines.extend(rank(cands, lambda c: c["key"]))
    detail(f"tier {tier} (>= {floors[tier]})")
    native_review = len(core._review_families(core._exposed_review_models(catalog, assets, core._review_discovery(a)))) == 1
    if not cands:
        return _select_below_tier(
            core=core, a=a, catalog=catalog, assets=assets, now=now, ap=ap, assets_exists=assets_exists, record_followups=record_followups,
            lines=lines, detail=detail, floors=floors, avail=avail, tier=tier, prefer_family=prefer_family, below_tier_mode=below_tier_mode,
            ref_arg=ref_arg, rank=rank, notes=notes, reasons=reasons, native_review=native_review,
        )

    return _select_available_implementer(
        core=core, a=a, catalog=catalog, assets=assets, now=now, ap=ap, assets_exists=assets_exists, record_followups=record_followups,
        lines=lines, detail=detail, floors=floors, avail=avail, tier=tier, prefer_family=prefer_family, fallback_mode=fallback_mode,
        below_tier_mode=below_tier_mode, ref_arg=ref_arg, cands=cands, notes=notes, native_review=native_review,
    )


def select(core, a):
    core._begin(a)
    try:
        plan = core._selection_plan(a)
    except (OSError, ValueError) as exc:
        core._action(str(exc) if type(exc) is ValueError else "restore the selection plan and its receipts")
        return 1
    if core._selection_owner_answer(a, plan[0] if plan else None):
        return 0
    gate = core._Gate(a=a, gate="select")
    res = _eval_select(core=core, a=a, record_followups=True, manual_reset=True, note_pending=True, gate=gate)
    if rule := core._opt_str(a, "surface_rule"):
        print(f"surface: {core._rule_surface(rule)} ({rule})")
    for line in res["lines"]:
        print(line)
    if (not core._opt_str(a, "ref")
            and any(line.startswith(("followup recorded:", "followup updated:")) and "] current-task (" in line
                    for line in res["lines"])
            and next(core._checkout_forge_remotes(core._default_repo_dir(), None), None) is not None):
        print("note: pass --ref ITEM once the item exists")
    if res["kind"] in ("stage", "queue_step", "hold", "ask", "gate", "stop"):
        gate.retry_after = res.get("resume_iso")
        followups = core._gate_resume_entries(gate.ap, a.ref, gate.retry_after)
        reason = res["kind"] if res["kind"] != "stop" else "stop-" + str(res["rc"])
        gate.hold(reason, followups=followups)
        core._selection_action(a, plan, res["action"])
    else:
        if res["rc"] == 0:
            gate.passed()
        core._action(res["action"])
    return res["rc"]
