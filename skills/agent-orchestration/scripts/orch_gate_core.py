"""Combine required evaluations before handing off to external checks."""

from types import MappingProxyType

import orch_gate_contract as c

try:
    import orch_gate_rule_budget as budget_rule
except ImportError:
    budget_rule = None


_REQUIRED = MappingProxyType({
    c.Operation.SELECT: (c.Rule.BUDGET, c.Rule.ELIGIBILITY, c.Rule.FINDINGS),
    c.Operation.LAND: tuple(c.Rule),
})


def combine(operation: c.Operation, facts: c.GateObservation, evidence: tuple[c.GateEvidence, ...] = ()) -> c.Decision:
    """Only observed inputs may enter the public admission path."""
    if type(operation) is not c.Operation or type(facts) is not c.GateObservation:
        raise TypeError("expected a gate operation and observation")
    if type(evidence) is not tuple or any(type(proof) is not c.GateEvidence for proof in evidence):
        raise TypeError("expected a tuple of GateEvidence values")
    return _combine(evaluate_gate(operation, facts), evidence)


def evaluate_gate(operation: c.Operation, facts: c.GateObservation) -> c.Evaluation:
    """Project observed facts onto the required rules before combination."""
    required = _REQUIRED[operation]

    def check(rule, observed):
        if observed is not None and observed.stop is not None:
            return c.Stop(observed.stop)
        if rule not in required:
            return c.Inapplicable()
        return c.Verified(observed.obligations) if observed is not None else None

    budget = budget_rule.evaluate_budget(facts.spend) if budget_rule is not None else None
    eligible = facts.family in facts.eligible_families
    return c.Evaluation(
        budget, c.Verified() if eligible else c.Denied(c.Blocker.INELIGIBLE),
        check(c.Rule.COVERAGE, facts.coverage),
        c.Stop(c.Blocker.BLOCKING_FINAL) if facts.blocking_final else c.Verified(facts.findings),
        check(c.Rule.EXTERNAL, facts.external),
        controlling=facts.controlling, operation=operation,
    )


def _invalid(rule, answer):
    if answer is None or (rule is c.Rule.BUDGET and budget_rule is None):
        return c.GateHold(c.GateFailure.MISSING, rule)
    if type(answer) is c.Problem:
        if answer.missing is not None:
            return c.GateHold(answer.failure, rule, missing=answer.missing)
        return c.GateHold(answer.failure, rule)
    if type(answer) is c.Inapplicable:
        return c.GateHold(c.GateFailure.MISSING, rule)
    expected = c.Budget if rule is c.Rule.BUDGET else c.Verified
    if type(answer) is not expected:
        return c.GateHold(c.GateFailure.UNKNOWN, rule)
    return None


def _order(work, closed):
    pending = {key: set(item.requires) for key, item in work.items()}
    missing = {key for deps in pending.values() for key in deps if key not in work}
    if missing:
        return c.GateHold(c.GateFailure.MISSING, key=min(missing))
    ordered = []
    while pending:
        ready = [work[key] for key, deps in pending.items() if not deps]
        if not ready:
            key = min(pending)
            seen = set()
            while key not in seen:
                seen.add(key)
                key = min(pending[key])
            return c.GateHold(c.GateFailure.CYCLE, key=key)
        item = min(ready, key=lambda item: (item.key not in closed, item.position, item.key))
        ordered.append(item)
        del pending[item.key]
        for deps in pending.values():
            deps.discard(item.key)
    return tuple(ordered)


def _reason_order(identity):
    reason = identity.reason
    if isinstance(reason, c.LabelConflict):
        return (1, reason.requested, reason.recorded)
    return ({c.Reason.MISSING_PROJECT: 0, c.Reason.CONTRADICTORY: 2,
             c.Reason.MISSING_PROOF: 3}.get(reason, 4),)


def identity_hold(identities):
    for identity in sorted(identities, key=_reason_order):
        if identity.reason is c.Reason.MISSING_PROJECT:
            projects = tuple(sorted({name for i in identities for name in i.verified_candidates}))
            identity = c.Identity(c.SameItem.UNRESOLVED, identity.reason, projects)
        if identity.relation is c.SameItem.UNRESOLVED:
            return c.GateHold(c.GateFailure.IDENTITY, identity=identity)
    return None


def _outstanding(work, evidence):
    closed = set()
    unresolved = {}
    for proof in evidence:
        item = work.get(proof.key)
        if item is None or proof.authority != item.authority:
            continue
        if proof.identity.relation is c.SameItem.SAME:
            closed.add(item.key)
        elif proof.identity.relation is c.SameItem.UNRESOLVED:
            unresolved.setdefault(item.key, []).append(proof.identity)
    ordered = _order(work, closed)
    if isinstance(ordered, c.GateHold):
        return ordered
    for item in ordered:
        if item.key in closed:
            continue
        if item.key in unresolved:
            return identity_hold(unresolved[item.key])
        return c.Need(item)
    return c.Continue()


def _complete_obligation(item):
    return bool(item.key.scope and item.key.origin)


def _combine(inputs: c.Evaluation, evidence: tuple[c.GateEvidence, ...] = ()) -> c.Decision:
    answers = (
        (c.Rule.BUDGET, inputs.budget),
        (c.Rule.ELIGIBILITY, inputs.eligibility),
        (c.Rule.COVERAGE, inputs.coverage),
        (c.Rule.FINDINGS, inputs.findings),
        (c.Rule.EXTERNAL, inputs.external),
    )
    required = tuple((rule, answer) for rule, answer in answers
                     if rule in _REQUIRED[inputs.operation] or type(answer) is c.Stop)
    for _, answer in required:
        if type(answer) is c.Stop:
            return answer
    for _, answer in required:
        if type(answer) is c.Denied:
            return answer
        if type(answer) is c.Budget and answer.denial is not None:
            return c.Denied(answer.denial)
    work = {}
    for rule, answer in required:
        invalid = _invalid(rule, answer)
        if invalid:
            return invalid
        if isinstance(answer, (c.Verified, c.Budget)):
            for item in sorted(answer.obligations, key=lambda row: (_complete_obligation(row), row.key)):
                if not _complete_obligation(item):
                    return c.GateHold(c.GateFailure.MISSING, rule, item.key)
                if item.key in work and work[item.key] != item:
                    return c.GateHold(c.GateFailure.CONFLICT, rule, item.key)
                work[item.key] = item
    controlling = []
    for identity in inputs.controlling:
        if identity.relation is c.SameItem.UNRESOLVED:
            controlling.append(identity)
    return identity_hold(controlling) or _outstanding(work, evidence)
