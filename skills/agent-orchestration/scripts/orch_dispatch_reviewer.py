"""Reviewer model and effort selection."""

def reviewer_tier(tier, risk):
    return tier if risk != "high" else "T" + str(min(4, int(tier[1]) + 1))


def _pick_reviewer(core, meet, anyc, impl_model, floor):
    """Return `(stage, candidate, below_tier)` for the first usable reviewer, or None.

    Preference order: different family -> different model of the author's family ->
    the author's model in a fresh context. Try candidates meeting the floor first,
    then below the floor.
    """
    policy = core._sibling_module("orch_review_policy")
    author_family = core.review_family(impl_model)
    checks = (
        (1, meet, lambda m: core.review_family(m) != author_family and policy.independent(impl_model, m)),
        (2, meet, lambda m: core.review_family(m) == author_family and policy.independent(impl_model, m)),
        (3, meet, lambda m: policy.same_model(impl_model, m)),
        (4, anyc, lambda m: core.review_family(m) != author_family and policy.independent(impl_model, m)),
        (5, anyc, lambda m: core.review_family(m) == author_family and policy.independent(impl_model, m)),
        (6, anyc, lambda m: policy.same_model(impl_model, m)),
    )
    for stage, pool, pred in checks:
        hit = next((c for c in pool if pred(c["model"])), None)
        if hit is not None:
            return stage, hit, hit["score"] < floor
    return None


def _reviewer_why(rt, pick, impl_model, floor, native_review=False):
    stage, c, below = pick
    if stage in (1, 2, 3) or native_review:
        return None
    reasons = {
        4: f"no candidate meets {rt}; using the best different-family score",
        5: f"no candidate meets {rt} and no different-family candidate is usable; using the best same-family score",
        6: f"no candidate meets {rt} and no other model is usable; using the implementer's model in a fresh context",
    }
    return reasons[stage] + (f" (below {rt}: score {c['score']} < {floor})" if below else "")


def _reviewer_header(rt, pick, impl_model, floor, native_review=False):
    stage = pick[0]
    if stage == 1:
        return None
    if stage == 2:
        return "reviewer: same-family (different model, fresh context)"
    if stage == 3:
        return "reviewer: same-family (same-model, fresh context)"
    why = _reviewer_why(rt, pick, impl_model, floor, native_review=native_review)
    return f"reviewer degraded: {why} (step {stage}); state it in the report" if why else None


def _reviewer_lines(core, rt, pick, impl_model, floor, always=False, native_review=False):
    """Reviewer lines; notes show in compact mode only when the reviewer is the output (`always`)."""
    stage, c, _ = pick
    labels = {
        1: "different family",
        2: "same family, different model, fresh context",
        3: "same-model, fresh context",
        4: "different family, below tier",
        5: "same family, different model, fresh context, below tier",
        6: "same-model, fresh context, below tier",
    }
    lines = []
    if core._FULL:
        lines.append(f"reviewer ({rt}, {labels[stage]}): {core._fmt_cand(c)}")
    if always or core._FULL:
        if stage == 2 and not native_review:
            lines.append(f"[note] same-family review: no different-family candidate meets {rt}; using a different model with fresh context.")
        elif stage == 3:
            if native_review:
                lines.append("[note] same-family review (same-model, fresh context): using the implementer's model in a fresh context.")
            else:
                lines.append(f"[note] same-family review (same-model, fresh context): no other model meets {rt}; using the implementer's model in a fresh context.")
        else:
            why = _reviewer_why(rt, pick, impl_model, floor, native_review=native_review)
            if why:
                lines.append(f"[note] reviewer degraded: {why}. State this in the report.")
    return lines


def print_reviewer(core, rt, pick, impl_model, floor, always=False, native_review=False):
    """Print the reviewer lines and return any degradation reason."""
    for line in _reviewer_lines(
        core=core, rt=rt, pick=pick, impl_model=impl_model, floor=floor, always=always, native_review=native_review,
    ):
        print(line)
    return _reviewer_why(rt, pick, impl_model, floor, native_review=native_review)


def _reviewer_action_suffix(core, pick, impl_model, native_review):
    stage = pick[0]
    if stage == 1:
        return ""
    if stage in (2, 3):
        return "; use a fresh review context"
    if stage == 4:
        return "" if native_review else "; state the reviewer degradation in the report"
    fresh = "; use a fresh review context"
    return fresh if native_review else fresh + "; state the reviewer degradation in the report"


def choose_reviewer(core, catalog, assets, avail, floors, rt, now, impl_model, fail_on_low, risk, below_tier_mode,
                    impl_below_tier=False, *, complexity=None):
    """Return `(pick, wait, meet, notes, reasons)` from the reviewer candidate scans."""
    floor = floors[rt]
    ctx = core.RankingContext(catalog, assets, now, role="reviewer", complexity=complexity, risk=risk)
    meet = []
    ranked, _, _ = core.rank_candidates(
        avail, ctx, floor=floor, floors=floors, task_tier=rt, fail_on_low=fail_on_low, discovery=meet, review_author=impl_model,
    )
    anyc, notes, reasons = core.rank_candidates(
        avail, ctx, floor=0, floors=floors, fail_on_low=fail_on_low,
        pick_top=True, task_floor=floor, task_tier=rt, order="score", review_author=impl_model,
    )
    if risk == "high" and (below_tier_mode == "stage" or (below_tier_mode == "proceed" and impl_below_tier)):
        pick = _pick_reviewer(
            core=core, meet=ranked, anyc=(), impl_model=impl_model, floor=floor,
        )
        if pick:
            return pick, None, meet, notes, reasons
        saw, earliest_dt, needs, _ = core.exhausted_tier_candidates(
            catalog=catalog, assets=assets, available=avail, tier=rt, floor=floor, now=now, review_author=impl_model,
        )
        if saw:
            return None, (earliest_dt, needs), meet, notes, reasons
    return _pick_reviewer(
        core=core, meet=ranked, anyc=anyc, impl_model=impl_model, floor=floor,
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


def _review_floors(core, assets):
    return {**core.FLOORS, **(core._preference(assets, "tier_floors") or {})}


def _author_reviewer_floor(core, catalog, assets, author=None, *, risk="high", complexity=None):
    floors = _review_floors(core, assets)
    if complexity in core.TIER and risk in core.TIER[complexity]:
        return floors[reviewer_tier(core.TIER[complexity][risk], risk)]
    name = author.get("model") if isinstance(author, dict) else author if isinstance(author, str) else None
    if isinstance(name, str) and (model := core.resolve_implementer(catalog, name)):
        scores = model.get("scores") or {}
        effort = author.get("effort") if isinstance(author, dict) else None
        score = scores.get(effort) if isinstance(effort, str) else None
        if not isinstance(score, (int, float)) or isinstance(score, bool):
            emerg = core._emergency_efforts(catalog)
            rated = [val for key, val in scores.items()
                     if key not in emerg and isinstance(val, (int, float)) and not isinstance(val, bool)]
            if not rated:
                rated = [val for val in scores.values() if isinstance(val, (int, float)) and not isinstance(val, bool)]
            score = max(rated) if rated else None
        if isinstance(score, (int, float)) and not isinstance(score, bool):
            impl_tier = next((t for t in ("T4", "T3", "T2", "T1") if score >= floors[t]), "T1")
            return floors[reviewer_tier(impl_tier, risk)]
    return 0


def _usable_review_models(core, catalog, assets, available, now, *, floor=0):
    if available is None:
        return None
    floors = _review_floors(core, assets)
    offers, _, _ = core._candidate_offers(
        catalog=catalog, assets=assets, available=available, floor=floor,
        floors=floors, now=now, pick_top=(floor == 0), exclude_coordinator=True,
    )
    if not offers and floor > 0 and core._preference(assets, "below_tier") == "proceed":
        offers, _, _ = core._candidate_offers(
            catalog=catalog, assets=assets, available=available, floor=0,
            floors=floors, now=now, pick_top=True, exclude_coordinator=True,
        )
    return [row["model"] for row, *_ in offers]


def _review_families(core, models):
    return {family for model in models or () if (family := core.review_family(model)) and model.get("rating") != "unrated"}


def _review_need_label(core, need, models, available=()):
    if models is not None and need.startswith("!"):
        family, _, tier = need[1:].partition("/")
        if not any(core.review_family(model) == family for model in models):
            return f"another family at {tier}"
    if models is not None and need.startswith("provider:"):
        provider = need.removeprefix("provider:").partition("/")[0]
        if not any(pair.partition(":")[0] == provider for pair in available):
            return "a matching model"
    return need


def _reviewer_reset(core, catalog, assets, avail, rt, floor, now, author):
    for tier, minimum in ((rt, floor), ("any", 0)):
        saw, earliest, needs, _ = core.exhausted_tier_candidates(
            catalog=catalog, assets=assets, available=avail, tier=tier, floor=minimum, now=now, review_author=author,
        )
        if saw:
            return (earliest, needs, f"{rt} reviewers") if tier == rt else (earliest, "any", "reviewers")
    return None


def _identity_notes(core, catalog, assets, avail, now, floors, floor, fail_on_low, author):
    """Check non-identity constraints only for advice after reviewer selection stops."""
    if all(m.get("_review_vouched", True) and core.review_family(m) for m in catalog["models"]):
        return
    eligible, _, _ = core._candidate_offers(
        catalog=catalog, assets=assets, available=avail, now=now, floor=0, floors=floors,
        fail_on_low=fail_on_low, pick_top=True, task_floor=floor,
    )
    candidates = [row["model"] for row, *_ in eligible]
    invalid = dict.fromkeys(m["id"] for m in [author, *candidates] if not core.review_family(m))
    for mid in invalid:
        yield f"warning: set a non-empty family for {mid} in the catalog and rerun select"
    policy = core._sibling_module("orch_review_policy")
    yield from core._capped(dict.fromkeys(policy.vouching_notes(author, candidates)))


def _eval_select_reviewer(
    core,
    a, catalog, assets, avail, floors, tier, impl_id, now, ap=None, below_tier_mode="stage", assets_exists=False, record_followups=True
):
    """Evaluate the reviewer step without printing; return structured result dict."""
    lines = []
    detail = lambda s: lines.append(s) if core._FULL else None
    exposed = _exposed_review_models(core, catalog, assets, _review_discovery(core, a))
    native_review = len(_review_families(core, exposed)) == 1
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
    emerg = core._sibling_module("orch_dispatch_candidates")._instance_blocked(core, core._provider_config(assets, impl_provider), emerg)
    impl_baseline = core.best_effort(m, floors[tier], emerg)
    detail(f"tier {tier} (>= {floors[tier]}); reviewer tier {rt} (>= {floors[rt]})")
    detail(f"implementer (given): {core.review_family(m)} / {m['id']}" if exposed is None or m in exposed
           else "implementer: previous implementation")
    avail = core._review_availability(a, avail, getattr(a, "_target_policy", None))
    pick, wait, meet, notes, reasons = choose_reviewer(
        core=core, catalog=catalog, assets=assets, avail=avail, floors=floors, rt=rt, now=now, impl_model=m,
        fail_on_low=fail_on_low, risk=a.risk, below_tier_mode=below_tier_mode, impl_below_tier=impl_baseline is None,
        complexity=a.complexity,
    )
    if pick:
        pacing_prefix = core._sibling_module("orch_quota_pacing").ADVISORY_PREFIX
        lines.extend(core._note_lines([
            note for note in notes if note.startswith(pacing_prefix)
            or (core._FULL and (": unreadable groups;" in note or ": unreadable policy;" in note
                                or ": not independent of the implementer" in note
                                or ": coordinator, cannot review" in note))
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
        reviewer_suffix = _reviewer_action_suffix(core, pick, m, native_review)
        act = f"dispatch reviewer {core._dispatch_ref(pick[1])} now{reviewer_suffix}"
        fu_suffix = ""
        if a.risk == "high" and pick[2] and pick[0] != 4 and record_followups and not native_review:
            needs = f"!{core.review_family(m)}/{rt}"
            shown_need = _review_need_label(core, needs, exposed)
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
    if reasons.get("self_excluded"):
        lines.extend(_identity_notes(core, catalog, assets, avail, now, floors, floors[rt], fail_on_low, m))
    if reasons["threshold"] > 0 or (reasons["gated"] > 0 and reasons["exhausted"] == 0):
        cause = core._gate_cause(reasons)
        return {
            "rc": 3,
            "kind": "ask" if cause == "ask" else "stop",
            "approval_kind": "spend" if cause == "ask" else None,
            "lines": lines,
            "action": core._stop_action_text(rc=3, resume_iso=None, who="the review", cause=cause),
            "candidate": None,
            "provider": None,
            "reviewer_stage": None,
            "provisional": False,
            "resume_iso": None,
        }
    reset = reasons["exhausted"] and _reviewer_reset(core, catalog, assets, avail, rt, floors[rt], now, m)
    if reset:
        earliest_dt, needs, label = reset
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
        "approval_kind": None if reasons["exhausted"] or reasons.get("self_excluded") else "no-tier",
        "action": ("no independent reviewer available; rerun select --role reviewer with a different model in --available"
                   if reasons["exhausted"] or reasons.get("self_excluded")
                   else core._stop_action_text(rc=2, resume_iso=None, notes=notes)),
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
