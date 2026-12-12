"""Read-only implementer calibration and chronological predictive checks."""

from bisect import bisect_left
from math import isfinite, log


def _replay_rows(core, receipt, canonical, catalog):
    candidates, scores = receipt.get("candidates"), receipt.get("score_breakdown")
    if not isinstance(candidates, list) or len(candidates) < 2 or not isinstance(scores, dict):
        return []
    rows = []
    for rung in candidates:
        parsed = core._parse_pme(rung, allow_slash=True)
        if not parsed:
            return []
        provider, model, effort = parsed
        model = catalog.get(canonical(model))
        detail = core._map(core._map(scores.get(rung)).get("calibration_replay"))
        hard, tail, pacing, emergency = (detail.get(f) for f in ("hard", "tail", "pacing", "emergency"))
        if (model is None or not isinstance(hard, list) or len(hard) != 6 or any(type(x) is not int for x in hard)
                or hard[0] not in (0, 1) or type(tail) is not int or tail < 0 or type(emergency) is not bool
                or type(pacing) not in (int, float) or not 0 <= pacing <= 2.5):
            return []
        rows.append({"model": model, "provider": provider, "pair": f"{provider}:{model['id']}",
                     "effort": effort, "rung": rung, "handback_demoted": bool(hard[0]),
                     "key": (*hard[1:], -pacing, tail), "emergency": emergency,
                     "apply_quota_pacing": True, "quota_surplus": pacing})
    return rows


def _flip_check(core, dataset, rows, assets, catalog, now, fit_at):
    ranking = core._sibling_module("orch_ranking")
    outcomes = core._sibling_module("orch_outcomes")
    canonical = outcomes._outcome_resolver(core, catalog)
    flips = decisions = skipped = violations = 0
    for _, receipt in rows:
        stamp = core._ts(receipt) if receipt["event"] == "select-receipt" and core._entry_role(receipt) == "implementer" else None
        complexity, risk = receipt.get("complexity"), receipt.get("risk")
        if stamp is None or stamp > now or not isinstance(complexity, str) or complexity not in core.TIER or risk not in ("low", "medium", "high"):
            continue
        offers = _replay_rows(core, receipt, canonical, dataset.models)
        if not offers or offers[0]["rung"] != receipt.get("rung"):
            skipped += 1
            continue
        for row in offers:
            row["calibration_options"] = dataset.options
        fit = fit_at(stamp)
        ctx = core.RankingContext(catalog, assets, stamp, role="implementer", complexity=complexity, risk=risk)
        key = lambda row: row["key"]  # noqa: E731
        original = offers[0]
        trial, changed = (ranking._calibrated_rows(core, ctx, offers, fit, dataset.options, key, "precedence")
                          if fit.covered else (offers, False))
        decisions += 1
        flips += changed and trial[0]["rung"] != original["rung"]
        hard = lambda row: (row["handback_demoted"], row["key"][:5])  # noqa: E731
        violations += (sorted(row["rung"] for row in trial) != sorted(row["rung"] for row in offers)
                       or any(hard(left) > hard(right) for left, right in zip(trial, trial[1:])))
        violations += any(abs(sum(row["adjustment"])) > dataset.options.total_cap + 1e-9 for row in trial) if changed else 0
    return flips, decisions, skipped, violations


def _log_loss(actual, prediction):
    prediction = min(1 - 1e-9, max(1e-9, prediction))
    return -actual * log(prediction) - (1 - actual) * log(1 - prediction)


def walk_forward(core, dataset, rows, assets, catalog, now):
    calibration = core._sibling_module("orch_calibration")
    # Fit only timestamps needed for prediction. Consecutive predictions at the
    # same timestamp share the same prefix and cannot train on one another.
    dated = sorted((stamp, pos, row) for pos, row in rows if (stamp := core._ts(row)) is not None)
    fit_stamp = fit = None

    def fit_at(stamp):
        nonlocal fit_stamp, fit
        if stamp != fit_stamp:
            end = bisect_left(dated, stamp, key=lambda entry: entry[0])
            # Preserve original ledger positions for receipt/binding reconciliation.
            prefix = [(pos, row) for _, pos, row in dated[:end]]
            fit_stamp = stamp
            fit = calibration.Dataset(core, prefix, catalog, assets, stamp).fit(stamp, strict=True)
        return fit

    losses = [0., 0., 0., 0.]
    predicted = violations = 0
    rungs = set()
    for sample, revert in sorted(dataset.samples, key=lambda pair: pair[0].started):
        if not sample.qualified or (sample.state is None and revert is None):
            continue
        current = fit_at(sample.started)
        estimate = current.estimate(sample.model, sample.effort, sample.stratum)
        baseline = calibration.quality(estimate.baseline)
        score = estimate.score if current.covered else baseline
        state = calibration.SEVERE if revert is not None else sample.state
        actual = (1., .5, 0.)[state]
        predicted += 1
        rungs.add((sample.model, sample.effort))
        violations += not all(isfinite(p) and 0 <= p <= 1 for p in (baseline, score))
        values = ((actual - score) ** 2, (actual - baseline) ** 2,
                  _log_loss(actual, score), _log_loss(actual, baseline))
        for i, value in enumerate(values):
            losses[i] += value
    flips, decisions, skipped, replay_violations = _flip_check(core, dataset, rows, assets, catalog, now, fit_at)
    violations += replay_violations
    if predicted:
        brier, base_brier, loss, base_loss = (value / predicted for value in losses)
        print(f"walk-forward: {predicted} predictions; Brier {brier:.4f} vs {base_brier:.4f}; "
              f"log-loss {loss:.4f} vs {base_loss:.4f}")
    else:
        print("walk-forward: 0 predictions; Brier n/a; log-loss n/a")
    flip = f"{flips / decisions:.1%} ({flips}/{decisions})" if decisions else "n/a"
    print(f"flip rate: {flip}; {skipped} receipt(s) without replay inputs; invariant violations: {violations}")
    if violations:
        core._action("inspect calibration ledger evidence before enabling calibration")
        return 1
    ready = (predicted >= 30 and len(rungs) >= 2 and dataset.fit(now).covered
             and base_brier - brier >= .005 and loss < base_loss and decisions and 0 < flips / decisions <= .4)
    print("ok: calibration walk-forward check; evidence gates " + ("passed" if ready else "pending"))
    return 0


def calibration_history_report(core, a, assets_path):
    path = core._opt_str(a, "ledger") or core.def_ledger(assets_path)
    raw_now = core._opt_str(a, "now")
    now = core.get_now() if raw_now is None else core._ts({"ts": raw_now}, require_offset=True)
    if now is None:
        core._action("pass an ISO timestamp with UTC offset for --now")
        return 1
    role = core._opt_str(a, "role") or "implementer"
    if role != "implementer":
        print(f"ok: calibration evidence unavailable for {role}; pass --role implementer")
        return 0
    assets = core._assets_at(assets_path, validate="providers")
    catalog = core.load_catalog_with_local(core._opt_str(a, "catalog") or core.DEF_CATALOG, assets_path)
    rows = core._sibling_module("orch_selection_history").ranking_rows(core, path)
    module = core._sibling_module("orch_calibration")
    dataset = module.Dataset(core, rows, catalog, assets, now)
    fit = dataset.fit(now)
    coverage = "; ".join(f"{field} {fit.coverage[field]}/{fit.total_items}" for field in ("complexity", "risk", "effort", "quality"))
    print(f"coverage: {coverage}; joint context {fit.known_items}/{fit.total_items}")
    lines, covered_efforts = [], []
    for (model, effort), strata in sorted(fit.rungs.items()):
        by_complexity = {}
        for stratum, counts in sorted(strata.items()):
            estimate = fit.estimate(model, effort, stratum)
            complexity, risk = stratum
            lines.append(f"{core._shown(model, 80)}@{core._shown(effort, 24)} {complexity}/{risk}: "
                         f"n={counts.n}, weight {counts.weight:.1f}; shrunk clean {estimate.rates[0]:.0%}/"
                         f"severe {estimate.rates[1]:.0%}; score {estimate.score:.0%} vs "
                         f"stratum {module.quality(estimate.baseline):.0%}")
            weight, escalated = by_complexity.get(complexity, (0, 0))
            by_complexity[complexity] = weight + counts.weight, escalated + counts.escalated
        covered_efforts.extend(f"{core._shown(model, 80)}@{core._shown(effort, 24)} {cx} ({n} escalated)"
                               for cx, (weight, n) in sorted(by_complexity.items()) if weight >= dataset.options.min_items)
    for line in core._capped(lines):
        print(line)
    for (pool, model), count in sorted(fit.discounts.items(), key=lambda entry: (entry[0][0] or "", entry[0][1])):
        print(f"snapshot discount: {core._shown(pool or 'unknown', 40)}:{core._shown(model, 80)} "
              f"{count} attempt(s) weighted x{module.VERSION_WEIGHT:.2f}")
    print("effort-evidence coverage: " + ("; ".join(core._capped(covered_efforts)) if covered_efforts else "none"))
    if core._opt_bool(a, "check"):
        return walk_forward(core, dataset, rows, assets, catalog, now)
    print(f"ok: calibration {dataset.options.mode}; {fit.total_items} finished attempts")
    return 0
