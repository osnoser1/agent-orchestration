"""Join implementer outcomes and look up quota evidence from ledger summaries."""

from bisect import bisect_left
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from math import ceil
from statistics import median


def _text(row, key):
    value = row.get(key)
    return value if isinstance(value, str) and value.strip() and value.isprintable() else None


def _item(core, aliases, row):
    repo = core._alias_repo(_text(row, "repo"), aliases)
    ref = core._ledger_ref_key(row.get("ref"))
    return (repo, ref) if repo and ref else None


def _outcome_identity(core, row):
    for key in ("effective", "rung", "from"):
        if (value := _text(row, key)) and (rung := core._parse_pme(value, allow_slash=True)):
            return tuple(rung)
    return tuple(_text(row, key) for key in ("provider", "model", "effort"))


@dataclass
class Attempt:
    provider: str | None
    model: str | None
    effort: str | None
    complexity: str | None = None
    risk: str | None = None
    run: str | None = None
    selection: str | None = None
    start: datetime | None = None
    dispatch: datetime | None = None
    complete: tuple | None = None
    reviews: dict = field(default_factory=dict)
    escalations: int = 0
    rework: bool = False
    censored: datetime | None = None

    def context(self):
        return {key: value for key, value in (
            ("implementer_effort", self.effort), ("implementer_run", self.run or self.selection),
            ("complexity", self.complexity), ("risk", self.risk),
        ) if value is not None}


def _selection_pairs(core, aliases, rows):
    """Pair receipt and worker binding before folding so they open just one attempt."""
    receipts, bindings = {}, {}
    for pos, row in rows:
        if core._entry_role(row) != "implementer" or row["event"] not in ("select", "select-receipt"):
            continue
        repo = core._alias_repo(_text(row, "repo"), aliases)
        if not repo or not (run := _text(row, "run_id")):
            continue
        if row["event"] == "select-receipt":
            receipts[repo, run] = pos, row
        elif _text(row, "worker_run"):
            bindings[repo, run] = pos, row
    pairs = {}
    for key in receipts.keys() & bindings.keys():
        pos, receipt = receipts[key]
        bound_pos, bound = bindings[key]
        ref = core._ledger_ref_key(receipt.get("ref"))
        if pos < bound_pos and (not ref or ref == core._ledger_ref_key(bound.get("ref"))):
            pairs[pos] = {**receipt, **bound, "ts": receipt.get("ts"), "event": "select-receipt"}
            pairs[bound_pos] = None
    return pairs


class Evidence:
    def __init__(self, core, aliases, rows, now):
        self.attempts = []
        self.by_model = {}
        self.by_item = {}
        self.by_run = {}
        self.by_review = {}
        self.usage = {}
        dated = []
        owners = defaultdict(set)
        for pos, row in rows:
            stamp = core._ts({"ts": row.get("observed_at") or row.get("ts")}) if row["event"] == "usage" else core._ts(row)
            if stamp is not None and stamp <= now:
                dated.append((pos, row, stamp))
                if row["event"] in ("select", "select-receipt", "complete", "review-round"):
                    if item := _item(core, aliases, row):
                        owners[item[1]].add(item[0])
        pairs = _selection_pairs(core, aliases, ((pos, row) for pos, row, _ in dated))
        for pos, row, stamp in dated:
            row = pairs.get(pos, row)
            if row is None:
                continue
            if row["event"] == "usage":
                key = row["run_key"]
                if key not in self.usage or stamp >= self.usage[key][0]:
                    self.usage[key] = stamp, row
            else:
                item = _item(core, aliases, row)
                if item is None and row["event"] == "stalled-tick" and row.get("repo") is None:
                    ref = core._ledger_ref_key(row.get("ref"))
                    if len(owners.get(ref, ())) == 1:
                        item = next(iter(owners[ref])), ref
                if item:
                    self.fold(core, item, row, pos, stamp)

    def index(self, item, attempt):
        if attempt.model:
            self.by_model[item, attempt.model] = attempt
        self.by_item[item] = attempt
        self.bind(item, attempt)

    def bind(self, item, attempt):
        for run in (attempt.run, attempt.selection):
            if run:
                self.by_run[item, run] = attempt

    def fold(self, core, item, row, pos, stamp):
        event = row["event"]
        provider, model, effort = _outcome_identity(core, row)
        run = _text(row, "run_id")
        if event in ("select", "select-receipt"):
            if core._entry_role(row) == "implementer" and model:
                attempt = Attempt(provider, model, effort, _text(row, "complexity"), _text(row, "risk"),
                                  _text(row, "worker_run") or (run if event == "select" else None),
                                  run if event == "select-receipt" else None, start=stamp)
                self.attempts.append(attempt)
                self.index(item, attempt)
            return
        if event == "review-round":
            self.review(item, row, run, pos, stamp)
            return
        attempt = self.by_run.get((item, run)) if run else None
        if attempt and model and model != attempt.model:
            attempt = None
        if attempt is None:
            attempt = self.by_model.get((item, model)) if model else self.by_item.get(item)
            if run and attempt and attempt.run not in (None, run):
                attempt = None
        if event == "complete" and attempt is None and model:
            attempt = Attempt(provider, model, effort, _text(row, "complexity"), _text(row, "risk"))
            self.attempts.append(attempt)
            self.index(item, attempt)
        if attempt is None or (attempt.start and stamp < attempt.start):
            return
        if (event == "dispatch-check" and core._entry_role(row) == "implementer"
                and row.get("result") == "ok" and run and model == attempt.model and effort == attempt.effort):
            attempt.run = run
            attempt.dispatch = min(attempt.dispatch or stamp, stamp)
            self.bind(item, attempt)
        if event == "complete":
            attempt.run = attempt.run or run
            self.bind(item, attempt)
            attempt.complexity = attempt.complexity or _text(row, "complexity")
            attempt.risk = attempt.risk or _text(row, "risk")
            attempt.effort = effort or attempt.effort
            attempt.provider = provider or attempt.provider
            if attempt.complete is None or stamp >= attempt.complete[0]:
                attempt.complete = stamp, row
        if event == "escalate" and effort in (None, attempt.effort) and provider in (None, attempt.provider):
            attempt.escalations += 1
            attempt.rework |= row.get("cause") == "rework"
        if event in ("friction", "stalled-tick") or (event == "complete" and (
            row.get("outcome") == "stall" or row.get("failure_class") == "context-cap"
        )):
            attempt.censored = max(attempt.censored or stamp, stamp)

    def review(self, item, row, reviewer, pos, stamp):
        if not (model := _text(row, "implementer")):
            return
        run = _text(row, "implementer_run")
        review_key = item, reviewer or pos
        attempt = self.by_review.get(review_key)
        if attempt is None:
            attempt = self.by_run.get((item, run)) if run else self.by_model.get((item, model))
            if attempt and attempt.model != model:
                attempt = None
        if attempt is None:
            attempt = Attempt(None, model, _text(row, "implementer_effort"), run=run)
            self.attempts.append(attempt)
            self.by_model[item, model] = attempt
            self.by_item.setdefault(item, attempt)
            self.bind(item, attempt)
        attempt.effort = _text(row, "implementer_effort") or attempt.effort
        attempt.complexity = _text(row, "complexity") or attempt.complexity
        attempt.risk = _text(row, "risk") or attempt.risk
        self.by_review[review_key] = attempt
        attempt.reviews[review_key] = stamp, row


def _evidence(core, path, aliases, now, *, item=None):
    rows = core._sibling_module("orch_selection_history").ranking_rows(core, path)
    if item:
        rows = [(pos, row) for pos, row in rows if _item(core, aliases, row) == item
                or (row["event"] == "select-receipt" and row.get("ref") is None
                    and core._alias_repo(_text(row, "repo"), aliases) == item[0])]
    return Evidence(core, aliases, rows, now)


def review_context(core, path, aliases, row, now):
    """Inherit context once, when a new independent review is recorded."""
    item = _item(core, aliases, row)
    if not item or not (model := _text(row, "implementer")):
        return {}
    attempt = _evidence(core, path, aliases, now, item=item).by_model.get((item, model))
    return attempt.context() if attempt and attempt.start else {}


def _tokens(core, usage, attempt):
    if not usage or not attempt.run:
        return None
    module = core._usage_module()
    if not module.RUN_ID.fullmatch(attempt.run):
        return None
    observations = []
    for source in module.SOURCES:
        if observation := usage.get(module._run_key(source, attempt.run)):
            stamp, row = observation
            if _text(row, "model") in (None, attempt.model) and (not attempt.start or stamp >= attempt.start):
                observations.append((stamp, row["tokens"]))
    # Different adapters can observe the same turn. Prefer the most recent observation.
    return max(observations)[1] if observations else None


def _blocking(row, classes):
    counts = row.get("finding_classes")
    if counts in (None, {}) and row.get("result") == "clean":
        return 0
    if not isinstance(counts, dict) or not counts or any(type(n) is not int or n <= 0 for n in counts.values()):
        return None
    return sum(counts.get(kind, 0) for kind in classes)


def _outcome(core, evidence, attempt):
    reviews = sorted(attempt.reviews.values(), key=lambda entry: entry[0])
    completed = attempt.complete
    if not (completed or reviews or attempt.censored):
        return None
    finish = completed[0] if completed else (reviews[-1][0] if reviews else attempt.censored)
    censored = attempt.censored is not None and (not completed or attempt.censored >= finish)
    if censored:
        finish = max(finish, attempt.censored)
    start = attempt.dispatch or attempt.start
    classes = core._sibling_module("orch_review_rounds").REVIEW_BLOCKING_CLASSES
    blocking = [_blocking(row, classes) for _, row in reviews]
    clean = reviews[0][1].get("result") if reviews else None
    result = completed[1].get("outcome") if completed else None
    return finish, {
        "recorded": int(completed is not None),
        "derived": int(completed is None),
        "first clean": int(clean == "clean" and blocking[0] == 0) if clean else None,
        "blocking/item": sum(blocking) if blocking and None not in blocking else None,
        "extra rounds": len(reviews) - 1 if reviews else None,
        "rework": int(attempt.rework or result == "rework" or len(reviews) > 1)
        if reviews or attempt.rework or result in ("ok", "rework") else None,
        "escalations": attempt.escalations,
        "wall min": ((finish - start).total_seconds() / 60, censored)
        if start and finish >= start else None,
        "tokens": _tokens(core, evidence.usage, attempt),
        "effort": attempt.effort,
        "complexity": attempt.complexity,
        "risk": attempt.risk,
    }


_RATE_METRICS = ("first clean", "blocking/item", "extra rounds", "rework", "escalations")
_FIELDS = (*_RATE_METRICS, "wall min", "tokens", "effort", "complexity", "risk")


def _weighted_quantile(samples, quantile):
    total = sum(weight for _, weight in samples)
    target = total * quantile
    ordered = sorted(samples)
    for index, (value, weight) in enumerate(ordered):
        target -= weight
        if target <= 1e-9:
            if quantile == .5 and abs(target) <= 1e-9 and index + 1 < len(ordered):
                return (value + ordered[index + 1][0]) / 2
            return value
    return ordered[-1][0]


def _point(values, quantile):
    return median(values) if quantile == .5 else sorted(values)[ceil(len(values) * quantile) - 1]


def _metrics(groups, arm, *, standardized):
    coverage = defaultdict(list)
    samples = defaultdict(list)
    n = sum(len(arms[arm]) for arms in groups)
    for name in _FIELDS:
        known = 0
        for arms in groups:
            values = [row[name] for row in arms[arm] if row[name] is not None]
            known += len(values)
            if values and (not standardized or all(any(row[name] is not None for row in side) for side in arms)):
                weight = sum(map(len, arms)) / len(values) if standardized else 1
                samples[name].extend((value, weight) for value in values)
        coverage[f"{known}/{n}"].append(name)

    def mean(name):
        pairs = samples[name]
        return sum(value * weight for value, weight in pairs) / sum(weight for _, weight in pairs) if pairs else None

    def quantile(name, q, *, wall=False):
        pairs = samples[name]
        if not pairs:
            return None
        if wall:
            pairs = [(value, weight) for (value, _), weight in pairs]
        return _weighted_quantile(pairs, q) if standardized else _point([value for value, _ in pairs], q)

    def fmt(value):
        return "n/a" if value is None else f"{value:.2f}"

    parts = [f"{key} {sum(row[key] for arms in groups for row in arms[arm])}" for key in ("recorded", "derived")]
    for name in _RATE_METRICS:
        parts.append(f"{name} {fmt(mean(name))}")
    for label, q in (("median", .5), ("p75", .75)):
        value = quantile("wall min", q, wall=True)
        bound = ">=" if value is not None and any(censored for (_, censored), _ in samples["wall min"]) else ""
        parts.append(f"{label} wall min {bound}{fmt(value)}")
    parts.append(f"median tokens {fmt(quantile('tokens', .5))}")
    parts.append("coverage " + "; ".join(f"{', '.join(fields)} {count}" for count, fields in coverage.items()))
    return "; ".join(parts)


def _selectors(raw):
    arms = []
    for entry in raw.split(","):
        if not entry.strip() or not entry.strip().isprintable():
            return []
        label = entry.strip()
        model, _, effort = label.partition("@")
        provider, sep, model_name = model.partition(":")
        if not model or label.count("@") > 1 or ("@" in label and not effort) or (sep and not (provider and model_name)):
            return []
        arms.append((label, provider if sep else None, model_name if sep else model, effort or None))
    return arms


def compare_outcomes(core, a, path, aliases):
    selectors = _selectors(a.compare)
    if len(selectors) != 2 or selectors[0][0] == selectors[1][0]:
        core._action("pass two distinct model selectors as --compare MODEL[@EFFORT],MODEL[@EFFORT]")
        return 1
    _, left_provider, left_model, left_effort = selectors[0]
    _, right_provider, right_model, right_effort = selectors[1]
    if left_model == right_model and (not left_provider or not right_provider or left_provider == right_provider) and (
        not left_effort or not right_effort or left_effort == right_effort
    ):
        core._action("pass two nonoverlapping model selectors in --compare")
        return 1
    since = core._ts({"ts": a.since}, require_offset=True) if a.since is not None else None
    now = core._ts({"ts": a.now}, require_offset=True) if a.now is not None else core.get_now()
    if now is None or (a.since is not None and (since is None or since > now)):
        core._action("pass an ISO timestamp with UTC offset for --since and --now, with --since no later than --now")
        return 1
    groups = defaultdict(lambda: ([], []))
    evidence = _evidence(core, path, aliases, now)
    for attempt in evidence.attempts:
        for arm, (_, provider, model, effort) in enumerate(selectors):
            if model != attempt.model or (provider and provider != attempt.provider) or (effort and effort != attempt.effort):
                continue
            if (a.complexity and a.complexity != attempt.complexity) or (a.risk and a.risk != attempt.risk):
                continue
            if (outcome := _outcome(core, evidence, attempt)) and (since is None or outcome[0] >= since):
                groups[attempt.complexity or "unknown", attempt.risk or "unknown"][arm].append(outcome[1])
    lines, shared = [], []
    for (complexity, risk), arms in sorted(groups.items()):
        if all(arms) and "unknown" not in (complexity, risk):
            shared.append(arms)
        for arm, (label, *_) in enumerate(selectors):
            lines.append(f"complexity={complexity} risk={risk} {core._shown(label, 48)}: " + _metrics([arms], arm, standardized=False))
    print(f"standardized: {len(shared)} shared known stratum/strata (pooled item weights)")
    for arm, (label, *_) in enumerate(selectors):
        print(f"{core._shown(label, 48)}: " + _metrics(shared, arm, standardized=True))
    for line in core._capped(lines):
        print(line)
    print(f"ok: {len(groups)} stratum/strata")
    return 0


_UNKNOWN_WINDOW_MAX_AGE_SECONDS = 24 * 60 * 60


def _fresh_usage(samples, index, start):
    stamp, used, reset, max_age = samples[index]
    # Legacy rows with the same scope and timestamp can include unmarked informational usage.
    if index > 0 and samples[index - 1][0] == stamp:
        return None
    if (reset is not None and reset <= start) or (start - stamp).total_seconds() > max_age:
        return None
    return used


def quota_usage_lookup(core, ledger):
    """Find the tightest fresh sample across scopes, using timestamps strictly before run start."""
    by_provider = defaultdict(lambda: defaultdict(list))
    for _, row in core._sibling_module("orch_selection_history").ranking_rows(core, ledger):
        if row.get("event") != "quota-sample" or row.get("informational") is True:
            continue
        provider, group, window = (row.get(key) for key in ("provider", "group", "window"))
        if not isinstance(provider, str) or any(value is not None and not isinstance(value, str) for value in (group, window)):
            continue
        used = core._dispatch_quota_module._window_usage(row)
        if used is not None and (stamp := core._ts(row)) is not None:
            reset = core.parse_time(row.get("resets_at"), stamp)
            max_age = core._window_seconds(window, reset) or _UNKNOWN_WINDOW_MAX_AGE_SECONDS
            by_provider[provider][group, window].append((stamp, used, reset, max_age))
    for scopes in by_provider.values():
        for samples in scopes.values():
            samples.sort(key=lambda sample: sample[0])

    def lookup(provider, start):
        if start is None:
            return None
        used = []
        for samples in by_provider.get(provider, {}).values():
            index = bisect_left(samples, start, key=lambda sample: sample[0]) - 1
            if index < 0:
                continue
            percent = _fresh_usage(samples, index, start)
            if percent is None:
                return None
            used.append(percent)
        return max(used, default=None)

    return lookup
