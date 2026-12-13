"""Reviewer model and effort selection."""

def reviewer_tier(tier, risk):
    return tier if risk != "high" else "T" + str(min(4, int(tier[1]) + 1))


def _higher_review_effort(core, candidate, impl_effort):
    rank = core.EFFORT_ORDER[impl_effort]
    for effort, score in core._rated_efforts(candidate["model"], candidate["blocked_efforts"]):
        if core.EFFORT_ORDER.get(effort, -1) > rank and score >= candidate["score"]:
            return {**candidate, "effort": effort, "score": score}
    return None


def _pick_reviewer(core, meet, anyc, impl_model, floor, impl_effort=None):
    """Return `(stage, candidate, below_tier)` for the first usable reviewer, or None.

    Try all reviewers meeting the floor first. Below the floor, take the best score
    from a different family if available, then from the implementer's family.
    """
    fam = impl_model["family"]
    same = core._sibling_module("orch_review_models").same_model
    diff = lambda c: c["model"]["family"] != fam and not same(core, c["model"], impl_model)
    same_fam = lambda c: c["model"]["family"] == fam and not same(core, c["model"], impl_model)
    same_model = lambda c: c["model"]["family"] == fam and same(core, c["model"], impl_model)
    order = (
        (1, meet, diff),
        (2, meet, same_fam),
        (3, meet, same_model),
        (4, anyc, diff),
        (5, anyc, lambda c: c["model"]["family"] == fam),
    )
    for stage, pool, pred in order:
        if stage == 3 and impl_effort in core.EFFORT_ORDER:
            hit = next((higher for c in pool if pred(c) and (higher := _higher_review_effort(core, c, impl_effort))), None)
            if hit is not None:
                return stage, hit, hit["score"] < floor
        hit = next((c for c in pool if pred(c)), None)
        if hit is not None:
            return stage, hit, hit["score"] < floor
    return None


def _reviewer_why(rt, pick, impl_model, floor, native_review=False):
    stage, c, below = pick
    if stage == 1 or native_review:
        return None
    reasons = {
        2: f"no different-family candidate meets {rt}; using a different model with fresh context",
        3: f"no other model meets {rt}; using the implementer's model in a fresh conversation",
        4: f"no candidate meets {rt}; using the best different-family score",
        5: f"no candidate meets {rt} and no different-family candidate is usable; using the best same-family score",
    }
    return reasons[stage] + (f" (below {rt}: score {c['score']} < {floor})" if below else "")


def _reviewer_lines(core, rt, pick, impl_model, floor, always=False, native_review=False):
    """Reviewer lines; the degradation note shows in compact mode only when the reviewer is the output (`always`)."""
    stage, c, _ = pick
    same_model = stage == 5 and core._sibling_module("orch_review_models").same_model(core, c["model"], impl_model)
    labels = {
        1: "different family",
        2: "same family, different model, fresh context",
        3: "same model, fresh conversation",
        4: "different family, below tier",
        5: ("same model, fresh conversation, below tier" if same_model
            else "same family, different model, fresh context, below tier"),
    }
    lines = []
    if core._FULL:
        lines.append(f"reviewer ({rt}, {labels[stage]}): {core._fmt_cand(c)}")
    why = _reviewer_why(rt, pick, impl_model, floor, native_review=native_review)
    if why and (always or core._FULL):
        lines.append(f"[note] reviewer degraded: {why}. State this in the report.")
    return lines


def print_reviewer(core, rt, pick, impl_model, floor, always=False, native_review=False):
    """Print the reviewer lines and return any degradation reason."""
    for line in _reviewer_lines(
        core=core, rt=rt, pick=pick, impl_model=impl_model, floor=floor, always=always, native_review=native_review,
    ):
        print(line)
    return _reviewer_why(rt, pick, impl_model, floor, native_review=native_review)


def _reviewer_action_suffix(pick, impl_model, native_review):
    if pick[1]["model"]["family"] != impl_model["family"]:
        return "; state the reviewer degradation in the report" if not native_review and pick[0] != 1 else ""
    fresh = "; use a fresh review context"
    return fresh if native_review else fresh + "; state the reviewer degradation in the report"


def choose_reviewer(core, catalog, assets, avail, floors, rt, now, impl_model, fail_on_low, risk, below_tier_mode,
                    impl_below_tier=False, impl_effort=None, *, complexity=None):
    """Return `(pick, wait, meet, notes, reasons)` from the reviewer candidate scans."""
    floor = floors[rt]
    ctx = core.RankingContext(catalog, assets, now, role="reviewer", complexity=complexity, risk=risk)
    meet = []
    ranked, _, _ = core.rank_candidates(
        avail, ctx, floor=floor, floors=floors, task_tier=rt, fail_on_low=fail_on_low, discovery=meet,
    )
    anyc, notes, reasons = core.rank_candidates(
        avail, ctx, floor=0, floors=floors, fail_on_low=fail_on_low,
        pick_top=True, task_floor=floor, task_tier=rt, order="score",
    )
    if risk == "high" and (below_tier_mode == "stage" or (below_tier_mode == "proceed" and impl_below_tier)):
        pick = _pick_reviewer(
            core=core, meet=ranked, anyc=(), impl_model=impl_model, floor=floor, impl_effort=impl_effort,
        )
        if pick:
            return pick, None, meet, notes, reasons
        saw, earliest_dt, needs, _ = core.exhausted_tier_candidates(
            catalog=catalog, assets=assets, available=avail, tier=rt, floor=floor, now=now,
        )
        if saw:
            return None, (earliest_dt, needs), meet, notes, reasons
    return _pick_reviewer(
        core=core, meet=ranked, anyc=anyc, impl_model=impl_model, floor=floor, impl_effort=impl_effort,
    ), None, meet, notes, reasons


def _review_discovery(core, a):
    raw = core._opt_str(a, "review_discovery", core._opt_str(a, "available"))
    return [pair.strip() for pair in raw.split(",") if pair.strip()] if raw is not None else None


def _exposed_review_models(core, catalog, assets, available):
    if available is None:
        return None
    resolve = core._catalog_model_resolver(catalog)
    models = []
    for pair in available:
        provider, _, mid = pair.partition(":")
        model, _, _ = core._resolve_offer_model(resolve, mid, core._provider_config(assets, provider))
        if model is not None:
            models.append(model)
    return models


def _review_families(models):
    return {model["family"] for model in models or () if model.get("family") and model.get("rating") != "unrated"}


def _review_need_label(need, models, available=()):
    if models is not None and need.startswith("!"):
        family, _, tier = need[1:].partition("/")
        if not any(model and model.get("family") == family for model in models):
            return f"another family at {tier}"
    if models is not None and need.startswith("provider:"):
        provider = need.removeprefix("provider:").partition("/")[0]
        if not any(pair.partition(":")[0] == provider for pair in available):
            return "a matching model"
    return need


def _review_implementer_effort(core, impl_id, baseline):
    stated = impl_id.rpartition("@")[2].strip().lower()
    return stated if stated in core.EFFORT_ORDER else baseline[0] if baseline else None


def _eval_select_reviewer(
    core,
    a, catalog, assets, avail, floors, tier, impl_id, now, ap=None, below_tier_mode="stage", assets_exists=False, record_followups=True
):
    """Evaluate the reviewer step without printing; return structured result dict."""
    lines = []
    detail = lambda s: lines.append(s) if core._FULL else None
    exposed = _exposed_review_models(core, catalog, assets, _review_discovery(core, a))
    native_review = len(_review_families(exposed)) == 1
    m = core.resolve_implementer(catalog, impl_id)
    if not m:
        if exposed is None:
            detail(f"implementer {impl_id}: not in catalog")
        label = f" ({core._show_entry(impl_id)})" if exposed is None else " (model is not in catalog)"
        return {
            "rc": 1,
            "kind": "error",
            "lines": lines,
            "action": f"fix --implementer{label}; pass the implementing model's catalog ID and rerun select",
            "candidate": None,
            "provider": None,
            "reviewer_stage": None,
            "provisional": False,
            "resume_iso": None,
        }
    rt = reviewer_tier(tier, a.risk)
    fail_on_low = bool(a.fail_on_low)
    ref = core._resume_ref(core._opt_str(a, "ref"), assets_exists)
    impl_provider = core._implementer_provider(catalog, impl_id, avail, m)
    _, emerg = core._emergency_access(catalog, assets, m, impl_provider, now)
    impl_baseline = core.best_effort(m, floors[tier], emerg)
    impl_effort = _review_implementer_effort(core, impl_id, impl_baseline)
    detail(f"tier {tier} (>= {floors[tier]}); reviewer tier {rt} (>= {floors[rt]})")
    detail(f"implementer (given): {m['family']} / {m['id']}" if exposed is None or m in exposed
           else "implementer: previous implementation")
    avail = core._review_availability(a, avail)
    pick, wait, meet, notes, reasons = choose_reviewer(
        core=core, catalog=catalog, assets=assets, avail=avail, floors=floors, rt=rt, now=now, impl_model=m,
        fail_on_low=fail_on_low, risk=a.risk, below_tier_mode=below_tier_mode, impl_below_tier=impl_baseline is None,
        impl_effort=impl_effort, complexity=a.complexity,
    )
    if pick:
        pacing_prefix = core._sibling_module("orch_quota_pacing").ADVISORY_PREFIX
        lines.extend(core._note_lines([
            note for note in notes if note.startswith(pacing_prefix)
            or (core._FULL and (": unreadable groups;" in note or ": unreadable policy;" in note))
        ]))
        target = None
        if not pick[2]:
            lines.extend(core._note_lines(core._candidate_pace_notes(meet)))
            if not fail_on_low:
                target = core._short_reset_target(
                    catalog=catalog, assets=assets, avail=avail, meet=meet, pick=pick[1], tier=rt, floor=floors[rt],
                    now=now, implementer=m, allow_unknown_pace=True,
                )
                if target and (target.get("confirmed_short_reset") or all(c["over_pace"] for c in meet)):
                    return core._queue_short_reset(
                        target=target, lines=lines, ap=ap, ref=ref, now=now, record=record_followups,
                    )
        lines.extend(core._picked_pace_notes(pick[1], len(meet), short_reset=bool(target)))
        lines.extend(_reviewer_lines(
            core=core, rt=rt, pick=pick, impl_model=m, floor=floors[rt], always=True, native_review=native_review,
        ))
        reviewer_suffix = _reviewer_action_suffix(pick, m, native_review)
        act = f"dispatch reviewer {core._dispatch_ref(pick[1])} now{reviewer_suffix}"
        fu_suffix = ""
        if a.risk == "high" and pick[0] != 1 and record_followups and not native_review:
            needs = f"!{m['family']}/{rt}"
            shown_need = _review_need_label(needs, exposed)
            if ref:
                core.record_followup(ap, {"kind": "preferred-review", "ref": ref, "needs": needs}, now=now)
                lines.append(f"followup recorded: [preferred-review] {ref} (needs {shown_need})")
                fu_suffix = "; a cross-family re-review follow-up was recorded"
            elif shown_need == needs:
                fu_suffix = ("; no assets file and no --ref, so no follow-up was recorded: queue the cross-family re-review "
                             f"with followups --add --kind preferred-review --ref <item> --needs '{needs}'")
            else:
                fu_suffix = "; pass --ref to record the cross-family review follow-up"
        act += fu_suffix
        return {
            "rc": 0,
            "kind": "dispatch_reviewer",
            "lines": lines,
            "action": act,
            "followup_suffix": fu_suffix,
            "reviewer_suffix": reviewer_suffix,
            "candidate": pick[1],
            "candidates": meet,
            "provider": pick[1]["provider"],
            "reviewer_stage": pick[0],
            "provisional": False,
            "resume_iso": None,
        }
    if wait:
        earliest_dt, needs = wait
        detail(
            f"NO REVIEWER: high-risk work under below_tier={below_tier_mode} takes a reviewer meeting {rt} (>= {floors[rt]}); "
            "wait for one to renew"
        )
        resume_iso, sched_line = core._schedule_resume_line(f"{rt} reviewers", earliest_dt)
        if sched_line:
            lines.append(sched_line)
        rec = False
        if record_followups:
            rec, rline = core._record_resume_lines(
                ap=ap, ref=ref, needs=needs, after_iso=resume_iso, now=now, fail_on_low=fail_on_low,
            )
            lines.append(rline)
        return {
            "rc": 4,
            "kind": "hold",
            "lines": lines,
            "action": core._stop_action_text(rc=4, resume_iso=resume_iso, who="the review", recorded=rec),
            "candidate": None,
            "provider": None,
            "reviewer_stage": None,
            "provisional": False,
            "resume_iso": resume_iso,
        }
    detail("NO REVIEWER: no non-excluded model remains (quota recovery order in references/harnesses.md)")
    lines.extend(core._note_lines(notes))
    if reasons["threshold"] > 0 or (reasons["gated"] > 0 and reasons["exhausted"] == 0):
        cause = core._gate_cause(reasons)
        return {
            "rc": 3,
            "kind": "ask" if cause == "ask" else "stop",
            "lines": lines,
            "action": core._stop_action_text(rc=3, resume_iso=None, who="the review", cause=cause),
            "candidate": None,
            "provider": None,
            "reviewer_stage": None,
            "provisional": False,
            "resume_iso": None,
        }
    if reasons["exhausted"] > 0:
        saw, earliest_dt, needs, _ = core.exhausted_tier_candidates(
            catalog=catalog, assets=assets, available=avail, tier=rt, floor=floors[rt], now=now,
        )
        label = f"{rt} reviewers"
        if not saw:
            _, earliest_dt, _, _ = core.exhausted_tier_candidates(
                catalog=catalog, assets=assets, available=avail, tier="any", floor=0, now=now,
            )
            needs, label = "any", "reviewers"
        resume_iso, sched_line = core._schedule_resume_line(label, earliest_dt)
        if sched_line:
            lines.append(sched_line)
        rec = False
        if record_followups:
            rec, rline = core._record_resume_lines(
                ap=ap, ref=ref, needs=needs, after_iso=resume_iso, now=now, fail_on_low=fail_on_low,
            )
            lines.append(rline)
        return {
            "rc": 4,
            "kind": "hold",
            "lines": lines,
            "action": core._stop_action_text(rc=4, resume_iso=resume_iso, who="the review", recorded=rec),
            "candidate": None,
            "provider": None,
            "reviewer_stage": None,
            "provisional": False,
            "resume_iso": resume_iso,
        }
    return {
        "rc": 2,
        "kind": "stop",
        "lines": lines,
        "action": core._stop_action_text(rc=2, resume_iso=None, notes=notes),
        "candidate": None,
        "provider": None,
        "reviewer_stage": None,
        "provisional": False,
        "resume_iso": None,
    }


def select_reviewer_only(core, a, catalog, assets, avail, floors, tier, impl_id, now, ap=None, below_tier_mode="stage", assets_exists=False):
    """Reviewer step: the implementer already ran, so rank the reviewer against the model that did."""
    res = _eval_select_reviewer(
        core=core, a=a, catalog=catalog, assets=assets, avail=avail, floors=floors, tier=tier, impl_id=impl_id,
        now=now, ap=ap, below_tier_mode=below_tier_mode, assets_exists=assets_exists,
    )
    for line in res["lines"]:
        print(line)
    core._action(res["action"])
    return res["rc"]
