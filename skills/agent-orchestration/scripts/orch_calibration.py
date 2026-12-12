"""Estimate implementer quality from outcome residuals."""

import re
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta, timezone


MODES = ("off", "advisory", "auto", "on")
CROSS_COST = ("surcharge", "never", "free")
BASELINE_WEIGHT = 5
VERSION_WEIGHT = .30
ADVISORY_PREFIX = "note: calibration "
SNAPSHOT_DATE = re.compile(r"-(\d{4}-?\d{2}-?\d{2})$")
CLEAN, FIXED, SEVERE = range(3)
RISKS = ("low", "medium", "high")


def _number(lo, hi):
    return lambda value: type(value) in (int, float) and lo <= value <= hi


def _positive(value):
    return type(value) in (int, float) and 0 < value < float("inf")


def _calibration_selectors(value):
    return isinstance(value, list) and all(isinstance(x, str) and x.strip() and x.isprintable() for x in value)


@dataclass(frozen=True)
class CalibrationSettings:
    mode: str
    prior: float
    half_life: float
    scale: float
    max_points: float
    margin: float
    total_cap: float
    coverage: float
    cross_cost: str
    surcharge: float
    exclude: tuple
    min_items: int

    @property
    def emergency_margin(self):
        return self.margin + {"surcharge": self.surcharge, "never": float("inf"), "free": 0}[self.cross_cost]


def _calibration_settings_fields(core, assets):
    # Attribute, key, configured value, default, validator, validation message.
    return (
        ("mode", "selection.calibration", core._preference(assets, "selection.calibration"),
         "advisory", MODES.__contains__, "off, advisory, auto, or on"),
        ("prior", "selection.calibration_prior_weight", core._preference(assets, "selection.calibration_prior_weight"),
         10, _positive, "positive number"),
        ("half_life", "selection.calibration_half_life_days", core._preference(assets, "selection.calibration_half_life_days"),
         30, _positive, "positive days"),
        ("scale", "selection.calibration_scale_per_pct", core._preference(assets, "selection.calibration_scale_per_pct"),
         .20, _positive, "positive points per percentage point"),
        ("max_points", "selection.calibration_max_points", core._preference(assets, "selection.calibration_max_points"),
         5, _number(0, 15), "number from 0 to 15"),
        ("margin", "selection.tie_margin", core._preference(assets, "selection.tie_margin"),
         1, _number(0, 5), "number from 0 to 5"),
        ("total_cap", "selection.total_max_points", core._preference(assets, "selection.total_max_points"),
         7, _number(0, 20), "number from 0 to 20"),
        ("coverage", "selection.min_coverage", core._preference(assets, "selection.min_coverage"),
         .60, _number(0, 1), "ratio from 0 to 1"),
        ("cross_cost", "selection.calibration_cross_cost", core._preference(assets, "selection.calibration_cross_cost"),
         "surcharge", CROSS_COST.__contains__, "surcharge, never, or free"),
        ("surcharge", "selection.calibration_emergency_surcharge", core._preference(assets, "selection.calibration_emergency_surcharge"),
         2, _number(0, 5), "number from 0 to 5"),
        ("exclude", "selection.calibration_exclude", core._preference(assets, "selection.calibration_exclude"),
         (), _calibration_selectors, "list of model or provider:model selectors"),
    )


def calibration_preference_fields(core, assets):
    return [(key, value, valid, expected) for _, key, value, _, valid, expected in _calibration_settings_fields(core, assets)]


def calibration_settings(core, assets):
    fallback = {
        "mode": "off" if core._preference(assets, "select.measured_cost.enabled") is False else None,
        "half_life": core._preference(assets, "select.measured_cost.window_days"),
        "margin": core._preference(assets, "select.tie_margin"),
    }
    values = {}
    for attribute, _, value, default, valid, _ in _calibration_settings_fields(core, assets):
        if value is None:
            value = fallback.get(attribute)
        values[attribute] = value if valid(value) else default
    values["exclude"] = tuple(values["exclude"])
    minimum = core._preference(assets, "select.measured_cost.min_items")
    return CalibrationSettings(**values, min_items=minimum if core._POSITIVE_INT(minimum) else 5)


def epoch_date(value):
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        try:
            return datetime.combine(date.fromisoformat(value), time.min, timezone.utc)
        except ValueError:
            pass
    return None


def _dated_snapshot(raw):
    if isinstance(raw, str) and (match := SNAPSHOT_DATE.search(raw)):
        digits = match[1].replace("-", "")
        if epoch_date(f"{digits[:4]}-{digits[4:6]}-{digits[6:]}"):
            return digits
    return None


@dataclass(frozen=True)
class Sample:
    observed: datetime
    started: datetime
    provider: str | None
    model: str | None
    effort: str | None
    complexity: str | None
    risk: str | None
    state: int | None
    rounds: int | None
    escalated: bool
    version_at: datetime | None = None

    @property
    def stratum(self):
        return self.complexity, self.risk

    @property
    def qualified(self):
        return bool(self.model and self.effort and self.complexity and self.risk)


def _classification(outcomes, core, attempt, rounds, result, away):
    completed = attempt.complete[1] if attempt.complete else {}
    if result in ("failed", "stall", "incomplete", "rework") or attempt.rework or away or attempt.close_reason == "stall":
        return SEVERE
    if completed.get("failure_class") in ("regression", "design-gap", "context-cap"):
        return SEVERE
    if rounds and (result == "ok" or attempt.close_reason == "review"):
        review = core._sibling_module("orch_review_rounds")
        first_clean = outcomes._first_round_clean(rounds, review.REVIEW_BLOCKING_CLASSES, review.REVIEW_RESULTS)
        if first_clean:
            return FIXED if any(row.get("red_ci") is True for row in rounds[0]) else CLEAN
        if first_clean == 0:
            return FIXED
    return None


def _samples(core, outcomes, attempts):
    for attempt in attempts:
        result = attempt.complete[1].get("outcome") if attempt.complete else None
        if result in ("blocked-design", "quota"):
            continue
        reviews = sorted(attempt.reviews.values(), key=lambda review: review[0])
        rounds = outcomes._implementation_rounds(reviews)
        away = any(target[1] is not None and target != attempt.rung() for target in attempt.escalations)
        state = _classification(outcomes, core, attempt, rounds, result, away)
        if not attempt.complete and attempt.close_reason not in ("review", "stall") and not away:
            continue
        finished = attempt.outcome_time() or (attempt.activity if state == SEVERE else None)
        if finished is None:
            continue
        observed = max(finished, attempt.evidence_at or finished,
                       attempt.complete[0] if attempt.complete else finished,
                       reviews[-1][0] if reviews else finished)
        sample = Sample(observed, attempt.dispatch or attempt.start or finished,
                        attempt.provider, attempt.model, attempt.effort,
                        attempt.complexity if attempt.complexity in core.TIER else None,
                        attempt.risk if attempt.risk in RISKS else None, state,
                        max(0, len(rounds) - 1) if rounds else None, bool(attempt.escalations), attempt.version_at)
        yield attempt.item, finished, sample


def _snapshot_boundaries(core, outcomes, canonical, rows):
    events = []
    for pos, row in rows:
        verified = (row["event"] == "select" and row.get("verified") is not False
                    or row["event"] == "dispatch-check" and row.get("result") == "ok")
        if verified and (snapshot := _dated_snapshot(row.get("executed_model"))) and (stamp := core._ts(row)):
            provider, model, _ = outcomes._outcome_identity(core, canonical, row)
            if provider and model:
                events.append((stamp, pos, (provider, model), snapshot))
    previous, boundaries = {}, []
    for stamp, _, key, snapshot in sorted(events):
        if key in previous and previous[key] != snapshot:
            boundaries.append((stamp, key))
        previous[key] = snapshot
    return boundaries


class Dataset:
    def __init__(self, core, rows, catalog, assets, now):
        outcomes = core._sibling_module("orch_outcomes")
        self.options = calibration_settings(core, assets)
        self.models = {model["id"]: model for model in catalog.get("models", ())}
        self.epochs = {model_id: epoch for model_id, model in self.models.items()
                       if (epoch := epoch_date(model.get("prior_epoch")))}
        canonical = outcomes._outcome_resolver(core, catalog)
        aliases = core._repo_aliases(assets)
        evidence = outcomes.Evidence(core, aliases, canonical, rows, now, outcomes._continuation_hours(core, assets))
        samples = list(_samples(core, outcomes, evidence.attempts))
        reverts = defaultdict(list)
        for _, row in rows:
            if row["event"] == "revert" and (stamp := core._ts(row)) and stamp <= now:
                if item := outcomes._item(core, aliases, row):
                    reverts[item].append(stamp)
        # Attribute a revert to the latest finished attempt on that item.
        revisions = {}
        for index in sorted(range(len(samples)), key=lambda i: (samples[i][1], i), reverse=True):
            item, finish, _ = samples[index]
            for stamp in tuple(reverts.get(item, ())):
                if timedelta(0) <= stamp - finish <= timedelta(days=14):
                    revisions[index] = min(revisions.get(index, stamp), stamp)
                    reverts[item].remove(stamp)
        self.samples = [(sample, revisions.get(i)) for i, (_, _, sample) in enumerate(samples)]
        self.snapshots = _snapshot_boundaries(core, outcomes, canonical, rows)

    def fit(self, now, *, strict=False):
        boundaries = {}
        for stamp, key in self.snapshots:
            if stamp < now or (stamp == now and not strict):
                boundaries[key] = stamp
        fit = Fit(self, boundaries, now)
        for sample, rev in self.samples:
            if sample.observed > now or (strict and sample.observed == now):
                continue
            reverted = rev is not None and (rev < now or (rev == now and not strict))
            if reverted:
                sample = replace(sample, state=SEVERE)
            fit.add(sample)
        return fit


@dataclass
class Counts:
    weight: float = 0
    clean: float = 0
    severe: float = 0
    round_weight: float = 0
    rounds: float = 0
    n: int = 0
    escalated: int = 0

    def add(self, sample, weight):
        self.weight += weight
        self.clean += weight * (sample.state == CLEAN)
        self.severe += weight * (sample.state == SEVERE)
        if sample.rounds is not None:
            self.round_weight += weight
            self.rounds += weight * sample.rounds
        self.n += 1
        self.escalated += sample.escalated

    def rates(self, prior, weight=0):
        denom = self.weight + weight
        clean, severe, rounds = prior
        return (
            (self.clean + weight * clean) / denom if denom else clean,
            (self.severe + weight * severe) / denom if denom else severe,
            (self.rounds + weight * rounds) / (self.round_weight + weight) if self.round_weight + weight else rounds,
        )


@dataclass(frozen=True)
class Estimate:
    n: int
    weight: float
    raw: tuple
    rates: tuple
    baseline: tuple
    secondary: tuple

    @property
    def score(self):
        return quality(self.rates)


def quality(rates):
    return .5 * (1 + rates[0] - rates[1])


def _probability_rates(clean, severe, rounds):
    # Preserve clean - severe while projecting the residual estimate into the three-state simplex.
    difference = min(1., max(-1., clean - severe))
    mass = min(1., max(abs(difference), clean + severe))
    return (mass + difference) / 2, (mass - difference) / 2, max(0., rounds)


class Fit:
    def __init__(self, dataset, boundaries, now):
        self.dataset = dataset
        self.now = now
        self.boundaries = boundaries
        self.discounts = defaultdict(int)
        self.total = Counts()
        self.strata = defaultdict(Counts)
        self.rungs = defaultdict(lambda: defaultdict(Counts))
        self.coverage = defaultdict(int)
        self.total_items = 0
        self.known_items = 0

    def add(self, sample):
        self.total_items += 1
        for label, known in (("complexity", sample.complexity), ("risk", sample.risk), ("effort", sample.effort),
                             ("quality", sample.state is not None)):
            self.coverage[label] += bool(known)
        self.known_items += bool(sample.effort and sample.complexity and sample.risk)
        if not sample.qualified or sample.state is None:
            return
        age = (self.now - sample.observed).total_seconds() / 86400
        weight = 2 ** (-age / self.dataset.options.half_life)
        key = sample.provider, sample.model
        observed_epoch = self.boundaries.get(key)
        catalog_epoch = self.dataset.epochs.get(sample.model)
        version_at = sample.version_at or sample.started
        if any(version_at < epoch <= self.now for epoch in (observed_epoch, catalog_epoch) if epoch):
            self.discounts[key] += 1
            weight *= VERSION_WEIGHT
        self.total.add(sample, weight)
        self.strata[sample.stratum].add(sample, weight)
        self.rungs[sample.model, sample.effort][sample.stratum].add(sample, weight)

    @property
    def covered(self):
        return not self.total_items or self.known_items / self.total_items >= self.dataset.options.coverage

    def baseline(self, stratum):
        return self.strata.get(stratum, Counts()).rates(self.total.rates((0., 0., 0.)), BASELINE_WEIGHT)

    def estimate(self, model, effort, stratum):
        options = self.dataset.options
        baseline = self.baseline(stratum)
        cells = self.rungs.get((model, effort), {})
        k = options.prior
        entry = self.dataset.models.get(model, {})
        if entry.get("confidence") == "low" or entry.get("rating") == "estimated":
            k = max(1., k / 2)
        residuals = [[0., 0., 0.], [0., 0., 0.]]
        weights = [[0., 0., 0.], [0., 0., 0.]]
        local = Counts()
        for cell, counts in cells.items():
            level = int(cell[0] == stratum[0])
            anchor = self.baseline(cell)
            for i, (total, weight) in enumerate(zip((counts.clean, counts.severe, counts.rounds),
                                                    (counts.weight, counts.weight, counts.round_weight))):
                residuals[level][i] += total - weight * anchor[i]
                weights[level][i] += weight
            if level:
                local.n += counts.n
                local.weight += counts.weight
                local.clean += counts.clean
                local.severe += counts.severe
        delta = [(residuals[1][i] + k * (residuals[0][i] / (k + weights[0][i]))) / (k + weights[1][i])
                 for i in range(3)]
        rates = _probability_rates(*(value + change for value, change in zip(baseline, delta))) if cells else baseline
        secondary_rates = rates if local.weight >= options.min_items else baseline
        secondary = (round(secondary_rates[2] / .05), round(secondary_rates[1] / .02))
        return Estimate(local.n, local.weight, local.rates(baseline), rates, baseline, secondary)


def explain(core, row, ctx, adjustment, fit):
    estimate = row["calibration_estimate"]
    rung = f"{row['provider']}:{row['model']['id']}@{row['effort']}"
    text = (f"{ADVISORY_PREFIX}{adjustment:+.1f} for {core._shown(rung, 100)} on {ctx.complexity} "
            f"(n={estimate.n}, clean {estimate.raw[0]:.0%}/severe {estimate.raw[1]:.0%} "
            f"-> score {estimate.score:.0%} vs stratum {quality(estimate.baseline):.0%})")
    discounted = fit.discounts.get((row["provider"], row["model"]["id"]), 0)
    return text + (f"; snapshot discount on {discounted} attempt(s)" if discounted else "")
