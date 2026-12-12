"""Selection policy, fallbacks and command output."""

import os
import shlex
from copy import copy
from functools import cache, partial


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
    preview = _eval_select(core=core, a=a, record_followups=False, assets_override=simulated, instance_limits=False)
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


def _eval_select(core, a, record_followups=True, manual_reset=False, assets_override=None, note_pending=False, gate=None,
                 instance_limits=True):
    """Run select's exact filtering, ranking, fallback, and reviewer logic without printing."""
    now = core.get_now(core._opt_str(a, "now"))
    ap = core._opt_str(a, "assets") or core.def_assets()
    catalog = core.load_catalog_with_local(core.DEF_CATALOG if not core._opt_str(a, "catalog") else core._opt_str(a, "catalog"), ap)
    assets_exists = os.path.exists(ap)
    assets = core._asset_view(assets_override) if assets_override is not None else core._assets_at(ap, validate=True) if assets_exists else None
    if note_pending and record_followups:
        assets = core._observe_followups(ap, assets, now)

    limits = core._sibling_module("orch_instance_limits") if instance_limits else None
    caps = limits.capped_instances(core, a, assets, ap, now) if limits else {}

    path = core._opt_str(a, "ledger") or core.def_ledger(ap)
    ledger_rows = cache(partial(_ranking_rows, core, path))

    def evaluate(snapshot, record):
        def pick(args, persist):
            role = core._opt_str(args, "role") or ("reviewer" if core._opt_str(args, "implementer") else DEFAULT_SELECT_ROLE)
            notes = {}
            scoped = core._approval_context(
                snapshot, role=role, complexity=core._opt_str(args, "complexity"), risk=core._opt_str(args, "risk"), notes=notes,
            )
            result = _eval_selection(
                core=core, a=args, catalog=catalog, assets=scoped, now=now, ap=ap, assets_exists=assets_exists,
                record_followups=persist, manual_reset=manual_reset, ledger_rows=ledger_rows,
            )
            result["lines"].extend(core._capped(notes))
            return result

        return _select_with_instance_caps(core, a, snapshot, limits, caps, pick, record) if caps else pick(a, record)

    if gate is not None:
        gate.inputs = lambda: core._selection_gate_inputs(a, assets, catalog)
        gate.assets, gate.now = assets, now
    result = evaluate(assets, record_followups)
    if candidate := result.get("candidate"):
        result["lines"].extend(candidate.get("tier_advisories", []))
    if note_pending and result["kind"] != "error":
        stale = sum(core._expired_followup(fu, assets, now)
                    for fu in (assets or {}).get("followups") or [] if isinstance(fu, dict))
        if stale:
            result["lines"].append(f"note: {stale} stale follow-up(s); run orch.py followups --stale")
    if note_pending and result["kind"] != "error":
        result["lines"].extend(_pending_approval_notes(core, catalog, assets, evaluate, core._review_discovery(a)))
    return result


def _select_with_instance_caps(core, a, assets, limits, caps, pick, record):
    baseline = pick(a, False)
    hit = limits.instance_cap_match(core, assets, baseline, caps)
    if hit is None:
        return pick(a, True) if record else baseline

    pairs = [pair.strip() for pair in a.available.split(",") if pair.strip()]
    free = limits.without_capped_instances(core, assets, pairs, caps)
    if free:
        args = copy(a)
        args.review_discovery = core._opt_str(a, "review_discovery", a.available)
        args.available = ",".join(free)
        alternative = pick(args, False)
        if core._sibling_module("orch_gate_defer")._free_result_is_no_worse(baseline, alternative):
            return pick(args, True) if record else alternative

    return {**baseline, "kind": "queue_step", "lines": [], "action": limits.queue_action(core, a, hit),
            "candidate": None, "provider": None, "resume_iso": None}


def _pending_approval_notes(core, catalog, assets, evaluate, available=None):
    approvals = core._approval_lists(assets)
    pending = [
        (key, entry, target, until) for key, entries in approvals.items()
        for entry, target, until, _ in core._approval_entries(catalog, key, entries)
        if target is not None and isinstance(until, str) and "bound" not in entry
    ]
    if not pending:
        return []

    baseline = evaluate(assets, False)
    notes = []
    for key, entry, target, until in pending:
        standing = {field: value for field, value in entry.items() if field not in ("until", "backstop")}
        snapshot = copy(assets)
        snapshot.update(preferences={**core._assets._preference_container(assets), key: [*approvals[key], standing]})
        alternative = evaluate(snapshot, False)
        if (alternative["rc"], alternative["action"]) != (baseline["rc"], baseline["action"]):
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


def _handback_runs(core, rows, resolve, now, hours, outcomes):
    latest = {}
    for _, row in rows:
        if (row.get("event") != "complete" or core._entry_role(row) != "implementer"
                or row.get("outcome") not in core.HANDBACK_OUTCOMES):
            continue
        if not isinstance(row.get("repo"), (str, type(None))) or not isinstance(row.get("run_id"), (str, type(None))):
            continue
        stamp = core._ts(row)
        if stamp is None or not 0 <= (now - stamp).total_seconds() <= hours * 3600:
            continue
        key = row.get("repo"), core._ledger_ref_key(row.get("ref")), row.get("run_id")
        latest[key] = row
    runs = {}
    for key, row in latest.items():
        if row.get("outcome") in outcomes and (rung := _handback_rung(core, resolve, row.get("effective"))):
            runs.setdefault(rung, set()).add(key)
    return runs


def _counted_outcomes(core, assets):
    enabled = core._preference(assets, "select.count_design_blocks") is True
    return core.HANDBACK_OUTCOMES if enabled else ("incomplete",)


def scoped_handback_count(core, path, resolve, now, hours, *, assets, limit, effective, repo, ref):
    if not limit:
        return 0
    rung = _handback_rung(core, resolve, effective)
    runs = _handback_runs(core, core._ledger_entries(path), resolve, now, hours, _counted_outcomes(core, assets)).get(rung, ())
    if handback_limit_reached(len(runs), limit):
        provider, model, effort = rung
        print(f"advisory: select would demote {provider}:{model}@{effort} ({len(runs)} early handbacks in {hours}h)")
    return sum((run_repo, run_ref) == (repo, ref) for run_repo, run_ref, _ in runs)


def early_handback_settings(core, assets):
    limit = core._process_option({}, "early_handback_limit", core._preference(assets, "select.early_handback_limit"),
                            EARLY_HANDBACK_LIMIT, core._NONNEGATIVE_INT)
    hours = core._process_option({}, "early_handback_window_hours", core._preference(assets, "select.early_handback_window_hours"),
                            EARLY_HANDBACK_WINDOW_HOURS)
    return limit, hours


def handback_limit_reached(count, limit):
    return 0 < limit <= count


def handback_continuation(count, limit):
    return f"continue ({count} of {limit})" if limit > 1 else "continue"


def _rank_handbacks(core, catalog, assets, now, ledger_rows):
    limit, hours = early_handback_settings(core, assets)
    counts = (
        _handback_runs(core, ledger_rows(),
                       core._catalog_model_resolver(catalog), now, hours, _counted_outcomes(core, assets))
        if limit else {}
    )

    def rank(rows, key):
        demoted = {}
        for row in rows:
            rung = (row["provider"], row["model"]["id"], row["effort"])
            if handback_limit_reached(count := len(counts.get(rung, ())), limit):
                demoted[rung] = count
        for row in rows:
            row["handback_demoted"] = (row["provider"], row["model"]["id"], row["effort"]) in demoted
        rows.sort(key=lambda row: (row["handback_demoted"], key(row)))
        return core._capped(f"note: demoted {provider}:{model}@{effort} ({count} early handbacks in {hours}h)"
                       for (provider, model, effort), count in sorted(demoted.items()))

    return rank


def _rank_measured_cost(core, catalog, assets, now, complexity, rows, detail, ledger_rows):
    enabled = core._process_option({}, "enabled", core._preference(assets, "select.measured_cost.enabled"), True, core._BOOL)
    if not enabled:
        return
    minimum = core._process_option({}, "min_items", core._preference(assets, "select.measured_cost.min_items"), 5)
    days = core._process_option({}, "window_days", core._preference(assets, "select.measured_cost.window_days"), 30)
    stats = core._sibling_module("orch_ledger_reports").measured_costs(
        core, ledger_rows(), catalog, complexity, now, days, core._repo_aliases(assets),
    )
    groups = {}
    for i, row in enumerate(rows):
        st = stats.get((row["provider"], row["model"]["id"], row["effort"]))
        if not st or st["items"] < minimum:
            continue
        n = st["items"]
        row["measured_cost"] = (st["rounds"] / n, st["rework"] / n, st["escalations"] / n)
        detail(f"measured {row['provider']}:{row['model']['id']}@{row['effort']}: "
               f"{n} finished; review rounds/item {st['rounds'] / n:.2f}; "
               f"rework {st['rework'] / n:.2%}; escalations/item {st['escalations'] / n:.2f}")
        groups.setdefault((row.get("handback_demoted", False), *row["key"][:6]), []).append(i)
    for positions in groups.values():
        if len(positions) < 2:
            continue
        ranked = sorted((rows[i] for i in positions), key=lambda row: (row["measured_cost"], row["key"]))
        old = [rows[i] for i in positions]
        if old != ranked:
            changed = next((new, prior) for new, prior in zip(ranked, old) if new is not prior)
            winner, prior = changed
            a_cost, b_cost = winner["measured_cost"], prior["measured_cost"]
            metric = next((name for name, x, y in zip(("review rounds/item", "rework rate", "escalations/item"), a_cost, b_cost) if x != y), None)
            if metric:
                detail(f"measured ranking decided by {metric}: {winner['pair']}@{winner['effort']}")
        for i, row in zip(positions, ranked):
            rows[i] = row


def _ranking_rows(core, path):
    return core._sibling_module("orch_selection_history").ranking_rows(core, path)


def _rank_implementers(core, a, catalog, assets, ap, now, complexity, rows, lines, detail, ledger_rows=None):
    path = core._opt_str(a, "ledger") or core.def_ledger(ap)
    if ledger_rows is None:
        ledger_rows = cache(partial(_ranking_rows, core, path))
    rank = _rank_handbacks(core, catalog, assets, now, ledger_rows)
    lines.extend(rank(rows, lambda row: row["key"]))
    original, measured_lines = list(rows), []
    try:
        _rank_measured_cost(core, catalog, assets, now, complexity, rows, measured_lines.append, ledger_rows)
    except Exception:  # Selection remains usable if optional historical measurements fail.
        rows[:] = original
        lines.append(f"note: measured cost unavailable for ledger {path}; run orch.py ledger-check --ledger {shlex.quote(path)}")
    else:
        for line in measured_lines:
            detail(line)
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
    lines.extend(core._due_lines(core.due_followups(catalog, assets, now, available=avail), catalog, assets, avail, a=a, ap=ap))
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
        "candidates": cands,
        "provider": impl["provider"],
        "reviewer_stage": None,
        "provisional": provisional,
        "resume_iso": None,
        "pref_need": pref_need,
    }


def _eval_selection(core, a, catalog, assets, now, ap, assets_exists, record_followups, manual_reset, ledger_rows):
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
    rank = _rank_implementers(core, a, catalog, assets, ap, now, complexity, cands, lines, detail, ledger_rows)
    detail(f"tier {tier} (>= {floors[tier]})")
    native_review = len(core._review_families(core._exposed_review_models(catalog, assets, core._review_discovery(a)))) == 1
    if not cands:
        fallback = core._sibling_module("orch_dispatch_below_tier")
        return fallback._select_below_tier(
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
    core._project_options()
    try:
        plan = core._selection_plan(a)
    except (OSError, ValueError) as exc:
        core._action(str(exc) if type(exc) is ValueError else "restore the selection plan and its receipts")
        return 1
    if core._selection_owner_answer(a, plan[0] if plan else None):
        return 0
    receipts = core._sibling_module("orch_selection_receipts")
    gate = core._Gate(a=a, gate="select")
    try:
        run_id, rubric = receipts.selection_inputs(core, a, gate.path)
    except (OSError, ValueError) as exc:
        core._action(str(exc) if type(exc) is ValueError else "restore ledger access and rerun select")
        return 1
    ref = core._opt_str(a, "ref")
    tracked = bool(run_id or ref or plan)
    res = _eval_select(core=core, a=a, record_followups=tracked, manual_reset=True, note_pending=True, gate=gate)
    if run_id and res["rc"] == 0 and res.get("candidate") and not res.get("in_place"):
        try:
            res["action"] = receipts.record(core, a, gate, res, run_id, rubric)
        except (OSError, ValueError) as exc:
            core._action(str(exc) if type(exc) is ValueError else "restore ledger access and rerun select")
            return 1
    if rule := core._opt_str(a, "surface_rule"):
        print(f"surface: {core._rule_surface(rule)} ({rule})")
    for line in res["lines"]:
        print(line)
    if (not ref
            and any(line.startswith(("followup recorded:", "followup updated:")) and "] current-task (" in line
                    for line in res["lines"])
            and next(core._checkout_forge_remotes(core._default_repo_dir(), None), None) is not None):
        print("note: pass --ref ITEM once the item exists")
    if res["kind"] in ("stage", "queue_step", "hold", "ask", "gate", "stop"):
        gate.retry_after = res.get("resume_iso")
        followups = core._gate_resume_entries(gate.ap, ref, gate.retry_after)
        reason = res["kind"] if res["kind"] != "stop" else "stop-" + str(res["rc"])
        if tracked:
            gate.hold(reason, followups=followups)
        core._selection_action(a, plan, res["action"])
    else:
        if tracked and res["rc"] == 0:
            gate.passed()
        core._action(res["action"])
    return res["rc"]
