"""Shared offer ranking, approval scope and implementer history."""

import shlex
from dataclasses import KW_ONLY, dataclass, replace
from functools import cache, partial
from itertools import groupby, takewhile
from math import isfinite, isnan
from typing import NamedTuple

_POLICY_PREFIX = 5
_TIE_PREFIX = _POLICY_PREFIX + 2
_DEFAULT_TIE_MARGIN = 0.5


EARLY_HANDBACK_LIMIT = 2


EARLY_HANDBACK_WINDOW_HOURS = 24


@dataclass(frozen=True)
class RankingContext:
    catalog: dict
    assets: object
    now: object
    _: KW_ONLY
    role: str | None
    complexity: str | None = None
    risk: str | None = None


class Adjustment(NamedTuple):
    calibration: float
    pacing: float


def bounded_adjustment(row, ctx, *, role, complexity, risk, cost_class, pool):
    options = row.get("calibration_options")
    max_cal = options.max_points if options else 5.
    total_cap = options.total_cap if options else 7.
    raw = row.get("calibration_points", 0.)
    calibration = max(-max_cal, min(max_cal, raw)) if role == "implementer" and not isnan(raw) else 0.
    surplus = row.get("quota_surplus", 0.) if row.get("apply_quota_pacing") else 0.
    if cost_class == "emergency" or row.get("emergency") or row.get("metered") or row.get("service_tier", "default") != "default":
        surplus = 0.
    pacing = max(0., min(2.5, surplus)) if isfinite(surplus) else 0.
    total = max(-total_cap, min(total_cap, calibration + pacing))
    # Remove overflow from pacing first and retain both signed contributions for audit.
    calibration = max(-total_cap - pacing, min(total_cap, calibration))
    pacing = min(pacing, total - calibration)
    return Adjustment(calibration, pacing)


def _ranking_context(core, catalog, assets, now, *, role, complexity, risk, notes):
    ctx = RankingContext(catalog, assets, now, role=role, complexity=complexity, risk=risk)
    scoped = core._approval_context(ctx.assets, role=ctx.role, complexity=ctx.complexity, risk=ctx.risk, notes=notes)
    return replace(ctx, assets=scoped)


def _precedence_key(core, row, adjustment, manual_reset, pace_penalty, top_score, reset, *, ui_primary, prefer_family, tier_pacing):
    model = row["model"]
    ui_rank = int(ui_primary and "ui-ux-review" not in (model.get("strengths") or []))
    fam_rank = int(bool(prefer_family) and not core._model_matches_need(model, prefer_family, emerg=row.get("blocked_efforts")))
    low_pen = int((row["status"] == "low" or pace_penalty) and tier_pacing is not None and not manual_reset)
    if row.get("apply_quota_pacing"):
        low_pen = max(low_pen, row["quota_penalty"])
    weak = int(tier_pacing is not None and (model.get("confidence") == "low" or top_score < tier_pacing + 3))
    return (
        ui_rank, fam_rank, low_pen, weak, core.POLICY.get(row["policy"], 2), -sum(adjustment),
        reset.timestamp() if reset else float("inf"), core.COST[model["cost"]],
        core.EFFORT_ORDER.get(row["effort"], 99), row["score"],
    )


def _ranking_routes(rows):
    """Prefer direct catalog spellings within tied routes while keeping each pool's discovery positions."""
    slots = {}
    for i, row in enumerate(rows):
        key = (row["provider"], row["model"]["id"], row["key"])
        slots.setdefault(key, []).append(i)
    for positions in slots.values():
        if len(positions) > 1:
            ranked = sorted((rows[i] for i in positions), key=lambda row: row["suffix_match"])
            for i, row in zip(positions, ranked):
                rows[i] = row


def _ranking_rows(core, path, *, strict=False):
    return core._sibling_module("orch_selection_history").ranking_rows(core, path, strict=strict)


def _ranking_history(core, a, ap, *, strict=False):
    path = core._opt_str(a, "ledger") or core.def_ledger(ap)
    return path, cache(partial(_ranking_rows, core, path, strict=strict))


def _anchored_bands(rows, margin):
    bands = []
    for row in rows:
        evidence = -sum(row["adjustment"])
        if not bands or evidence + sum(bands[-1][0]["adjustment"]) > margin:
            bands.append([])
        bands[-1].append(row)
    return bands


def _calibration_bands(group, margin, emergency_margin):
    regular = [row for row in group if not row["emergency"]]
    if not regular or len(regular) == len(group):
        return _anchored_bands(group, margin)
    bands = _anchored_bands(regular, margin)
    ahead, behind = [], []
    for row in group:
        if not row["emergency"]:
            continue
        evidence = sum(row["adjustment"])
        if evidence - sum(regular[0]["adjustment"]) > emergency_margin:
            ahead.append(row)
            continue
        for band in bands:
            leader = band[0]
            if sum(leader["adjustment"]) - evidence <= margin:
                row["secondary"] = max(row["secondary"], leader["secondary"])
                band.append(row)
                break
        else:
            behind.append(row)
    return [*_anchored_bands(ahead, margin), *bands, *_anchored_bands(behind, margin)]


def _evidence_group(row, order):
    score = (-row["score"],) if order == "score" else ()
    return row.get("handback_demoted", False), score, row["key"][:_POLICY_PREFIX]


def _rank_evidence_bands(rows, key, order, margin, *, emergency_margin=None):
    prefix = partial(_evidence_group, order=order)

    def prior_tail(row):
        tail = row["key"][_POLICY_PREFIX + 1:]
        return (*tail, row["provider"]) if order == "provider" else tail

    rows.sort(key=lambda row: (prefix(row), -sum(row["adjustment"]), prior_tail(row)))
    ranked = []
    for _, group in groupby(rows, key=prefix):
        members = list(group)
        bands = (_anchored_bands(members, margin) if emergency_margin is None else
                 _calibration_bands(members, margin, emergency_margin))
        for band, band_members in enumerate(bands):
            for row in band_members:
                precedence = row["key"]
                evidence_key = (band, row["secondary"]) if emergency_margin is not None else band + 1
                row["key"] = (*precedence[:_POLICY_PREFIX], evidence_key, *precedence[_POLICY_PREFIX + 1:])
            ranked.extend(sorted(band_members, key=key))
    rows[:] = ranked


def _adjustment(core, row, ctx):
    return core.bounded_adjustment(
        row, ctx, role=ctx.role, complexity=ctx.complexity, risk=ctx.risk, cost_class=row["model"]["cost"],
        pool=core._pool_id(ctx.assets, row["provider"]),
    )


def _has_calibration_signals(rows):
    """Skip joins on ledgers with no quality signals."""
    return any((row["event"] == "review-round" and row.get("result") in ("clean", "findings"))
               or (row["event"] == "complete" and row.get("outcome") in ("failed", "stall", "incomplete", "rework"))
               or row["event"] in ("escalate", "revert", "stalled-tick", "friction") for _, row in rows)



def _calibration_fit(core, ctx, history, rows):
    if not rows or ctx.role != "implementer" or not ctx.complexity or not ctx.risk or history is None:
        return None
    mode = core._preference(ctx.assets, "selection.calibration")
    if mode == "off" or (mode is None and core._preference(ctx.assets, "select.measured_cost.enabled") is False):
        return None
    ledger = history[1]()
    if not _has_calibration_signals(ledger):
        return None
    module = core._sibling_module("orch_calibration")
    cached = core._sibling_module("orch_calibration_cache")
    return cached.selection_fit(core, module, history[0], ledger, ctx.catalog, ctx.assets, ctx.now)


def _pacing_tie_margin(core, assets):
    configured = core._preference(assets, "select.tie_margin")
    return core._process_option({}, "tie_margin", configured, _DEFAULT_TIE_MARGIN,
                                core._sibling_module("orch_quota_pacing").nonnegative_number)


def _calibrated_rows(core, ctx, rows, fit, options, key, order, *, winner_only=False):
    trial = []
    quality = core._sibling_module("orch_calibration").quality
    estimates = {}
    for original in rows:
        row = original.copy()
        model, effort = row["model"]["id"], row["effort"]
        if (model, effort) not in estimates:
            estimates[model, effort] = fit.estimate(model, effort, (ctx.complexity, ctx.risk))
        estimate = estimates[model, effort]
        excluded = any(selector in (model, row["pair"], f"{core._pool_id(ctx.assets, row['provider'])}:{model}")
                       for selector in options.exclude)
        row["calibration_options"] = options
        row["calibration_estimate"] = estimate
        row["calibration_points"] = ((100 * (estimate.score - quality(estimate.baseline))) * options.scale
                                     if not excluded else 0.)
        row["secondary"] = estimate.secondary if not excluded else (
            round(estimate.baseline[2] / .05), round(estimate.baseline[1] / .02))
        row["adjustment"] = _adjustment(core, row, ctx)
        trial.append(row)
    changed = (any(row["adjustment"].calibration != 0. for row in trial)
               or len({row["secondary"] for row in trial}) > 1)
    if changed:
        pacing = any(row["adjustment"].pacing for row in trial)
        margin = _pacing_tie_margin(core, ctx.assets) if pacing else options.margin
        emergency_margin = margin + (options.emergency_margin - options.margin)
        competing = trial
        if winner_only:
            first = _evidence_group(trial[0], order)
            competing = list(takewhile(lambda row: _evidence_group(row, order) == first, trial))
        _rank_evidence_bands(competing, key, order, margin, emergency_margin=emergency_margin)
        if winner_only:
            trial[:len(competing)] = competing
    return trial, changed


def _calibration_note(core, ctx, trial, actual, fit, lines):
    def rung(row):
        return core._shown(f"{row['provider']}:{row['model']['id']}@{row['effort']}", 100)

    winner = trial[0]
    adjustment = winner["adjustment"].calibration
    if not any(round(row["adjustment"].calibration, 1)
               or (row["provider"], row["model"]["id"]) in fit.discounts for row in trial):
        return
    module = core._sibling_module("orch_calibration")
    active = fit.dataset.options.mode == "on"
    detail = module.explain(core, winner, ctx, adjustment, fit) if active or core._FULL else None
    if active:
        note = detail
    elif (old := rung(actual)) == (new := rung(winner)):
        note = f"note: calibration would keep {old} ({adjustment:+.1f} pts)"
    else:
        prior = next(row for row in trial if (row["pair"], row["effort"]) == (actual["pair"], actual["effort"]))
        note = f"note: calibration would pick {new} over {old} ({adjustment:+.1f} vs {prior['adjustment'].calibration:+.1f} pts)"
    if core._FULL:
        if note != detail:
            note += f"; evidence: {detail.removeprefix(module.ADVISORY_PREFIX)}"
        note += f"; scale {fit.dataset.options.scale:g} points per quality percentage point"
    elif note != detail and (discounted := fit.discounts.get((winner["provider"], winner["model"]["id"]))):
        note += f"; snapshot discount on {discounted} attempt(s)"
    lines.append(note)


def _apply_calibration(core, ctx, history, rows, lines, key, order):
    fit = _calibration_fit(core, ctx, history, rows) if key is not None else None
    if fit is None:
        return None, [], False
    if not fit.covered:
        lines.append("note: calibration coverage below minimum; run orch.py ledger-check to inspect missing context")
        return None, [], False
    options = fit.dataset.options
    trial, calibrated = _calibrated_rows(core, ctx, rows, fit, options, key, order, winner_only=options.mode != "on")
    return fit, trial, calibrated


def _finish_ranking(core, ctx, history, rows, lines, key, order, measured_cost, detail):
    fit, trial, calibrated = _apply_calibration(core, ctx, history, rows, lines, key, order)
    applied = calibrated and fit.dataset.options.mode == "on"
    if applied:
        rows[:] = trial
    elif measured_cost:
        path, ledger_rows = history
        _apply_measured_cost(core, ctx.catalog, ctx.assets, ctx.now, ctx.complexity, rows, lines, detail, path, ledger_rows)
    if trial:
        if not calibrated:
            trial = [next(row for row in trial if (row["pair"], row["effort"]) == (rows[0]["pair"], rows[0]["effort"]))]
        _calibration_note(core, ctx, trial, rows[0], fit, lines)


def rank_candidates(core, cands, ctx, *, floor, floors, order="precedence", ui_primary=False, prefer_family=None,
                    task_floor=None, task_tier=None, history=None, lines=None, demote_handbacks=False, measured_cost=False,
                    detail=None, discovery=None, **eligibility):
    """Rank offered pairs. The caller supplies its existing fallback and history policy."""
    if history is not None and lines is None:
        raise ValueError("ranking with history requires a lines list")
    if history is None and (demote_handbacks or measured_cost):
        raise ValueError("historical ranking requires history")
    catalog, assets, now = ctx.catalog, ctx.assets, ctx.now
    offers, notes, reasons = core._candidate_offers(
        catalog=catalog, assets=assets, now=now, available=cands, floor=floor, floors=floors,
        task_floor=task_floor, **eligibility,
    )
    effective_floor = floor if task_floor is None else task_floor
    tier_pacing = effective_floor if effective_floor >= floors.get("T3", core.FLOORS["T3"]) else None
    preferred = prefer_family.strip().lower() if prefer_family else None
    quota_pacing = core._sibling_module("orch_quota_pacing")
    options = quota_pacing.settings(core, assets)
    if task_tier is None:
        task_tier = core.TIER.get(ctx.complexity, {}).get(ctx.risk)
        if ctx.role == "reviewer" and task_tier is not None:
            task_tier = core.reviewer_tier(task_tier, ctx.risk)
    if task_tier is None and ctx.role is not None and effective_floor == floors.get("T4", core.FLOORS["T4"]):
        task_tier = "T4"
    high_risk = ctx.risk == "high" or task_tier == "T4"
    config = (core._sibling_module("orch_calibration").calibration_settings(core, assets)
              if options.mode == "on" and core._preference(assets, "selection.total_max_points") is not None else None)
    emergency_efforts = core._emergency_efforts(catalog)
    rows = []
    for row, manual_reset, pace_penalty, top_score, reset in offers:
        row["emergency"] = row["model"]["cost"] == "emergency" or row["effort"] in emergency_efforts
        if config:
            row["calibration_options"] = config
        if options.mode != "legacy":
            pool = core._provider_config(assets, row["provider"])
            row["metered"] = bool(pool.get("pay_per_use"))
            group = core.model_group(pool, row["pair"].partition(":")[2], row["model"])
            windows = quota_pacing.projections(core, pool, group, now, options)
            row["apply_quota_pacing"] = options.mode == "on"
            row["quota_penalty"] = max(quota_pacing.reserve_penalty(options, windows, row["policy"], high_risk=high_risk),
                                       quota_pacing.budget_penalty(windows))
            row["quota_surplus"] = quota_pacing.surplus(
                windows, cost_class=row["model"]["cost"], effort=row["effort"],
                emergency_efforts=emergency_efforts, service_tier=row["service_tier"], pool=pool,
            )
        row["adjustment"] = _adjustment(core, row, ctx)
        if order == "precedence" and ctx.role == "implementer" and history is not None:
            row["base_pacing"] = row["adjustment"].pacing
        row["key"] = _precedence_key(
            core, row, row["adjustment"], manual_reset, pace_penalty, top_score, reset,
            ui_primary=ui_primary, prefer_family=preferred, tier_pacing=tier_pacing,
        )
        rows.append(row)
    if options.mode != "legacy" and order != "discovery":
        if advisory := quota_pacing.advisory(core, rows):
            notes.append(advisory)
    _ranking_routes(rows)
    if discovery is not None:
        discovery.extend(rows)
    key = {
        "precedence": lambda row: row["key"],
        "score": lambda row: (-row["score"], row["key"]),
        "provider": lambda row: (row["key"], row["provider"]),
        "discovery": None,
    }[order]
    if demote_handbacks:
        lines.extend(_demote_handbacks(core, catalog, assets, now, history[1], rows, key))
    elif key is not None:
        rows.sort(key=key)
    if key is not None and any(sum(row["adjustment"]) != 0 for row in rows):
        _rank_evidence_bands(rows, key, order, _pacing_tie_margin(core, assets))
    _finish_ranking(core, ctx, history, rows, lines, key, order, measured_cost, detail)
    return rows, notes, reasons


def candidates(core, *, catalog, assets, available, now, **options):
    """Expose candidates in discovery order to callers using the original query."""
    return rank_candidates(core, available, RankingContext(catalog, assets, now, role=None), order="discovery", **options)


def _handback_rung(core, resolve, value):
    parsed = core._parse_pme(value, allow_slash=True)
    if parsed:
        provider, model, effort = parsed
        entry, _ = resolve(model)
        return provider, entry["id"] if entry else core.norm(model), effort
    return None


def _handback_runs(core, rows, resolve, now, hours, outcomes, *, repo=None, ref_key=None):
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
        row_repo = row.get("repo")
        key_for = ref_key if ref_key and row_repo == repo else core._ledger_ref_key
        key = row_repo, key_for(row.get("ref")), row.get("run_id")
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
    key = core._forge.review_ref_key(core, ref, legacy=True)
    runs = _handback_runs(core, core._ledger.backend(path).iter_entries(), resolve, now, hours,
                          _counted_outcomes(core, assets), repo=repo, ref_key=key).get(rung, ())
    if handback_limit_reached(len(runs), limit):
        provider, model, effort = rung
        print(f"advisory: select would demote {provider}:{model}@{effort} ({len(runs)} early handbacks in {hours}h)")
    return sum((run_repo, run_ref) == (repo, key(ref)) for run_repo, run_ref, _ in runs)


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


def _demote_handbacks(core, catalog, assets, now, ledger_rows, rows, key):
    limit, hours = early_handback_settings(core, assets)
    counts = (
        _handback_runs(core, ledger_rows(),
                       core._catalog_model_resolver(catalog), now, hours, _counted_outcomes(core, assets))
        if limit else {}
    )
    demoted = {}
    for row in rows:
        rung = (row["provider"], row["model"]["id"], row["effort"])
        count = len(counts.get(rung, ()))
        row["handback_demoted"] = handback_limit_reached(count, limit)
        if row["handback_demoted"]:
            demoted[rung] = count
    rows.sort(key=lambda row: (row["handback_demoted"], key(row)))
    return core._capped(f"note: demoted {provider}:{model}@{effort} ({count} early handbacks in {hours}h)"
                        for (provider, model, effort), count in sorted(demoted.items()))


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
        groups.setdefault((row.get("handback_demoted", False), *row["key"][:_TIE_PREFIX]), []).append(i)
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


def _apply_measured_cost(core, catalog, assets, now, complexity, rows, lines, detail, path, ledger_rows):
    original, measured_lines = list(rows), []
    try:
        _rank_measured_cost(core, catalog, assets, now, complexity, rows, measured_lines.append, ledger_rows)
    except Exception:  # Selection remains usable if optional historical measurements fail.
        rows[:] = original
        lines.append(f"note: measured cost unavailable for ledger {path}; run orch.py ledger-check --ledger {shlex.quote(path)}")
    else:
        if detail is not None:
            for line in measured_lines:
                detail(line)
