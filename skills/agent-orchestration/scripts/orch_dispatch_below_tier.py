"""Below-tier selection and staged dispatch."""


def _stage_below_tier(core, *, a, catalog, assets, now, ap, record_followups, lines, detail, floors, avail, tier, below_cands, ex_cands, ref_val, earliest_iso, resume_iso, resume_needs, fmt, rt, notes):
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
    lines.extend(core._due_lines(core.due_followups(catalog, assets, now, available=avail), catalog, assets, avail, a=a, ap=ap))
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
        "candidates": below_cands,
        "target": target,
        "tier": tier,
        "provider": impl["provider"],
        "reviewer_stage": None,
        "provisional": False,
        "resume_iso": resume_iso,
    }


def _select_below_tier(core, *, a, catalog, assets, now, ap, assets_exists, record_followups, lines, detail, floors, avail, tier, prefer_family, below_tier_mode, ref_arg, history, notes, reasons, native_review):
    below_cands, _, _ = core.rank_candidates(
        avail, core.RankingContext(catalog, assets, now, role="implementer", complexity=a.complexity, risk=a.risk),
        floor=0, floors=floors,
        ui_primary=bool(a.ui),
        prefer_family=prefer_family,
        fail_on_low=bool(a.fail_on_low),
        pick_top=True,
        task_floor=floors[tier], order="score", history=history, lines=lines, demote_handbacks=True,
    )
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
            fail_on_low=bool(a.fail_on_low), risk=a.risk, below_tier_mode=below_tier_mode, impl_below_tier=True, complexity=a.complexity,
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
        lines.extend(core._due_lines(core.due_followups(catalog, assets, now, available=avail), catalog, assets, avail, a=a, ap=ap))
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
            "candidates": below_cands,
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
            "action": core._stop_action_text(rc=4, resume_iso=sched_iso, recorded=rec),
            "candidate": None,
            "provider": None,
            "reviewer_stage": None,
            "provisional": False,
            "resume_iso": sched_iso,
        }
    if reasons["threshold"] > 0 or (reasons["gated"] > 0 and reasons["tier"] == 0 and reasons["exhausted"] == 0):
        cause = core._gate_cause(reasons)
        return {
            "rc": 3,
            "kind": "ask" if cause == "ask" else "stop",
            "approval_kind": "spend" if cause == "ask" else None,
            "lines": lines,
            "action": core._stop_action_text(rc=3, resume_iso=None, who="", cause=cause),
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
        "approval_kind": "no-tier",
        "action": core._stop_action_text(rc=2, resume_iso=None, notes=notes),
        "candidate": None,
        "provider": None,
        "reviewer_stage": None,
        "provisional": False,
        "resume_iso": None,
    }
