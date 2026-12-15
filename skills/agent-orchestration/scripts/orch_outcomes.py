"""Join implementer outcomes and look up quota evidence from ledger summaries."""

from bisect import bisect_left
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from functools import cache
from math import ceil
from statistics import median


def _text(row, key):
    value = row.get(key)
    return value if isinstance(value, str) and value.strip() and value.isprintable() else None


def _item(core, aliases, row):
    repo = core._alias_repo(_text(row, "repo"), aliases)
    ref = core._ledger_ref_key(row.get("ref"))
    return (repo, ref) if repo and ref else None


def _outcome_resolver(core, catalog):
    resolve = core._catalog_model_resolver(catalog)

    @cache
    def canonical(raw):
        if raw is None:
            return None
        model, _ = resolve(raw)
        return model["id"] if model else core.norm(raw) or None

    return canonical


def _outcome_identity(core, canonical, row):
    for key in ("effective", "rung", "from"):
        if (value := _text(row, key)) and (rung := core._parse_pme(value, allow_slash=True)):
            provider, model, effort = rung
            break
    else:
        provider, model, effort = (_text(row, key) for key in ("provider", "model", "effort"))
    return provider, canonical(model), effort.lower() if effort else None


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
    escalations: list = field(default_factory=list)
    rework: bool = False
    closed: datetime | None = None
    close_reason: str | None = None
    worker_runs: set[str] = field(default_factory=set)
    initial_run: str | None = None
    order: int = -1
    activity: datetime | None = None
    item: tuple | None = None
    evidence_at: datetime | None = None
    version_at: datetime | None = None

    def rung(self):
        return self.provider, self.model, self.effort

    def close(self, stamp, reason):
        self.closed = stamp
        self.close_reason = reason

    def expired(self, hours, stamp):
        return (stamp - self.activity).total_seconds() / 3600 > hours

    def outcome_time(self):
        if self.complete or self.reviews or self.close_reason == "stall":
            return self.closed or self.activity
        return None

    def context(self):
        return {key: value for key, value in (
            ("implementer_effort", self.effort), ("implementer_run", self.run or self.selection),
            ("complexity", self.complexity), ("risk", self.risk),
        ) if value is not None}


def _selection_pairs(core, aliases, rows):
    """Pair receipts with bindings and suppress duplicate legacy logs of those turns."""
    receipts, selections, bindings = {}, [], {}
    for pos, row, _ in rows:
        if row["event"] not in ("select", "select-receipt") or core._entry_role(row) != "implementer":
            continue
        run = _text(row, "run_id")
        if row["event"] == "select-receipt":
            repo = core._alias_repo(_text(row, "repo"), aliases)
            if repo and run:
                receipts[repo, run] = pos, row
        elif item := _item(core, aliases, row):
            worker = _text(row, "worker_run")
            if worker or run:
                selections.append((pos, item, worker or run))
            if worker and run:
                bindings[item[0], run] = pos, row, item, worker
    pairs, bound_workers = {}, set()
    for key in receipts.keys() & bindings.keys():
        pos, receipt = receipts[key]
        bound_pos, bound, item, worker = bindings[key]
        ref = core._ledger_ref_key(receipt.get("ref"))
        if pos < bound_pos and (not ref or ref == item[1]):
            pairs[pos] = {**receipt, **bound, "ts": receipt.get("ts"), "binding_ts": bound.get("ts"), "event": "select-receipt"}
            bound_workers.add((item, worker))
    for pos, item, worker in selections:
        if (item, worker) in bound_workers:
            pairs[pos] = None
    return pairs


def _compatible_rung(known, observed):
    return all(left is None or right is None or left == right for left, right in zip(known, observed))


def _continuation_hours(core, assets):
    value = core._preference(assets, "history.continuation_hours")
    return value if core._POSITIVE_INT(value) else 24


class Evidence:
    def __init__(self, core, aliases, canonical, rows, now, continuation_hours):
        self.run_key = core._runs.key
        self.attempts = []
        self.by_item = defaultdict(dict)
        self.by_run = defaultdict(list)
        self.by_review = {}
        self.canonical = canonical
        self.continuation_hours = continuation_hours
        dated = []
        owners = defaultdict(set)
        for pos, row in rows:
            stamp = core._ts(row)
            if stamp is not None and stamp <= now:
                dated.append((pos, row, stamp))
                if item := _item(core, aliases, row):
                    owners[item[1]].add(item[0])
        pairs = _selection_pairs(core, aliases, dated)
        for pos, row, stamp in sorted(dated, key=lambda entry: (entry[2], entry[0])):
            if (row := pairs.get(pos, row)) is None:
                continue
            item = _item(core, aliases, row)
            if item is None and row["event"] == "stalled-tick" and row.get("repo") is None:
                ref = core._ledger_ref_key(row.get("ref"))
                if len(owners.get(ref, ())) == 1:
                    item = next(iter(owners[ref])), ref
            if item:
                self.fold(core, item, row, pos, stamp)
        for attempt in self.attempts:
            self.active(attempt, now)

    def active(self, attempt, stamp):
        if attempt.closed is None and attempt.expired(self.continuation_hours, stamp):
            attempt.close(attempt.activity, "gap")
        return attempt.closed is None

    def bound(self, item, run, rung):
        return next((attempt for attempt in reversed(self.by_run.get((item, run), ()))
                     if _compatible_rung(attempt.rung(), rung)), None)

    def current(self, item, rung, stamp, *, active_only=False):
        attempts = self.by_item.get(item, {})
        candidates = [attempt for key, attempt in attempts.items()
                      if (rung[1] is None or key[1] == rung[1]) and _compatible_rung(key, rung)]
        active = [attempt for attempt in candidates if self.active(attempt, stamp)]
        if active_only:
            exact = attempts.get(rung)
            if exact and self.active(exact, stamp):
                return exact
            return active[0] if len(active) == 1 else None
        return max(active or candidates, key=lambda attempt: (attempt.activity, attempt.order), default=None)

    def bind(self, item, attempt, run):
        if run and self.run_key(run) not in attempt.worker_runs:
            attempt.worker_runs.add(run)
            self.by_run[item, run].append(attempt)

    def open(self, item, rung, stamp, *, started=False):
        attempt = Attempt(*rung, start=stamp if started else None, order=len(self.attempts), activity=stamp, item=item)
        self.attempts.append(attempt)
        self.by_item[item][rung] = attempt
        return attempt

    def enrich(self, item, attempt, rung, row):
        previous = attempt.rung()
        attempt.provider, attempt.model, attempt.effort = (old or new for old, new in zip(previous, rung))
        if attempt.rung() != previous:
            attempts = self.by_item[item]
            current = attempts.get(attempt.rung())
            if attempts.get(previous) is attempt:
                del attempts[previous]
            if current is None or current.order < attempt.order:
                attempts[attempt.rung()] = attempt
        attempt.complexity = attempt.complexity or _text(row, "complexity")
        attempt.risk = attempt.risk or _text(row, "risk")

    def fold(self, core, item, row, pos, stamp):
        event, run = row["event"], _text(row, "run_id")
        if event == "review-round":
            self.review(item, row, run, pos, stamp)
            return
        rung = _outcome_identity(core, self.canonical, row)
        if event in ("select", "select-receipt", "dispatch-check"):
            if core._entry_role(row) != "implementer" or rung[1] is None:
                return
            if event != "dispatch-check" or row.get("result") == "ok":
                self.record_start(core, item, row, rung, run, stamp)
        elif event == "complete":
            self.record_complete(core, item, row, rung, run, stamp)
        elif event in ("escalate", "friction", "stalled-tick"):
            self.record_signal(core, item, row, rung, run, stamp)

    def record_start(self, core, item, row, rung, run, stamp):
        event = row["event"]
        receipt = run if event == "select-receipt" else None
        worker = _text(row, "worker_run") or (None if receipt else run)
        attempt = self.bound(item, worker, rung) if worker else None
        if attempt is None or not self.active(attempt, stamp):
            attempt = self.current(item, rung, stamp, active_only=True) or self.open(item, rung, stamp, started=True)
        self.enrich(item, attempt, rung, row)
        binding_ts = row.get("binding_ts")
        binding = core._ts({"ts": binding_ts}) if binding_ts else None
        if binding:
            attempt.evidence_at = max(attempt.evidence_at or binding, binding)
        if _text(row, "executed_model") and row.get("verified") is not False:
            attempt.version_at = attempt.version_at or binding or stamp
        if receipt:
            attempt.selection = receipt
            self.by_run[item, receipt].append(attempt)
        if worker:
            if not (attempt.worker_runs or attempt.complete or attempt.reviews):
                attempt.initial_run = worker
            self.bind(item, attempt, worker)
            if event != "dispatch-check" or attempt.run is None:
                attempt.run = worker
            if event == "dispatch-check" and worker == attempt.initial_run:
                attempt.dispatch = attempt.dispatch or stamp
        attempt.start = attempt.start or stamp
        attempt.activity = stamp

    def record_complete(self, core, item, row, rung, run, stamp):
        outcome = row.get("outcome")
        final = outcome not in core.HANDBACK_OUTCOMES
        attempt = self.bound(item, run, rung) if run else None
        if attempt is not None:
            self.active(attempt, stamp)
        if attempt is None or attempt.close_reason == "gap":
            attempt = self.current(item, rung, stamp, active_only=True)
            if attempt is None and run is None and final:
                closed = self.review_target(item, rung, None, stamp)
                if closed is not None and closed.close_reason in ("review", "stall") and (
                    closed.complete is None or closed.complete[1].get("outcome") in core.HANDBACK_OUTCOMES
                ):
                    attempt = closed
            if attempt is None:
                attempt = self.open(item, rung, stamp)
        self.enrich(item, attempt, rung, row)
        self.bind(item, attempt, run)
        attempt.rework |= outcome == "rework"
        if attempt.complete is None or attempt.complete[1].get("outcome") in core.HANDBACK_OUTCOMES:
            attempt.complete = stamp, row
        if self.active(attempt, stamp):
            attempt.run = run or attempt.run
            attempt.activity = stamp
            stalled = outcome == "stall" or row.get("failure_class") == "context-cap"
            if final or stalled:
                attempt.close(stamp, "stall" if stalled else "completion")

    def record_signal(self, core, item, row, rung, run, stamp):
        escalated = row["event"] == "escalate"
        if run:
            attempt = self.bound(item, run, rung)
        elif escalated:
            attempt = self.by_item.get(item, {}).get(rung) or self.current(item, rung, stamp)
        else:
            attempt = self.current(item, rung, stamp, active_only=True)
        if attempt is None:
            return
        active = self.active(attempt, stamp)
        if active:
            attempt.activity = stamp
        attempt.evidence_at = max(attempt.evidence_at or stamp, stamp)
        if escalated:
            attempt.escalations.append(_outcome_identity(core, self.canonical, {"rung": row.get("to")}))
            attempt.rework |= row.get("cause") == "rework"
        elif active:
            attempt.close(stamp, "stall")

    def review_target(self, item, rung, run, stamp):
        if run:
            return self.bound(item, run, rung) or self.current(item, rung, stamp, active_only=True)
        attempt = self.current(item, rung, stamp)
        if attempt and not attempt.expired(self.continuation_hours, stamp):
            return attempt
        unknown = self.by_item.get(item, {}).get((None, None, None))
        if unknown and not unknown.worker_runs and not unknown.expired(self.continuation_hours, stamp):
            return unknown
        return None

    def review(self, item, row, reviewer, pos, stamp):
        model = self.canonical(_text(row, "implementer"))
        if not model:
            return
        run, effort = _text(row, "implementer_run"), _text(row, "implementer_effort")
        rung = None, model, effort.lower() if effort else None
        key = item, reviewer or pos
        attempt = self.by_review.get(key)
        if attempt and not _compatible_rung(attempt.rung(), rung):
            return
        attempt = attempt or self.review_target(item, rung, run, stamp) or self.open(item, rung, stamp)
        self.enrich(item, attempt, rung, row)
        self.bind(item, attempt, run)
        self.by_review[key] = attempt
        attempt.reviews[key] = stamp, row
        if self.active(attempt, stamp):
            attempt.run = run or attempt.run
            attempt.activity = stamp
            if _clean_review(attempt.reviews.values(), row):
                attempt.close(stamp, "review")


def _evidence(core, path, aliases, canonical, now, *, continuation_hours, item=None, usage=None):
    reader = core._sibling_module("orch_selection_history")
    rows = reader.ranking_rows(core, path, usage=usage, usage_until=now) if usage is not None else reader.ranking_rows(core, path)
    if item:
        rows = [(pos, row) for pos, row in rows if _item(core, aliases, row) == item
                or (row["event"] == "select-receipt" and row.get("ref") is None
                    and core._alias_repo(_text(row, "repo"), aliases) == item[0])]
    return Evidence(core, aliases, canonical, rows, now, continuation_hours)


def review_context(core, path, aliases, row, now, catalog, assets):
    """Inherit context once, when a new independent review is recorded."""
    item = _item(core, aliases, row)
    if not item or not (model := _text(row, "implementer")):
        return {}
    canonical = _outcome_resolver(core, catalog())
    evidence = _evidence(core, path, aliases, canonical, now, item=item,
                         continuation_hours=_continuation_hours(core, assets))
    attempt = evidence.review_target(item, (None, canonical(model), None), None, now)
    return attempt.context() if attempt else {}


def _turn_tokens(module, usage, canonical, run, start, attempt_model):
    if not module._runs.key(run):
        return None
    observations = []
    for source in module.SOURCES:
        if observation := usage.get(module._run_key(source, run)):
            stamp, model, tokens = observation
            if tokens is not None and (model is None or canonical(model) == attempt_model) and (not start or stamp >= start):
                observations.append((stamp, tokens))
    return max(observations, key=lambda observation: observation[0])[1] if observations else None


def _attempt_tokens(core, usage, canonical, attempt):
    if not usage or not attempt.worker_runs:
        return None
    reader = core._sibling_module("orch_selection_history")
    start = reader._utc_key(attempt.start) if attempt.start else None
    module = core._usage_module()
    observations = [_turn_tokens(module, usage, canonical, run, start, attempt.model) for run in attempt.worker_runs]
    return sum(observations) if None not in observations else None


def _blocking(row, classes):
    counts = row.get("finding_classes")
    if counts in (None, {}) and row.get("result") == "clean":
        return 0
    if not isinstance(counts, dict) or not counts or any(type(n) is not int or n <= 0 for n in counts.values()):
        return None
    return sum(counts.get(kind, 0) for kind in classes)


def _implementation_rounds(reviews):
    rounds = {}
    for number, (_, row) in enumerate(reviews):
        if row.get("scope") not in ("range-diff", "merge-resolution") and row.get("full_rebase") is not True:
            rounds.setdefault(_text(row, "head") or number, []).append(row)
    return list(rounds.values())


def _clean_review(reviews, row):
    rounds = _implementation_rounds(reviews)
    if rounds and all(review.get("result") == "clean" for review in rounds[-1]):
        return True
    head = _text(row, "head")
    return bool(head and all(review.get("result") == "clean"
                             for _, review in reviews if _text(review, "head") == head))


def _first_round_clean(rounds, classes, results):
    if not rounds:
        return None
    first = rounds[0]
    if any(row.get("result") in results and row["result"] != "clean" for row in first):
        return 0
    if all(row.get("result") == "clean" for row in first):
        return int(all(_blocking(row, classes) == 0 for row in first))
    return None


def _outcome(core, usage, canonical, attempt):
    reviews = sorted(attempt.reviews.values(), key=lambda entry: entry[0])
    completed = attempt.complete
    finish = attempt.outcome_time()
    if finish is None:
        return None
    start = attempt.dispatch or attempt.start
    review_module = core._sibling_module("orch_review_rounds")
    classes, results = review_module.REVIEW_BLOCKING_CLASSES, review_module.REVIEW_RESULTS
    blocking = [_blocking(row, classes) for _, row in reviews]
    rounds = _implementation_rounds(reviews)
    preceding_findings = any(row.get("result") in results and row["result"] != "clean"
                             for review_round in rounds[:-1] for row in review_round)
    result = completed[1].get("outcome") if completed else None
    return finish, {
        "recorded": int(completed is not None),
        "derived": int(completed is None),
        "first clean": _first_round_clean(rounds, classes, results),
        "blocking/item": sum(blocking) if blocking and None not in blocking else None,
        "extra rounds": max(0, len(rounds) - 1) if reviews else None,
        "rework": int(attempt.rework or preceding_findings) if rounds or attempt.rework or result == "ok" else None,
        "escalations": len(attempt.escalations),
        "wall min": ((finish - start).total_seconds() / 60, attempt.close_reason == "stall")
        if start and finish >= start else None,
        "tokens": _attempt_tokens(core, usage, canonical, attempt),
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
        bound = ">=" if value is not None and any(censored and lower <= value for (lower, censored), _ in samples["wall min"]) else ""
        parts.append(f"{label} wall min {bound}{fmt(value)}")
    parts.append(f"median tokens {fmt(quantile('tokens', .5))}")
    parts.append("coverage " + "; ".join(f"{', '.join(fields)} {count}" for count, fields in coverage.items()))
    return "; ".join(parts)


def _selectors(raw, canonical):
    arms = []
    for entry in raw.split(","):
        if not entry.strip() or not entry.strip().isprintable():
            return []
        label = entry.strip()
        model, _, effort = label.partition("@")
        provider, sep, model_name = model.partition(":")
        if not model or label.count("@") > 1 or ("@" in label and not effort) or (sep and not (provider and model_name)):
            return []
        if not (model_id := canonical(model_name if sep else model)):
            return []
        arms.append((label, provider if sep else None, model_id, effort.lower() or None))
    return arms


def _comparison_arm(attempt, selectors):
    incomplete = False
    for arm, (_, provider, model, effort) in enumerate(selectors):
        if model != attempt.model:
            continue
        qualifiers = ((provider, attempt.provider), (effort, attempt.effort))
        if any(wanted and known is not None and wanted != known for wanted, known in qualifiers):
            continue
        if all(not wanted or known is not None for wanted, known in qualifiers):
            return arm, False
        incomplete = True
    return None, incomplete


def compare_outcomes(core, a, path, assets, catalog):
    canonical = _outcome_resolver(core, catalog)
    selectors = _selectors(a.compare, canonical)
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
    usage = {}
    evidence = _evidence(core, path, core._repo_aliases(assets), canonical, now, usage=usage,
                         continuation_hours=_continuation_hours(core, assets))
    unattributed, unqualified = 0, 0
    for attempt in evidence.attempts:
        if (a.complexity and a.complexity != attempt.complexity) or (a.risk and a.risk != attempt.risk):
            continue
        arm, missing = _comparison_arm(attempt, selectors)
        if arm is not None:
            if (outcome := _outcome(core, usage, canonical, attempt)) and (since is None or outcome[0] >= since):
                groups[attempt.complexity or "unknown", attempt.risk or "unknown"][arm].append(outcome[1])
        elif (finish := attempt.outcome_time()) is not None and (since is None or finish >= since):
            unattributed += attempt.model is None and attempt.complete is not None
            unqualified += bool(missing)
    lines, shared = [], []
    for (complexity, risk), arms in sorted(groups.items()):
        if all(arms) and "unknown" not in (complexity, risk):
            shared.append(arms)
        for arm, (label, *_) in enumerate(selectors):
            if arms[arm]:
                lines.append(f"complexity={complexity} risk={risk} {core._shown(label, 48)}: " + _metrics([arms], arm, standardized=False))
    print(f"standardized: {len(shared)} shared known stratum/strata (pooled item weights)")
    for arm, (label, *_) in enumerate(selectors):
        print(f"{core._shown(label, 48)}: " + _metrics(shared, arm, standardized=True))
    for line in core._capped(lines):
        print(line)
    if unattributed:
        print(f"advisory: {unattributed} completion(s) lack an attributable implementer model")
    if unqualified:
        print(f"advisory: {unqualified} attempt(s) with a completion lack provider or effort required by --compare")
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
